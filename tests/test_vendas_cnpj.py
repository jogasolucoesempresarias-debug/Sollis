"""Cadastro do cliente novo pelo CNPJ: validação dos dígitos e a rota (consulta externa simulada)."""
import pytest

from tests.conftest import login_as


@pytest.mark.parametrize('cnpj,ok', [
    ('00000000000191', True),    # Banco do Brasil (CNPJ público de exemplo)
    ('11222333000181', True),
    ('11222333000182', False),   # dígito errado
    ('11111111111111', False),   # repetido
    ('123', False),
])
def test_cnpj_valido(cnpj, ok):
    import server
    assert server._cnpj_valido(cnpj) is ok


def test_rota_cnpj_preenche_e_recusa_invalido(client, usuario_vendedor, monkeypatch):
    import server
    chamadas = []

    def falsa(cnpj):
        chamadas.append(cnpj)
        return {'razao_social': 'EMPRESA TESTE LTDA', 'cidade': 'CACHOEIRO DE ITAPEMIRIM', 'uf': 'ES', 'situacao': 'ATIVA'}
    monkeypatch.setattr(server, '_consulta_cnpj_publica', falsa)
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    r = client.get('/api/vendas/cnpj/11.222.333.0001-81')   # o app manda só os dígitos; ponto/traço também valem
    assert r.status_code == 200
    j = r.get_json()
    assert j['dados']['razao_social'] == 'EMPRESA TESTE LTDA' and j['cnpj'] == '11222333000181'
    assert client.get('/api/vendas/cnpj/11222333000182').status_code == 400
    assert chamadas == ['11222333000181']     # inválido nem chega a consultar fora


def test_rota_cnpj_exige_login(client):
    assert client.get('/api/vendas/cnpj/00000000000191').status_code == 401
