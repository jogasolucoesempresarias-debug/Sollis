"""Registro de "quem mexeu em quê": toda gravação, antes/depois de usuário, página só do admin."""
import server
from tests.conftest import _remover_usuario, login_as

EMAIL = 'registro-teste@local.test'


def _ultimas_acoes(rota_parte, n=5):
    conn = server.get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT usuario_nome, metodo, rota, status, corpo FROM registro_acao WHERE rota LIKE %s "
                        "ORDER BY id DESC LIMIT %s", (f'%{rota_parte}%', n))
            return cur.fetchall()
    finally:
        conn.close()


def _limpar(uid=None):
    conn = server.get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM registro_acao WHERE rota LIKE '/api/admin/users%%' AND corpo::text LIKE %s", (f'%{EMAIL}%',))
            if uid:
                cur.execute("DELETE FROM registro_acao WHERE rota = %s", (f'/api/admin/users/{uid}',))
                cur.execute("DELETE FROM alteracao_log WHERE entidade = 'usuario' AND chave = %s", (str(uid),))
        conn.commit()
    finally:
        conn.close()
    _remover_usuario(EMAIL)


def test_gravacao_registrada_sem_senha_e_usuario_com_antes_depois(client, usuario_admin):
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    uid = None
    try:
        r = client.post('/api/admin/users', json={'nome': 'Registro Teste', 'email': EMAIL, 'role': 'viewer',
                                                  'senha': 'SenhaSecreta123', 'areas': ['comercial']})
        assert r.status_code == 200, r.get_json()
        uid = r.get_json()['id']
        quem, metodo, rota, status, corpo = _ultimas_acoes('/api/admin/users', 1)[0]
        assert (metodo, rota, status) == ('POST', '/api/admin/users', 200)
        assert corpo['senha'] == '***' and 'SenhaSecreta123' not in str(corpo)   # senha nunca vai para o registro
        assert client.put(f'/api/admin/users/{uid}', json={'telefone': '(28) 99999-0002'}).status_code == 200
        j = client.get('/api/admin/registro?area=usuarios&q=' + EMAIL).get_json()
        tel = [x for x in j['registros'] if x['oque'] == 'Telefone']
        assert tel and tel[0]['depois'] == '(28) 99999-0002' and tel[0]['alvo'] == EMAIL
        assert any(x['oque'] == 'Usuário criado' for x in j['registros'])
        # pedido de ação recusada também fica (status)
        client.post('/api/faturamento/pedidos/999999999/reabrir')
        assert _ultimas_acoes('/999999999/reabrir', 1)[0][3] == 404
    finally:
        _limpar(uid)


def test_registro_so_admin(client, usuario_viewer, usuario_supervisor):
    for u in (usuario_viewer, usuario_supervisor):
        login_as(client, u['email'], u['senha'])
        assert client.get('/api/admin/registro').status_code in (302, 401, 403)
        client.get('/logout')


def test_registro_mostra_equipe_e_metas(client, usuario_admin):
    """Equipe (desativar, tirar da meta) e metas do mês entram no Registro com o antes → depois."""
    import equipe
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    cu, cp = 990021, 990022          # códigos que não existem na base real
    c = server._db_app()
    try:
        equipe.registrar(c, cu, 'desativado', 'teste do registro', {'id': None, 'nome': 'teste-registro'})
        equipe.salvar_metas(c, 202612, [{'codusur': cu, 'codprod': cp, 'meta': 0}], {'id': None, 'nome': 'teste-registro'})
        r = client.get('/api/admin/registro?area=equipe&q=teste-registro').get_json()
        assert any(x['oque'] == 'desativado' and f'cód. {cu}' in x['alvo'] for x in r['registros']), r
        r = client.get('/api/admin/registro?area=metas&q=teste-registro').get_json()
        linha = next(x for x in r['registros'] if f'produto {cp}' in x['alvo'])
        assert (linha['oque'], linha['antes'], linha['depois']) == ('Meta de 12/2026', 'padrão da tabela', '0')
        todas = client.get('/api/admin/registro?q=teste-registro').get_json()
        assert {'Equipe de vendas', 'Metas do mês'} <= {x['area'] for x in todas['registros']}
    finally:
        with c.cursor() as cur:
            cur.execute("DELETE FROM vendedor_cadastro_hist WHERE codusur = %s", (cu,))
            cur.execute("DELETE FROM meta_mensal WHERE codusur = %s", (cu,))
            cur.execute("DELETE FROM meta_mensal_hist WHERE codusur = %s", (cu,))
        c.commit()
        c.close()
