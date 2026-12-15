"""Carga noturna do ERP Athenas (Firebird) no banco analítico — notas, clientes e produtos.

O ARQUIVO do banco do Athenas nunca é aberto pelo compartilhamento: a carga da noite lê uma CÓPIA do .fdb
(copiada de madrugada e conferida — ver Sollis/infra/athenas/). O Firebird 5 roda num contêiner
só para ler a cópia; o usuário do banco é o SYSDBA do próprio contêiner.

    python -I -X utf8 carga/athenas.py exportar <copia.fdb> <empresa> <pasta_saida>
    python -I -X utf8 carga/athenas.py exportar-direto <host/porta:banco> <empresa> <pasta_saida>
    python -I -X utf8 carga/athenas.py carregar <pasta_export> <regras.json> [--aplicar]
    python -I -X utf8 carga/athenas.py vender      # refaz vínculo + venda pelo ERP com o que já está carregado

`exportar-direto` (15/12/2026) lê o banco em uso pela rede, com usuário próprio de leitura (FB_USUARIO/FB_SENHA) e
SEMPRE em transação somente leitura: menos de 1 min, contra ~3h30 da cópia do arquivo. Gera os mesmos arquivos.
`exportar` gera notas_<emp>.psv, itens_<emp>.psv, clientes_<emp>.psv e produtos_<emp>.psv.
`carregar` lê as pastas de todas as empresas listadas nas regras e grava as tabelas athenas_*:
    athenas_nota      cabeçalho das saídas (venda sim/não pela régua de tipos de movimento)
    athenas_item      itens das notas de venda
    athenas_cliente   cadastro de quem comprou (CNPJ, contato, cidade…) + o codcli do app
    athenas_produto   cadastro dos produtos vendidos + o codprod do app
    athenas_carga     quando foi a carga e até que data vão os dados
Depois de carregar, a VENDA DAS ANÁLISES (faturamento_vendas) é refeita pelas notas do ERP (`vendas_do_erp`,
11/12/2026); da planilha ficam só o dono de cada cliente e a divisão de cada produto. VENDAS_FONTE=planilha desliga.
O vínculo com os códigos do app (que nasceram da planilha) é feito pelas notas em comum: a mesma
(empresa, número de NF) na planilha e no Athenas diz qual cliente é qual; o CNPJ estende o vínculo de
uma empresa para a outra. Produto: dentro de cada nota em comum, itens pareados pelo valor.

Regras (arquivo FORA do repositório, é dado do cliente), por exemplo:
    {"empresas": {"1": {"nome": "Sollis", "tm_venda": [68, 69, 91, 26, 20]},
                  "2": {"nome": "Active", "tm_venda": [20, 64, 73, 77]}},
     "desde": "2024-01-01"}
"""
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP / 'carga'))
sys.path.insert(0, str(APP))   # sincronia_clientes / cadastro (módulos do app)

# Comando que roda o isql do Firebird 5 sobre a pasta da cópia. Troque por ISQL_CMD se o servidor
# tiver o isql instalado. {pasta} e {arquivo} são preenchidos aqui.
ISQL_PADRAO = ('docker run --rm -v "{pasta}:/db" --entrypoint /opt/firebird/bin/isql firebirdsql/firebird:5 '
               '-user SYSDBA -i /db/{sql} /db/{arquivo}')


def _txt(expr):
    """Campo texto sem separador nem quebra de linha (o export é uma linha por registro, '|')."""
    return (f"COALESCE(REPLACE(REPLACE(REPLACE(TRIM(CAST({expr} AS VARCHAR(400))), '|', '/'), "
            f"ASCII_CHAR(10), ' '), ASCII_CHAR(13), ' '), '')")


def _linha(campos):
    return " || '|' || ".join(_txt(c) for c in campos)


def sqls(desde):
    d = desde
    notas = ["E.IDMASTER", "E.NUMERODOCUMENTOFISCAL", "E.NUMERORPS", "E.DATAMOVIMENTO", "E.CODIGOTIPOMOVIMENTO",
             "T.NOME", "E.VALORTOTAL", "E.DATACANCELAMENTO", "E.CODIGOPESSOA", "E.CODIGOFILIAL"]
    itens = ["M.IDMASTER", "M.CODIGOPRODUTO", "M.QUANTIDADE", "M.VALORTOTAL", "M.PRECOUNITARIO"]
    clientes = ["P.CODIGO", "P.CNPJCPF", "P.NOME", "P.FANTASIA", "P.ENDERECO", "P.BAIRRO", "P.CIDADE", "P.UF", "P.CEP",
                "P.TELEFONE", "P.CELULAR", "P.TELEFONECELULAR", "P.EMAIL", "P.CONTATOGERAL", "P.CONTATOVENDAS",
                "P.SITUACAO", "P.DATACADASTRO"]
    produtos = ["PR.CODIGO", "PR.NOME", "PR.CODIGOUNIDADE", "PR.NCM", "PR.ATIVO", "PR.CODIGOGRUPO", "PR.PESOLIQUIDO"]
    saidas = f"SELECT IDMASTER FROM TABENTRADASAIDA WHERE TIPO = 'S' AND DATAMOVIMENTO >= '{d}'"
    cab = "SET HEADING OFF;\n"
    return {
        'notas': cab + f"SELECT {_linha(notas)} FROM TABENTRADASAIDA E "
                       f"LEFT JOIN TABTIPOMOVIMENTO T ON T.CODIGO = E.CODIGOTIPOMOVIMENTO "
                       f"WHERE E.TIPO = 'S' AND E.DATAMOVIMENTO >= '{d}';\n",
        'itens': cab + f"SELECT {_linha(itens)} FROM TABMOVPRODUTOS M WHERE M.IDMASTER IN ({saidas});\n",
        'clientes': cab + f"SELECT {_linha(clientes)} FROM TABPESSOAS P WHERE P.CODIGO IN "
                          f"(SELECT CODIGOPESSOA FROM TABENTRADASAIDA WHERE TIPO = 'S' AND DATAMOVIMENTO >= '{d}');\n",
        'produtos': cab + f"SELECT {_linha(produtos)} FROM TABPRODUTOS PR WHERE PR.CODIGO IN "
                          f"(SELECT CODIGOPRODUTO FROM TABMOVPRODUTOS WHERE IDMASTER IN ({saidas}));\n",
    }


def exportar(fdb, empresa, saida, desde='2024-01-01'):
    fdb, saida = Path(fdb).resolve(), Path(saida).resolve()
    saida.mkdir(parents=True, exist_ok=True)
    cmd_base = os.getenv('ISQL_CMD', ISQL_PADRAO)
    pasta = str(fdb.parent)
    for nome, sql in sqls(desde).items():
        arq_sql = fdb.parent / f'_export_{nome}.sql'
        arq_sql.write_text(sql, encoding='utf-8')
        cmd = cmd_base.format(pasta=pasta, sql=arq_sql.name, arquivo=fdb.name)
        env = dict(os.environ, MSYS_NO_PATHCONV='1')
        r = subprocess.run(cmd, shell=True, capture_output=True, env=env)
        arq_sql.unlink(missing_ok=True)
        texto = r.stdout.decode('cp1252', errors='replace')
        erros = r.stderr.decode('cp1252', errors='replace').strip()
        if r.returncode != 0 or 'Statement failed' in texto + erros:
            raise SystemExit(f'isql falhou em {nome}: {erros or texto[:500]}')
        linhas = [ln.strip() for ln in texto.splitlines() if '|' in ln]
        (saida / f'{nome}_{empresa}.psv').write_text('\n'.join(linhas) + '\n', encoding='utf-8')
        print(f'{nome}_{empresa}: {len(linhas)} registros')


def sql_direto(desde):
    """As quatro consultas numa transação só, SOMENTE LEITURA e SNAPSHOT (a mesma foto do banco para notas e itens).
    Cada bloco é aberto por uma linha #nome; #fim prova que a leitura chegou até o final."""
    partes = ['SET BAIL ON;', 'SET HEADING OFF;', 'COMMIT;', 'SET TRANSACTION READ ONLY ISOLATION LEVEL SNAPSHOT;']
    for nome, sql in sqls(desde).items():
        partes += [f"SELECT '#{nome}' FROM RDB$DATABASE;", sql.replace('SET HEADING OFF;\n', '').strip()]
    return '\n'.join(partes + ["SELECT '#fim' FROM RDB$DATABASE;", 'COMMIT;', ''])


def separar_direto(texto):
    """Saída do isql → {bloco: [linhas]}. Sem o #fim, ou sem algum bloco, a leitura foi cortada: erro."""
    blocos, atual = {}, None
    for ln in (x.strip() for x in texto.splitlines()):
        if ln.startswith('#') and '|' not in ln:
            atual = ln[1:]
            blocos[atual] = []
        elif atual and '|' in ln:
            blocos[atual].append(ln)
    faltam = [n for n in ('notas', 'itens', 'clientes', 'produtos', 'fim') if n not in blocos]
    vazios = [n for n in ('notas', 'itens', 'clientes', 'produtos') if n in blocos and not blocos[n]]
    if faltam or vazios:
        raise ValueError(f'leitura incompleta (faltou {faltam}, vazio {vazios})')
    return blocos


def exportar_direto(conexao, empresa, saida, desde='2024-01-01'):
    saida = Path(saida).resolve()
    saida.mkdir(parents=True, exist_ok=True)
    usuario, senha = os.getenv('FB_USUARIO', ''), os.getenv('FB_SENHA', '')
    if not usuario or not senha:
        raise SystemExit('faltam FB_USUARIO e FB_SENHA')
    # a senha vai pelo ambiente (não aparece na lista de processos); FB_REDE = rede do contêiner da VPN
    rede = ['--network', os.environ['FB_REDE']] if os.getenv('FB_REDE') else []
    cmd = ['docker', 'run', '--rm', '-i', *rede, '-e', 'ISC_USER', '-e', 'ISC_PASSWORD', '--entrypoint',
           '/opt/firebird/bin/isql', 'firebirdsql/firebird:5', '-q', '-i', '/dev/stdin', conexao]
    try:
        r = subprocess.run(cmd, input=sql_direto(desde).encode('utf-8'), capture_output=True, timeout=900,
                           env=dict(os.environ, ISC_USER=usuario, ISC_PASSWORD=senha, MSYS_NO_PATHCONV='1'))
    except subprocess.TimeoutExpired:
        raise SystemExit(f'empresa {empresa}: o banco não terminou de responder em 15 min') from None
    texto = r.stdout.decode('cp1252', errors='replace')
    erros = r.stderr.decode('cp1252', errors='replace').strip()
    if r.returncode != 0 or 'Statement failed' in texto + erros:
        raise SystemExit(f'empresa {empresa}: o banco recusou a leitura — {" ".join(erros.split())[:300] or texto[:300]}')
    try:
        blocos = separar_direto(texto)
    except ValueError as e:
        raise SystemExit(f'empresa {empresa}: {e}') from None
    for nome in ('notas', 'itens', 'clientes', 'produtos'):
        (saida / f'{nome}_{empresa}.psv').write_text('\n'.join(blocos[nome]) + '\n', encoding='utf-8')
    print(f'empresa {empresa}: ' + ' · '.join(f'{len(blocos[n])} {n}' for n in ('notas', 'itens', 'clientes', 'produtos')))


# ───────────────────────────── carga ─────────────────────────────

def _dec(v):
    try:
        return Decimal(v.replace(',', '.')) if v else Decimal(0)
    except InvalidOperation:
        return Decimal(0)


def _data(v):
    try:
        return date.fromisoformat(v[:10]) if v else None
    except ValueError:
        return None


def _so_digitos(v):
    return ''.join(ch for ch in (v or '') if ch.isdigit())


def _ler(pasta, nome, emp, ncampos):
    arq = Path(pasta) / f'{nome}_{emp}.psv'
    out = []
    for ln in arq.read_text(encoding='utf-8').splitlines():
        c = ln.split('|')
        if len(c) == ncampos:
            out.append([x.strip() for x in c])
    return out


def ler_exports(pasta, regras):
    notas, itens, clientes, produtos = [], [], {}, {}
    for emp_s, cfg in regras['empresas'].items():
        emp = int(emp_s)
        tm_venda = {str(t) for t in cfg['tm_venda']}
        for idm, nf, rps, dmov, tm, tnome, val, canc, codp, fil in _ler(pasta, 'notas', emp, 10):
            num = nf if nf not in ('', '0') else rps
            notas.append({'empresa': emp, 'idmaster': idm, 'numero': int(num) if num.isdigit() else None,
                          'nfse': nf in ('', '0') and bool(rps), 'data': _data(dmov), 'tm': int(tm) if tm.isdigit() else None,
                          'tipo': tnome, 'venda': tm in tm_venda, 'cancelada': bool(canc), 'valor': _dec(val),
                          'codpessoa': codp, 'filial': fil})
        for idm, codprod, qt, val, unit in _ler(pasta, 'itens', emp, 5):
            itens.append({'empresa': emp, 'idmaster': idm, 'codproduto': codprod, 'qt': _dec(qt), 'valor': _dec(val),
                          'preco': _dec(unit)})
        for r in _ler(pasta, 'clientes', emp, 17):
            (cod, cnpj, nome, fant, end, bairro, cid, uf, cep, fone, cel, cel2, email, cont, contv, sit, dcad) = r
            clientes[(emp, cod)] = {'empresa': emp, 'codpessoa': cod, 'cnpj': _so_digitos(cnpj), 'nome': nome,
                                    'fantasia': fant, 'endereco': end, 'bairro': bairro, 'cidade': cid, 'uf': uf[:2],
                                    'cep': _so_digitos(cep), 'telefone': fone or cel or cel2, 'celular': cel or cel2,
                                    'email': email, 'contato': cont or contv, 'situacao': sit, 'cadastro': _data(dcad)}
        for cod, nome, un, ncm, ativo, grupo, peso in _ler(pasta, 'produtos', emp, 7):
            produtos[(emp, cod)] = {'empresa': emp, 'codproduto': cod, 'nome': nome, 'unidade': un, 'ncm': ncm,
                                    'ativo': ativo not in ('0', 'N', 'F'), 'grupo': grupo, 'peso': _dec(peso)}
    return notas, itens, clientes, produtos


def _chave_nome(s):
    import unicodedata
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode().lower()
    for lixo in (' ltda', ' me', ' eireli', ' s/a', ' s.a', ' epp', ' comercio', ' industria'):
        s = s.replace(lixo, ' ')
    return ' '.join(''.join(ch if ch.isalnum() else ' ' for ch in s).split())


def vincular(notas, itens, clientes, produtos, cur):
    """codcli / codprod do app para cada cliente / produto do Athenas, pelas notas em comum."""
    # + as vendas para empresa do grupo (regras_cliente tirou da tabela principal): sem elas o cliente perde o vínculo
    cur.execute("SELECT to_regclass('public.faturamento_vendas_interna')")
    lado = " UNION ALL SELECT codfilial::int, numnota, codcli, codprod, qt, vlvenda FROM faturamento_vendas_interna" \
        if cur.fetchone()[0] else ""
    cur.execute("SELECT codfilial::int, numnota, codcli, codprod, qt, vlvenda FROM faturamento_vendas" + lado)
    pla_cli, pla_itens, pla_valor = {}, defaultdict(list), defaultdict(Decimal)
    for emp, nn, codcli, codprod, qt, vl in cur.fetchall():
        pla_cli[(emp, int(nn))] = codcli
        pla_itens[(emp, int(nn))].append((codprod, Decimal(qt or 0), Decimal(vl or 0)))
        pla_valor[(emp, int(nn))] += Decimal(vl or 0)
    cur.execute("SELECT codcli, cliente FROM pcclient")
    nome_cli = dict(cur.fetchall())

    # voto do cliente: nota com o mesmo número E o mesmo valor vale 1; número igual com valor diferente
    # (NF digitada errada na planilha) quase não conta — antes, 3 notas com número trocado ligavam o
    # cadastro de uma empresa ao cliente errado.
    votos_cli = defaultdict(Counter)
    itens_nota = defaultdict(list)
    for it in itens:
        itens_nota[(it['empresa'], it['idmaster'])].append(it)
    votos_prod = defaultdict(Counter)
    for n in notas:
        k = (n['empresa'], n['numero'])
        if not n['venda'] or n['numero'] is None or k not in pla_cli:
            continue
        vp, va = pla_valor[k], n['valor'] or Decimal(0)
        bate = abs(vp - va) <= max(Decimal('1'), abs(va) * Decimal('0.02'))
        votos_cli[(n['empresa'], n['codpessoa'])][pla_cli[k]] += 1.0 if bate else 0.01
        # itens: pareia pelo valor (o mais próximo ainda livre)
        livres = list(pla_itens[k])
        sobra = []
        for it in sorted(itens_nota[(n['empresa'], n['idmaster'])], key=lambda x: -x['valor']):
            if not livres:
                break
            j = min(range(len(livres)), key=lambda i: abs(livres[i][2] - it['valor']))
            if abs(livres[j][2] - it['valor']) <= max(Decimal('0.05'), it['valor'] * Decimal('0.01')):
                votos_prod[(n['empresa'], it['codproduto'])][livres[j][0]] += 1
                livres.pop(j)
            else:
                sobra.append(it)
        # sobrou UM item de cada lado na mesma nota: é o mesmo produto com valor digitado diferente (voto fraco —
        # o pareamento pelo valor, quando existe em outra nota, ganha)
        if len(sobra) == 1 and len(livres) == 1:
            votos_prod[(n['empresa'], sobra[0]['codproduto'])][livres[0][0]] += 0.5

    def parecido(c, codcli):
        from difflib import SequenceMatcher
        alvo = _chave_nome(nome_cli.get(codcli))
        return max(SequenceMatcher(None, _chave_nome(c.get(x)), alvo).ratio() for x in ('nome', 'fantasia'))

    def escolher(votos, membros):
        """Mais votos; empate (comum quando só há notas com valor diferente) decide pelo nome parecido."""
        if not votos:
            return None
        return max(votos, key=lambda cc: (round(votos[cc], 6), max(parecido(m, cc) for m in membros)))

    # o mesmo CNPJ é o mesmo cliente nas duas empresas: soma os votos das duas e escolhe uma vez só
    grupos = defaultdict(list)
    for k, c in clientes.items():
        grupos[('cnpj', c['cnpj']) if len(c['cnpj'] or '') >= 11 else ('pessoa', k)].append(k)
    for chaves in grupos.values():
        total = Counter()
        for k in chaves:
            total.update(votos_cli.get(k, {}))
        cod = escolher(total, [clientes[k] for k in chaves])
        for k in chaves:
            clientes[k]['codcli'] = cod
    # cliente que nasceu de pré-cadastro do app ganhou código pelo DOCUMENTO (sincronia_clientes):
    # mantém o mesmo código em toda carga
    cur.execute("SELECT to_regclass('codigo_map')")
    if cur.fetchone()[0]:
        cur.execute("SELECT substr(chave, 5), codigo FROM codigo_map WHERE tipo = 'cliente' AND chave LIKE 'doc:%%'")
        por_doc = dict(cur.fetchall())
        for c in clientes.values():
            if not c['codcli'] and c['cnpj'] in por_doc:
                c['codcli'] = por_doc[c['cnpj']]
    # o CNPJ leva o vínculo de uma empresa para a outra
    por_cnpj = {}
    for c in clientes.values():
        if c['codcli'] and len(c['cnpj']) >= 11:
            por_cnpj.setdefault(c['cnpj'], c['codcli'])
    for c in clientes.values():
        if not c['codcli'] and c['cnpj'] in por_cnpj:
            c['codcli'] = por_cnpj[c['cnpj']]
    for k, p in produtos.items():
        p['codprod'] = votos_prod[k].most_common(1)[0][0] if votos_prod.get(k) else None
    # serviço faturado com nome do mês ("Serviço de tratamento… 05/2025", "Locação de mão de obra…") é o produto
    # "Serviços" das análises — no ERP cada mês vira um cadastro novo
    cur.execute("SELECT codprod FROM pcprodut WHERE lower(descricao) IN ('serviços', 'servicos') ORDER BY codprod LIMIT 1")
    r = cur.fetchone()
    if r:
        for p in produtos.values():
            nome = _chave_nome(p.get('nome'))
            if not p['codprod'] and (nome.startswith('servi') or nome.startswith('loca')):
                p['codprod'] = r[0]
    for n in notas:
        n['codcli'] = (clientes.get((n['empresa'], n['codpessoa'])) or {}).get('codcli')


DDL = """
CREATE TABLE IF NOT EXISTS athenas_nota (
    empresa SMALLINT, idmaster TEXT, numero BIGINT, nfse BOOLEAN, data DATE, tipo_mov INTEGER, tipo_nome TEXT,
    venda BOOLEAN, cancelada BOOLEAN, valor NUMERIC(14,2), codpessoa TEXT, codcli INTEGER, filial TEXT,
    PRIMARY KEY (empresa, idmaster));
CREATE INDEX IF NOT EXISTS ix_athenas_nota_num ON athenas_nota (empresa, numero);
CREATE INDEX IF NOT EXISTS ix_athenas_nota_cli ON athenas_nota (codcli, data);
CREATE TABLE IF NOT EXISTS athenas_item (
    empresa SMALLINT, idmaster TEXT, codproduto TEXT, codprod INTEGER, qt NUMERIC(14,4), valor NUMERIC(14,2),
    preco NUMERIC(14,4));
CREATE INDEX IF NOT EXISTS ix_athenas_item_nota ON athenas_item (empresa, idmaster);
CREATE TABLE IF NOT EXISTS athenas_cliente (
    empresa SMALLINT, codpessoa TEXT, codcli INTEGER, cnpj TEXT, nome TEXT, fantasia TEXT, endereco TEXT,
    bairro TEXT, cidade TEXT, uf TEXT, cep TEXT, telefone TEXT, celular TEXT, email TEXT, contato TEXT,
    situacao TEXT, cadastro DATE, PRIMARY KEY (empresa, codpessoa));
CREATE INDEX IF NOT EXISTS ix_athenas_cliente_codcli ON athenas_cliente (codcli);
CREATE TABLE IF NOT EXISTS athenas_produto (
    empresa SMALLINT, codproduto TEXT, codprod INTEGER, nome TEXT, unidade TEXT, ncm TEXT, ativo BOOLEAN,
    grupo TEXT, peso NUMERIC(14,4), PRIMARY KEY (empresa, codproduto));
CREATE TABLE IF NOT EXISTS athenas_carga (
    id SERIAL PRIMARY KEY, carregado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(), dados_ate DATE,
    notas INTEGER, clientes INTEGER, clientes_vinculados INTEGER, produtos INTEGER, produtos_vinculados INTEGER);
"""


def relatorio(notas, itens, clientes, produtos):
    vendas = [n for n in notas if n['venda'] and not n['cancelada']]
    print(f"notas: {len(notas)} saídas · {len(vendas)} vendas válidas · R$ {sum(n['valor'] for n in vendas):,.2f} · "
          f"até {max(n['data'] for n in notas if n['data'])}")
    for emp in sorted({n['empresa'] for n in notas}):
        v = [n for n in vendas if n['empresa'] == emp]
        print(f"  empresa {emp}: {len(v)} vendas · R$ {sum(n['valor'] for n in v):,.2f} · "
              f"NFS-e {sum(1 for n in v if n['nfse'])} · canceladas {sum(1 for n in notas if n['empresa'] == emp and n['venda'] and n['cancelada'])}")
    cli_venda = {(n['empresa'], n['codpessoa']) for n in vendas}
    cv = [c for k, c in clientes.items() if k in cli_venda]
    print(f"clientes com venda: {len(cv)} · vinculados ao app: {sum(1 for c in cv if c['codcli'])} · "
          f"códigos do app distintos: {len({c['codcli'] for c in cv if c['codcli']})}")
    print(f"produtos: {len(produtos)} · vinculados ao app: {sum(1 for p in produtos.values() if p['codprod'])} · "
          f"códigos do app distintos: {len({p['codprod'] for p in produtos.values() if p['codprod']})}")
    print(f"itens: {len(itens)}")


ENRIQUECER_SQL = """
WITH cad AS (
    SELECT DISTINCT ON (codcli) codcli, nullif(trim(cidade), '') AS cidade, nullif(upper(trim(uf)), '') AS uf,
           nullif(trim(telefone), '') AS telefone, nullif(trim(celular), '') AS celular
    FROM athenas_cliente WHERE codcli IS NOT NULL
    ORDER BY codcli, (coalesce(uf, '') <> '') DESC, (coalesce(telefone, '') <> '') DESC, empresa)
UPDATE pcclient p SET municent = coalesce(cad.cidade, p.municent), estent = coalesce(cad.uf, p.estent),
                      telent = coalesce(cad.telefone, p.telent), telcelent = coalesce(cad.celular, p.telcelent)
FROM cad WHERE cad.codcli = p.codcli;
-- quem ficou sem UF (o mesmo cliente com dois nomes na planilha: o vínculo ficou com um só):
-- pelas próprias notas — a NF da planilha diz qual é o cliente no Athenas
WITH pela_nota AS (
    SELECT DISTINCT ON (f.codcli) f.codcli, nullif(trim(a.cidade), '') AS cidade, nullif(upper(trim(a.uf)), '') AS uf,
           nullif(trim(a.telefone), '') AS telefone, nullif(trim(a.celular), '') AS celular
    FROM faturamento_vendas f
    JOIN athenas_nota n ON n.empresa = f.codfilial::int AND n.numero = f.numnota
    JOIN athenas_cliente a ON a.empresa = n.empresa AND a.codpessoa = n.codpessoa
    GROUP BY f.codcli, a.cidade, a.uf, a.telefone, a.celular
    ORDER BY f.codcli, count(*) DESC)
UPDATE pcclient p SET municent = coalesce(p.municent, x.cidade), estent = coalesce(p.estent, x.uf),
                      telent = coalesce(p.telent, x.telefone), telcelent = coalesce(p.telcelent, x.celular)
FROM pela_nota x WHERE x.codcli = p.codcli AND p.estent IS NULL;
UPDATE faturamento_vendas f SET uf = p.estent FROM pcclient p
WHERE p.codcli = f.codcli AND p.estent IS NOT NULL AND f.uf IS DISTINCT FROM p.estent;
-- praça do vendedor (a planilha não tem cadastro de vendedor): a cidade/UF mais comum da carteira
WITH praca AS (
    SELECT codusur1 AS codusur, mode() WITHIN GROUP (ORDER BY estent) AS uf,
           mode() WITHIN GROUP (ORDER BY municent) AS cidade
    FROM pcclient WHERE codusur1 IS NOT NULL AND estent IS NOT NULL GROUP BY codusur1)
UPDATE pcusuari u SET estado = coalesce(nullif(u.estado, ''), praca.uf), cidade = coalesce(nullif(u.cidade, ''), praca.cidade)
FROM praca WHERE praca.codusur = u.codusur;
-- vendedor sem carteira (só vendas): a praça dos clientes para quem ele vendeu
WITH praca_venda AS (
    SELECT f.codusur, mode() WITHIN GROUP (ORDER BY p.estent) AS uf, mode() WITHIN GROUP (ORDER BY p.municent) AS cidade
    FROM faturamento_vendas f JOIN pcclient p ON p.codcli = f.codcli
    WHERE p.estent IS NOT NULL GROUP BY f.codusur)
UPDATE pcusuari u SET estado = praca_venda.uf, cidade = coalesce(nullif(u.cidade, ''), praca_venda.cidade)
FROM praca_venda WHERE praca_venda.codusur = u.codusur AND coalesce(u.estado, '') = '';
"""


def enriquecer(cur):
    """Cidade, UF e telefones do cadastro do ERP no cliente das análises (pcclient) e a UF em cada venda.
    A planilha não traz nada disso. Roda no fim da carga do Athenas e da carga da planilha (que apaga e
    regrava pcclient). Sem as tabelas athenas_* não faz nada."""
    cur.execute("SELECT to_regclass('athenas_cliente')")
    if not cur.fetchone()[0]:
        return 0
    from sincronia_clientes import garantir_clientes_extra
    garantir_clientes_extra(cur)          # clientes nascidos de pré-cadastro voltam ao pcclient
    cur.execute(ENRIQUECER_SQL)
    cur.execute("SELECT count(*) FROM pcclient WHERE estent IS NOT NULL")
    return cur.fetchone()[0]


def gravar(cur, notas, itens, clientes, produtos):
    cur.execute("SET lock_timeout = '10s'")
    cur.execute(DDL)
    cur.execute("TRUNCATE athenas_nota, athenas_item, athenas_cliente, athenas_produto")
    cur.executemany("INSERT INTO athenas_nota VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [(n['empresa'], n['idmaster'], n['numero'], n['nfse'], n['data'], n['tm'], n['tipo'], n['venda'],
                      n['cancelada'], n['valor'], n['codpessoa'], n['codcli'], n['filial']) for n in notas])
    prod_map = {k: p['codprod'] for k, p in produtos.items()}
    venda_ids = {(n['empresa'], n['idmaster']) for n in notas if n['venda']}
    cur.executemany("INSERT INTO athenas_item VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    [(i['empresa'], i['idmaster'], i['codproduto'], prod_map.get((i['empresa'], i['codproduto'])),
                      i['qt'], i['valor'], i['preco']) for i in itens if (i['empresa'], i['idmaster']) in venda_ids])
    cur.executemany("INSERT INTO athenas_cliente VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [(c['empresa'], c['codpessoa'], c['codcli'], c['cnpj'], c['nome'], c['fantasia'], c['endereco'],
                      c['bairro'], c['cidade'], c['uf'], c['cep'], c['telefone'], c['celular'], c['email'],
                      c['contato'], c['situacao'], c['cadastro']) for c in clientes.values()])
    cur.executemany("INSERT INTO athenas_produto VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [(p['empresa'], p['codproduto'], p['codprod'], p['nome'], p['unidade'], p['ncm'], p['ativo'],
                      p['grupo'], p['peso']) for p in produtos.values()])
    cur.execute("INSERT INTO athenas_carga (dados_ate, notas, clientes, clientes_vinculados, produtos, produtos_vinculados) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (max(n['data'] for n in notas if n['data']), len(notas), len(clientes),
                 sum(1 for c in clientes.values() if c['codcli']), len(produtos),
                 sum(1 for p in produtos.values() if p['codprod'])))


# ════════════════ Venda das análises pelo ERP (Sollis, 11/12/2026) ════════════════
# A venda (faturamento_vendas) passa a vir das notas do Athenas; da planilha fica só o que o ERP não tem: o DONO
# de cada cliente (aba "Clientes por Vendedor", já em pcclient.codusur1 + trocas feitas na plataforma) e a
# divisão de cada produto (pcprodut.codepto — o grupo do Athenas é vazio/numérico). Sem a planilha (desligada a partir
# de 11/12/2026), donos e divisões continuam no banco, mudam pela plataforma, e a carga segue sozinha.
# Regras: nota de VENDA (tipos de movimento do athenas_regras), não cancelada e EMITIDA (com número — sem número é
# rascunho/rejeitada; várias são cópia de uma nota emitida). Cliente/produto que o ERP tem e a planilha nunca teve
# ganha código novo (codigo_map) e volta sozinho depois da carga da planilha (cliente_extra / produto_extra).
VENDAS_DESDE = date(2025, 1, 1)          # mesma janela da planilha (comparação entre anos começa em 2025)
DIVISAO_A_CLASSIFICAR = 'A CLASSIFICAR'

DDL_VENDAS = """
CREATE TABLE IF NOT EXISTS codigo_map (tipo TEXT, chave TEXT, codigo INTEGER, PRIMARY KEY (tipo, chave));
CREATE TABLE IF NOT EXISTS cliente_extra (
    codcli INTEGER PRIMARY KEY, cliente TEXT NOT NULL, documento TEXT, codusur1 INTEGER, origem TEXT,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE IF NOT EXISTS produto_extra (
    codprod INTEGER PRIMARY KEY, descricao TEXT NOT NULL, embalagem TEXT, origem TEXT,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW());
-- divisão escolhida pelo admin em Cadastros (vazia = "A CLASSIFICAR")
ALTER TABLE produto_extra ADD COLUMN IF NOT EXISTS codepto INTEGER;
CREATE TABLE IF NOT EXISTS carga_parametro (chave TEXT PRIMARY KEY, valor TEXT);
"""


def _proximo(cur, tipo):
    """Próximo código livre: acima do mapa de códigos E do que já está na base (como sincronia_clientes)."""
    cur.execute("SELECT coalesce(max(codigo), 0) + 1 FROM codigo_map WHERE tipo = %s", (tipo,))
    cod = cur.fetchone()[0]
    tab = {'cliente': ('pcclient', 'codcli'), 'produto': ('pcprodut', 'codprod'), 'divisao': ('pcdepto', 'codepto')}.get(tipo)
    if tab:
        cur.execute(f"SELECT coalesce(max({tab[1]}), 0) + 1 FROM {tab[0]}")
        cod = max(cod, cur.fetchone()[0])
    return cod


def _divisao_a_classificar(cur):
    cur.execute("SELECT codigo FROM codigo_map WHERE tipo = 'divisao' AND chave = 'a classificar'")
    r = cur.fetchone()
    cod = r[0] if r else _proximo(cur, 'divisao')
    if not r:
        cur.execute("INSERT INTO codigo_map VALUES ('divisao', 'a classificar', %s)", (cod,))
    for tab, col in (('pcdepto', 'codepto'), ('pcsecao', 'codsec')):
        cur.execute(f"INSERT INTO {tab} ({col}, descricao) SELECT %s, %s "
                    f"WHERE NOT EXISTS (SELECT 1 FROM {tab} WHERE {col} = %s)", (cod, DIVISAO_A_CLASSIFICAR, cod))
    cur.execute("SELECT to_regclass('pcfornec')")
    if cur.fetchone()[0]:
        cur.execute("INSERT INTO pcfornec (codfornec, fornecedor, fantasia) SELECT %s, %s, %s "
                    "WHERE NOT EXISTS (SELECT 1 FROM pcfornec WHERE codfornec = %s)",
                    (cod, DIVISAO_A_CLASSIFICAR, DIVISAO_A_CLASSIFICAR, cod))
    return cod


SERVICO_TRANS0 = 900_000_000   # numtransvenda das vendas de serviço vindas do app (não colide com as notas do ERP)


def _servicos_do_app(cur, app, desde):
    """Serviço com NFS-e da PREFEITURA (não passa pelo Athenas — Sollis 13/12/2026): o pedido do app faturado com o
    número da NFS-e vira venda. Só itens de produto da divisão SERVICES; nota que o ERP também tem (empresa + número
    + ano) fica com o ERP. Valor = preço × quantidade faturada, com o desconto à vista do pedido rateado."""
    cur.execute("""SELECT p.codprod FROM pcprodut p JOIN pcdepto d ON d.codepto = p.codepto
                   WHERE upper(d.descricao) IN ('SERVICES', 'SERVIÇOS', 'SERVICOS')""")
    servicos = [r[0] for r in cur.fetchall()]
    if not servicos or app is None:
        return []
    with app.cursor() as ac:
        ac.execute("SELECT to_regclass('pedido')")
        if not ac.fetchone()[0]:
            return []
        ac.execute("""SELECT p.id, p.empresa, p.codcli, p.nf, (p.faturado_em AT TIME ZONE 'America/Sao_Paulo')::date,
                             i.codprod, coalesce(i.qtd_faturada, 0), i.preco_unit,
                             CASE WHEN p.subtotal > 0 THEN 1 - p.desconto_avista / p.subtotal ELSE 1 END
                      FROM pedido p JOIN pedido_item i ON i.pedido_id = p.id
                      WHERE p.status IN ('faturado', 'parcial') AND p.nf IS NOT NULL AND p.codcli IS NOT NULL
                        AND p.faturado_em >= %s AND i.codprod = ANY(%s) AND coalesce(i.qtd_faturada, 0) > 0""",
                   (desde, servicos))
        linhas = ac.fetchall()
    if not linhas:
        return []
    cur.execute("""SELECT empresa, numero, extract(year FROM data)::int FROM athenas_nota
                   WHERE venda AND NOT coalesce(cancelada, false) AND numero IS NOT NULL""")
    no_erp = set(cur.fetchall())
    out = []
    for pid, emp, codcli, nf, dia, codprod, qt, preco, fator in linhas:
        numeros = [int(''.join(ch for ch in x if ch.isdigit())) for x in str(nf).split(',')
                   if any(ch.isdigit() for ch in x)]
        if not numeros or any((emp, n, dia.year) in no_erp for n in numeros):
            continue                     # sem número legível, ou a nota está no ERP (vale a do ERP)
        out.append((SERVICO_TRANS0 + pid, numeros[0], dia, codcli, codprod, emp, float(qt),
                    round(float(qt) * float(preco) * float(fator), 2)))
    return out


def vendas_do_erp(cur, desde=VENDAS_DESDE, dono_sem_carteira=None, app=None):
    """Regrava faturamento_vendas a partir de athenas_nota/athenas_item (já carregadas e vinculadas) + os serviços
    com NFS-e faturados no app (`app` = conexão do banco do app; sem ela, só o ERP).
    Devolve um resumo. `dono_sem_carteira`: codusur de quem fica com cliente novo do ERP (padrão: a Sede)."""
    cur.execute(DDL_VENDAS)
    cur.execute("SELECT to_regclass('athenas_nota')")
    if not cur.fetchone()[0]:
        return {'aviso': 'sem carga do Athenas'}
    if dono_sem_carteira is None:
        cur.execute("SELECT codusur FROM pcusuari WHERE lower(nome) = 'sede' ORDER BY codusur LIMIT 1")
        r = cur.fetchone()
        dono_sem_carteira = r[0] if r else None
    res = Counter()

    # 1. clientes do ERP sem código: pelo CNPJ (doc:) senão código novo; voltam ao pcclient pelo cliente_extra
    cur.execute("""SELECT DISTINCT ON (coalesce(nullif(a.cnpj, ''), a.empresa || ':' || a.codpessoa))
                          a.empresa, a.codpessoa, a.cnpj, coalesce(nullif(trim(a.fantasia), ''), a.nome)
                   FROM athenas_nota n JOIN athenas_cliente a ON a.empresa = n.empresa AND a.codpessoa = n.codpessoa
                   WHERE n.venda AND NOT coalesce(n.cancelada, false) AND n.numero IS NOT NULL AND n.data >= %s
                     AND n.codcli IS NULL""", (desde,))
    for emp, codp, cnpj, nome in cur.fetchall():
        chave = f'doc:{cnpj}' if len(cnpj or '') >= 11 else f'erp:{emp}:{codp}'
        cur.execute("SELECT codigo FROM codigo_map WHERE tipo = 'cliente' AND chave = %s", (chave,))
        r = cur.fetchone()
        cod = r[0] if r else _proximo(cur, 'cliente')
        if not r:
            cur.execute("INSERT INTO codigo_map VALUES ('cliente', %s, %s)", (chave, cod))
            res['clientes_novos'] += 1
        cur.execute("""INSERT INTO cliente_extra (codcli, cliente, documento, codusur1, origem) VALUES (%s,%s,%s,%s,'ERP')
                       ON CONFLICT (codcli) DO NOTHING""", (cod, (nome or f'Cliente {cod}').strip().title(), cnpj or None,
                                                             dono_sem_carteira))
        if len(cnpj or '') >= 11:
            cur.execute("UPDATE athenas_cliente SET codcli = %s WHERE cnpj = %s AND codcli IS NULL", (cod, cnpj))
        else:
            cur.execute("UPDATE athenas_cliente SET codcli = %s WHERE empresa = %s AND codpessoa = %s", (cod, emp, codp))
    # o CNPJ de todo cliente casado fica gravado: quando a planilha sair, o vínculo continua pelo documento
    cur.execute("""INSERT INTO codigo_map (tipo, chave, codigo)
                   SELECT DISTINCT ON (cnpj) 'cliente', 'doc:' || cnpj, codcli FROM athenas_cliente
                   WHERE codcli IS NOT NULL AND length(cnpj) >= 11 ORDER BY cnpj, codcli
                   ON CONFLICT (tipo, chave) DO NOTHING""")
    cur.execute("""UPDATE athenas_nota n SET codcli = a.codcli FROM athenas_cliente a
                   WHERE a.empresa = n.empresa AND a.codpessoa = n.codpessoa AND n.codcli IS NULL AND a.codcli IS NOT NULL""")
    cur.execute("""INSERT INTO pcclient (codcli, cliente, fantasia, codusur1, bloqueio)
                   SELECT e.codcli, e.cliente, e.cliente, e.codusur1, 'N' FROM cliente_extra e
                   WHERE NOT EXISTS (SELECT 1 FROM pcclient p WHERE p.codcli = e.codcli)""")

    # 2. produtos do ERP sem código: código novo (erp:<empresa>:<produto>), divisão "A CLASSIFICAR"
    cur.execute("""SELECT DISTINCT i.empresa, i.codproduto, p.nome, p.unidade FROM athenas_item i
                   JOIN athenas_nota n ON n.empresa = i.empresa AND n.idmaster = i.idmaster
                   LEFT JOIN athenas_produto p ON p.empresa = i.empresa AND p.codproduto = i.codproduto
                   WHERE i.codprod IS NULL AND n.venda AND NOT coalesce(n.cancelada, false) AND n.numero IS NOT NULL
                     AND n.data >= %s""", (desde,))
    novos_prod = cur.fetchall()
    for emp, codp, nome, un in novos_prod:
        chave = f'erp:{emp}:{codp}'
        cur.execute("SELECT codigo FROM codigo_map WHERE tipo = 'produto' AND chave = %s", (chave,))
        r = cur.fetchone()
        cod = r[0] if r else _proximo(cur, 'produto')
        if not r:
            cur.execute("INSERT INTO codigo_map VALUES ('produto', %s, %s)", (chave, cod))
            res['produtos_novos'] += 1
        cur.execute("INSERT INTO produto_extra (codprod, descricao, embalagem, origem) VALUES (%s,%s,%s,'ERP') "
                    "ON CONFLICT (codprod) DO NOTHING",
                    (cod, (nome or f'Produto {cod}').strip(),
                     None if not un or str(un).strip().isdigit() else str(un).strip().lower()))   # unidade do ERP = código
        cur.execute("UPDATE athenas_item SET codprod = %s WHERE empresa = %s AND codproduto = %s", (cod, emp, codp))
        cur.execute("UPDATE athenas_produto SET codprod = %s WHERE empresa = %s AND codproduto = %s", (cod, emp, codp))
    cur.execute("SELECT to_regclass('produto_extra') IS NOT NULL AND EXISTS (SELECT 1 FROM produto_extra "
                "WHERE codprod NOT IN (SELECT codprod FROM pcprodut))")
    if cur.fetchone()[0]:
        div = _divisao_a_classificar(cur)
        cur.execute("""INSERT INTO pcprodut (codprod, descricao, codepto, codsec, codfornec, embalagem, revenda)
                       SELECT e.codprod, e.descricao, coalesce(e.codepto, %s), coalesce(e.codepto, %s), coalesce(e.codepto, %s),
                              e.embalagem, 'S' FROM produto_extra e
                       WHERE NOT EXISTS (SELECT 1 FROM pcprodut p WHERE p.codprod = e.codprod)""", (div, div, div))

    # 3. a venda: uma linha por item; vendedor = dono do cliente (régua da carteira); divisão = a do produto
    cur.execute("SET lock_timeout = '10s'")
    cur.execute("TRUNCATE faturamento_vendas")
    cur.execute("""
        INSERT INTO faturamento_vendas
          (numtransvenda, numnota, dtsaida, codcli, cliente, uf, codusur, codsupervisor, codprod, descricao, codepto,
           codsec, codmarca, codfornecprinc, fornecprinc, codfornec, codfilial, codoper, bonific, qt, vlvenda,
           icmsretido, vlfecp, vlcustofin, vlcustofinbonif)
        SELECT dense_rank() OVER (ORDER BY n.empresa, n.idmaster), n.numero, n.data, n.codcli, c.cliente, c.estent,
               c.codusur1, coalesce(u.codsupervisor, 1), i.codprod, p.descricao, p.codepto, p.codepto, NULL, p.codepto,
               d.descricao, p.codepto, n.empresa::text, 'S', 'N', coalesce(i.qt, 0), i.valor, 0, 0, 0, 0
        FROM athenas_nota n
        JOIN athenas_item i ON i.empresa = n.empresa AND i.idmaster = n.idmaster
        JOIN pcclient c ON c.codcli = n.codcli
        JOIN pcprodut p ON p.codprod = i.codprod
        LEFT JOIN pcdepto d ON d.codepto = p.codepto
        LEFT JOIN pcusuari u ON u.codusur = c.codusur1
        WHERE n.venda AND NOT coalesce(n.cancelada, false) AND n.numero IS NOT NULL AND n.data >= %s
          AND coalesce(i.valor, 0) <> 0""", (desde,))
    res['linhas'] = cur.rowcount
    # 4. serviço com NFS-e da prefeitura: a venda vem do pedido faturado no app
    serv = _servicos_do_app(cur, app, desde)
    if serv:
        cur.executemany("""
            INSERT INTO faturamento_vendas
              (numtransvenda, numnota, dtsaida, codcli, cliente, uf, codusur, codsupervisor, codprod, descricao, codepto,
               codsec, codmarca, codfornecprinc, fornecprinc, codfornec, codfilial, codoper, bonific, qt, vlvenda,
               icmsretido, vlfecp, vlcustofin, vlcustofinbonif)
            SELECT %s, %s, %s, c.codcli, c.cliente, c.estent, c.codusur1, coalesce(u.codsupervisor, 1), p.codprod,
                   p.descricao, p.codepto, p.codepto, NULL, p.codepto, d.descricao, p.codepto, %s::text, 'S', 'N', %s, %s,
                   0, 0, 0, 0
            FROM pcclient c JOIN pcprodut p ON p.codprod = %s LEFT JOIN pcdepto d ON d.codepto = p.codepto
            LEFT JOIN pcusuari u ON u.codusur = c.codusur1 WHERE c.codcli = %s""",
            [(t, n, dia, emp, qt, v, cp, cc) for t, n, dia, cc, cp, emp, qt, v in serv])
    res['servicos_do_app'] = len({s[0] for s in serv})
    res['valor_servicos_do_app'] = round(sum(s[7] for s in serv), 2)
    cur.execute("""SELECT count(*), coalesce(round(sum(valor)), 0) FROM athenas_nota n
                   WHERE n.venda AND NOT coalesce(n.cancelada, false) AND n.data >= %s
                     AND (n.numero IS NULL OR n.codcli IS NULL)""", (desde,))
    res['notas_fora'], res['valor_fora'] = cur.fetchone()
    cur.execute("INSERT INTO carga_parametro VALUES ('fonte_vendas', 'erp') "
                "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor")
    cur.execute("""SELECT count(*), round(sum(vlvenda)), count(DISTINCT codcli), count(DISTINCT numtransvenda),
                          min(dtsaida), max(dtsaida) FROM faturamento_vendas""")
    t = cur.fetchone()
    return {**res, 'total': dict(zip(('linhas', 'valor', 'clientes', 'notas', 'de', 'ate'), t))}


def conferir_tamanho(cur, n_notas, forcar=False):
    """O histórico de notas só cresce: leitura com bem menos notas que a anterior veio cortada — não grava."""
    cur.execute("SELECT to_regclass('athenas_carga')")
    if forcar or not cur.fetchone()[0]:
        return
    cur.execute("SELECT notas FROM athenas_carga ORDER BY id DESC LIMIT 1")
    r = cur.fetchone()
    if r and r[0] and n_notas < r[0] * 0.98:
        raise SystemExit(f'leitura suspeita: {n_notas} notas, a anterior tinha {r[0]} — nada gravado (--forcar ignora)')


def revincular_da_base(cur):
    """Refaz o vínculo cliente/produto com as tabelas athenas_* JÁ carregadas (sem os arquivos exportados) — para
    trocar a fonte da venda sem esperar a próxima cópia do banco. Mesma regra do `carregar`."""
    cur.execute("SELECT empresa, idmaster, numero, data, venda, cancelada, valor, codpessoa FROM athenas_nota")
    notas = [{'empresa': e, 'idmaster': i, 'numero': n, 'data': d, 'venda': v, 'cancelada': c,
              'valor': val if val is not None else Decimal(0), 'codpessoa': p}
             for e, i, n, d, v, c, val, p in cur.fetchall()]
    cur.execute("SELECT empresa, idmaster, codproduto, qt, valor FROM athenas_item")
    itens = [{'empresa': e, 'idmaster': i, 'codproduto': cp, 'qt': q, 'valor': v if v is not None else Decimal(0)}
             for e, i, cp, q, v in cur.fetchall()]
    cur.execute("SELECT empresa, codpessoa, cnpj, nome, fantasia FROM athenas_cliente")
    clientes = {(e, cp): {'empresa': e, 'codpessoa': cp, 'cnpj': cnpj or '', 'nome': nome, 'fantasia': fant, 'codcli': None}
                for e, cp, cnpj, nome, fant in cur.fetchall()}
    cur.execute("SELECT empresa, codproduto, nome FROM athenas_produto")
    produtos = {(e, cp): {'empresa': e, 'codproduto': cp, 'nome': nome, 'codprod': None} for e, cp, nome in cur.fetchall()}
    vincular(notas, itens, clientes, produtos, cur)
    cur.executemany("UPDATE athenas_cliente SET codcli = %s WHERE empresa = %s AND codpessoa = %s",
                    [(c['codcli'], c['empresa'], c['codpessoa']) for c in clientes.values()])
    cur.executemany("UPDATE athenas_produto SET codprod = %s WHERE empresa = %s AND codproduto = %s",
                    [(p['codprod'], p['empresa'], p['codproduto']) for p in produtos.values()])
    cur.execute("""UPDATE athenas_item i SET codprod = p.codprod FROM athenas_produto p
                   WHERE p.empresa = i.empresa AND p.codproduto = i.codproduto AND i.codprod IS DISTINCT FROM p.codprod""")
    cur.execute("""UPDATE athenas_nota n SET codcli = a.codcli FROM athenas_cliente a
                   WHERE a.empresa = n.empresa AND a.codpessoa = n.codpessoa AND n.codcli IS DISTINCT FROM a.codcli""")
    return (sum(1 for c in clientes.values() if c['codcli']), len(clientes),
            sum(1 for p in produtos.values() if p['codprod']), len(produtos))


def _venda_e_regras(c, app_c):
    """Venda das análises pelo ERP + regras dos clientes (depois de carregar ou de revincular)."""
    with c.cursor() as cur:
        print('venda pelo ERP:', vendas_do_erp(cur, app=app_c))
        enriquecer(cur)
    # sem commit aqui: `reaplicar` fecha a transação. De dia tem gente no painel, e a venda entre as empresas não
    # pode aparecer nem por um instante (o cache guardaria)
    import regras_cliente   # empresa do grupo / vendedor por divisão (ficha do cliente)
    print('regras dos clientes (linhas fora, linhas por divisão):', regras_cliente.reaplicar(app_c, c, depois_da_carga=True))


def _app_conn():
    import psycopg2
    return psycopg2.connect(host=os.getenv('DB_HOST', 'localhost'), port=os.getenv('DB_PORT', '5432'),
                            user=os.getenv('DB_USER', 'postgres'), password=os.getenv('DB_PASSWORD', ''),
                            dbname=os.getenv('DB_NAME'))


def main(argv):
    if len(argv) >= 2 and argv[1] == 'vender':
        # troca a fonte JÁ, com o que a última carga deixou em athenas_* (sem copiar o banco de novo)
        from planilha_vendas import conectar
        from dotenv import load_dotenv
        load_dotenv(APP / '.env')
        banco = os.getenv('ANALYTICS_DB_NAME', '')
        if not banco or 'demo' in banco:
            raise SystemExit(f"ANALYTICS_DB_NAME='{banco}': aponte para o banco analítico da Sollis.")
        c = conectar(banco)
        with c.cursor() as cur:
            print('vínculo refeito (clientes casados/total, produtos casados/total):', revincular_da_base(cur))
        c.commit()
        app_c = _app_conn()
        try:
            _venda_e_regras(c, app_c)
        finally:
            app_c.close()
        c.close()
        print(f"gravado em {banco} ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC) — renove o cache do app")
        return
    if len(argv) >= 5 and argv[1] == 'exportar-direto':
        exportar_direto(argv[2], argv[3], argv[4])
        return
    if len(argv) >= 5 and argv[1] == 'exportar':
        exportar(argv[2], argv[3], argv[4], argv[5] if len(argv) > 5 and not argv[5].startswith('-') else '2024-01-01')
        return
    if len(argv) >= 4 and argv[1] == 'carregar':
        from planilha_vendas import conectar
        from dotenv import load_dotenv
        regras = json.loads(Path(argv[3]).read_text(encoding='utf-8'))
        notas, itens, clientes, produtos = ler_exports(argv[2], regras)
        load_dotenv(APP / '.env')
        banco = os.getenv('ANALYTICS_DB_NAME', '')
        if not banco or 'demo' in banco:
            raise SystemExit(f"ANALYTICS_DB_NAME='{banco}': aponte para o banco analítico da Sollis.")
        c = conectar(banco)
        with c.cursor() as cur:
            conferir_tamanho(cur, len(notas), '--forcar' in argv)
            vincular(notas, itens, clientes, produtos, cur)
        relatorio(notas, itens, clientes, produtos)
        if '--aplicar' in argv:
            with c.cursor() as cur:
                gravar(cur, notas, itens, clientes, produtos)
                n = enriquecer(cur)
            c.commit()
            print(f"clientes das análises com cidade/UF do ERP: {n}")
            # ciclo do cliente novo: pré-cadastros do app × cadastro do ERP (banco do app = DB_* do .env)
            import psycopg2
            import sincronia_clientes
            app_c = psycopg2.connect(host=os.getenv('DB_HOST', 'localhost'), port=os.getenv('DB_PORT', '5432'),
                                     user=os.getenv('DB_USER', 'postgres'), password=os.getenv('DB_PASSWORD', ''),
                                     dbname=os.getenv('DB_NAME'))
            try:
                print('sincronia com o app:', sincronia_clientes.sincronizar(app_c, c))
                import carteira_dono   # troca de vendedor feita na plataforma vale por cima da planilha
                print('trocas de vendedor da plataforma (reaplicadas, caíram):', carteira_dono.reaplicar(app_c, c, pode_cair=False))
                # a venda das análises vem das notas do ERP (VENDAS_FONTE=planilha volta para a planilha)
                if os.getenv('VENDAS_FONTE', 'erp').lower() != 'planilha':
                    _venda_e_regras(c, app_c)
            finally:
                app_c.close()
            print(f"gravado em {banco} ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)")
        else:
            print('\n(relatório — nada gravado; rode com --aplicar)')
        c.close()
        return
    raise SystemExit(__doc__)


if __name__ == '__main__':
    main(sys.argv)
