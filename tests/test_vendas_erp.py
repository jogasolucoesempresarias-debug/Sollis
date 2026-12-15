"""Venda das análises pelas notas do ERP (carga/athenas.py vendas_do_erp, 11/12/2026), num banco TEMPORÁRIO com o
schema da base analítica: só nota de venda emitida e não cancelada, dono do cliente = vendedor, divisão = a do
produto, cliente/produto que só o ERP tem ganha código e volta depois da carga da planilha."""
import uuid
from datetime import date
from decimal import Decimal

import psycopg2
import pytest

import server
from carga import athenas, planilha_vendas as pv


@pytest.fixture
def ana():
    app = server._db_app()
    params = app.get_dsn_parameters()
    app.close()
    nome = 'vendas_erp_teste_' + uuid.uuid4().hex[:8]
    kw = dict(host=params.get('host'), port=params.get('port'), user=params.get('user'),
              password=server.os.getenv('DB_PASSWORD', ''))
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    c = psycopg2.connect(dbname=nome, **kw)
    with c.cursor() as cur:
        cur.execute(pv.SCHEMA.read_text(encoding='utf-8'))
        cur.execute("""CREATE TABLE IF NOT EXISTS pcdepto (codepto INTEGER PRIMARY KEY, descricao TEXT);
                       CREATE TABLE IF NOT EXISTS pcsecao (codsec INTEGER PRIMARY KEY, descricao TEXT);""")
        cur.execute(athenas.DDL)
        cur.execute(athenas.DDL_VENDAS)
        cur.execute("""
            INSERT INTO pcdepto VALUES (7, 'ÁGUAS'), (6, 'ÁCIDOS');
            INSERT INTO pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) VALUES (1, 'Ana', 1, 'R', 'N'), (12, 'Sede', 1, 'R', 'N');
            INSERT INTO pcclient (codcli, cliente, fantasia, codusur1, bloqueio) VALUES (10, 'Cliente Dez', 'Cliente Dez', 1, 'N');
            INSERT INTO pcprodut (codprod, descricao, codepto, codsec, codfornec, embalagem, revenda) VALUES (5, 'Polímero', 7, 7, 7, 'kg', 'S');
            INSERT INTO codigo_map VALUES ('cliente', 'cliente dez', 10), ('produto', 'polimero', 5);
            INSERT INTO athenas_cliente (empresa, codpessoa, codcli, cnpj, nome, fantasia) VALUES
              (1, 'P1', 10, '11111111000111', 'CLIENTE DEZ LTDA', ''), (2, 'P9', NULL, '22222222000122', 'NOVO DO ERP LTDA', 'Novo');
            INSERT INTO athenas_produto (empresa, codproduto, codprod, nome, unidade) VALUES (1, 'X5', 5, 'POLIMERO', 'KG'), (2, 'Z1', NULL, 'ACIDO NOVO', 'L');
            INSERT INTO athenas_nota (empresa, idmaster, numero, data, tipo_mov, venda, cancelada, valor, codpessoa, codcli) VALUES
              (1, 'a', 100, '2026-11-02', 68, true,  false, 300, 'P1', 10),   -- venda
              (1, 'b', 101, '2026-11-03', 68, true,  true,  999, 'P1', 10),   -- cancelada
              (1, 'c', NULL, '2026-11-03', 68, true, false, 300, 'P1', 10),   -- sem número (não emitida)
              (1, 'd', 102, '2026-11-04', 60, false, false, 500, 'P1', 10),   -- remessa (não é venda)
              (2, 'e', 200, '2026-11-05', 20, true,  false, 80,  'P9', NULL), -- cliente e produto só do ERP
              (1, 'f', 90,  '2024-12-20', 68, true,  false, 50,  'P1', 10);   -- antes da janela
            INSERT INTO athenas_item VALUES (1, 'a', 'X5', 5, 10, 300, 30), (1, 'b', 'X5', 5, 1, 999, 999),
              (1, 'c', 'X5', 5, 10, 300, 30), (1, 'd', 'X5', 5, 5, 500, 100), (2, 'e', 'Z1', NULL, 4, 80, 20),
              (1, 'f', 'X5', 5, 1, 50, 50);""")
    c.commit()
    yield c
    c.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def test_venda_pelo_erp(ana):
    with ana.cursor() as cur:
        r = athenas.vendas_do_erp(cur)
        assert r['linhas'] == 2 and r['clientes_novos'] == 1 and r['produtos_novos'] == 1
        assert r['notas_fora'] == 1                                    # a sem número
        cur.execute("""SELECT f.numnota, f.codfilial, f.codcli, f.codusur, f.codprod, f.codepto, f.vlvenda, f.dtsaida
                       FROM faturamento_vendas f ORDER BY f.numnota""")
        linhas = cur.fetchall()
        assert linhas[0][:7] == (100, '1', 10, 1, 5, 7, 300) and linhas[0][7] == date(2026, 11, 2)
        novo_cli, novo_prod = linhas[1][2], linhas[1][4]
        assert linhas[1][3] == 12                                      # cliente novo do ERP fica com a Sede
        cur.execute("SELECT d.descricao FROM pcprodut p JOIN pcdepto d ON d.codepto = p.codepto WHERE p.codprod = %s", (novo_prod,))
        assert cur.fetchone()[0] == athenas.DIVISAO_A_CLASSIFICAR
        cur.execute("SELECT codigo FROM codigo_map WHERE tipo = 'cliente' AND chave = 'doc:22222222000122'")
        assert cur.fetchone()[0] == novo_cli
        # a carga da planilha apaga pcclient/pcprodut: na noite seguinte os mesmos códigos voltam
        cur.execute("DELETE FROM pcclient WHERE codcli = %s; DELETE FROM pcprodut WHERE codprod = %s", (novo_cli, novo_prod))
        cur.execute("UPDATE athenas_nota SET codcli = NULL WHERE idmaster = 'e'")
        cur.execute("UPDATE athenas_cliente SET codcli = NULL WHERE codpessoa = 'P9'")
        cur.execute("UPDATE athenas_item SET codprod = NULL WHERE idmaster = 'e'")
        r2 = athenas.vendas_do_erp(cur)
        assert r2['linhas'] == 2 and not r2.get('clientes_novos') and not r2.get('produtos_novos')
        cur.execute("SELECT codcli, codprod FROM faturamento_vendas WHERE numnota = 200")
        assert cur.fetchone() == (novo_cli, novo_prod)


def test_servico_com_nfse_da_prefeitura_vem_do_pedido(ana):
    """NFS-e emitida na prefeitura não passa pelo Athenas: o pedido do app faturado com o número vira venda.
    Nota que o ERP também tem fica com o ERP (sem contar duas vezes); produto que não é serviço não entra."""
    with ana.cursor() as cur:
        cur.execute("""
            INSERT INTO pcdepto VALUES (4, 'SERVICES');
            INSERT INTO pcprodut (codprod, descricao, codepto, codsec, codfornec, embalagem, revenda) VALUES (33, 'Serviços', 4, 4, 4, 'un', 'S');
            CREATE TABLE pedido (id INTEGER PRIMARY KEY, empresa SMALLINT, codcli INTEGER, nf TEXT, status TEXT,
                                 faturado_em TIMESTAMPTZ, subtotal NUMERIC, desconto_avista NUMERIC);
            CREATE TABLE pedido_item (pedido_id INTEGER, codprod INTEGER, qtd NUMERIC, qtd_faturada NUMERIC, preco_unit NUMERIC);
            INSERT INTO pedido VALUES
              (1, 1, 10, 'NFS 61', 'faturado', '2026-11-06 14:00-03', 7996.80, 0),   -- serviço, NFS-e da prefeitura
              (2, 1, 10, '100', 'faturado', '2026-11-02 10:00-03', 300, 0),          -- o ERP já tem a nota 100 de 2026
              (3, 1, 10, '62', 'faturado', '2026-11-07 10:00-03', 300, 0),           -- produto (não é serviço)
              (4, 1, 10, NULL, 'a_faturar', NULL, 500, 0);                           -- ainda não faturado
            INSERT INTO pedido_item VALUES (1, 33, 1, 1, 7996.80), (2, 33, 1, 1, 300), (3, 5, 10, 10, 30), (4, 33, 1, NULL, 500);
        """)
        r = athenas.vendas_do_erp(cur, app=ana)
        assert r['servicos_do_app'] == 1 and r['valor_servicos_do_app'] == 7996.80
        cur.execute(f"SELECT numnota, dtsaida, codcli, codusur, codprod, codepto, vlvenda FROM faturamento_vendas "
                    f"WHERE numtransvenda >= {athenas.SERVICO_TRANS0}")
        assert cur.fetchall() == [(61, date(2026, 11, 6), 10, 1, 33, 4, Decimal('7996.80'))]
        assert athenas.vendas_do_erp(cur)['servicos_do_app'] == 0        # sem o banco do app: só o ERP


# ── leitura direta do Firebird (15/12/2026) ──
def test_leitura_direta_so_le_e_numa_foto_so():
    sql = athenas.sql_direto('2024-01-01')
    assert sql.count('SET TRANSACTION') == 1 and 'SET TRANSACTION READ ONLY ISOLATION LEVEL SNAPSHOT;' in sql
    assert sql.index('READ ONLY') < sql.index('TABENTRADASAIDA')           # antes de tocar em qualquer tabela
    assert sql.startswith('SET BAIL ON;') and "'#fim'" in sql
    import re
    assert not re.search(r'\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|GRANT|EXECUTE)\b', sql.upper())


def test_leitura_direta_cortada_e_recusada():
    tudo = '#notas\na|1\n\n#itens\nb|2\nc|3\n#clientes\nd|4\n#produtos\ne|5\n#fim\n'
    assert {k: len(v) for k, v in athenas.separar_direto(tudo).items()} == \
        {'notas': 1, 'itens': 2, 'clientes': 1, 'produtos': 1, 'fim': 0}
    for ruim in (tudo.replace('#fim\n', ''), tudo.replace('b|2\nc|3\n', ''), tudo.split('#clientes')[0], ''):
        with pytest.raises(ValueError):
            athenas.separar_direto(ruim)


def test_carga_com_menos_notas_que_a_anterior_nao_grava(ana):
    with ana.cursor() as cur:
        athenas.conferir_tamanho(cur, 10)                                   # primeira carga: nada a comparar
        cur.execute("INSERT INTO athenas_carga (dados_ate, notas) VALUES ('2026-12-14', 1000)")
        athenas.conferir_tamanho(cur, 1003)
        with pytest.raises(SystemExit):
            athenas.conferir_tamanho(cur, 600)
        athenas.conferir_tamanho(cur, 600, forcar=True)
