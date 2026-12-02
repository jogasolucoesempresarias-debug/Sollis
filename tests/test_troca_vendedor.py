"""Troca do vendedor (dono da carteira) feita na plataforma, por cima da planilha.

Banco analítico TEMPORÁRIO criado aqui; no banco do app só linhas de clientes fictícios (apagadas no fim).
"""
import uuid

import psycopg2
import pytest

import carteira_dono as dono
from tests.conftest import login_as

USU = {'id': None, 'nome': 'teste-troca'}
CLI = 990001   # código de cliente que não existe na base real


@pytest.fixture
def bancos():
    import server
    app = server._db_app()
    params = app.get_dsn_parameters()
    nome = 'troca_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    ana = psycopg2.connect(dbname=nome, **kw)
    with ana.cursor() as cur:
        cur.execute(f"""
            CREATE TABLE pcusuari (codusur INTEGER PRIMARY KEY, nome TEXT, codsupervisor INTEGER);
            CREATE TABLE pcclient (codcli INTEGER PRIMARY KEY, cliente TEXT, codusur1 INTEGER);
            CREATE TABLE faturamento_vendas (codcli INTEGER, codusur INTEGER, codsupervisor INTEGER, vlvenda NUMERIC);
            CREATE TABLE carga_parametro (chave TEXT PRIMARY KEY, valor TEXT);
            INSERT INTO carga_parametro VALUES ('regua_vendedor', 'carteira');
            INSERT INTO pcusuari VALUES (1, 'Ana', 1), (2, 'Beto', 1);
            INSERT INTO pcclient VALUES ({CLI}, 'Cliente Teste', 1), ({CLI + 1}, 'Outro', 1);
            INSERT INTO faturamento_vendas VALUES ({CLI}, 1, 1, 100), ({CLI}, 1, 1, 50), ({CLI + 1}, 1, 1, 70);""")
    ana.commit()
    yield app, ana
    with app.cursor() as cur:
        cur.execute("DELETE FROM cliente_vendedor WHERE codcli IN (%s, %s)", (CLI, CLI + 1))
        cur.execute("DELETE FROM cliente_vendedor_hist WHERE codcli IN (%s, %s)", (CLI, CLI + 1))
    app.commit()
    app.close()
    ana.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def _dono(ana, cc):
    with ana.cursor() as cur:
        cur.execute("SELECT codusur1 FROM pcclient WHERE codcli = %s", (cc,))
        d = cur.fetchone()[0]
        cur.execute("SELECT DISTINCT codusur FROM faturamento_vendas WHERE codcli = %s", (cc,))
        return d, sorted(r[0] for r in cur.fetchall())


def test_troca_vale_na_hora_com_historico_e_vendas_juntas(bancos):
    app, ana = bancos
    assert dono.trocar(app, ana, CLI, 2, USU, 'assumiu a carteira') == {'antes': 1, 'depois': 2}
    assert _dono(ana, CLI) == (2, [2])                 # régua carteira: as vendas acompanham o dono
    assert _dono(ana, CLI + 1) == (1, [1])             # o outro cliente não mexe
    assert dono.em_vigor(app, CLI)['antes'] == 1       # o vendedor da planilha fica guardado
    h = dono.historico(app, CLI)
    assert h[0]['antes'] == 'Ana' and h[0]['depois'] == 'Beto' and h[0]['motivo'] == 'assumiu a carteira'
    assert dono.trocar(app, ana, CLI, 2, USU) is None  # já é dele: nada muda


def test_regua_linha_nao_mexe_nas_vendas(bancos):
    app, ana = bancos
    with ana.cursor() as cur:
        cur.execute("UPDATE carga_parametro SET valor = 'linha'")
    ana.commit()
    dono.trocar(app, ana, CLI, 2, USU)
    assert _dono(ana, CLI) == (2, [1])


def test_carga_reaplica_e_troca_cai_quando_a_planilha_ja_tem(bancos):
    app, ana = bancos
    dono.trocar(app, ana, CLI, 2, USU)
    with ana.cursor() as cur:   # carga da planilha regravou a aba antiga
        cur.execute("UPDATE pcclient SET codusur1 = 1 WHERE codcli = %s", (CLI,))
        cur.execute("UPDATE faturamento_vendas SET codusur = 1 WHERE codcli = %s", (CLI,))
    ana.commit()
    assert dono.reaplicar(app, ana) == (1, 0) and _dono(ana, CLI) == (2, [2])
    with ana.cursor() as cur:   # a planilha foi atualizada com o mesmo vendedor
        cur.execute("UPDATE pcclient SET codusur1 = 2 WHERE codcli = %s", (CLI,))
    ana.commit()
    assert dono.reaplicar(app, ana, pode_cair=False) == (0, 0) and dono.em_vigor(app, CLI)   # carga do Athenas: não derruba
    assert dono.reaplicar(app, ana) == (0, 1) and dono.em_vigor(app, CLI) is None


def test_vendedor_inexistente(bancos):
    app, ana = bancos
    with pytest.raises(ValueError):
        dono.trocar(app, ana, CLI, 99, USU)


def test_so_admin_troca(client, usuario_vendedor, usuario_viewer, usuario_supervisor):
    for u in (usuario_vendedor, usuario_viewer, usuario_supervisor):
        login_as(client, u['email'], u['senha'])
        assert client.post(f'/api/cadastro/clientes/{CLI}/vendedor', json={'codusur': 2}).status_code == 403
        client.get('/logout')
