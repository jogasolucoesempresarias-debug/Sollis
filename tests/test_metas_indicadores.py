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
        {'codusur': 1, 'codfilial': 1, 'venda': '150000,50', 'clientes': '20', 'mix': 8},
        {'codusur': 2, 'codfilial': 1, 'venda': '', 'clientes': 0, 'mix': None}], USU)   # tudo vazio/0 = sem meta
    assert n == 3
    assert equipe.metas_indicadores(banco, 202612) == {1: {1: {'venda': 150000.5, 'clientes': 20, 'mix': 8}}}
    # só o indicador informado muda; clientes/mix são inteiros
    assert equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'codfilial': 1, 'mix': '9.6'}], USU) == 1
    assert equipe.metas_indicadores(banco, 202612)[1][1] == {'venda': 150000.5, 'clientes': 20, 'mix': 10}
    assert equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'codfilial': 1, 'mix': 10}], USU) == 0
    for ruim in ({'codusur': 1, 'codfilial': 1, 'venda': -1}, {'codusur': 1, 'codfilial': 1, 'clientes': 'abc'},
                 {'codusur': 1, 'venda': 10}):                                     # sem empresa: recusa
        with pytest.raises(ValueError):
            equipe.salvar_metas_indicadores(banco, 202612, [ruim], USU)
    with pytest.raises(ValueError):
        equipe.salvar_metas_indicadores(banco, 202613, [], USU)            # mês inválido
    # zerar tudo apaga a linha
    equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'codfilial': 1, 'venda': 0, 'clientes': '', 'mix': ''}], USU)
    assert equipe.metas_indicadores(banco, 202612) == {}
    with banco.cursor() as cur:
        cur.execute("SELECT indicador, antes, depois, codfilial FROM meta_indicador_hist ORDER BY id")
        hist = cur.fetchall()
    assert [h[0] for h in hist] == ['venda', 'clientes', 'mix', 'mix', 'venda', 'clientes', 'mix']
    assert hist[0][1] is None and float(hist[0][2]) == 150000.5 and {h[3] for h in hist} == {1}


def test_por_empresa_e_soma_nas_duas(banco):
    equipe.salvar_metas_indicadores(banco, 202612, [
        {'codusur': 1, 'codfilial': 1, 'venda': 100000, 'clientes': 20, 'mix': 8},
        {'codusur': 1, 'codfilial': 2, 'venda': 30000, 'clientes': 5, 'mix': ''},
        {'codusur': 2, 'codfilial': 2, 'venda': 10000}], USU)
    m = equipe.metas_indicadores(banco, 202612)
    assert equipe.meta_no_escopo(m[1], 1) == {'venda': 100000.0, 'clientes': 20, 'mix': 8}
    assert equipe.meta_no_escopo(m[1], 2) == {'venda': 30000.0, 'clientes': 5, 'mix': None}
    assert equipe.meta_no_escopo(m[1]) == {'venda': 130000.0, 'clientes': 25, 'mix': 8}       # as duas = soma
    assert equipe.meta_no_escopo(m[2], 1) == {'venda': None, 'clientes': None, 'mix': None}   # só vende na Active
    assert equipe.meta_no_escopo(None) == {'venda': None, 'clientes': None, 'mix': None}


def test_tabela_antiga_migra_e_meta_sem_empresa_e_trocada(banco):
    # tabela de antes de 09/12/2026 (sem empresa), com uma meta lançada
    with banco.cursor() as cur:
        cur.execute("""CREATE TABLE meta_indicador (anomes INTEGER NOT NULL, codusur INTEGER NOT NULL,
                         venda NUMERIC(14,2), clientes INTEGER, mix INTEGER, usuario_nome TEXT,
                         em TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (anomes, codusur));
                       CREATE TABLE meta_indicador_hist (id SERIAL PRIMARY KEY, anomes INTEGER NOT NULL,
                         codusur INTEGER NOT NULL, indicador TEXT NOT NULL, antes NUMERIC(14,2), depois NUMERIC(14,2),
                         usuario_id INTEGER, usuario_nome TEXT, em TIMESTAMPTZ NOT NULL DEFAULT NOW());
                       INSERT INTO meta_indicador (anomes, codusur, venda) VALUES (202612, 1, 50000);""")
    banco.commit()
    m = equipe.metas_indicadores(banco, 202612)                       # migra na 1ª chamada
    assert m == {1: {0: {'venda': 50000.0, 'clientes': None, 'mix': None}}}
    assert equipe.meta_no_escopo(m[1]) == {'venda': 50000.0, 'clientes': None, 'mix': None}   # entra só nas duas
    assert equipe.meta_no_escopo(m[1], 1)['venda'] is None
    equipe.garantir_tabelas(banco)                                    # de novo: não quebra (já migrou)
    # salvar sem limpar mantém a antiga; com limpar (o editor), a antiga sai e fica no histórico
    equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'codfilial': 1, 'venda': 40000}], USU)
    assert set(equipe.metas_indicadores(banco, 202612)[1]) == {0, 1}
    n = equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'codfilial': 2, 'venda': 12000}], USU,
                                        limpar_sem_empresa=True)
    assert n == 2 and set(equipe.metas_indicadores(banco, 202612)[1]) == {1, 2}
    with banco.cursor() as cur:
        cur.execute("SELECT codfilial, antes, depois FROM meta_indicador_hist WHERE codfilial = 0")
        assert [(f, float(a), d) for f, a, d in cur.fetchall()] == [(0, 50000.0, None)]


def test_falha_no_meio_nao_grava_nada(banco):
    with pytest.raises(ValueError):
        equipe.salvar_metas_indicadores(banco, 202612, [{'codusur': 1, 'codfilial': 1, 'venda': 100},
                                                        {'codusur': 2, 'codfilial': 1, 'venda': -5}], USU)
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
    emps = [str(e['codfilial']) for e in ed['empresas']]
    assert emps and [v['codusur'] for v in ed['vendedores']]
    v0 = ed['vendedores'][0]
    assert set(v0['metas']) == set(emps) == set(v0['venda_real']) and set(v0['metas'][emps[0]]) == {'venda', 'clientes', 'mix'}
    sg = client.get(f"/api/admin/metas/indicadores/sugestao?anomes={r['anomes']}&metodo=ano_anterior&crescimento=0.1").get_json()
    assert sg['ok'] and sg['metodo'] == 'ano_anterior' and set(sg['sugestao']) == set(emps)
    assert str(v0['codusur']) in sg['sugestao'][emps[0]]
    assert client.put('/api/admin/metas/indicadores', json={'anomes': r['anomes'], 'metas': 'x'}).status_code == 400
    ruim = [{'codusur': v0['codusur'], 'codfilial': 99, 'venda': 1}]           # empresa que não existe
    assert client.put('/api/admin/metas/indicadores', json={'anomes': r['anomes'], 'metas': ruim}).status_code == 400


def test_vendedor_ve_so_a_propria_e_nao_edita(client, usuario_vendedor, monkeypatch):
    _pg(client, usuario_vendedor, monkeypatch)
    r = client.get('/api/metas/indicadores?codusur=999999').get_json()
    assert r['ok'] and r['codusur'] == usuario_vendedor['codusur']
    assert [v['codusur'] for v in r['vendedores']] == [usuario_vendedor['codusur']]
    assert r['vendedores_opcoes'] == [] and r['venda_fora_da_meta'] is None
    assert client.get('/api/admin/metas/indicadores').status_code in (302, 401, 403)
    assert client.put('/api/admin/metas/indicadores', json={'anomes': 202612, 'metas': []}).status_code in (302, 401, 403)
