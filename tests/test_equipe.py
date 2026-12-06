"""Equipe e metas (equipe.py): vendedor cadastrado na plataforma, desativar e metas do mês.

Tudo num banco TEMPORÁRIO criado aqui (faz o papel do banco do app e da base analítica): não toca dado real.
"""
import uuid

import psycopg2
import pytest

import equipe

USU = {'id': None, 'nome': 'teste-equipe'}


@pytest.fixture
def banco():
    import server
    app = server._db_app()
    params = app.get_dsn_parameters()
    app.close()
    nome = 'equipe_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    c = psycopg2.connect(dbname=nome, **kw)
    with c.cursor() as cur:
        cur.execute("""
            CREATE TABLE pcusuari (codusur INTEGER PRIMARY KEY, nome TEXT, codsupervisor INTEGER, tipovend CHAR(1),
                                   bloqueio CHAR(1) DEFAULT 'N');
            CREATE TABLE pcsuperv (codsupervisor INTEGER PRIMARY KEY, nome TEXT);
            CREATE TABLE codigo_map (tipo TEXT, chave TEXT, codigo INTEGER, PRIMARY KEY (tipo, chave));
            INSERT INTO pcsuperv VALUES (1, 'Time');
            INSERT INTO pcusuari VALUES (1, 'Ana', 1, 'R', 'N'), (2, 'Beto Souza', 1, 'R', 'N');
            INSERT INTO codigo_map VALUES ('vendedor', 'ana', 1), ('vendedor', 'beto souza', 2), ('vendedor', 'tiago', 7);""")
    c.commit()
    yield c
    c.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def _carga(c):
    """O que a carga da planilha faz com os vendedores: regrava pcusuari só com quem está na planilha."""
    with c.cursor() as cur:
        cur.execute("TRUNCATE pcusuari")
        cur.execute("INSERT INTO pcusuari VALUES (1, 'Ana', 1, 'R', 'N'), (2, 'Beto Souza', 1, 'R', 'N')")
    c.commit()


def _bloqueio(c, cu):
    with c.cursor() as cur:
        cur.execute("SELECT bloqueio FROM pcusuari WHERE codusur = %s", (cu,))
        r = cur.fetchone()
        return r[0] if r else None


def test_chave_igual_a_da_carga():
    from carga.planilha_vendas import chave as chave_carga
    for nome in ['Bruna', '  CARLOS  silva ', 'José Antônio', 'Ana/Beto', 'Íris.', '']:
        assert equipe.chave(nome) == chave_carga(nome)


def test_vendedor_novo_ganha_codigo_e_sobrevive_a_carga(banco):
    c = banco
    cod = equipe.criar(c, c, '  Carlos   Lima ', USU)
    assert cod == 8                                   # depois do maior código já dado (Tiago = 7, saiu da base)
    with c.cursor() as cur:
        cur.execute("SELECT codigo FROM codigo_map WHERE tipo = 'vendedor' AND chave = 'carlos lima'")
        assert cur.fetchone()[0] == 8                 # a planilha que trouxer "Carlos Lima" usa o MESMO código
        cur.execute("SELECT nome, bloqueio FROM pcusuari WHERE codusur = 8")
        assert cur.fetchone() == ('Carlos Lima', 'N')
    _carga(c)
    assert _bloqueio(c, 8) is None
    assert equipe.reaplicar(c, c) == (1, 0)
    assert _bloqueio(c, 8) == 'N'


def test_nome_repetido_nao_cria_outro(banco):
    with pytest.raises(ValueError, match='código 2'):
        equipe.criar(banco, banco, 'BETO   souza', USU)
    with pytest.raises(ValueError, match='código 7'):
        equipe.criar(banco, banco, 'Tíago', USU)       # já teve código (saiu): reativa, não duplica
    with pytest.raises(ValueError):
        equipe.criar(banco, banco, ' ', USU)


def test_desativar_bloqueia_sai_da_meta_e_sobrevive_a_carga(banco):
    c = banco
    assert equipe.alterar(c, c, 2, USU, ativo=False, motivo='saiu') == ['desativado']
    assert _bloqueio(c, 2) == 'S'
    assert equipe.inativos(c) == {2} and equipe.fora_da_meta(c) == {2}
    _carga(c)
    assert _bloqueio(c, 2) == 'N'
    assert equipe.reaplicar(c, c) == (0, 1)
    assert _bloqueio(c, 2) == 'S'
    assert equipe.alterar(c, c, 2, USU, ativo=False) == []          # nada mudou: sem histórico repetido
    assert equipe.alterar(c, c, 2, USU, ativo=True) == ['reativado']
    assert _bloqueio(c, 2) == 'N'
    assert equipe.alterar(c, c, 1, USU, tem_meta=False) == ['tirado da meta']
    assert equipe.fora_da_meta(c) == {1} and equipe.inativos(c) == set()
    acoes = [h['acao'] for h in equipe.historico(c)]
    assert acoes == ['tirado da meta', 'reativado', 'desativado']
    with pytest.raises(LookupError):
        equipe.alterar(c, c, 999, USU, ativo=False)


def test_metas_do_mes_ajuste_padrao_e_copia(banco):
    c = banco
    padrao = {10: 300.0, 11: 50.0}
    n = equipe.salvar_metas(c, 202612, [{'codusur': 1, 'codprod': 10, 'meta': '450'},
                                        {'codusur': 2, 'codprod': 11, 'meta': 0},
                                        {'codusur': 2, 'codprod': 12, 'meta': '12,5'}], USU)
    assert n == 3
    aj = equipe.metas_do_mes(c, 202612)
    assert equipe.meta_efetiva(aj, padrao, 1, 10) == 450          # ajustada
    assert equipe.meta_efetiva(aj, padrao, 2, 10) == 300          # padrão da tabela
    assert equipe.meta_efetiva(aj, padrao, 2, 11) == 0            # 0 = sem meta nesse produto
    assert equipe.meta_efetiva(aj, padrao, 2, 12) == 12.5         # produto sem padrão, com meta no mês
    assert equipe.meta_efetiva(aj, padrao, 1, 99) is None
    # mesmo valor não grava de novo; vazio volta ao padrão
    assert equipe.salvar_metas(c, 202612, [{'codusur': 1, 'codprod': 10, 'meta': 450}], USU) == 0
    assert equipe.salvar_metas(c, 202612, [{'codusur': 2, 'codprod': 11, 'meta': ''}], USU) == 1
    assert (2, 11) not in equipe.metas_do_mes(c, 202612)
    with pytest.raises(ValueError):
        equipe.salvar_metas(c, 202612, [{'codusur': 1, 'codprod': 10, 'meta': -1}], USU)
    c.rollback()
    with pytest.raises(ValueError):
        equipe.salvar_metas(c, 202613, [], USU)
    # copiar dezembro para janeiro substitui o que janeiro tinha
    equipe.salvar_metas(c, 202701, [{'codusur': 1, 'codprod': 11, 'meta': 5}], USU)
    equipe.copiar_mes(c, 202612, 202701, USU)
    assert equipe.metas_do_mes(c, 202701) == {(1, 10): 450.0, (2, 12): 12.5}
    hist = equipe.historico_metas(c, 202612)
    assert [(h['codusur'], h['codprod'], h['antes'], h['depois']) for h in hist][:1] == [(2, 11, 0.0, None)]


# ─────────────────── acesso: desativar o login derruba a sessão aberta ───────────────────

def test_usuario_desativado_perde_a_sessao_na_hora(client, clean_redis, usuario_admin, usuario_vendedor):
    from tests.conftest import login_as
    vend = client.application.test_client()
    assert login_as(vend, usuario_vendedor['email'], usuario_vendedor['senha']).status_code == 200
    assert vend.get('/api/me').status_code == 200
    login_as(client, usuario_admin['email'], usuario_admin['senha'])
    assert client.put(f"/api/admin/users/{usuario_vendedor['id']}", json={'ativo': False}).get_json()['ok']
    assert vend.get('/api/me').status_code == 401          # a sessão aberta caiu
    assert vend.get('/carteira').status_code == 302
    assert client.put(f"/api/admin/users/{usuario_vendedor['id']}", json={'ativo': True}).get_json()['ok']
    assert login_as(vend, usuario_vendedor['email'], usuario_vendedor['senha']).status_code == 200
    assert vend.get('/api/me').status_code == 200


def test_tela_equipe_so_admin(client, clean_redis, usuario_vendedor):
    from tests.conftest import login_as
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    assert client.get('/api/admin/equipe').status_code == 403
    assert client.patch('/api/admin/equipe/vendedores/1', json={'ativo': False}).status_code == 403
    assert client.put('/api/admin/equipe/metas', json={'anomes': 202612, 'alteracoes': []}).status_code == 403
