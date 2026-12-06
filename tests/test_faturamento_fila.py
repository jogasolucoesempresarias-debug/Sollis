"""Fila do faturamento: regras de faturar / parcial / cancelar / reabrir e quem pode operar.

Usa o banco do app (pedido de teste com uuid próprio, apagado no fim). Não toca a base de vendas.
"""
import uuid
from decimal import Decimal

import pytest

import pedido as ped_mod
from tests.conftest import login_as

USUARIO = {'id': None, 'nome': 'teste-fila'}


@pytest.fixture
def pedido_teste():
    import server
    c = server.get_db()
    ped_mod.garantir_tabelas(c)
    itens, totais = ped_mod.calcular([
        {'codprod': 1, 'descricao': 'Produto A', 'unidade': 'kg', 'qtd': 10, 'preco_ref': 5, 'ipi_pct': 0},
        {'codprod': 2, 'descricao': 'Produto B', 'unidade': 'un', 'qtd': 4, 'preco_ref': 25, 'ipi_pct': 0},
    ])
    cab = {'uuid': 'teste-fila-' + uuid.uuid4().hex, 'empresa': 1, 'codcli': None, 'cliente_nome': 'Cliente Teste Fila',
           'cliente_novo': {'nome': 'Cliente Teste Fila', 'cnpj': '', 'telefone': '', 'cidade': ''}, 'codusur': None,
           'vendedor_nome': 'teste', 'prazo': '30', 'a_vista': False, 'observacao': None}
    pid, _ = ped_mod.gravar(c, cab, itens, totais, USUARIO)
    yield c, pid
    with c.cursor() as cur:
        cur.execute("DELETE FROM pedido WHERE id = %s", (pid,))
    c.commit()
    c.close()


def _status(c, pid):
    with c.cursor() as cur:
        cur.execute("SELECT status, nf FROM pedido WHERE id = %s", (pid,))
        return cur.fetchone()


def test_faturar_inteiro(pedido_teste):
    c, pid = pedido_teste
    assert ped_mod.faturar(c, pid, ' 13350 ', USUARIO) == 'faturado'
    assert _status(c, pid) == ('faturado', '13350')
    ped = ped_mod.obter(c, pid)
    assert [i['qtd_faturada'] for i in ped['itens']] == [10.0, 4.0]
    assert [e['evento'] for e in ped['eventos']] == ['enviado', 'faturado']


def test_faturar_parcial_e_varias_notas(pedido_teste):
    c, pid = pedido_teste
    item_b = ped_mod.obter(c, pid)['itens'][1]['id']
    assert ped_mod.faturar(c, pid, '13350; 13351', USUARIO, {item_b: 2}) == 'parcial'
    assert _status(c, pid) == ('parcial', '13350, 13351')


def test_nao_fatura_sem_nf_nem_acima_do_pedido_nem_tudo_zero(pedido_teste):
    c, pid = pedido_teste
    itens = ped_mod.obter(c, pid)['itens']
    with pytest.raises(ValueError):
        ped_mod.faturar(c, pid, '  ', USUARIO)
    c.rollback()
    with pytest.raises(ValueError):
        ped_mod.faturar(c, pid, '1', USUARIO, {itens[0]['id']: Decimal('10.5')})
    c.rollback()
    with pytest.raises(ValueError):
        ped_mod.faturar(c, pid, '1', USUARIO, {i['id']: 0 for i in itens})
    c.rollback()
    assert _status(c, pid) == ('a_faturar', None)


def test_cancelar_exige_motivo_e_reabrir_volta(pedido_teste):
    c, pid = pedido_teste
    with pytest.raises(ValueError):
        ped_mod.cancelar(c, pid, ' ', USUARIO)
    c.rollback()
    ped_mod.cancelar(c, pid, 'cliente desistiu', USUARIO)
    assert _status(c, pid)[0] == 'cancelado'
    with pytest.raises(ValueError):  # cancelado não fatura
        ped_mod.faturar(c, pid, '1', USUARIO)
    c.rollback()
    ped_mod.reabrir(c, pid, USUARIO)
    assert _status(c, pid) == ('a_faturar', None)
    assert ped_mod.faturar(c, pid, '777', USUARIO) == 'faturado'


def test_permissoes_da_fila(client, usuario_vendedor, usuario_viewer, usuario_admin, pedido_teste):
    _, pid = pedido_teste
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    assert client.get('/api/faturamento/fila').status_code == 403
    assert client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': '1'}).status_code == 403
    client.get('/logout')

    login_as(client, usuario_viewer['email'], usuario_viewer['senha'])
    r = client.get('/api/faturamento/fila')
    assert r.status_code == 200 and r.get_json()['pode_operar'] is False
    assert client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': '1'}).status_code == 403
    client.get('/logout')

    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    r = client.get('/api/faturamento/fila')
    assert r.status_code == 200 and any(p['id'] == pid for p in r.get_json()['pedidos'])
    r = client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': ''})
    assert r.status_code == 400
    r = client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': '13350'})
    assert r.status_code == 200 and r.get_json()['pedido']['status'] == 'faturado'
    assert client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': '2'}).status_code == 400
    assert client.post('/api/faturamento/pedidos/999999999/reabrir').status_code == 404


# ── ciclo completo: editar, em faturamento, parcial + restante, cancelar faturamento, pedir alteração ──
def _itens_novos():
    return ped_mod.calcular([{'codprod': 1, 'descricao': 'Produto A', 'unidade': 'kg', 'qtd': 12, 'preco_ref': 5, 'ipi_pct': 0}])


def test_ciclo_editar_parcial_restante_e_cancelar_faturamento(pedido_teste):
    c, pid = pedido_teste
    cab = {'empresa': 1, 'prazo': '30/60', 'a_vista': False, 'observacao': 'alterado'}
    itens, totais = _itens_novos()
    ped_mod.editar(c, pid, cab, itens, totais, USUARIO)                     # A faturar: vendedor edita
    ped = ped_mod.obter(c, pid)
    assert len(ped['itens']) == 1 and ped['prazo'] == '30/60' and ped['eventos'][-1]['evento'] == 'editado'

    ped_mod.iniciar_faturamento(c, pid, USUARIO)                             # faturamento pegou
    with pytest.raises(ValueError):
        ped_mod.editar(c, pid, cab, itens, totais, USUARIO)                 # vendedor não edita mais
    c.rollback()
    with pytest.raises(ValueError):
        ped_mod.cancelar(c, pid, 'desisti', USUARIO, por_vendedor=True)     # nem cancela
    c.rollback()
    ped_mod.solicitar_alteracao(c, pid, 'trocar para 10 kg', USUARIO)       # mas pede alteração
    assert ped_mod.obter(c, pid)['solicitacao'] == 'trocar para 10 kg'

    item = ped_mod.obter(c, pid)['itens'][0]['id']
    assert ped_mod.faturar(c, pid, '100', USUARIO, {item: 8}) == 'parcial'   # faltou produto: 8 de 12
    assert ped_mod.obter(c, pid)['solicitacao'] == 'trocar para 10 kg'       # faturar NÃO apaga o pedido de alteração
    ped_mod.resolver_solicitacao(c, pid, USUARIO, 'faturei 8, o resto vai depois')
    assert ped_mod.obter(c, pid)['solicitacao'] is None
    with pytest.raises(ValueError):
        ped_mod.faturar(c, pid, '101', USUARIO, {item: 5})                   # restante é 4, não 5
    c.rollback()
    assert ped_mod.faturar(c, pid, '101', USUARIO) == 'faturado'            # restante (nova NF)
    ped = ped_mod.obter(c, pid)
    assert ped['nf'] == '100, 101' and ped['itens'][0]['qtd_faturada'] == 12.0

    with pytest.raises(ValueError):
        ped_mod.cancelar_faturamento(c, pid, '  ', USUARIO)                  # motivo obrigatório
    c.rollback()
    ped_mod.cancelar_faturamento(c, pid, 'NF 101 cancelada - valor errado', USUARIO)
    ped = ped_mod.obter(c, pid)
    assert ped['status'] == 'a_faturar' and ped['nf'] is None and ped['itens'][0]['qtd_faturada'] is None
    ev = ped['eventos'][-1]
    assert ev['evento'] == 'faturamento_cancelado' and ev['detalhe']['nf_cancelada'] == '100, 101'
    ped_mod.editar(c, pid, cab, itens, totais, USUARIO)                     # volta a poder editar
    assert ped_mod.faturar(c, pid, '102', USUARIO) == 'faturado'            # e fatura de novo


def test_vendedor_cancela_e_faturamento_reativa(pedido_teste):
    c, pid = pedido_teste
    ped_mod.cancelar(c, pid, 'cliente desistiu', USUARIO, por_vendedor=True)
    assert ped_mod.obter(c, pid)['eventos'][-1]['evento'] == 'cancelado_vendedor'
    ped_mod.reativar(c, pid, USUARIO)
    assert _status(c, pid)[0] == 'a_faturar'


def test_nao_fatura_versao_que_nao_viu(pedido_teste):
    """Ela abriu o pedido; o vendedor alterou antes do clique em Faturar: o sistema recusa e pede conferência."""
    c, pid = pedido_teste
    versao = ped_mod.obter(c, pid)['atualizado_em']
    itens, totais = _itens_novos()
    ped_mod.editar(c, pid, {'empresa': 1, 'prazo': '30'}, itens, totais, {'id': None, 'nome': 'Vendedor X'})
    with pytest.raises(ped_mod.PedidoAlterado) as e:
        ped_mod.faturar(c, pid, '555', USUARIO, versao=versao)
    c.rollback()
    assert 'Vendedor X' in str(e.value)
    nova = ped_mod.obter(c, pid)['atualizado_em']
    assert ped_mod.faturar(c, pid, '555', USUARIO, versao=nova) == 'faturado'      # conferiu a versão nova: fatura


# ── revisão 02/12: entradas ruins viram 400/403, nunca 500 ──

def test_revisao_entradas_ruins(client, usuario_viewer, usuario_admin, pedido_teste):
    c, pid = pedido_teste
    with c.cursor() as cur:  # texto livre com "<" e "&" quebrava o PDF (ReportLab lê como HTML)
        cur.execute("UPDATE pedido SET observacao = %s, cliente_nome = %s WHERE id = %s",
                    ('entregar <manhã> & ligar antes', 'A & B <Ltda>', pid))
    c.commit()
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    r = client.get(f'/api/vendas/pedidos/{pid}/pdf')
    assert r.status_code == 200 and r.data[:5] == b'%PDF-'
    r = client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': '1', 'qtds': {'abc': 1}})
    assert r.status_code == 400
    item = ped_mod.obter(c, pid)['itens'][0]['id']
    r = client.post(f'/api/faturamento/pedidos/{pid}/faturar', json={'nf': '1', 'qtds': {str(item): 'dez'}})
    assert r.status_code == 400
    assert _status(c, pid)[0] == 'a_faturar'
    client.get('/logout')

    login_as(client, usuario_viewer['email'], usuario_viewer['senha'])
    assert client.post('/api/vendas/pedidos', json={}).status_code == 403
    assert client.post('/api/vendas/pedidos/simular', json={}).status_code == 403


def test_numero_invalido_vira_valueerror():
    with pytest.raises(ValueError):
        ped_mod._d('dez')
    assert ped_mod._d('2,5') == Decimal('2.5')


def test_pdf_pedido_sem_marca_e_com_marca(tmp_path, monkeypatch):
    """Sem app/marca/ (servidor novo) o PDF sai só com o nome; com empresas.json usa razão social/CNPJ."""
    import json
    import pdf_pedido
    ped = {'id': 7, 'criado_em': '2026-12-02T21:30:00-03:00', 'status': 'a_faturar', 'empresa': 2, 'codcli': None,
           'cliente_nome': 'Cliente <Novo> & Cia', 'vendedor_nome': 'V', 'prazo': '30', 'a_vista': False, 'nf': None,
           'cliente_novo': {'nome': 'Cliente <Novo> & Cia', 'cnpj': '11222333000181', 'cidade': 'Castelo', 'uf': 'ES'},
           'itens': [{'codprod': 1, 'descricao': 'Produto <A>', 'unidade': 'kg', 'qtd': 2, 'preco_unit': 5, 'total': 10,
                      'ipi_pct': 0, 'tipo_preco': 'varejo'}],
           'subtotal': 10, 'desconto_avista': 0, 'ipi': 0, 'total': 10, 'observacao': 'a < b & c'}
    monkeypatch.setattr(pdf_pedido, 'MARCA_DIR', tmp_path)
    assert pdf_pedido.gerar(ped, 2, 'Empresa 2')[:5] == b'%PDF-'
    (tmp_path / 'empresas.json').write_text(json.dumps({'2': {'nome': 'Teste', 'razao_social': 'TESTE LTDA',
                                                              'cnpj': '11222333000181', 'logo': 'nao_existe.png'}}))
    assert pdf_pedido.empresas()[2]['razao_social'] == 'TESTE LTDA'
    assert pdf_pedido.gerar(ped, 2, 'Empresa 2')[:5] == b'%PDF-'


# ── limite de comissão (preço mínimo da tabela) ──

def test_abaixo_do_limite_trava_ate_autorizar(pedido_teste):
    c, pid = pedido_teste
    tabela = {1: {'limite': 6}, 2: {'limite': None}}
    abaixo = ped_mod.abaixo_do_limite([{'codprod': 1, 'descricao': 'Produto A', 'preco_unit': 5},
                                       {'codprod': 2, 'descricao': 'Produto B', 'preco_unit': 25}], tabela)
    assert abaixo == [{'descricao': 'Produto A', 'preco_unit': 5.0, 'limite': 6.0}]
    with c.cursor() as cur:
        cur.execute("UPDATE pedido SET autorizacao = 'pendente' WHERE id = %s", (pid,))
    c.commit()
    with pytest.raises(ValueError, match='autorização'):
        ped_mod.iniciar_faturamento(c, pid, USUARIO)
    c.rollback()
    with pytest.raises(ValueError, match='autorização'):
        ped_mod.faturar(c, pid, '1', USUARIO)
    c.rollback()
    ped_mod.autorizar(c, pid, USUARIO, 'ok do diretor')
    assert ped_mod.obter(c, pid)['autorizacao'] == 'autorizada'
    assert ped_mod.faturar(c, pid, '13350', USUARIO) == 'faturado'
    assert [e['evento'] for e in ped_mod.obter(c, pid)['eventos']][-2:] == ['preco_autorizado', 'faturado']


def test_so_admin_autoriza_preco(client, usuario_supervisor, usuario_admin, pedido_teste):
    c, pid = pedido_teste
    with c.cursor() as cur:
        cur.execute("UPDATE pedido SET autorizacao = 'pendente' WHERE id = %s", (pid,))
    c.commit()
    login_as(client, usuario_supervisor['email'], usuario_supervisor['senha'])
    assert client.post(f'/api/faturamento/pedidos/{pid}/autorizar', json={}).status_code == 403
    client.get('/logout')
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    assert client.post(f'/api/faturamento/pedidos/{pid}/autorizar', json={}).status_code == 200
