"""Lote de 06/12/2026 (apontamentos da Sollis): crescimento do Dashboard pelo período, gráfico da tela
Vendedores pelos vendedores filtrados, vendedor exato + PDF, carteira com "compraram em 12m" e o pedido
do app mais novo que a base. Modo Postgres sobre a base SINTÉTICA (joga_demo)."""
import server
import provider_sql
from tests.conftest import login_as


def _pg(client, usuario_admin, monkeypatch):
    server._R.flushall()
    monkeypatch.setitem(server.CONFIG, 'data_source', 'postgres')
    login_as(client, usuario_admin['email'], usuario_admin['senha'])


def test_crescimento_segue_o_periodo(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    doze = client.get('/api/dashboard/yoy').get_json()
    assert 'info' not in doze                                   # sem período: o contrato antigo (12m)
    for per in ('mes_anterior', '3m'):
        r = client.get(f'/api/dashboard/yoy?periodo={per}').get_json()
        k = client.get(f'/api/dashboard/kpis?periodo={per}').get_json()
        assert r['yoy'] == k['yoy_mes']                         # o gráfico e o % dos cards: a mesma conta
        assert r['info']['periodo'] == k['yoy_mes_info']['periodo']
    assert client.get('/api/dashboard/yoy?periodo=3m').get_json()['yoy'] != \
        client.get('/api/dashboard/yoy?periodo=mes_anterior').get_json()['yoy']


def test_mix_do_crescimento_e_cliente_por_produto():
    rbac = {'role': 'admin'}
    with provider_sql.analytics_conn() as c:
        cur = c.cursor()
        d0, d1 = provider_sql.periodo_sql('mes_anterior')
        mix = provider_sql._yoy_metricas(cur, d0, d1, rbac)[3]
        cur.execute("SELECT count(DISTINCT (codcli, codprod)) FROM faturamento_vendas "
                    "WHERE dtsaida BETWEEN %s AND %s AND codoper='S'", (d0, d1))
        assert mix == cur.fetchone()[0]


def test_serie_positivacao_pelos_vendedores_da_tela(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    todos = client.get('/api/serie/positivacao?periodo=12m').get_json()['rows']
    rank = client.get('/api/vendedores?tipovend=').get_json()['vendedores']
    cu = rank[0]['codusur']
    um = client.get(f'/api/serie/positivacao?periodo=12m&codusurs={cu}').get_json()['rows']
    so = client.get(f'/api/serie/positivacao?periodo=12m&codusur={cu}').get_json()['rows']
    assert um == so                                              # a lista com um = o cockpit dele
    assert sum(r['Clientes'] for r in um) < sum(r['Clientes'] for r in todos)
    assert client.get('/api/serie/positivacao?codusurs=1,x').status_code == 400


def test_vendedor_exato_e_pdf(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    rank = client.get('/api/vendedores?tipovend=').get_json()['vendedores']
    cu = rank[0]['codusur']
    r = client.get(f'/api/vendedores?tipovend=&codusur={cu}').get_json()
    assert [v['codusur'] for v in r['vendedores']] == [cu]
    pdf = client.get(f'/api/vendedores/pdf?tipovend=&codusur={cu}')
    assert pdf.status_code == 200 and pdf.data[:4] == b'%PDF'
    assert 'attachment' in pdf.headers['Content-Disposition']
    equipe = client.get('/api/vendedores/pdf?tipovend=')
    assert equipe.status_code == 200 and equipe.data[:4] == b'%PDF'
    cab, linhas = server._linhas_pdf_vendedores(rank)
    assert not any('ucro' in h or 'argem' in h for h in cab)    # base sem custo: sem lucro/margem
    assert len(linhas) == len(rank)


def test_carteira_conta_quem_comprou_em_12m(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    tudo = client.get('/api/carteira/clientes?limit=1').get_json()
    assert 0 < tudo['compraram_12m'] <= tudo['total']
    cu = client.get('/api/vendedores?tipovend=').get_json()['vendedores'][0]['codusur']
    r = client.get(f'/api/carteira/clientes?vendedor={cu}&limit=1000').get_json()   # a página cobre tudo
    assert r['total'] <= 1000
    assert r['compraram_12m'] == sum(1 for c in r['rows'] if (c.get('frequencia_12m') or 0) > 0)


def test_pedido_do_app_mais_novo_que_a_base(monkeypatch):
    from datetime import date

    class Cur:
        def __init__(self, linhas): self.linhas = linhas
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass
        def fetchall(self): return self.linhas

    class Conn:
        def cursor(self): return Cur([(1, 77, 'faturado', date(2026, 12, 6), 500),
                                      (2, 78, 'a_faturar', date(2026, 11, 1), 90)])
        def close(self): pass

    monkeypatch.setattr(server, '_db_app', lambda: Conn())
    base = [{'codcli': 1, 'ultima_compra': '2025-02-28'}, {'codcli': 2, 'ultima_compra': '2026-11-10'},
            {'codcli': 3, 'ultima_compra': '2026-11-10'}]
    rows = list(base)
    server._marcar_pedido_app(rows)
    assert rows[0]['pedido_app'] == {'id': 77, 'status': 'faturado', 'data': '2026-12-06', 'total': 500.0, 'faturado': True}
    assert 'pedido_app' not in rows[1]                           # a base já tem venda mais nova que o pedido
    assert 'pedido_app' not in rows[2]
    assert 'pedido_app' not in base[0]                           # não suja a linha original (cache)
