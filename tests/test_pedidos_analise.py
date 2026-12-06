"""Tela Pedidos (pedido.analise): cartões, escopo do vendedor e filtros. Banco TEMPORÁRIO: não toca dado real."""
import uuid
from datetime import date, timedelta

import psycopg2
import pytest

import pedido as ped_mod

USU = {'id': None, 'nome': 'teste-analise'}


@pytest.fixture
def conn():
    import server
    app = server._db_app()
    params = app.get_dsn_parameters()
    app.close()
    nome = 'pedidos_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    c = psycopg2.connect(dbname=nome, **kw)
    with c.cursor() as cur:            # garantir_tabelas roda uma vez por processo: aqui o DDL vai direto
        cur.execute(ped_mod.DDL)
    c.commit()
    yield c
    c.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def _pedido(c, codusur, cliente, qtd, preco, codcli=None, empresa=1):
    itens, totais = ped_mod.calcular([{'codprod': 1, 'descricao': 'Produto A', 'unidade': 'L', 'qtd': qtd,
                                       'preco_ref': preco, 'ipi_pct': 0}])
    cab = {'uuid': 'analise-' + uuid.uuid4().hex, 'empresa': empresa, 'codcli': codcli, 'cliente_nome': cliente,
           'cliente_novo': None if codcli else {'nome': cliente, 'cnpj': '', 'telefone': '', 'cidade': ''},
           'codusur': codusur, 'vendedor_nome': f'Vendedor {codusur}', 'prazo': '30', 'a_vista': False, 'observacao': None}
    return ped_mod.gravar(c, cab, itens, totais, USU)[0]


def test_cartoes_escopo_e_filtros(conn):
    c = conn
    p1 = _pedido(c, 1, 'Cliente Um', 10, 10, codcli=501)            # R$ 100
    p2 = _pedido(c, 1, 'Cliente Dois', 20, 10, codcli=502)          # R$ 200 → faturado
    p3 = _pedido(c, 2, 'Cliente Novo', 5, 10, empresa=2)            # R$ 50 → cancelado
    ped_mod.faturar(c, p2, '13350', USU)
    ped_mod.cancelar(c, p3, 'desistiu', USU)
    hoje = date.today()
    d0, d1 = hoje - timedelta(days=2), hoje + timedelta(days=1)

    r = ped_mod.analise(c, d0, d1)
    k = r['kpis']
    assert (k['pedidos'], k['cancelados'], k['faturados'], k['em_aberto']) == (3, 1, 1, 1)
    assert k['valor'] == pytest.approx(300)           # cancelado fica fora do valor
    assert k['ticket'] == pytest.approx(150)
    assert k['pct_faturado'] == pytest.approx(.5)
    assert k['clientes_novos'] == 1
    assert sum(s['valor'] for s in r['semanas']) == pytest.approx(300)
    assert {v['codusur']: v['pedidos'] for v in r['por_vendedor']} == {1: 2, 2: 1}
    assert {x['id'] for x in r['lista']} == {p1, p2, p3}

    # vendedor só enxerga os dele (escopo), mesmo pedindo outro código
    r = ped_mod.analise(c, d0, d1, codusur=2, codusurs=[1])
    assert r['lista'] == []
    assert {x['id'] for x in ped_mod.analise(c, d0, d1, codusurs=[1])['lista']} == {p1, p2}
    # filtros
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, status='aberto')['lista']] == [p1]
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, status='cancelado')['lista']] == [p3]
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, empresa=2)['lista']] == [p3]
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, q='13350')['lista']] == [p2]
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, q=str(p1))['lista']] == [p1]   # nº exato, não "contém"
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, q='1335')['lista']] == []
    assert [x['id'] for x in ped_mod.analise(c, d0, d1, q='dois')['lista']] == [p2]
    # fora do período
    assert ped_mod.analise(c, hoje - timedelta(days=60), hoje - timedelta(days=30))['kpis']['pedidos'] == 0
