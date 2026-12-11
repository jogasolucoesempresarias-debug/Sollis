"""Regras do cliente (ficha em Cadastros, 11/12/2026): empresa do grupo (venda sai das análises e volta) e vendedor
por divisão (por cima do dono; desligar devolve ao dono), valendo na hora e de novo depois de toda carga.
Banco TEMPORÁRIO (faz as vezes do banco do app e da base analítica) + a rota com a base sintética."""
import uuid

import psycopg2
import pytest

import regras_cliente as rc
import server
from carga import planilha_vendas as pv
from tests.conftest import login_as

USU = {'id': None, 'nome': 'teste-regras'}


@pytest.fixture
def banco():
    app = server._db_app()
    params = app.get_dsn_parameters()
    app.close()
    nome = 'regras_cli_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    c = psycopg2.connect(dbname=nome, **kw)
    with c.cursor() as cur:
        cur.execute(pv.SCHEMA.read_text(encoding='utf-8'))
        cur.execute(CADASTRO + FV)
    c.commit()
    yield c
    c.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


CADASTRO = """
INSERT INTO pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) VALUES (7, 'Leo', 1, 'R', 'N'), (4, 'Edu', 1, 'R', 'N');
INSERT INTO pcclient (codcli, cliente, fantasia, codusur1, bloqueio) VALUES (1, 'IGM', 'IGM', 7, 'N'), (2, 'Grupo', 'Grupo', 7, 'N');
"""
FV = """
INSERT INTO faturamento_vendas (numtransvenda, numnota, dtsaida, codcli, codusur, codsupervisor, codprod, codepto, codfilial,
                                codoper, qt, vlvenda, icmsretido, vlfecp, vlcustofin) VALUES
  (1, 10, '2026-11-02', 1, 7, 1, 1, 6, '1', 'S', 1, 100, 0, 0, 0),   -- ácido
  (1, 10, '2026-11-02', 1, 7, 1, 2, 7, '1', 'S', 1, 50, 0, 0, 0),    -- águas
  (2, 11, '2026-11-03', 2, 7, 1, 2, 7, '1', 'S', 1, 900, 0, 0, 0);   -- venda para a empresa do grupo
"""


def _q(c, sql, *a):
    with c.cursor() as cur:
        cur.execute(sql, a)
        return cur.fetchall()


def test_empresa_do_grupo_sai_e_volta(banco):
    assert rc.marcar_interno(banco, banco, 2, True, USU) == 1
    assert _q(banco, "SELECT count(*) FROM faturamento_vendas WHERE codcli = 2") == [(0,)]
    assert _q(banco, f"SELECT sum(vlvenda) FROM {rc.LADO} WHERE codcli = 2")[0][0] == 900
    assert rc.marcar_interno(banco, banco, 2, True, USU) is None            # já estava: nada muda
    assert rc.marcar_interno(banco, banco, 2, False, USU) == 1
    assert _q(banco, "SELECT sum(vlvenda) FROM faturamento_vendas WHERE codcli = 2")[0][0] == 900
    assert [h['depois'] for h in rc.historico(banco, 2)] == ['não', 'sim']


def test_vendedor_por_divisao_e_volta_ao_dono(banco):
    nomes = {7: 'Leo', 4: 'Edu', ('d', 6): 'ÁCIDOS'}
    assert rc.definir_divisao(banco, banco, 1, 6, 4, USU, nomes) == 1
    assert _q(banco, "SELECT codepto, codusur FROM faturamento_vendas WHERE codcli = 1 ORDER BY codepto") == [(6, 4), (7, 7)]
    assert _q(banco, "SELECT codusur1 FROM pcclient WHERE codcli = 1") == [(7,)]       # o dono não muda
    h = rc.historico(banco, 1)[0]
    assert h['regra'] == 'Vendedor de ÁCIDOS' and h['antes'] == 'dono da carteira' and h['depois'] == 'Edu'
    assert rc.definir_divisao(banco, banco, 1, 6, None, USU, nomes) == 1                # desliga: volta ao dono
    assert _q(banco, "SELECT codusur FROM faturamento_vendas WHERE codcli = 1 AND codepto = 6") == [(7,)]


def test_carga_nova_reaplica_tudo(banco):
    rc.marcar_interno(banco, banco, 2, True, USU)
    rc.definir_divisao(banco, banco, 1, 6, 4, USU)
    # a carga apaga e regrava a venda (as linhas voltam como vieram da fonte)
    with banco.cursor() as cur:
        cur.execute("TRUNCATE faturamento_vendas")
        cur.execute(FV)
    banco.commit()
    assert rc.reaplicar(banco, banco, depois_da_carga=True) == (1, 1)
    assert _q(banco, "SELECT count(*) FROM faturamento_vendas WHERE codcli = 2") == [(0,)]
    assert _q(banco, f"SELECT count(*) FROM {rc.LADO}") == [(1,)]                     # a do lado recomeça, sem duplicar
    assert _q(banco, "SELECT codusur FROM faturamento_vendas WHERE codcli = 1 AND codepto = 6") == [(4,)]


def test_reaplicar_fora_da_carga_nao_perde_venda_interna(banco):
    rc.marcar_interno(banco, banco, 2, True, USU)
    rc.reaplicar(banco, banco)                       # ex.: troca de dono / produto reclassificado
    rc.reaplicar(banco, banco, codcli=2)
    assert _q(banco, f"SELECT sum(vlvenda) FROM {rc.LADO} WHERE codcli = 2")[0][0] == 900
    assert rc.marcar_interno(banco, banco, 2, False, USU) == 1   # desmarcar ainda devolve a venda
    assert _q(banco, "SELECT sum(vlvenda) FROM faturamento_vendas WHERE codcli = 2")[0][0] == 900


def test_rota_so_admin(client, usuario_admin, usuario_vendedor, monkeypatch):
    server._R.flushall()
    monkeypatch.setitem(server.CONFIG, 'data_source', 'postgres')
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    assert client.post('/api/cadastro/clientes/1/regras', json={'interno': True}).status_code == 403
    assert client.get('/api/cadastro/regras/internos').get_json()['clientes'] == []
    client.get('/logout')
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    cod = client.get('/api/carteira/clientes?limit=1').get_json()['rows'][0]['codcli']
    ficha = client.get(f'/api/cadastro/clientes/{cod}').get_json()
    assert ficha['regras'] is not None and 'interno' in ficha['regras'] and 'divisoes' in ficha['regras']
    assert client.post(f'/api/cadastro/clientes/{cod}/regras', json={}).status_code == 400
    assert client.post(f'/api/cadastro/clientes/{cod}/regras', json={'codepto': 1, 'codusur': 99999999}).status_code == 400


def test_produto_novo_do_erp_so_admin(client, usuario_admin, usuario_vendedor, monkeypatch):
    server._R.flushall()
    monkeypatch.setitem(server.CONFIG, 'data_source', 'postgres')
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    assert client.get('/api/cadastro/produtos/novos').get_json()['produtos'] == []
    assert client.post('/api/cadastro/produtos/1/divisao', json={'codepto': 1}).status_code == 403
    client.get('/logout')
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    assert client.get('/api/cadastro/produtos/novos').get_json()['ok']
    assert client.post('/api/cadastro/produtos/1/divisao', json={}).status_code == 400
