"""Cadastro do cliente: correção por cima do ERP, validação dos campos e histórico."""
import pytest

import cadastro as cad

USUARIO = {'id': None, 'nome': 'teste-cadastro'}
CODCLI_TESTE = -987654   # não existe em base nenhuma


@pytest.mark.parametrize('campo,valor,esperado', [
    ('cnpj', '11.222.333/0001-81', '11222333000181'),
    ('telefone', '(28) 99999-0000', '28999990000'),
    ('uf', 'es', 'ES'),
    ('email', 'A@B.COM; c@d.com', 'a@b.com; c@d.com'),
    ('cidade', '  Cachoeiro   de Itapemirim ', 'Cachoeiro de Itapemirim'),
    ('contato', '', None),
])
def test_normalizar(campo, valor, esperado):
    assert cad.normalizar(campo, valor) == esperado


@pytest.mark.parametrize('campo,valor', [('cnpj', '123'), ('telefone', '9999-0000'), ('uf', 'E1'),
                                         ('email', 'sem-arroba'), ('cep', '2930')])
def test_normalizar_recusa(campo, valor):
    with pytest.raises(ValueError):
        cad.normalizar(campo, valor)


def test_montar_correcao_vale_por_cima_do_erp():
    erp = {k: None for k in cad.CAMPOS} | {'telefone': '2833334444', 'cidade': 'Vitória'}
    k = cad.montar(erp, {'dados': {'telefone': '28999990000'}, 'em': None, 'por': 'x'})
    assert k['telefone'] == '28999990000' and k['cidade'] == 'Vitória'
    assert k['corrigidos'] == ['telefone'] and k['erp']['telefone'] == '2833334444'


@pytest.fixture
def conexoes():
    import server
    import provider_sql
    c = server.get_db()
    cad.garantir_tabelas(c)
    with provider_sql.analytics_conn() as ac:
        yield ac, c
    with c.cursor() as cur:
        cur.execute("DELETE FROM cliente_cadastro WHERE codcli = %s", (CODCLI_TESTE,))
        cur.execute("DELETE FROM cliente_cadastro_hist WHERE codcli = %s", (CODCLI_TESTE,))
    c.commit()
    c.close()


def test_salvar_historico_e_voltar_ao_erp(conexoes):
    ac, c = conexoes
    mudou = cad.salvar(ac, c, CODCLI_TESTE, {'telefone': '(28) 99999-0000', 'contato': 'Maria', 'uf': ''}, USUARIO)
    assert sorted(mudou) == ['contato', 'telefone']          # UF vazia = já estava vazia: não muda
    k = cad.obter(ac, c, CODCLI_TESTE)
    assert k['telefone'] == '28999990000' and k['contato'] == 'Maria' and sorted(k['corrigidos']) == ['contato', 'telefone']
    assert cad.salvar(ac, c, CODCLI_TESTE, {'telefone': '28999990000'}, USUARIO) == []   # igual: nada muda
    # voltar ao ERP (aqui o ERP não tem o cliente: vazio) desfaz a correção do campo
    assert cad.salvar(ac, c, CODCLI_TESTE, {'contato': ''}, USUARIO) == ['contato']
    k = cad.obter(ac, c, CODCLI_TESTE)
    assert k['contato'] is None and k['corrigidos'] == ['telefone']
    h = cad.historico(c, CODCLI_TESTE)
    assert [x['campo'] for x in h][:1] == ['contato'] and len(h) == 3
    with pytest.raises(ValueError):
        cad.salvar(ac, c, CODCLI_TESTE, {'email': 'invalido'}, USUARIO)
    c.rollback()


def test_rotas_exigem_login(client):
    assert client.get('/api/cadastro/clientes').status_code == 401
    assert client.post('/api/cadastro/clientes/1', json={'campos': {}}).status_code == 401


def test_telefone_normalizado_e_botao_whatsapp():
    import cadastro as cad
    assert cad.numeros_fone('5528999887766') == [('28999887766', 'movel')]
    assert cad.numeros_fone('0 15 28 99988-7766') == [('28999887766', 'movel')]      # operadora na frente
    assert cad.numeros_fone('28 9988-7766') == [('28999887766', 'movel')]            # celular antigo ganha o 9
    assert cad.numeros_fone('(28) 3522-1100') == [('2835221100', 'fixo')]
    assert [n for n, _ in cad.numeros_fone('28 3522-1100 / 28 99988-7766')] == ['2835221100', '28999887766']
    assert cad.numeros_fone('99988-7766') == [] and cad.numeros_fone('99988-7766', '28') == [('28999887766', 'movel')]
    # fixo não vira WhatsApp; WhatsApp do cadastro vence (pode ser fixo: WhatsApp Business)
    assert cad.contato({'telefone': '2835221100'}) == {'ligar': '2835221100', 'whatsapp': None, 'whatsapp_de': None}
    assert cad.contato({'telefone': '2835221100', 'celular': '99988-7766'})['whatsapp'] == '28999887766'
    assert cad.contato({'telefone': '2835221100', 'whatsapp': '(28) 3522-1100'})['whatsapp_de'] == 'whatsapp'
    assert cad.normalizar('whatsapp', '+55 (28) 9 9988-7766') == '28999887766'
