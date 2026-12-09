"""Lote de 09/12/2026 (apontamentos da Sollis/JV): vendedor na lista do Próximo Pedido, plano de ação no
app do vendedor, aba Tratativas (da Multpel), maior item da Curva ABC sempre A, top 10 clientes no item
da curva e metas por empresa no painel. Modo Postgres sobre a base SINTÉTICA (joga_demo)."""
import os

import server
from tests.conftest import login_as

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _pg(client, usuario, monkeypatch):
    server._R.flushall()
    monkeypatch.setitem(server.CONFIG, 'data_source', 'postgres')
    login_as(client, usuario['email'], usuario['senha'])


def test_proximo_pedido_traz_o_vendedor(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    r = client.get('/api/carteira/proximo-pedido?janela=7d&limit=50').get_json()
    assert r['ok'] and all('vendedor' in x for x in r['rows'])
    csv = client.get('/api/carteira/proximo-pedido/csv?janela=7d')
    assert csv.status_code == 200
    cab = [l for l in csv.get_data(as_text=True).splitlines() if l.startswith('CodCli')][0]
    assert cab.split(';')[:3] == ['CodCli', 'Cliente', 'Vendedor'] or cab.split(',')[:3] == ['CodCli', 'Cliente', 'Vendedor']
    assert client.get('/api/carteira/proximo-pedido/pdf?janela=7d').status_code == 200
    html = open(os.path.join(APP, 'carteira.html'), encoding='utf-8').read()
    assert "ordenarProximo('vendedor')" in html


def test_curva_abc_item_traz_top_10_clientes(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    abc = client.get('/api/abc').get_json()
    cod = abc['rows'][0]['codprod'] if 'rows' in abc else abc['itens'][0]['codprod']
    d = client.get(f'/api/abc/produto/{cod}').get_json()
    cli = d['clientes']
    assert 0 < len(cli) <= 10 and d['n_clientes'] >= len(cli)
    assert [c['venda'] for c in cli] == sorted((c['venda'] for c in cli), reverse=True)
    assert {'codcli', 'cliente', 'venda', 'qt', 'pct', 'ultima'} <= set(cli[0])


def test_tratativas_no_menu_e_na_rota(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    assert client.get('/tratativas').status_code == 200
    r = client.get('/api/tratativas?dias=60').get_json()
    assert r['ok'] and 'kpis' in r and 'feed' in r
    menu = open(os.path.join(APP, 'static', 'joga-header.js'), encoding='utf-8').read()
    assert "href: '/tratativas'" in menu


def test_app_do_vendedor_tem_o_plano_de_acao():
    html = open(os.path.join(APP, 'vendas', 'app.html'), encoding='utf-8').read()
    sw = open(os.path.join(APP, 'vendas', 'sw.js'), encoding='utf-8').read()
    assert '/static/plano-cliente.js' in html and 'PlanoCliente.selo' in html and 'id="planoSelo"' in html
    assert "'/static/plano-cliente.js'" in sw and "vendas-v8" in sw     # casca nova (o celular baixa o script)


def test_plano_pelo_celular_respeita_a_carteira(client, usuario_admin, usuario_vendedor, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    cod = client.get('/api/carteira/clientes?limit=1').get_json()['rows'][0]['codcli']
    r = client.get(f'/api/plano/{cod}', headers={'X-App': 'vendas'}).get_json()   # o que o celular abre
    assert r['ok'] and r['status_opcoes']
    client.get('/logout')
    _pg(client, usuario_vendedor, monkeypatch)
    meus = {c['codcli'] for c in client.get('/api/carteira/clientes?limit=1000', headers={'X-App': 'vendas'}).get_json()['rows']}
    if cod not in meus:                                    # cliente de outro vendedor: não abre nem grava
        assert client.get(f'/api/plano/{cod}', headers={'X-App': 'vendas'}).status_code == 404
        assert client.post(f'/api/plano/{cod}', json={'status': 'ligacao_feita'}).status_code == 404


def test_metas_seguem_a_empresa_do_painel(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    duas = client.get('/api/metas/indicadores').get_json()
    assert duas['ok'] and duas['empresa'] is None and duas['empresas']
    emp = duas['empresas'][0]['codfilial']
    monkeypatch.setattr(server, '_empresas_validas', lambda: {e['codfilial']: e['nome'] for e in duas['empresas']})
    client.set_cookie('empresa', str(emp))
    uma = client.get('/api/metas/indicadores').get_json()
    assert uma['ok'] and uma['empresa']['codfilial'] == emp and uma['metas_sem_empresa'] == 0
