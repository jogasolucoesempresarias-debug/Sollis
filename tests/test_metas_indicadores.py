"""Metas por indicador (venda, clientes, mix) por vendedor e mês — o painel de Metas da Multpel na Sollis.
Gravação/validação/histórico num banco TEMPORÁRIO; rotas no modo Postgres sobre a base SINTÉTICA (joga_demo)."""
import uuid

import psycopg2
import pytest

import equipe
import server
from tests.conftest import login_as

USU = {'id': None, 'nome': 'teste-metas'}


@pytest.fixture
def banco():
    app = server._db_app()
    params = app.get_dsn_parameters()
    app.close()
    nome = 'metas_ind_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    c = psycopg2.connect(dbname=nome, **kw)
    yield c
    c.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def test_salvar_validar_e_historico(banco):
    n = equipe.salvar_metas_indicadores(banco, 202612, [
        {'codusur': 1, 'venda': '150000,50', 'clientes': '20', 'mix': 8},
        {'codusur': 2, 'venda': '', 'clientes': 0, 'mix': None}], USU)       # tudo vazio/0 = sem meta: nada grava
    assert n == 3
    assert equipe.metas_indicadores(banco, 202612) == {1: {'venda': 150000.5, 'clientes': 20, 'mix': 8}}
    # só o indicador informado muda; clientes/mix são inteiros
    assert equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'mix': '9.6'}], USU) == 1
    assert equipe.metas_indicadores(banco, 202612)[1] == {'venda': 150000.5, 'clientes': 20, 'mix': 10}
    assert equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'mix': 10}], USU) == 0   # igual: não registra
    for ruim in ({'codusur': 1, 'venda': -1}, {'codusur': 1, 'clientes': 'abc'}):
        with pytest.raises(ValueError):
            equipe.salvar_metas_indicadores(banco, 202612, [ruim], USU)
    with pytest.raises(ValueError):
        equipe.salvar_metas_indicadores(banco, 202613, [], USU)            # mês inválido
    # zerar tudo apaga a linha
    equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'venda': 0, 'clientes': '', 'mix': ''}], USU)
    assert equipe.metas_indicadores(banco, 202612) == {}
    with banco.cursor() as cur:
        cur.execute("SELECT indicador, antes, depois FROM meta_indicador_hist ORDER BY id")
        hist = cur.fetchall()
    assert [h[0] for h in hist] == ['venda', 'clientes', 'mix', 'mix', 'venda', 'clientes', 'mix']
    assert hist[0][1] is None and float(hist[0][2]) == 150000.5


def test_falha_no_meio_nao_grava_nada(banco):
    with pytest.raises(ValueError):
        equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'venda': 100},
                                                        {'codusur': 2, 'venda': -5}], USU)
    assert equipe.metas_indicadores(banco, 202612) == {}


def _pg(client, usuario, monkeypatch):
    server._R.flushall()
    monkeypatch.setitem(server.CONFIG, 'data_source', 'postgres')
    login_as(client, usuario['email'], usuario['senha'])


def test_painel_e_editor(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    r = client.get('/api/metas/indicadores').get_json()
    assert r['ok'] and set(r['total']) == {'venda', 'clientes', 'mix'}
    assert {'meta', 'realizado', 'falta', 'necessidade_dia', 'projecao', 'pct_realizado', 'pct_projecao'} <= set(r['total']['venda'])
    assert r['meses'][0] > r['anomes']                       # o mês que vem, para lançar a meta antes
    vend = r['vendedores']
    if len(vend) > 1:
        # venda soma; clientes/mix são distintos (o total não passa da soma das linhas)
        assert abs(r['total']['venda']['realizado'] - sum(v['venda']['realizado'] for v in vend)) < 0.05
        assert r['total']['clientes']['realizado'] <= sum(v['clientes']['realizado'] for v in vend)
    ed = client.get(f"/api/admin/metas/indicadores?anomes={r['anomes']}").get_json()
    assert [v['codusur'] for v in ed['vendedores']] and {'venda', 'clientes', 'mix', 'venda_real'} <= set(ed['vendedores'][0])
    sg = client.get(f"/api/admin/metas/indicadores/sugestao?anomes={r['anomes']}&metodo=ano_anterior&crescimento=0.1").get_json()
    assert sg['ok'] and sg['metodo'] == 'ano_anterior' and str(ed['vendedores'][0]['codusur']) in sg['sugestao']
    assert client.put('/api/admin/metas/indicadores', json={'anomes': r['anomes'], 'metas': 'x'}).status_code == 400


def test_vendedor_ve_so_a_propria_e_nao_edita(client, usuario_vendedor, monkeypatch):
    _pg(client, usuario_vendedor, monkeypatch)
    r = client.get('/api/metas/indicadores?codusur=999999').get_json()
    assert r['ok'] and r['codusur'] == usuario_vendedor['codusur']
    assert [v['codusur'] for v in r['vendedores']] == [usuario_vendedor['codusur']]
    assert r['vendedores_opcoes'] == [] and r['venda_fora_da_meta'] is None
    assert client.get('/api/admin/metas/indicadores').status_code in (302, 401, 403)
    assert client.put('/api/admin/metas/indicadores', json={'anomes': 202612, 'metas': []}).status_code in (302, 401, 403)
