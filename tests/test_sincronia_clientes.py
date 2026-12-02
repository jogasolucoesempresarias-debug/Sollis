"""Ciclo do cliente novo: pré-cadastro do app → cadastro no ERP → vínculo automático pela chave CNPJ.

Usa o banco do app (pedido/pré-cadastro de teste, apagados no fim) e um banco analítico TEMPORÁRIO
criado aqui (pcclient, athenas_cliente…), para não tocar a base de ninguém.
"""
import uuid

import psycopg2
import pytest

import cadastro as cad
import pedido as ped_mod
import sincronia_clientes as sinc

DOC = '11222333000181'
USU = {'id': None, 'nome': 'teste-sinc'}


@pytest.fixture
def bancos():
    import server
    app = server._db_app()
    params = app.get_dsn_parameters()
    nome = 'sinc_teste_' + uuid.uuid4().hex[:8]
    adm = psycopg2.connect(host=params.get('host'), port=params.get('port'), user=params.get('user'),
                           password=server.os.getenv('DB_PASSWORD', ''), dbname='postgres')
    adm.autocommit = True
    adm.cursor().execute(f'CREATE DATABASE "{nome}"')
    ana = psycopg2.connect(host=params.get('host'), port=params.get('port'), user=params.get('user'),
                           password=server.os.getenv('DB_PASSWORD', ''), dbname=nome)
    with ana.cursor() as cur:
        cur.execute("""
            CREATE TABLE pcclient (codcli INTEGER PRIMARY KEY, cliente TEXT, fantasia TEXT, municent TEXT, municcob TEXT,
                                   estent TEXT, telcelent TEXT, telent TEXT, codusur1 INTEGER, bloqueio CHAR(1));
            CREATE TABLE athenas_cliente (empresa SMALLINT, codpessoa TEXT, codcli INTEGER, cnpj TEXT, nome TEXT, fantasia TEXT,
                endereco TEXT, bairro TEXT, cidade TEXT, uf TEXT, cep TEXT, telefone TEXT, celular TEXT, email TEXT,
                contato TEXT, situacao TEXT, cadastro DATE, PRIMARY KEY (empresa, codpessoa));
            CREATE TABLE faturamento_vendas (codcli INTEGER, codfilial CHAR(1), numnota BIGINT);
            CREATE TABLE athenas_nota (empresa SMALLINT, numero BIGINT, codpessoa TEXT);
            INSERT INTO pcclient (codcli, cliente) VALUES (10, 'Cliente Antigo');""")
    ana.commit()
    yield app, ana
    with app.cursor() as cur:
        cur.execute("DELETE FROM pedido WHERE cliente_nome LIKE 'Zezinho%%' OR vendedor_nome = 'teste-sinc'")
        cur.execute("DELETE FROM cliente_pre_cadastro WHERE documento = %s", (DOC,))
        cur.execute("DELETE FROM cliente_cadastro WHERE codcli IN (10, 11)")
        cur.execute("DELETE FROM cliente_cadastro_hist WHERE codcli IN (10, 11)")
    app.commit()
    app.close()
    ana.close()
    adm.cursor().execute(f'DROP DATABASE "{nome}"')
    adm.close()


def _pedido_cliente_novo(app):
    itens, totais = ped_mod.calcular([{'codprod': 1, 'descricao': 'P', 'qtd': 1, 'preco_ref': 10, 'ipi_pct': 0}])
    cn = {'nome': 'Zezinho Pedras LTDA', 'fantasia': 'Zezinho Pedras', 'cnpj': '11.222.333/0001-81',
          'telefone': '(28) 99999-0000', 'cidade': 'Cachoeiro de Itapemirim', 'uf': 'ES'}
    cab = {'uuid': 'sinc-' + uuid.uuid4().hex, 'empresa': 1, 'codcli': None, 'cliente_nome': 'Zezinho Pedras LTDA',
           'cliente_novo': cn, 'codusur': 7, 'vendedor_nome': 'teste-sinc', 'prazo': '30', 'a_vista': False, 'observacao': None}
    pid, _ = ped_mod.gravar(app, cab, itens, totais, USU)
    return pid, sinc.registrar_pre_cadastro(app, pid, cn, 7, 'teste-sinc', None)


def test_ciclo_do_cliente_novo(bancos):
    app, ana = bancos
    ped1, pre1 = _pedido_cliente_novo(app)
    ped2, pre2 = _pedido_cliente_novo(app)
    assert pre1 == pre2                                   # mesmo CNPJ em aberto: um pré-cadastro só
    assert sinc.pre_cadastro_aberto(app, DOC)['id'] == pre1

    # ainda não está no ERP: fica aguardando
    r = sinc.sincronizar(app, ana, USU)
    assert r['vinculados'] == 0 and r['aguardando'] >= 1

    # faturamento cadastrou no ERP (telefone diferente do que o vendedor mandou)
    with ana.cursor() as cur:
        cur.execute("INSERT INTO athenas_cliente (empresa, codpessoa, cnpj, nome, fantasia, cidade, uf, telefone) VALUES "
                    "(1, '1500', %s, 'ZEZINHO PEDRAS LTDA', 'ZEZINHO PEDRAS', 'CACHOEIRO DE ITAPEMIRIM', 'ES', '2835110000')", (DOC,))
    ana.commit()
    r = sinc.sincronizar(app, ana, USU)
    assert r['vinculados'] == 1 and r['novos_na_base'] == 1 and r['pedidos_ligados'] == 2
    pre = next(p for p in sinc.listar(app) if p['id'] == pre1)
    assert pre['status'] == 'vinculado' and pre['codcli'] == 11            # próximo código livre da base
    assert [d['campo'] for d in pre['divergencias']] == ['telefone']         # nome/cidade iguais (sem acento/caixa)
    with ana.cursor() as cur:
        cur.execute("SELECT cliente, codusur1, estent FROM pcclient WHERE codcli = 11")
        assert cur.fetchone() == ('Zezinho Pedras', 7, 'ES')                  # dono = vendedor do pré-cadastro
    with app.cursor() as cur:
        cur.execute("SELECT codcli FROM pedido WHERE id IN (%s, %s)", (ped1, ped2))
        assert {x[0] for x in cur.fetchall()} == {11}

    # idempotente
    r = sinc.sincronizar(app, ana, USU)
    assert r['vinculados'] == 0 and r['novos_na_base'] == 0

    # "usar o do vendedor" vira correção a atualizar no ERP; quando o ERP fica igual, a correção sai sozinha
    sinc.resolver_divergencia(app, ana, 11, 'telefone', 'usar_vendedor', USU)
    assert cad.obter(ana, app, 11)['corrigidos'] == ['telefone']
    with ana.cursor() as cur:
        cur.execute("UPDATE athenas_cliente SET telefone = '(28) 99999-0000' WHERE cnpj = %s", (DOC,))
    ana.commit()
    r = sinc.sincronizar(app, ana, USU)
    assert r['atualizados_no_erp'] == 1 and cad.obter(ana, app, 11)['corrigidos'] == []
