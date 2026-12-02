"""Preços e condições comerciais: gravação com registro de TODA alteração e acesso só de admin."""
import uuid

import pytest

import comercial_admin as com
from tests.conftest import login_as

USUARIO = {'id': None, 'nome': 'teste-comercial'}
COD_TESTE = 987650


@pytest.fixture
def conn():
    import server
    c = server._db_app()
    nome_cond = 'TESTE ' + uuid.uuid4().hex[:6]
    with c.cursor() as cur:
        cur.execute("SELECT chave, valor FROM parametro_comercial")
        params_antes = dict(cur.fetchall())
    yield c, nome_cond
    with c.cursor() as cur:
        cur.execute("DELETE FROM preco_tabela WHERE codprod = %s", (COD_TESTE,))
        cur.execute("DELETE FROM condicao_comercial WHERE nome LIKE 'TESTE %%'")
        cur.execute("DELETE FROM alteracao_log WHERE usuario_nome = 'teste-comercial'")
        cur.execute("DELETE FROM parametro_comercial")
        cur.executemany("INSERT INTO parametro_comercial VALUES (%s,%s)", list(params_antes.items()))
    c.commit()
    c.close()


def test_preco_inclui_altera_e_registra(conn):
    c, _ = conn
    mudou = com.salvar_preco(c, COD_TESTE, {'descricao': 'Produto Teste', 'varejo': '35,50', 'ipi_pct': '0'}, USUARIO,
                             'teste', descricao_padrao='Produto Teste')
    assert 'varejo' in mudou and 'ativo' in mudou
    assert com.salvar_preco(c, COD_TESTE, {'varejo': '35.5'}, USUARIO) == []          # igual: nada muda
    assert com.salvar_preco(c, COD_TESTE, {'varejo': '37', 'atacado': '34'}, USUARIO, 'reajuste') == ['varejo', 'atacado']
    h = com.historico(c, 'preco', COD_TESTE)
    campos = [x['campo'] for x in h]
    assert 'Varejo' in campos and 'inclusão na tabela' in campos
    ult = h[0]
    assert ult['motivo'] == 'reajuste' and ult['usuario'] == 'teste-comercial'
    with pytest.raises(ValueError):
        com.salvar_preco(c, COD_TESTE, {'varejo': '-1'}, USUARIO)
    c.rollback()


def test_condicao_cria_edita_e_nao_duplica(conn):
    c, nome = conn
    cid, mudou = com.salvar_condicao(c, None, {'nome': nome, 'desconto_pct': '3'}, USUARIO)
    assert mudou == ['criacao']
    with pytest.raises(ValueError):
        com.salvar_condicao(c, None, {'nome': nome.lower()}, USUARIO)
    c.rollback()
    _, mudou = com.salvar_condicao(c, cid, {'desconto_pct': '4,5', 'ativo': False}, USUARIO, 'teste')
    assert sorted(mudou) == ['ativo', 'desconto_pct']
    assert not any(x['id'] == cid for x in com.listar_condicoes(c, so_ativas=True))
    assert len(com.historico(c, 'condicao', cid)) == 3


def test_parametros_registram_e_validam(conn):
    c, _ = conn
    assert com.salvar_parametros(c, {'desconto_max_pct': '12'}, USUARIO) == ['desconto_max_pct']
    assert com.parametro_num(c, 'desconto_max_pct') == 12
    assert com.salvar_parametros(c, {'desconto_max_pct': '12'}, USUARIO) == []
    with pytest.raises(ValueError):
        com.salvar_parametros(c, {'pedido_minimo': 'abc'}, USUARIO)
    c.rollback()


def test_rotas_so_admin(client, usuario_vendedor, usuario_viewer, usuario_admin):
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    assert client.get('/api/admin/precos').status_code == 403
    client.get('/logout')
    login_as(client, usuario_viewer['email'], usuario_viewer['senha'])
    assert client.post('/api/admin/precos/1', json={'campos': {'varejo': 1}}).status_code == 403
    client.get('/logout')
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    assert client.get('/api/admin/condicoes').get_json()['ok'] is True
    assert client.get('/api/admin/alteracoes').status_code == 200
