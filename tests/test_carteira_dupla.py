"""Carteira compartilhada (dupla "A/B") e régua do vendedor pela carteira na carga da planilha."""
import server
from carga import planilha_vendas as pv


def _linha(cli, vend, total, nota):
    return {'cliente': cli, 'produto': 'Produto X', 'divisao': 'LIMPEZA', 'un': 'kg', 'total': total, 'vendedor': vend,
            'empresa': 1, 'nota': nota}


def test_regua_carteira_poe_toda_venda_no_dono_atual():
    linhas = [_linha('Cliente A', 'Ana', 100, 1), _linha('Cliente A', 'Beto', 50, 2), _linha('Cliente B', 'Beto', 70, 3)]
    carteira = {'cliente a': 'Carla'}            # A mudou de dono; B não está na aba → quem mais vendeu
    m = pv.montar([dict(x) for x in linhas], carteira, regua='carteira')
    carla, beto = m['cod_vend']['carla'], m['cod_vend']['beto']
    assert m['dono'][pv.chave('Cliente A')] == carla and m['dono'][pv.chave('Cliente B')] == beto
    assert m['regua'] == 'carteira' and m['trocadas'] == 2   # as duas linhas de A saíram de Ana/Beto para Carla


def test_regua_linha_mantem_o_vendedor_da_planilha():
    linhas = [dict(_linha('Cliente A', 'Ana', 100, 1))]
    m = pv.montar(linhas, {'cliente a': 'Carla'}, regua='linha')
    assert linhas[0]['codusur'] == m['cod_vend']['ana'] and m['trocadas'] == 0


def test_membros_da_dupla_viram_vendedores():
    m = pv.montar([dict(_linha('Cliente A', 'Ana/Beto', 10, 1))], {'cliente a': 'Ana/Beto'}, regua='carteira')
    assert {'ana', 'beto', 'ana/beto'} <= set(m['cod_vend'])


def test_duplas_e_escopo_do_vendedor(monkeypatch):
    vmap = {'1': {'nome': 'Ana'}, '15': {'nome': 'Beto'}, '14': {'nome': 'Ana/Beto'}, '16': {'nome': 'Caio'}}
    monkeypatch.setattr(server, '_carregar_vendedores_map', lambda: vmap)
    assert server._duplas() == {14: [1, 15]}
    with server.app.test_request_context():
        server.session['codusur'] = 15
        server.session['role'] = 'vendedor'
        assert server._meus_codusur() == [15, 14]
        assert server._rbac_sql()['codusurs'] == [15, 14]
        server.session['codusur'] = 16
        assert server._meus_codusur() == [16]


def test_escopo_where_com_lista_de_codigos():
    import provider_sql
    assert provider_sql.escopo_where({'role': 'vendedor', 'codusur': 15, 'codusurs': [15, 14]}, 'f') == ' AND f.codusur IN (15,14)'
    assert provider_sql.escopo_where({'role': 'vendedor', 'codusur': 15}, 'f') == ' AND f.codusur = 15'
