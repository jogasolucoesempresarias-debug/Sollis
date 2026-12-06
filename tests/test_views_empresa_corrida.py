"""Filtro de empresa: as views de empresa_<n> nascem na 1ª requisição do processo. Logo depois de o app
subir, várias requisições chegam juntas — antes uma delas caía com UniqueViolation no CREATE SCHEMA
(erro 500 em produção, 06/12/2026). Banco TEMPORÁRIO: não toca dado real."""
import threading
import uuid

import psycopg2
import pytest

import provider_sql


@pytest.fixture
def banco_temp(monkeypatch):
    import server
    app = server._db_app()
    params = app.get_dsn_parameters()
    app.close()
    nome = 'views_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    c = psycopg2.connect(dbname=nome, **kw)
    with c.cursor() as cur:
        cur.execute("""
            CREATE TABLE faturamento_vendas (codcli INTEGER, codfilial CHAR(1), vlvenda NUMERIC);
            CREATE TABLE faturamento_devolucao (codcli INTEGER, codfilial CHAR(1));
            CREATE TABLE faturamento_devolucao_avulsa (codcli INTEGER, codfilial CHAR(1));
            CREATE TABLE pcclient (codcli INTEGER PRIMARY KEY, cliente TEXT);
            INSERT INTO pcclient VALUES (1, 'Só da 1'), (2, 'Só da 2'), (3, 'Sem compra');
            INSERT INTO faturamento_vendas VALUES (1, '1', 10), (2, '2', 20);""")
    c.commit()
    c.close()
    monkeypatch.setattr(provider_sql, '_conectar', lambda **extra: psycopg2.connect(dbname=nome, **kw, **extra))
    monkeypatch.setattr(provider_sql, '_VIEWS_PRONTAS', set())
    yield nome, kw
    adm.cursor().execute(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{nome}'")
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def test_muitas_requisicoes_juntas_criam_as_views_sem_erro(banco_temp):
    nome, kw = banco_temp
    erros = []
    for _ in range(12):                       # várias "subidas do app": a corrida é de milissegundos
        adm = psycopg2.connect(dbname=nome, **kw)
        adm.autocommit = True
        adm.cursor().execute("DROP SCHEMA IF EXISTS empresa_1 CASCADE; DROP SCHEMA IF EXISTS empresa_2 CASCADE")
        adm.close()
        provider_sql._VIEWS_PRONTAS.clear()
        largada = threading.Barrier(16)

        def requisicao(emp):
            largada.wait()
            try:
                provider_sql.garantir_views_empresa(emp)
            except Exception as e:  # noqa: BLE001
                erros.append(repr(e))

        th = [threading.Thread(target=requisicao, args=(1 + i % 2,)) for i in range(16)]
        [t.start() for t in th]
        [t.join(30) for t in th]
    assert erros == []
    assert provider_sql._VIEWS_PRONTAS == {'1', '2'}
    for emp, esperado in ((1, [1, 3]), (2, [2, 3])):
        c = psycopg2.connect(dbname=nome, options=f'-c search_path=empresa_{emp},public', **kw)
        with c.cursor() as cur:
            cur.execute("SELECT codcli FROM pcclient ORDER BY 1")
            assert [r[0] for r in cur.fetchall()] == esperado      # cliente sem compra aparece nas duas
            cur.execute("SELECT sum(vlvenda) FROM faturamento_vendas")
            assert float(cur.fetchone()[0]) == emp * 10
        c.close()


def test_outro_processo_criando_ao_mesmo_tempo(banco_temp, monkeypatch):
    """Dois processos (o app e a carga, ou dois workers) não compartilham o lock da thread: quem
    segura é o advisory lock no banco. Simula tirando o lock da thread e o 'já pronto' do processo."""
    import contextlib
    monkeypatch.setattr(provider_sql, '_VIEWS_LOCK', contextlib.nullcontext())
    erros, largada = [], threading.Barrier(6)

    def processo():
        largada.wait()
        try:
            provider_sql._VIEWS_PRONTAS.discard('1')
            provider_sql.garantir_views_empresa(1)
        except Exception as e:  # noqa: BLE001
            erros.append(repr(e))

    th = [threading.Thread(target=processo) for _ in range(6)]
    [t.start() for t in th]
    [t.join(30) for t in th]
    assert erros == []
