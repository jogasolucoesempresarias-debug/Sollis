"""Carga da planilha de controle de vendas da Sollis no banco analítico (formato Winthor).

A planilha é dado real de cliente: ela, o banco e o arquivo de regras (de-para) ficam FORA deste
repositório, que é público. Aqui só mora o código.

    python -I -X utf8 carga/planilha_vendas.py <planilha.xlsx> <de_para.json>            # relatório
    python -I -X utf8 carga/planilha_vendas.py <planilha.xlsx> <de_para.json> --aplicar  # grava

O banco é o `ANALYTICS_DB_NAME` do `.env` (criado se faltar). `--aplicar` zera as tabelas da carga
e regrava tudo: a planilha é a fonte inteira, não há carga incremental.

De-para (aba VENDAS, uma linha por item de nota):
    Data             → dtsaida
    NF               → empresa pela série: número puro = empresa 1, "A ####" = empresa 2 (codfilial)
                       numnota = só os dígitos; numtransvenda = código único por (empresa, NF)
    Cliente          → pcclient (código pelo nome normalizado); vendedor da carteira pela aba
                       "Clientes por Vendedor", senão o vendedor que mais vendeu para ele
    Vendedor         → pcusuari (grafias unidas pelo de-para); um time só (pcsuperv 1)
    Divisão          → pcdepto/pcsecao e o slot de "fornecedor" (o produto é fabricação própria)
    Produto          → pcprodut (grafias que só diferem em caixa/acento viram um)
    Qtd / Valor Total→ qt / vlvenda
    Remessa, Retorno, Estorno, NF compl. e linhas sem valor → não são venda: ficam só em
                       `planilha_origem`, com o motivo
    custo            → não existe na planilha: vlcustofin = 0 (lucro e margem sem significado)
"""
import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl
import psycopg2
from dotenv import load_dotenv

APP = Path(__file__).resolve().parent.parent
SCHEMA = APP / "_seed_demo" / "schema.sql"
SEM_VENDEDOR = "Sem vendedor"
CODSUPERV = 1


def chave(txt):
    """Texto sem acento, caixa nem espaço repetido — só para casar grafias."""
    s = unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode()
    return " ".join(s.lower().split()).strip(" .-") or "."


def limpo(txt):
    return " ".join(str(txt).split())


def num(v):
    return float(v) if isinstance(v, (int, float)) else None


def empresa_e_nota(nf):
    """(empresa, número) a partir do NF da planilha. 'A 2417' → (2, 2417); 10848 → (1, 10848)."""
    if nf is None:
        return None, None
    s = str(nf).strip().upper().replace(" ", "")
    if isinstance(nf, float) and nf.is_integer():
        s = str(int(nf))
    m = re.fullmatch(r"(A?)(\d+)", s)
    if not m:
        return None, None
    return (2 if m.group(1) else 1), int(m.group(2))


def ler(planilha, regras):
    wb = openpyxl.load_workbook(planilha, read_only=True, data_only=True)
    alias_v = {k: v for k, v in regras.get("vendedor", {}).items()}
    alias_p = regras.get("produto", {})
    # unidade forçada por produto (a planilha registra errado, ex.: produto vendido por unidade lançado como kg)
    un_fixa = {chave(k): v for k, v in regras.get("unidade_produto", {}).items()}
    nao_venda = set(regras.get("nao_venda", []))

    def resolve(nome):
        """Apelido → nome, em cadeia (ex.: "fulano12/09" → Fulano → Beltrano, quem assumiu a carteira)."""
        vistos = set()
        while True:
            k = chave(nome) if nome is not None else "none"
            if k not in alias_v or k in vistos:
                return limpo(nome).title()
            vistos.add(k)
            nome = alias_v[k]
            if nome is None:
                return SEM_VENDEDOR

    def vendedor(v):
        k = chave(v) if v is not None else "none"
        if k in alias_v or "/" not in str(v):
            return resolve(v)
        # dupla ("Ana/Fulano"): cada nome passa pelos apelidos; vira "Ana/Beltrano"
        partes = [resolve(p) for p in str(v).split("/") if p.strip()]
        partes = [p for p in partes if p != SEM_VENDEDOR]
        return "/".join(dict.fromkeys(partes)) or SEM_VENDEDOR

    linhas, fora = [], []
    for n, r in enumerate(wb["VENDAS"].iter_rows(min_row=3, max_col=19, values_only=True), start=3):
        mes, data, rom, nf, cli, div, prod, lote, vrun, qtd, un, cobr, total, prazo, _, venc, modal, vend, obs = r
        if not (cli or prod):
            continue
        base = dict(linha=n, data=data.date() if isinstance(data, datetime) else None, rom=rom, nf=nf,
                    cliente=limpo(cli or ""), divisao=limpo(div or ""), produto=limpo(alias_p.get(chave(prod), prod) or ""),
                    lote=lote, vrun=num(vrun), qtd=num(qtd), un=chave(un_fixa.get(chave(alias_p.get(chave(prod), prod) or "")) or un or ""), total=num(total),
                    prazo=limpo(prazo or ""), modal=limpo(modal or ""), vendedor=vendedor(vend), obs=obs)
        emp, nota = empresa_e_nota(nf)
        base.update(empresa=emp, nota=nota)
        motivo = None
        if base["data"] is None:
            motivo = "sem data"
        elif chave(prod) in nao_venda:
            motivo = f"não é venda ({limpo(prod)})"
        elif not base["total"] or base["total"] <= 0:
            motivo = "sem valor"
        elif emp is None:
            motivo = "NF não reconhecida"
        elif not base["cliente"] or not base["produto"]:
            motivo = "sem cliente ou produto"
        (fora if motivo else linhas).append({**base, "motivo": motivo})

    carteira = {}
    ws = wb["Clientes por Vendedor"]
    for cli, vend, _farm in ws.iter_rows(min_row=3, max_col=3, values_only=True):
        if cli and vend:
            carteira[chave(cli)] = vendedor(vend)
    return linhas, fora, carteira


def rotulos(valores):
    """chave → grafia mais frequente (empate: a primeira em ordem alfabética)."""
    por = defaultdict(Counter)
    for v in valores:
        por[chave(v)][v] += 1
    return {k: sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] for k, c in por.items()}, por


def codigos(rot, existentes=None):
    """chave → código. Código já dado a uma chave nunca muda (pedidos e a tabela de preços apontam para
    ele); chave nova recebe o próximo número. Sem histórico, numera em ordem alfabética."""
    mapa = dict(existentes or {})
    prox = max(mapa.values(), default=0) + 1
    for k in sorted(rot, key=lambda k: rot[k].lower()):
        if k not in mapa:
            mapa[k] = prox
            prox += 1
    return {k: mapa[k] for k in rot}


def codigos_existentes():
    """{tipo: {chave: código}} já gravados no banco analítico (vazio na primeira carga)."""
    load_dotenv(APP / ".env")
    banco = os.getenv("ANALYTICS_DB_NAME", "")
    try:
        c = conectar(banco)
    except psycopg2.OperationalError:
        return {}
    with c, c.cursor() as cur:
        cur.execute("SELECT to_regclass('codigo_map')")
        if not cur.fetchone()[0]:
            return {}
        cur.execute("SELECT tipo, chave, codigo FROM codigo_map")
        out = defaultdict(dict)
        for tipo, ch, cod in cur.fetchall():
            out[tipo][ch] = cod
    c.close()
    return out


def atribuir_sem_vendedor(linhas, carteira, padrao=None):
    """Linha sem vendedor na planilha vai para o dono do cliente: a aba de carteira; sem ela, quem
    mais vendeu para o cliente; cliente que nunca teve vendedor vai para `padrao` (regras:
    "vendedor_sem_dono", na Sollis a "Sede" = venda do escritório). Devolve quantas foram atribuídas."""
    vend_cli = defaultdict(Counter)
    for l in linhas:
        if l["vendedor"] != SEM_VENDEDOR:
            vend_cli[chave(l["cliente"])][l["vendedor"]] += l["total"] or 0
    n = 0
    for l in linhas:
        if l["vendedor"] != SEM_VENDEDOR:
            continue
        k = chave(l["cliente"])
        dono = carteira.get(k) if carteira.get(k) != SEM_VENDEDOR else None
        dono = dono or (vend_cli[k].most_common(1)[0][0] if vend_cli.get(k) else None) or padrao
        if dono and dono != SEM_VENDEDOR:
            l["vendedor"], l["vendedor_origem"] = dono, "dono do cliente (linha sem vendedor)"
            n += 1
    return n


def montar(linhas, carteira, existentes=None, padrao_sem_dono=None, regua="linha"):
    """`regua`: "linha" = vendedor de cada linha da planilha; "carteira" = toda venda do cliente vai para o
    DONO atual da carteira (aba Clientes por Vendedor). A planilha de 2026 já é assim (PROCV na aba); a
    régua "carteira" põe 2025 na mesma régua, para a comparação por vendedor entre anos valer."""
    existentes = existentes or {}
    atribuidas = atribuir_sem_vendedor(linhas, carteira, padrao_sem_dono)
    cli_rot, cli_var = rotulos(l["cliente"] for l in linhas)
    prod_rot, prod_var = rotulos(l["produto"] for l in linhas)
    nomes_vend = [l["vendedor"] for l in linhas] + list(carteira.values())
    nomes_vend += [p for n in list(nomes_vend) if "/" in str(n) for p in str(n).split("/")]  # membros da dupla
    vend_rot, _ = rotulos(n for n in nomes_vend if n)
    # divisão: a do próprio item; vazia herda a divisão mais comum do produto
    div_prod = defaultdict(Counter)
    for l in linhas:
        if l["divisao"] and chave(l["divisao"]) != ".":
            div_prod[chave(l["produto"])][chave(l["divisao"])] += 1
    for l in linhas:
        if not l["divisao"] or chave(l["divisao"]) == ".":
            mc = div_prod[chave(l["produto"])].most_common(1)
            l["divisao"] = mc[0][0].upper() if mc else "OUTROS"
    div_rot, _ = rotulos(l["divisao"] for l in linhas)

    cod_cli, cod_prod = codigos(cli_rot, existentes.get('cliente')), codigos(prod_rot, existentes.get('produto'))
    cod_div, cod_vend = codigos(div_rot, existentes.get('divisao')), codigos(vend_rot, existentes.get('vendedor'))

    un_prod = defaultdict(Counter)
    for l in linhas:
        un_prod[chave(l["produto"])][l["un"]] += 1

    # vendedor da carteira: aba Clientes por Vendedor; sem ela, quem mais vendeu para o cliente
    vend_cli = defaultdict(Counter)
    for l in linhas:
        vend_cli[chave(l["cliente"])][l["vendedor"]] += l["total"]
    dono = {}
    for k in cli_rot:
        v = carteira.get(k) or vend_cli[k].most_common(1)[0][0]
        dono[k] = cod_vend[chave(v)]

    docs = {}
    for l in linhas:
        dk = (l["empresa"], l["nota"])
        docs.setdefault(dk, len(docs) + 1)
        l["numtransvenda"] = docs[dk]
        l["codcli"] = cod_cli[chave(l["cliente"])]
        l["codprod"] = cod_prod[chave(l["produto"])]
        l["codepto"] = cod_div[chave(l["divisao"])]
        l["vendedor_planilha"] = l["vendedor"]
        if regua == "carteira":
            l["codusur"] = dono[chave(l["cliente"])]
        else:
            l["codusur"] = cod_vend[chave(l["vendedor"])]
        l["cli_nome"] = cli_rot[chave(l["cliente"])]
        l["prod_nome"] = prod_rot[chave(l["produto"])]
        l["div_nome"] = div_rot[chave(l["divisao"])]
    return dict(cli_rot=cli_rot, cli_var=cli_var, prod_rot=prod_rot, prod_var=prod_var,
                vend_rot=vend_rot, div_rot=div_rot, cod_cli=cod_cli, cod_prod=cod_prod,
                cod_div=cod_div, cod_vend=cod_vend, un_prod=un_prod, dono=dono, docs=docs, atribuidas=atribuidas,
                carteira_casada=sum(1 for k in cli_rot if k in carteira), regua=regua,
                trocadas=sum(1 for l in linhas if l["codusur"] != cod_vend.get(chave(l["vendedor_planilha"]))))


def relatorio(linhas, fora, m, regras):
    emp_nome = {int(k): v["nome"] for k, v in regras.get("empresas", {}).items()}
    print(f"vendas: {len(linhas)} linhas · R$ {sum(l['total'] for l in linhas):,.2f}")
    print(f"período: {min(l['data'] for l in linhas)} a {max(l['data'] for l in linhas)}")
    for e in sorted({l['empresa'] for l in linhas}):
        L = [l for l in linhas if l['empresa'] == e]
        print(f"  empresa {e} ({emp_nome.get(e, '?')}): {len(L)} linhas · {len({l['nota'] for l in L})} notas · "
              f"R$ {sum(l['total'] for l in L):,.2f}")
    print(f"clientes {len(m['cod_cli'])} (na aba de carteira: {m['carteira_casada']}) · produtos {len(m['cod_prod'])} "
          f"· divisões {len(m['cod_div'])} · vendedores {len(m['cod_vend'])} · notas {len(m['docs'])}")
    print("vendedores:", sorted(m["vend_rot"].values()))
    print(f"linhas sem vendedor atribuídas ao dono do cliente: {m.get('atribuidas', 0)}")
    print(f"régua do vendedor: {m.get('regua')} · linhas com vendedor diferente do da planilha: {m.get('trocadas', 0)}")
    print("divisões:", sorted(m["div_rot"].values()))
    for nome, var in (("cliente", m["cli_var"]), ("produto", m["prod_var"])):
        juntos = {k: dict(c) for k, c in var.items() if len(c) > 1}
        print(f"grafias de {nome} unidas ({len(juntos)}):", juntos or "nenhuma")
    print(f"fora da venda: {len(fora)} linhas ·", dict(Counter(l['motivo'].split(' (')[0] for l in fora)))
    print("  detalhe:", dict(Counter(l['motivo'] for l in fora)))


def conectar(dbname):
    load_dotenv(APP / ".env")
    return psycopg2.connect(host=os.getenv("ANALYTICS_DB_HOST", os.getenv("DB_HOST", "localhost")),
                            port=os.getenv("ANALYTICS_DB_PORT", os.getenv("DB_PORT", "5432")),
                            user=os.getenv("ANALYTICS_DB_USER", os.getenv("DB_USER", "postgres")),
                            password=os.getenv("ANALYTICS_DB_PASSWORD", os.getenv("DB_PASSWORD", "")),
                            dbname=dbname)


def reaplicar_trocas(ana):
    """Trocas de vendedor feitas na plataforma (banco do app) valem por cima da aba da planilha."""
    sys.path.insert(0, str(APP))
    import carteira_dono
    try:
        app_c = psycopg2.connect(host=os.getenv("DB_HOST", "localhost"), port=os.getenv("DB_PORT", "5432"),
                                 user=os.getenv("DB_USER", "postgres"), password=os.getenv("DB_PASSWORD", ""),
                                 dbname=os.getenv("DB_NAME"))
    except psycopg2.Error as e:
        print(f"trocas de vendedor da plataforma: banco do app indisponível ({e})")
        return
    try:
        # equipe primeiro: vendedor cadastrado na plataforma volta a existir antes de receber a carteira
        import equipe
        criados, bloqueados = equipe.reaplicar(app_c, ana)
        print(f"equipe da plataforma: {criados} vendedor(es) cadastrado(s) aqui · {bloqueados} desativado(s)")
        mantidas, cairam = carteira_dono.reaplicar(app_c, ana)
        print(f"trocas de vendedor da plataforma: {mantidas} reaplicada(s) · {cairam} já na planilha (caíram)")
        import regras_cliente   # empresa do grupo / vendedor por divisão, feitas na ficha do cliente
        print("regras dos clientes (linhas fora, linhas por divisão):", regras_cliente.reaplicar(app_c, ana, depois_da_carga=True))
    finally:
        app_c.close()


def gravar(linhas, fora, m, regras):
    load_dotenv(APP / ".env")
    banco = os.getenv("ANALYTICS_DB_NAME", "")
    if not banco or "demo" in banco:
        raise SystemExit(f"ANALYTICS_DB_NAME='{banco}': aponte para o banco analítico da Sollis, nunca para a demo.")
    c = conectar("postgres")
    c.autocommit = True
    cur = c.cursor()
    cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (banco,))
    if not cur.fetchone():
        cur.execute(f'CREATE DATABASE "{banco}"')
        print(f"banco {banco} criado")
    c.close()

    c = conectar(banco)
    cur = c.cursor()
    cur.execute(SCHEMA.read_text(encoding="utf-8"))
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pcdepto (codepto INTEGER PRIMARY KEY, descricao TEXT);
        CREATE TABLE IF NOT EXISTS pcsecao (codsec INTEGER PRIMARY KEY, descricao TEXT);
        CREATE TABLE IF NOT EXISTS empresa (codfilial CHAR(1) PRIMARY KEY, nome TEXT);
        CREATE TABLE IF NOT EXISTS planilha_origem (
            linha INTEGER PRIMARY KEY, data DATE, rom TEXT, nf TEXT, empresa SMALLINT, nota BIGINT,
            cliente TEXT, divisao TEXT, produto TEXT, lote TEXT, vr_un NUMERIC(14,4), qtd NUMERIC(14,4),
            un TEXT, valor_total NUMERIC(14,2), prazo TEXT, modalidade TEXT, vendedor TEXT, obs TEXT,
            motivo_fora TEXT, codcli INTEGER, codprod INTEGER, codusur INTEGER, numtransvenda BIGINT);
        CREATE TABLE IF NOT EXISTS codigo_map (tipo TEXT, chave TEXT, codigo INTEGER, PRIMARY KEY (tipo, chave));
    """)
    cur.execute("""TRUNCATE faturamento_vendas, faturamento_devolucao, faturamento_devolucao_avulsa,
                   pcclient, pcprodut, pcusuari, pcsuperv, pcfornec, calendario, pcdepto, pcsecao,
                   empresa, planilha_origem""")

    cur.executemany("INSERT INTO empresa VALUES (%s,%s)",
                    [(k, v["nome"]) for k, v in regras.get("empresas", {}).items()])
    divs = [(cd, m["div_rot"][k]) for k, cd in m["cod_div"].items()]
    cur.executemany("INSERT INTO pcdepto VALUES (%s,%s)", divs)
    cur.executemany("INSERT INTO pcsecao VALUES (%s,%s)", divs)
    cur.executemany("INSERT INTO pcfornec (codfornec, fornecedor, fantasia) VALUES (%s,%s,%s)",
                    [(cd, n, n) for cd, n in divs])
    cur.execute("INSERT INTO pcsuperv VALUES (%s,%s,%s)", (CODSUPERV, regras.get("time_padrao", "Comercial"), None))
    cur.executemany("INSERT INTO pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) VALUES (%s,%s,%s,'R','N')",
                    [(cd, m["vend_rot"][k], CODSUPERV) for k, cd in m["cod_vend"].items()])
    cur.executemany("INSERT INTO pcclient (codcli, cliente, fantasia, codusur1, bloqueio) VALUES (%s,%s,%s,%s,'N')",
                    [(cd, m["cli_rot"][k], m["cli_rot"][k], m["dono"][k]) for k, cd in m["cod_cli"].items()])
    div_do_prod = defaultdict(Counter)
    for l in linhas:
        div_do_prod[l["codprod"]][l["codepto"]] += 1
    cur.executemany("INSERT INTO pcprodut (codprod, descricao, codepto, codsec, codfornec, embalagem, revenda) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'S')",
                    [(cd, m["prod_rot"][k], div_do_prod[cd].most_common(1)[0][0], div_do_prod[cd].most_common(1)[0][0],
                      div_do_prod[cd].most_common(1)[0][0], m["un_prod"][k].most_common(1)[0][0])
                     for k, cd in m["cod_prod"].items()])

    d, fim = date(2024, 1, 1), date(2028, 12, 31)
    cal = []
    while d <= fim:
        cal.append((d, d.year * 100 + d.month, d.year, d.month, "S" if d.weekday() < 5 else "N"))
        d += timedelta(days=1)
    cur.executemany("INSERT INTO calendario VALUES (%s,%s,%s,%s,%s)", cal)

    cur.executemany("""INSERT INTO faturamento_vendas
        (numtransvenda, numnota, dtsaida, codcli, cliente, uf, codusur, codsupervisor, codprod,
         descricao, codepto, codsec, codmarca, codfornecprinc, fornecprinc, codfornec, codfilial,
         codoper, bonific, qt, vlvenda, icmsretido, vlfecp, vlcustofin, vlcustofinbonif)
        VALUES (%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,'S','N',%s,%s,0,0,0,0)""",
        [(l["numtransvenda"], l["nota"], l["data"], l["codcli"], l["cli_nome"], l["codusur"], CODSUPERV,
          l["codprod"], l["prod_nome"], l["codepto"], l["codepto"], l["codepto"], l["div_nome"], l["codepto"],
          str(l["empresa"]), l["qtd"] or 0, l["total"]) for l in linhas])

    def origem(l):
        return (l["linha"], l["data"], str(l["rom"]) if l["rom"] is not None else None,
                str(l["nf"]) if l["nf"] is not None else None, l["empresa"], l["nota"], l["cliente"],
                l["divisao"], l["produto"], str(l["lote"]) if l["lote"] is not None else None, l["vrun"], l["qtd"],
                l["un"], l["total"], l["prazo"], l["modal"], l["vendedor"],
                str(l["obs"]) if l["obs"] is not None else None, l["motivo"], l.get("codcli"), l.get("codprod"),
                l.get("codusur"), l.get("numtransvenda"))
    cur.executemany("INSERT INTO planilha_origem VALUES (" + ",".join(["%s"] * 23) + ")",
                    [origem(l) for l in linhas + fora])
    cur.executemany("INSERT INTO codigo_map VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                    [(tipo, k, cd) for tipo, mp in (('cliente', m['cod_cli']), ('produto', m['cod_prod']),
                     ('divisao', m['cod_div']), ('vendedor', m['cod_vend'])) for k, cd in mp.items()])
    # a planilha não traz cidade/UF/telefone: volta o que veio do cadastro do ERP (carga do Athenas)
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I tira a pasta do script do caminho
    from athenas import enriquecer
    n = enriquecer(cur)
    if n:
        print(f"clientes com cidade/UF do ERP: {n}")
    # régua do vendedor desta carga: o servidor usa para aplicar as trocas de vendedor feitas na plataforma
    cur.execute("CREATE TABLE IF NOT EXISTS carga_parametro (chave TEXT PRIMARY KEY, valor TEXT)")
    cur.execute("INSERT INTO carga_parametro VALUES ('regua_vendedor', %s) "
                "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor", (m.get("regua", "linha"),))
    c.commit()
    reaplicar_trocas(c)

    cur.execute("SELECT count(*), round(sum(vlvenda)::numeric, 2), count(DISTINCT codcli), count(DISTINCT codprod), "
                "count(DISTINCT numtransvenda), min(dtsaida), max(dtsaida) FROM faturamento_vendas")
    print("gravado em faturamento_vendas (linhas, R$, clientes, produtos, notas, de, até):", cur.fetchone())
    c.close()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    planilha, de_para = Path(sys.argv[1]), Path(sys.argv[2])
    regras = json.loads(de_para.read_text(encoding="utf-8"))
    linhas, fora, carteira = ler(planilha, regras)
    m = montar(linhas, carteira, codigos_existentes(), regras.get("vendedor_sem_dono", "Sede"),
               regras.get("regua_vendedor", "linha"))
    relatorio(linhas, fora, m, regras)
    if "--aplicar" in sys.argv:
        gravar(linhas, fora, m, regras)
    else:
        print("\n(relatório — nada gravado; rode com --aplicar)")
