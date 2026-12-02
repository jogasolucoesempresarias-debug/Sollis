"""Filtro de empresa do painel: quando vale, quando não vale, e o cache separado por empresa."""
import pytest

import server


@pytest.fixture(autouse=True)
def _empresas(monkeypatch):
    monkeypatch.setattr(server, '_empresas_validas', lambda: {1: 'Empresa 1', 2: 'Empresa 2'})


def _emp(path='/api/dashboard/kpis', method='GET', cookie='2', headers=None):
    env = {'HTTP_COOKIE': f'empresa={cookie}'} if cookie is not None else {}
    with server.app.test_request_context(path, method=method, headers=headers or {}, environ_base=env):
        return server._empresa_req()


def test_vale_na_leitura_do_painel():
    assert _emp() == 2
    assert _emp(cookie='1') == 1


def test_nao_vale_sem_cookie_empresa_invalida_ou_gravacao():
    assert _emp(cookie=None) is None
    assert _emp(cookie='9') is None           # empresa que não existe na base
    assert _emp(cookie='x') is None
    assert _emp(method='POST') is None        # gravação nunca passa pelas views filtradas


def test_nao_vale_no_app_do_vendedor_nem_nas_telas_de_operacao():
    assert _emp('/api/carteira/clientes', headers={'X-App': 'vendas'}) is None
    for p in ('/api/vendas/cliente/1', '/api/faturamento/fila', '/api/cadastro/clientes', '/api/admin/precos', '/admin'):
        assert _emp(p) is None, p


def test_cache_separado_por_empresa():
    env = {'HTTP_COOKIE': 'empresa=2'}
    with server.app.test_request_context('/api/abc', environ_base=env):
        filtrada = server._cache_ns('multpel:x')
    with server.app.test_request_context('/api/abc'):
        ambas = server._cache_ns('multpel:x')
    assert filtrada.endswith(':emp2:multpel:x') and ':emp' not in ambas
    assert len(server._cache_ns_todas('multpel:carteira:*')) == 2
