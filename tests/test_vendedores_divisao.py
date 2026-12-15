"""Vendedores → aba "Por divisão" (15/12/2026): a venda do ranking aberta por divisão. Base sintética (joga_demo)."""
import server
from tests.conftest import login_as


def _pg(client, u, monkeypatch):
    server._R.flushall()
    monkeypatch.setitem(server.CONFIG, 'data_source', 'postgres')
    login_as(client, u['email'], u['senha'])


def test_soma_bate_com_o_ranking_e_os_filtros_valem(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    q = 'tipovend=&periodo=3m'
    t = client.get('/api/vendedores/divisoes?' + q).get_json()
    rank = {v['codusur']: v['venda_liq'] or 0 for v in client.get('/api/vendedores?' + q).get_json()['vendedores']}
    assert t['ok'] and t['total'] > 0 and len(t['divisoes']) > 1
    assert {v['codusur'] for v in t['vendedores']} == set(rank)                       # a mesma lista
    assert all(abs(v['venda'] - rank[v['codusur']]) < 0.06 for v in t['vendedores'])   # e a mesma venda
    for d in t['divisoes']:
        assert abs(sum(v['por'].get(d['codepto'], 0) for v in t['vendedores']) - d['venda']) < 1
    assert abs(sum(d['share'] for d in t['divisoes']) - 1) < 1e-6
    v = t['vendedores'][0]
    so = client.get(f"/api/vendedores/divisoes?{q}&codusur={v['codusur']}").get_json()
    assert [x['codusur'] for x in so['vendedores']] == [v['codusur']] and abs(so['total'] - v['venda']) < 0.06
    assert client.get('/api/vendedores/divisoes?tipovend=&periodo=range:2001-01-01:2001-01-02').get_json()['divisoes'] == []


def test_clique_abre_os_clientes_que_formam_o_valor(client, usuario_admin, monkeypatch):
    _pg(client, usuario_admin, monkeypatch)
    q = 'tipovend=&periodo=3m'
    t = client.get('/api/vendedores/divisoes?' + q).get_json()
    v = t['vendedores'][0]
    cod, valor = next(iter(v['por'].items()))
    u = '/api/vendedores/divisoes/clientes?' + q
    r = client.get(f"{u}&vendedor={v['codusur']}&divisao={cod}").get_json()
    assert r['clientes'] and abs(r['total'] - valor) < 0.06
    assert abs(client.get(u).get_json()['total'] - t['total']) < 1
    assert client.get(f'{u}&vendedor=999999999').get_json()['clientes'] == []          # fora da lista: nada
    assert client.get(f'{u}&divisao=1;drop').status_code == 400
    pdf = client.get('/api/vendedores/divisoes/pdf?' + q)
    assert pdf.status_code == 200 and pdf.data[:4] == b'%PDF'


def test_vendedor_nao_ve(client, usuario_vendedor, monkeypatch):
    _pg(client, usuario_vendedor, monkeypatch)
    for r in ('', '/clientes', '/pdf'):
        assert client.get('/api/vendedores/divisoes' + r).status_code == 403
