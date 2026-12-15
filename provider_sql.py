"""
Provider SQL — modo DATA_SOURCE=postgres (produtização).

Lê os dados analíticos (formato Winthor) de um Postgres — a demo aponta pro `joga_demo`;
um cliente "só banco" apontaria pro Winthor dele. Devolve as MESMAS formas de dado que o
caminho DAX, pra reusar rfm.py/cohort.py/estoque.core sem alteração.

- Conexão SEPARADA do banco de auth do app (ANALYTICS_DB_*, com fallback pro DB_* padrão).
- `periodo_sql` espelha filtro_periodo (server.py); `escopo_where` espelha aplicar_rbac_dax.
- Medidas em coluna crua (as mesmas fórmulas validadas em medidas_dax.py, agora em SQL).
"""
import os
import calendar
import threading
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

try:
    import psycopg2 as _pg
except ImportError:
    import psycopg as _pg

# defensivo: no app o server.py já carregou; standalone (gate/testes) precisa daqui.
load_dotenv(Path(__file__).resolve().parent / ".env")


# ───────────────────────── conexão analítica ─────────────────────────
def _conectar(**extra):
    return _pg.connect(
        host=os.getenv("ANALYTICS_DB_HOST", os.getenv("DB_HOST", "localhost")),
        port=os.getenv("ANALYTICS_DB_PORT", os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("ANALYTICS_DB_NAME", "joga_demo"),
        user=os.getenv("ANALYTICS_DB_USER", os.getenv("DB_USER", "postgres")),
        password=os.getenv("ANALYTICS_DB_PASSWORD", os.getenv("DB_PASSWORD", "")),
        **extra,
    )


# ───────────────────────── filtro de empresa (Sollis × Active) ─────────────────────────
# O servidor pluga aqui a empresa da requisição (None = as duas). Com empresa, a conexão abre com
# search_path = empresa_<n>, public: as tabelas de venda e o cadastro de clientes viram VIEWS filtradas
# por codfilial, e TODA consulta (sem mexer em nenhuma) passa a ver só aquela empresa. O resto
# (produtos, vendedores, calendário, athenas_*) continua vindo do public.
EMPRESA_ATUAL = lambda: None  # noqa: E731
_VIEWS_PRONTAS = set()
_VIEWS_LOCK = threading.Lock()
_TABELAS_VENDA = ("faturamento_vendas", "faturamento_devolucao", "faturamento_devolucao_avulsa")


def garantir_views_empresa(emp):
    """(Re)cria o schema empresa_<emp> com as views. Uma vez por processo (pega coluna nova da carga).

    Serializado: logo depois de o app subir, várias requisições com o filtro de empresa chegam juntas e
    todas tentavam criar o schema ao mesmo tempo — o `IF NOT EXISTS` do Postgres não protege dessa
    corrida e uma delas caía com UniqueViolation (erro 500 em produção, 06/12/2026). O lock do processo
    segura as threads; o advisory lock do banco segura outro processo (carga, 2º worker) fazendo o mesmo."""
    emp = str(int(emp))
    if emp in _VIEWS_PRONTAS:
        return
    with _VIEWS_LOCK:
        if emp in _VIEWS_PRONTAS:          # outra thread terminou enquanto esta esperava
            return
        sch = f"empresa_{emp}"
        c = _conectar()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('joga:views_empresa'))")
                cur.execute(f"CREATE SCHEMA IF NOT EXISTS {sch}")
                for t in _TABELAS_VENDA + ("pcclient",):
                    cur.execute(f"DROP VIEW IF EXISTS {sch}.{t}")
                for t in _TABELAS_VENDA:
                    cur.execute(f"CREATE VIEW {sch}.{t} AS SELECT * FROM public.{t} WHERE trim(codfilial::text) = %s", (emp,))
                # cliente da empresa = comprou dela; cliente sem compra nenhuma (novo) aparece nas duas
                cur.execute(f"""CREATE VIEW {sch}.pcclient AS SELECT p.* FROM public.pcclient p
                                WHERE EXISTS (SELECT 1 FROM public.faturamento_vendas f
                                              WHERE f.codcli = p.codcli AND trim(f.codfilial::text) = %s)
                                   OR NOT EXISTS (SELECT 1 FROM public.faturamento_vendas f WHERE f.codcli = p.codcli)""", (emp,))
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()
        _VIEWS_PRONTAS.add(emp)


def analytics_conn():
    emp = EMPRESA_ATUAL()
    if emp:
        garantir_views_empresa(emp)
        return _conectar(options=f"-c search_path=empresa_{int(emp)},public")
    return _conectar()


# ───────────────────────── medidas em SQL (coluna crua) ─────────────────────────
VB = "coalesce(sum(vlvenda-icmsretido-vlfecp) FILTER (WHERE codoper='S'), 0)"          # VENDA BRUTA
CT = "coalesce(sum(vlcustofin+vlcustofinbonif) FILTER (WHERE codoper IN ('S','SB')), 0)"  # CUSTO TOTAL
# LUCRO no grão agrupado (por depto/produto/cliente): venda − custo, só 'S'. Mesma simplificação de
# categorias_dados/ranking_vendedores_dados (no grão agregado ignora-se a devolução).
LUCRO = "coalesce(sum(vlvenda-icmsretido-vlfecp-vlcustofin) FILTER (WHERE codoper='S'), 0)"
_AM_FAT = "extract(year FROM dtsaida)::int*100 + extract(month FROM dtsaida)::int"   # AnoMes YYYYMM
_AM_DEV = "extract(year FROM dtent)::int*100 + extract(month FROM dtent)::int"
_DEV_EXCL = "NOT (codativ=37 AND coddevol<>9)"   # exclui transferência interna de filial
DEV = f"coalesce(sum(vldevolucao) FILTER (WHERE {_DEV_EXCL}), 0)"
CDEV = f"coalesce(sum(vlcustofin) FILTER (WHERE {_DEV_EXCL}), 0)"


# ───────────────────────── "hoje" ancorado no dado (não em date.today()) ─────────────────────────
_HOJE_CACHE = None
_HOJE_EM = 0.0
_HOJE_TTL = 600   # s


def esquecer_hoje():
    """Chamado quando a base muda (nova geração de cache depois da carga)."""
    global _HOJE_CACHE
    _HOJE_CACHE = None


def hoje_analitico():
    """'Hoje' do modo BD = max(dtsaida) da base (override por env ANALYTICS_HOJE=YYYY-MM-DD).
    Ancorar o "hoje" no dado (em vez de date.today()) mantém as janelas relativas (12m, mês corrente)
    no último dia com venda.
    ⚠️ Era guardado PARA SEMPRE no processo: a carga noturna trazia vendas novas e o "hoje" ficava no dia
    em que o app subiu — "dias parado" e recência saíam NEGATIVOS (Sollis, 03/12/2026: hoje preso em 13/11
    com vendas até 02/12). Agora vale por 10 min e é esquecido quando a geração do cache muda."""
    global _HOJE_CACHE, _HOJE_EM
    import time as _t
    if _HOJE_CACHE is not None and _t.time() - _HOJE_EM < _HOJE_TTL:
        return _HOJE_CACHE
    env = os.getenv("ANALYTICS_HOJE")
    if env:
        _HOJE_CACHE, _HOJE_EM = date.fromisoformat(env), _t.time()
        return _HOJE_CACHE
    with _conectar() as c:   # "hoje" é o da base inteira, nunca o de uma empresa só
        cur = c.cursor()
        cur.execute("SELECT max(dtsaida) FROM public.faturamento_vendas")
        r = cur.fetchone()[0]
    _HOJE_CACHE, _HOJE_EM = (r or date.today()), _t.time()
    return _HOJE_CACHE


# ───────────────────────── período (espelha filtro_periodo) ─────────────────────────
def _mes(y, m):
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def periodo_sql(tipo, hoje=None):
    """Token de período → (d0, d1) inclusivo. Espelha server.py:filtro_periodo.
    'hoje' ancorado no dado (hoje_analitico) — ver docstring de hoje_analitico. Pedidos do app (que são
    de hoje mesmo) passam `hoje` = o dia de hoje."""
    hoje = hoje or hoje_analitico()
    if isinstance(tipo, str) and tipo.startswith("range:"):
        _, i, f = tipo.split(":")
        return date.fromisoformat(i), date.fromisoformat(f)
    if tipo == "mes_atual":
        return date(hoje.year, hoje.month, 1), hoje
    if tipo == "mes_anterior":
        y, m = (hoje.year, hoje.month - 1) if hoje.month > 1 else (hoje.year - 1, 12)
        return _mes(y, m)
    if tipo == "ytd":
        return date(hoje.year, 1, 1), hoje
    if tipo == "ano_anterior":
        return date(hoje.year - 1, 1, 1), date(hoje.year - 1, 12, 31)
    if tipo == "12m":
        return hoje - timedelta(days=365), hoje
    if tipo in ("6m", "3m"):                       # janelas da Curva ABC (espelham EDATE(TODAY(), -n))
        n = int(tipo[:-1]); y, m = hoje.year, hoje.month - n
        while m <= 0:
            m += 12; y -= 1
        return date(y, m, min(hoje.day, calendar.monthrange(y, m)[1])), hoje
    if tipo == "12m_anterior":
        return hoje - timedelta(days=730), hoje - timedelta(days=365)
    if tipo == "24m":
        return hoje - timedelta(days=730), hoje
    y, m = tipo.split("-")           # 'YYYY-MM'
    return _mes(int(y), int(m))


# ───────────────────────── RBAC (espelha aplicar_rbac_dax) ─────────────────────────
def escopo_where(rbac, tab="faturamento_vendas"):
    """Fragmento ' AND ...' de RBAC por VENDA. rbac = {role, codusur, supervisores}."""
    if not rbac or rbac.get("role") in ("admin", "viewer"):
        return ""
    cus = rbac.get("codusurs")   # vendedor + duplas de que faz parte (carteira compartilhada)
    if cus:
        return f" AND {tab}.codusur IN ({','.join(str(int(x)) for x in cus)})"
    cu = rbac.get("codusur")
    if cu is not None:
        return f" AND {tab}.codusur = {int(cu)}"
    sups = rbac.get("supervisores") or []
    if sups:
        return f" AND {tab}.codsupervisor IN ({','.join(str(int(s)) for s in sups)})"
    return " AND 1=0"   # supervisor sem áreas → nada


# ───────────────────────── resultado financeiro (alinhamento RCA) ─────────────────────────
def resultado(cur, d0, d1, rbac):
    """{vb, liquida, lucro, margem} — venda por DTSAIDA, devoluções por DTENT (RCA F.3/F.4)."""
    wv = escopo_where(rbac, "faturamento_vendas")
    cur.execute(f"SELECT {VB}, {CT} FROM faturamento_vendas "
                f"WHERE dtsaida BETWEEN %s AND %s{wv}", (d0, d1))
    vb, ct = (float(x) for x in cur.fetchone())
    wd = escopo_where(rbac, "faturamento_devolucao")
    cur.execute(f"SELECT {DEV}, {CDEV} FROM faturamento_devolucao "
                f"WHERE dtent BETWEEN %s AND %s{wd}", (d0, d1))
    dev, cdev = (float(x) for x in cur.fetchone())
    wa = escopo_where(rbac, "faturamento_devolucao_avulsa")
    cur.execute(f"SELECT coalesce(sum(vldevolucao),0), coalesce(sum(vlcusto),0) "
                f"FROM faturamento_devolucao_avulsa WHERE dtent BETWEEN %s AND %s{wa}", (d0, d1))
    dav, cdav = (float(x) for x in cur.fetchone())
    liquida = vb - dev - dav
    lucro = liquida - (ct - cdev - cdav)
    return {"vb": vb, "liquida": liquida, "lucro": lucro,
            "margem": (lucro / liquida) if liquida else 0}


def _scalar(cur, sql, args):
    cur.execute(sql, args)
    v = cur.fetchone()[0]
    return float(v) if v is not None else 0.0


# ───────────────────────── YoY (4 percentuais) — espelha _yoy_parse do server ─────────────────────────
_MESES_ABREV = ("jan", "fev", "mar", "abr", "mai", "jun",
                "jul", "ago", "set", "out", "nov", "dez")


def _yoy_metricas(cur, d0, d1, rbac):
    """(receita_liquida, lucro, clientes_pos, mix) numa janela — mesmas 4 métricas do _yoy_query.
    Mix = positivações de produto: pares cliente × produto vendidos na janela (cada produto que cada
    cliente comprou conta uma vez). Era a soma, dia a dia, dos produtos distintos do dia (a [TOTAL MIX] do
    BI da Multpel): com o gráfico seguindo o período (06/12/2026), comparar janelas curtas por essa conta
    media o calendário (quantos dias com nota), não o mix."""
    r = resultado(cur, d0, d1, rbac)
    w = escopo_where(rbac, "faturamento_vendas")
    cli = _scalar(cur, "SELECT count(DISTINCT codcli) FILTER (WHERE codoper='S') "
                  f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{w}", (d0, d1))
    mix = _scalar(cur, "SELECT count(*) FROM (SELECT DISTINCT codcli, codprod "
                  f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s AND codoper='S'{w}) t", (d0, d1))
    return r["liquida"], r["lucro"], cli, mix


def _yoy4(cur, atual, anterior, rbac):
    """{receita_liquida, lucro_bruto, positivacao_cliente, positivacao_mix} — variação atual vs anterior.
    Formato IDÊNTICO ao _yoy_parse do server (é o que o front lê nos badges e no gráfico YoY)."""
    a = _yoy_metricas(cur, *atual, rbac)
    b = _yoy_metricas(cur, *anterior, rbac)

    def _v(x, y):
        return ((x - y) / y) if y else None

    return {"receita_liquida": _v(a[0], b[0]), "lucro_bruto": _v(a[1], b[1]),
            "positivacao_cliente": _v(a[2], b[2]), "positivacao_mix": _v(a[3], b[3])}


def _janelas_yoy_mes(d0, d1):
    """Janelas MTD: (1º→corte do mês corrente) vs (mesmo intervalo do ano anterior). d0/d1 já são
    (1º do mês, corte=hoje_analitico). Dia do ano anterior clampado ao fim do mês (29/02→28/02)."""
    dia_ant = min(d1.day, calendar.monthrange(d1.year - 1, d1.month)[1])
    return (d0, d1), (date(d0.year - 1, d0.month, 1), date(d1.year - 1, d1.month, dia_ant))


def _yoy_mes_info(atual, anterior):
    """Rótulo/tooltip do YoY mensal (espelha _yoy_mes_meta do server)."""
    (ia, fa), (ip, fp) = atual, anterior

    def _du(ini, fim):
        return sum(1 for n in range((fim - ini).days + 1) if (ini + timedelta(n)).weekday() < 5)

    return {"rotulo": f"vs {_MESES_ABREV[ip.month - 1]}/{ip.year % 100:02d}",
            "periodo": f"{ia.day:02d}–{fa.day:02d}/{_MESES_ABREV[ia.month - 1]}/{ia.year % 100:02d} "
                       f"vs {ip.day:02d}–{fp.day:02d}/{_MESES_ABREV[ip.month - 1]}/{ip.year % 100:02d}",
            "dias_uteis": _du(ia, fa), "dias_uteis_anterior": _du(ip, fp)}


# ───────────────────────── tela: Dashboard KPIs ─────────────────────────
def menos_um_ano(d):
    """Mesmo dia no ano anterior (29/02 → 28/02)."""
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


def _info_periodo(atual, anterior):
    """Rótulo/tooltip da comparação com o mesmo período do ano anterior (períodos que não são o mês corrente)."""
    (ia, fa), (ip, fp) = atual, anterior

    def _du(ini, fim):
        return sum(1 for n in range((fim - ini).days + 1) if (ini + timedelta(n)).weekday() < 5)

    f = lambda d: f"{d.day:02d}/{d.month:02d}/{d.year % 100:02d}"  # noqa: E731
    return {"rotulo": f"vs mesmo período de {ip.year}" if ip.year == fp.year else "vs mesmo período do ano anterior",
            "periodo": f"{f(ia)} a {f(fa)} vs {f(ip)} a {f(fp)}",
            "dias_uteis": _du(ia, fa), "dias_uteis_anterior": _du(ip, fp)}


def yoy_periodo(cur, periodo, rbac):
    """(4 percentuais, info) do período contra o MESMO período do ano anterior — a régua dos cards do
    Dashboard e do gráfico YoY (que antes ficava preso em 12m e não mexia com o filtro). Mês corrente:
    1º→corte vs o mesmo intervalo do ano anterior (rótulo "vs dez/25")."""
    d0, d1 = periodo_sql(periodo)
    hoje = hoje_analitico()
    if periodo == "mes_atual" and (d0.year, d0.month) == (hoje.year, hoje.month):
        at, an = _janelas_yoy_mes(d0, d1)
        return _yoy4(cur, at, an, rbac), _yoy_mes_info(at, an)
    at, an = (d0, d1), (menos_um_ano(d0), menos_um_ano(d1))
    return _yoy4(cur, at, an, rbac), _info_periodo(at, an)


def dashboard_kpis(rbac, periodo="mes_atual"):
    """Mesma estrutura de /api/dashboard/kpis, lida do Postgres analítico. `periodo` = token de periodo_sql."""
    with analytics_conn() as c:
        cur = c.cursor()
        d0, d1 = periodo_sql(periodo)
        wv = escopo_where(rbac, "faturamento_vendas")
        r = resultado(cur, d0, d1, rbac)

        n_ped = _scalar(cur, "SELECT count(DISTINCT numtransvenda) FILTER (WHERE codoper='S') "
                        f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{wv}", (d0, d1))
        ticket = r["liquida"] / n_ped if n_ped else 0

        # Mix médio = produtos distintos por cliente positivado no período. Era a SOMA, dia a dia, dos
        # produtos distintos vendidos — um número que crescia com o tamanho do período e não era média
        # de nada ("mix médio 46" num mês de 48 clientes).
        total_mix = _scalar(cur, "SELECT coalesce(round(avg(pd)::numeric, 1), 0) FROM (SELECT count(DISTINCT codprod) pd "
                            f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s AND codoper='S'{wv} "
                            "GROUP BY codcli) t", (d0, d1))
        cli = _scalar(cur, "SELECT count(DISTINCT codcli) FILTER (WHERE codoper='S') "
                      f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{wv}", (d0, d1))
        # Clientes NOVOS = compraram no mês (no escopo) e nunca antes (empresa inteira). Antes
        # este campo repetia `cli` — espelhava o defeito da medida [TOTAL CLIENTES NOVO] do BI.
        novos = _scalar(cur, "SELECT count(*) FROM (SELECT codcli, min(dtsaida) p FROM faturamento_vendas "
                        "WHERE codoper='S' AND codcli IN (SELECT DISTINCT codcli FROM faturamento_vendas "
                        f"WHERE dtsaida BETWEEN %s AND %s AND codoper='S'{wv}) GROUP BY codcli) t "
                        "WHERE p >= %s", (d0, d1, d0))
        peso = _scalar(cur, "SELECT coalesce(sum(fv.qt*pr.pesobruto),0) FROM faturamento_vendas fv "
                       "JOIN pcprodut pr ON pr.codprod=fv.codprod "
                       f"WHERE fv.dtsaida BETWEEN %s AND %s AND fv.codoper='S'"
                       f"{escopo_where(rbac, 'fv')}", (d0, d1))
        vmp = r["liquida"] / peso if peso else 0

        # YoY 12m (contrato antigo) e YoY do PERÍODO (badges dos cards e o gráfico YoY) — 4
        # percentuais cada, no shape que o front lê (_yoy_parse).
        yoy = _yoy4(cur, periodo_sql("12m"), periodo_sql("12m_anterior"), rbac)
        yoy_mes, yoy_mes_info = yoy_periodo(cur, periodo, rbac)

    return {
        "ok": True,
        "primarios": {"venda_liquida": r["liquida"], "lucro_total": r["lucro"],
                      "margem": r["margem"], "ticket_medio": ticket},
        "secundarios": {"total_mix": total_mix, "clientes_novos": novos,
                        "valor_medio_peso": vmp, "clientes_positivados": cli},
        "yoy": yoy,
        "yoy_mes": yoy_mes,
        "yoy_mes_info": yoy_mes_info,
        "periodo": {"de": d0.isoformat(), "ate": d1.isoformat()},
    }


# ───────────────────────── Carteira RFM (alimenta o rfm.py do app) ─────────────────────────
def top_produtos_cliente(codcli, limit=10):
    """Top N produtos (12m) de 1 cliente: [{codprod, descricao, qt_12m, venda_12m}]. Espelha _top_produtos_cliente."""
    d12 = hoje_analitico() - timedelta(days=365)
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codprod, max(descricao), coalesce(sum(qt) FILTER (WHERE codoper='S'),0), {VB}
            FROM faturamento_vendas WHERE codcli=%s AND dtsaida>=%s GROUP BY codprod
            ORDER BY {VB} DESC LIMIT %s""", (int(codcli), d12, int(limit)))
        return [{"codprod": cp, "descricao": desc or f"Produto {cp}", "qt_12m": float(qt or 0), "venda_12m": float(v)}
                for cp, desc, qt, v in cur.fetchall() if cp is not None]


# ───────────────────────── Fase 4b: endpoints comerciais que faltaram na Fase 2 ─────────────────────────
def fornecedores_map():
    """{codfornec_str: nome} — FORNECPRINC textual da faturamento_vendas (distinct). Espelha
    _carregar_fornecedores_map (usado no rodapé do PDF do Mix, etc.)."""
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT DISTINCT codfornecprinc, fornecprinc FROM faturamento_vendas "
                    "WHERE codfornecprinc IS NOT NULL")
        return {str(cf): (fn or f"Fornec {cf}") for cf, fn in cur.fetchall()}


def carteira_evolucao(meses, rbac=None):
    """[{AnoMes, ClientesUnicos, Compras}] dos últimos `meses` (distinct codcli / distinct numnota)."""
    d0 = _primeiro_dia_meses_atras(int(meses))
    w = escopo_where(rbac, "faturamento_vendas")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT {_AM_FAT} am, count(DISTINCT codcli), count(DISTINCT numnota) "
                    f"FROM faturamento_vendas WHERE dtsaida >= %s{w} GROUP BY am ORDER BY am", (d0,))
        return [{"AnoMes": am, "ClientesUnicos": int(cl or 0), "Compras": int(cp or 0)}
                for am, cl, cp in cur.fetchall()]


def vendedor_serie(codusur, d0, d1, rbac=None):
    """[{AnoMes, VendaLiquida, LucroTotal}] mensal de 1 vendedor no período."""
    w = escopo_where(rbac, "faturamento_vendas")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT {_AM_FAT} am, {VB} v, {LUCRO} lu FROM faturamento_vendas "
                    f"WHERE codusur=%s AND dtsaida BETWEEN %s AND %s{w} GROUP BY am ORDER BY am",
                    (int(codusur), d0, d1))
        return [{"AnoMes": am, "VendaLiquida": float(v), "LucroTotal": float(lu)} for am, v, lu in cur.fetchall()]


def perfil_vendedor_row(codusur):
    """1 linha de pcusuari (chaves estilo clean_rows). None se não existir. A demo não tem CPF/email/
    comissão/admissão → o endpoint preenche None nesses campos."""
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT codusur, nome, codsupervisor, tipovend, cidade, estado, bloqueio "
                    "FROM pcusuari WHERE codusur=%s", (int(codusur),))
        r = cur.fetchone()
    if not r:
        return None
    return {"CODUSUR": r[0], "NOME": r[1], "CODSUPERVISOR": r[2], "TIPOVEND": r[3],
            "CIDADE": r[4], "ESTADO": r[5], "BLOQUEIO": r[6]}


def categoria_clientes(codepto, limit, rbac=None):
    """Top clientes de 1 depto (12m): [{CODCLI, CLIENTE, UF, CODUSUR, VendaCat, LucroCat}]. codepto 'null'=sem depto."""
    d12 = hoje_analitico() - timedelta(days=365)
    w = escopo_where(rbac, "faturamento_vendas")
    dim = "codepto IS NULL" if str(codepto) == "null" else f"codepto = {int(codepto)}"
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codcli, max(cliente), max(uf), max(codusur), {VB} v, {LUCRO} lu "
                    f"FROM faturamento_vendas WHERE {dim} AND dtsaida>=%s{w} "
                    f"GROUP BY codcli ORDER BY v DESC LIMIT %s", (d12, int(limit)))
        return [{"CODCLI": cc, "CLIENTE": cli, "UF": uf, "CODUSUR": cu,
                 "VendaCat": float(v), "LucroCat": float(lu)} for cc, cli, uf, cu, v, lu in cur.fetchall()]


def marcas_top(top, rbac=None):
    """[{CODMARCA, VendaLiquida, LucroTotal}] top marcas 12m."""
    d12 = hoje_analitico() - timedelta(days=365)
    w = escopo_where(rbac, "faturamento_vendas")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codmarca, {VB} v, {LUCRO} lu FROM faturamento_vendas "
                    f"WHERE dtsaida>=%s{w} GROUP BY codmarca ORDER BY v DESC LIMIT %s", (d12, int(top)))
        return [{"CODMARCA": cm, "VendaLiquida": float(v), "LucroTotal": float(lu)} for cm, v, lu in cur.fetchall()]


def fornecedores_top(top, rbac=None):
    """[{CODFORNECPRINC, FORNECPRINC, VendaLiquida, LucroTotal}] top fornecedores 12m."""
    d12 = hoje_analitico() - timedelta(days=365)
    w = escopo_where(rbac, "faturamento_vendas")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codfornecprinc, max(fornecprinc), {VB} v, {LUCRO} lu FROM faturamento_vendas "
                    f"WHERE dtsaida>=%s{w} GROUP BY codfornecprinc ORDER BY v DESC LIMIT %s", (d12, int(top)))
        return [{"CODFORNECPRINC": cf, "FORNECPRINC": fn, "VendaLiquida": float(v), "LucroTotal": float(lu)}
                for cf, fn, v, lu in cur.fetchall()]


def radar_produto_cliente_serie(codprod, codcli):
    """[{AnoMes, Venda, Qt}] série 12m de 1 produto × 1 cliente."""
    d12 = hoje_analitico() - timedelta(days=365)
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT {_AM_FAT} am, {VB} v, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) "
                    f"FROM faturamento_vendas WHERE codprod=%s AND codcli=%s AND dtsaida>=%s GROUP BY am",
                    (int(codprod), int(codcli), d12))
        return [{"AnoMes": am, "Venda": float(v), "Qt": float(q)} for am, v, q in cur.fetchall()]


def carteira_mes(anomes, codclis=None, rbac=None):
    """Peças do drill de 1 mês (VB-based, calibração de demo). Devolve dict com resumo + tops (raw) +
    comparativos, pro server montar a resposta idêntica ao caminho DAX."""
    ano, mes = anomes // 100, anomes % 100
    w = escopo_where(rbac, "faturamento_vendas") + _in_frag(codclis, "codcli")

    def _mes_ant(a, m):
        return (a - 1, 12) if m == 1 else (a, m - 1)

    ya_a, ya_m = ano - 1, mes
    ma_a, ma_m = _mes_ant(ano, mes)
    wy = "extract(year FROM dtsaida)=%s AND extract(month FROM dtsaida)=%s"
    with analytics_conn() as c:
        cur = c.cursor()

        def _vl_cli(a, m):
            cur.execute(f"SELECT {VB}, count(DISTINCT codcli) FROM faturamento_vendas WHERE {wy}{w}", (a, m))
            return cur.fetchone()

        v_at, cli_at = _vl_cli(ano, mes)
        v_ma, cli_ma = _vl_cli(ma_a, ma_m)
        v_ya, cli_ya = _vl_cli(ya_a, ya_m)
        cur.execute(f"SELECT {LUCRO}, count(DISTINCT numtransvenda) FILTER (WHERE codoper='S'), "
                    f"count(DISTINCT codusur) FROM faturamento_vendas WHERE {wy}{w}", (ano, mes))
        lucro, nped, vends = cur.fetchone()
        venda = float(v_at or 0)
        resumo = {"venda_total": round(venda, 2), "lucro_total": round(float(lucro or 0), 2),
                  "clientes_unicos": int(cli_at or 0),
                  "ticket_medio": round(venda / nped, 2) if nped else 0,
                  "vendedores_ativos": int(vends or 0)}
        cur.execute(f"SELECT codcli, max(cliente), max(uf), max(codusur), {VB} v, {LUCRO} lu "
                    f"FROM faturamento_vendas WHERE {wy}{w} GROUP BY codcli ORDER BY v DESC LIMIT 10", (ano, mes))
        top_clientes = [{"CODCLI": cc, "CLIENTE": cl, "UF": uf, "CODUSUR": cu, "Venda": float(v), "Lucro": float(l)}
                        for cc, cl, uf, cu, v, l in cur.fetchall()]
        cur.execute(f"SELECT codepto, {VB} v FROM faturamento_vendas WHERE {wy}{w} "
                    f"GROUP BY codepto ORDER BY v DESC LIMIT 5", (ano, mes))
        top_deptos = [{"CODEPTO": cd, "Venda": float(v)} for cd, v in cur.fetchall()]
        cur.execute(f"SELECT codprod, max(descricao), {VB} v, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) "
                    f"FROM faturamento_vendas WHERE {wy}{w} GROUP BY codprod ORDER BY v DESC LIMIT 20", (ano, mes))
        top_produtos = [{"CODPROD": cp, "DESCRICAO": ds, "Venda": float(v), "QtVenda": float(q)}
                        for cp, ds, v, q in cur.fetchall()]
    return {"resumo": resumo, "top_clientes": top_clientes, "top_deptos": top_deptos,
            "top_produtos": top_produtos, "venda_ma": round(float(v_ma or 0), 2),
            "venda_ya": round(float(v_ya or 0), 2), "cli_ma": int(cli_ma or 0), "cli_ya": int(cli_ya or 0)}


def _primeiro_dia_meses_atras(n):
    """1º dia do mês n meses atrás (âncora hoje_analitico). Espelha EOMONTH(TODAY(),-n)+1 do DAX."""
    h = hoje_analitico()
    idx = h.year * 12 + (h.month - 1) - n
    return date(idx // 12, idx % 12 + 1, 1)


def venda_mensal_por_cliente():
    """{codcli: {anomes_int: venda_bruta}} 24m — GLOBAL. Espelha _carregar_venda_mensal_por_cliente
    (VENDA BRUTA por DTSAIDA; o recorte por usuário é feito nos endpoints via codclis de cadastro)."""
    d0 = _primeiro_dia_meses_atras(24)
    out = {}
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codcli, {_AM_FAT} am, {VB} FROM faturamento_vendas "
                    f"WHERE dtsaida >= %s GROUP BY codcli, am HAVING {VB} > 0", (d0,))
        for cc, am, v in cur.fetchall():
            if cc is not None:
                out.setdefault(int(cc), {})[int(am)] = float(v)
    return out


def devolucao_mensal_por_cliente():
    """{codcli: {anomes_int: devolucao}} 24m (DEV normal + avulsa, por DTENT) — GLOBAL.
    Espelha _carregar_devolucao_mensal_por_cliente."""
    d0 = _primeiro_dia_meses_atras(24)
    out = {}
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codcli, {_AM_DEV} am, {DEV} FROM faturamento_devolucao "
                    f"WHERE dtent >= %s GROUP BY codcli, am HAVING {DEV} > 0", (d0,))
        for cc, am, v in cur.fetchall():
            if cc is not None:
                out.setdefault(int(cc), {})[int(am)] = float(v)
        cur.execute(f"SELECT codcli, {_AM_DEV} am, coalesce(sum(vldevolucao),0) "
                    f"FROM faturamento_devolucao_avulsa WHERE dtent >= %s GROUP BY codcli, am", (d0,))
        for cc, am, v in cur.fetchall():
            if cc is not None and float(v or 0) > 0:
                d = out.setdefault(int(cc), {})
                d[int(am)] = d.get(int(am), 0.0) + float(v)
    return out


def carteira_cliente_detalhe(codcli):
    """Drill 360° de 1 cliente (12m): (historico, deptos_rows). Espelha api_carteira_cliente.
    historico=[{AnoMes, VendaLiquida, LucroTotal}] mensal; deptos_rows=[{CODEPTO, VendaLiquida, LucroTotal}] top 5.
    Venda líq = bruta − devoluções − avulsa (mês a mês), como o caminho DAX."""
    h = hoje_analitico()
    d12 = h - timedelta(days=365)
    zero = {"b": 0.0, "ct": 0.0, "dv": 0.0, "cdv": 0.0, "dva": 0.0, "cdva": 0.0}
    with analytics_conn() as c:
        cur = c.cursor()
        hd = {}
        cur.execute(f"SELECT {_AM_FAT} am, {VB} b, {CT} ct FROM faturamento_vendas "
                    f"WHERE codcli=%s AND dtsaida>=%s GROUP BY am", (int(codcli), d12))
        for am, b, ct in cur.fetchall():
            hd.setdefault(am, dict(zero)); hd[am]["b"] = float(b); hd[am]["ct"] = float(ct)
        cur.execute(f"SELECT extract(year FROM dtent)::int*100+extract(month FROM dtent)::int am, {DEV} dv, {CDEV} cdv "
                    f"FROM faturamento_devolucao WHERE codcli=%s AND dtent>=%s GROUP BY am", (int(codcli), d12))
        for am, dv, cdv in cur.fetchall():
            if am is not None:
                hd.setdefault(am, dict(zero)); hd[am]["dv"] += float(dv); hd[am]["cdv"] += float(cdv)
        cur.execute("SELECT extract(year FROM dtent)::int*100+extract(month FROM dtent)::int am, "
                    "coalesce(sum(vldevolucao),0) dva, coalesce(sum(vlcusto),0) cdva "
                    "FROM faturamento_devolucao_avulsa WHERE codcli=%s AND dtent>=%s GROUP BY am", (int(codcli), d12))
        for am, dva, cdva in cur.fetchall():
            if am is not None:
                hd.setdefault(am, dict(zero)); hd[am]["dva"] += float(dva); hd[am]["cdva"] += float(cdva)
        historico = []
        for am in sorted(hd):
            d = hd[am]
            vl = round(d["b"] - d["dv"] - d["dva"], 2)
            historico.append({"AnoMes": am, "VendaLiquida": vl,
                              "LucroTotal": round(vl - (d["ct"] - d["cdv"] - d["cdva"]), 2)})
        cur.execute(f"SELECT codepto, {VB} v, {LUCRO} lu FROM faturamento_vendas "
                    f"WHERE codcli=%s AND dtsaida>=%s GROUP BY codepto ORDER BY v DESC LIMIT 5", (int(codcli), d12))
        deptos_rows = [{"CODEPTO": cd, "VendaLiquida": float(v), "LucroTotal": float(lu)}
                       for cd, v, lu in cur.fetchall()]
    return historico, deptos_rows


def carteira_dados():
    """Snapshot + datas + meta da carteira GLOBAL (todos os clientes), no formato que
    rfm.calcular_clientes() consome. Sem RBAC (recorte por cadastro é feito no app)."""
    hoje = hoje_analitico()
    d12 = hoje - timedelta(days=365)
    d24 = hoje - timedelta(days=730)
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("""
            SELECT codcli,
                max(dtsaida) FILTER (WHERE codoper='S') ultima,
                count(DISTINCT numnota) FILTER (WHERE codoper='S' AND dtsaida>=%s) compras12m,
                coalesce(sum(vlvenda-icmsretido-vlfecp) FILTER (WHERE codoper='S' AND dtsaida>=%s),0) venda12m,
                coalesce(sum(vlvenda-icmsretido-vlfecp-vlcustofin) FILTER (WHERE codoper='S' AND dtsaida>=%s),0) lucro12m
            FROM faturamento_vendas WHERE dtsaida >= %s GROUP BY codcli""",
                    (d12, d12, d12, d24))
        snapshot = []
        for codcli, ultima, compras, venda, lucro in cur.fetchall():
            if ultima is None:
                continue
            snapshot.append({
                "CODCLI": codcli, "UltimaCompra": ultima.isoformat(),
                "DiasSemComprar": (hoje - ultima).days,
                "Compras12m": compras or 0, "Venda12m": float(venda), "Lucro12m": float(lucro),
            })
        cur.execute("""SELECT codcli, dtsaida FROM faturamento_vendas
                       WHERE codoper='S' AND dtsaida >= %s GROUP BY codcli, dtsaida""", (d12,))
        datas = {}
        for codcli, dt in cur.fetchall():
            datas.setdefault(codcli, []).append(dt)
        cur.execute("""SELECT codcli, cliente, fantasia, municent, municcob, estent,
                              telcelent, telent, codusur1, bloqueio FROM pcclient""")
        meta = {r[0]: {"cliente": r[1], "fantasia": r[2], "cidade": r[3] or r[4], "uf": r[5],
                       "telefone": (r[6] or r[7] or "").strip() or None,
                       "codusur1": r[8], "bloqueio": r[9]} for r in cur.fetchall()}
    return snapshot, datas, meta


def clientes_excluidos():
    """Espelha a consulta de excluídos do `server._clientes_excluidos`: cadastro com DTEXCLUSAO.
    A base sintética não tem a coluna — devolve [] em vez de derrubar a Carteira com
    `column does not exist` (mesma defesa do `custoultent` no Compras)."""
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("""SELECT 1 FROM information_schema.columns
                       WHERE table_name='pcclient' AND column_name='dtexclusao'""")
        if not cur.fetchone():
            return []
        cur.execute("SELECT codcli, codusur1, dtexclusao FROM pcclient WHERE dtexclusao IS NOT NULL")
        return [{"CODCLI": cc, "CODUSUR1": u, "DTEXCLUSAO": d.isoformat() if d else None}
                for cc, u, d in cur.fetchall()]


# ───────────────────────── mapas de dimensão (PCUSUARI / PCSUPERV) ─────────────────────────
def supervisores_map():
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT codsupervisor, nome, tiposupervisor FROM pcsuperv")
        return {str(cs): {"nome": nome or f"Time {cs}", "tipo": tipo}
                for cs, nome, tipo in cur.fetchall() if cs is not None}


def vendedores_map(tecnicos=()):
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT codusur, nome, codsupervisor, tipovend, cidade, estado, bloqueio "
                    "FROM pcusuari")
        return {str(cu): {"nome": nome or f"RCA {cu}", "codsupervisor": cs, "tipo": tv,
                          "cidade": cid, "estado": est, "bloqueio": bl}
                for cu, nome, cs, tv, cid, est, bl in cur.fetchall()
                if cu is not None and cu not in tecnicos}


# ───────────────────────── Ranking de vendedores ─────────────────────────
def ranking_vendedores_dados(rbac, periodo="12m"):
    """(atual, anterior_idx, metricas_idx) por CODUSUR, como o caminho DAX. A positivação NÃO sai
    daqui: é calculada no server pelo `positivacao.py`, sobre a carteira de cadastro.
    `periodo`: o período da venda; a comparação (YoY) é o mesmo período do ano anterior."""
    d12, hoje = periodo_sql(periodo)
    w = escopo_where(rbac, "faturamento_vendas")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codusur, {VB} vl,
                coalesce(sum(vlvenda-icmsretido-vlfecp-vlcustofin) FILTER (WHERE codoper='S'),0) lucro,
                count(DISTINCT codcli) FILTER (WHERE codoper='S') clientes,
                coalesce(round(avg(vlvenda-icmsretido-vlfecp) FILTER (WHERE codoper='S'))::numeric,2) ticket
            FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{w}
            GROUP BY codusur""", (d12, hoje))
        atual = [{"CODUSUR": cu, "VendaLiq": float(vl), "LucroTotal": float(lu),
                  "ClientesUnicos": cl or 0, "TicketMedio": float(tk or 0)}
                 for cu, vl, lu, cl, tk in cur.fetchall() if cu is not None]
        metricas_idx = {r["CODUSUR"]: r for r in atual}
        cur.execute(f"SELECT codusur, {VB} FROM faturamento_vendas "
                    f"WHERE dtsaida BETWEEN %s AND %s{w} GROUP BY codusur", (menos_um_ano(d12), menos_um_ano(hoje)))
        anterior_idx = {cu: {"VendaLiqAnt": float(v)} for cu, v in cur.fetchall() if cu is not None}
    return atual, anterior_idx, metricas_idx


def vendedores_por_divisao(rbac, periodo, codusurs):
    """[(codusur, codepto, venda)] no período, só dos vendedores pedidos — a mesma venda do ranking, aberta por divisão."""
    d0, d1 = periodo_sql(periodo)
    w = escopo_where(rbac, "faturamento_vendas")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codusur, codepto, {VB} v FROM faturamento_vendas
                        WHERE dtsaida BETWEEN %s AND %s AND codusur = ANY(%s){w} GROUP BY 1, 2""",
                    (d0, d1, [int(x) for x in codusurs]))
        return [(cu, cd, float(v)) for cu, cd, v in cur.fetchall() if v]


def clientes_da_divisao(rbac, periodo, codusurs, codepto=None):
    """Clientes que formam um valor da tabela vendedor × divisão. `codepto` None = todas; 'null' = sem divisão."""
    d0, d1 = periodo_sql(periodo)
    w = escopo_where(rbac, "faturamento_vendas")
    dim, args = "", [d0, d1, [int(x) for x in codusurs]]
    if codepto == 'null':
        dim = " AND codepto IS NULL"
    elif codepto is not None:
        dim = " AND codepto = %s"
        args.append(int(codepto))
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codcli, max(cliente), {VB} v, count(DISTINCT numtransvenda) FILTER (WHERE codoper='S'),
                               max(dtsaida) FILTER (WHERE codoper='S')
                        FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s AND codusur = ANY(%s){dim}{w}
                        GROUP BY codcli HAVING {VB} <> 0 ORDER BY v DESC, codcli""", args)
        return [{'codcli': cc, 'cliente': n, 'venda': float(v), 'notas': k, 'ultima': u.isoformat() if u else None}
                for cc, n, v, k, u in cur.fetchall()]


def atendimentos_rca(anomes_ini, anomes_fim):
    """[(codusur, codcli, anomes, 1ª data no mês, skus, deptos, marcas, pedidos)] com VENDA BRUTA
    > 0 entre os dois meses (inclusive) — GLOBAL. Espelha _carregar_atendimentos_rca."""
    d0 = date(anomes_ini // 100, anomes_ini % 100, 1)
    a1 = anomes_fim + 1 if anomes_fim % 100 < 12 else (anomes_fim // 100 + 1) * 100 + 1
    d1 = date(a1 // 100, a1 % 100, 1)
    with analytics_conn() as c:
        cur = c.cursor()
        # Pedidos: a demo não tem NUMPED no fato; a NOTA é o proxy (no BI real, ago/26: 9.199
        # pedidos × 9.114 notas).
        cur.execute(f"SELECT codusur, codcli, {_AM_FAT} am, min(dtsaida), count(DISTINCT codprod), "
                    f"count(DISTINCT codepto), count(DISTINCT codmarca), count(DISTINCT numnota) "
                    f"FROM faturamento_vendas WHERE dtsaida >= %s AND dtsaida < %s AND codoper = 'S' "
                    f"GROUP BY codusur, codcli, am HAVING {VB} > 0", (d0, d1))
        return [(u, cc, int(am), d, sk, de, ma, pe) for u, cc, am, d, sk, de, ma, pe in cur.fetchall()
                if u is not None and cc is not None]


def compras_dia(anomes_ini, anomes_fim):
    """[(codcli, data, codusur, venda_bruta)] do 1º dia de `anomes_ini` até o fim de `anomes_fim`
    — GLOBAL. Espelha _carregar_compras_dia (página Carteira em risco × recuperada)."""
    d0 = date(anomes_ini // 100, anomes_ini % 100, 1)
    a1 = anomes_fim + 1 if anomes_fim % 100 < 12 else (anomes_fim // 100 + 1) * 100 + 1
    d1 = date(a1 // 100, a1 % 100, 1)
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codcli, dtsaida, codusur, {VB} FROM faturamento_vendas "
                    f"WHERE dtsaida >= %s AND dtsaida < %s "
                    f"GROUP BY codcli, dtsaida, codusur HAVING {VB} > 0", (d0, d1))
        return [(cc, d, u, float(v)) for cc, d, u, v in cur.fetchall()
                if cc is not None and u is not None]


def ultima_compra_antes(anomes):
    """[(codcli, data)] — última compra antes do mês (janela 24m). Espelha
    _carregar_ultima_compra_antes (regra comercial dos 60 dias)."""
    d1 = date(anomes // 100, anomes % 100, 1)
    d0 = date(anomes // 100 - 2, anomes % 100, 1)
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT codcli, max(dtsaida) FROM faturamento_vendas "
                    "WHERE dtsaida >= %s AND dtsaida < %s AND codoper = 'S' GROUP BY codcli", (d0, d1))
        return [(cc, d) for cc, d in cur.fetchall() if cc is not None]


# ───────────────────────── Cohort (alimenta o cohort.py do app) ─────────────────────────
def cohort_compras(periodo_meses=12):
    """{codcli: [meses 'YYYY-MM']} das compras 'S' no período (+12m de histórico)."""
    corte = hoje_analitico() - timedelta(days=30 * (periodo_meses + 12))
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("""SELECT codcli, to_char(date_trunc('month', dtsaida), 'YYYY-MM')
                       FROM faturamento_vendas WHERE codoper='S' AND dtsaida >= %s
                       GROUP BY codcli, 2""", (corte,))
        compras = {}
        for cc, am in cur.fetchall():
            if cc is not None:
                compras.setdefault(cc, []).append(am)
    return compras


# ───────────────────────── Categorias (por departamento) ─────────────────────────
def categorias_dados(rbac, codclis=None, periodo="12m"):
    """[(codepto, venda_liq, lucro, clientes, produtos)] no período (padrão 12m). codclis = escopo de cadastro."""
    d12, hoje = periodo_sql(periodo)
    w = escopo_where(rbac, "faturamento_vendas")
    if codclis is not None:
        ids = ",".join(str(int(x)) for x in codclis) or "-1"
        w += f" AND codcli IN ({ids})"
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codepto, {VB} venda,
                coalesce(sum(vlvenda-icmsretido-vlfecp-vlcustofin) FILTER (WHERE codoper='S'),0) lucro,
                count(DISTINCT codcli) FILTER (WHERE codoper='S') clientes,
                count(DISTINCT codprod) FILTER (WHERE codoper='S') produtos
            FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{w}
            GROUP BY codepto ORDER BY venda DESC""", (d12, hoje))
        return [{"CODEPTO": cd, "VendaLiquida": float(v), "LucroTotal": float(lu),
                 "ClientesUnicos": cl or 0, "ProdutosUnicos": pr or 0}
                for cd, v, lu, cl, pr in cur.fetchall()]


# ───────────────────────── Dashboard: sub-endpoints ─────────────────────────
def _dev_mes(cur, tab, vexpr, cexpr, d0, d1, w):
    cur.execute(f"SELECT to_char(date_trunc('month',dtent),'YYYYMM')::int am, {vexpr}, {cexpr} "
                f"FROM {tab} WHERE dtent BETWEEN %s AND %s{w} GROUP BY 1", (d0, d1))
    return {am: (float(v), float(cd)) for am, v, cd in cur.fetchall()}


def serie_mensal(rbac, d0, d1):
    """[{AnoMes, VendaLiquida, LucroTotal}] por mês — venda(dtsaida) − devoluções(dtent)."""
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT to_char(date_trunc('month',dtsaida),'YYYYMM')::int am, {VB} b, {CT} ct "
                    f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s"
                    f"{escopo_where(rbac,'faturamento_vendas')} GROUP BY 1", (d0, d1))
        vpm = {am: (float(b), float(ct)) for am, b, ct in cur.fetchall()}
        dpm = _dev_mes(cur, "faturamento_devolucao", DEV, CDEV, d0, d1,
                       escopo_where(rbac, "faturamento_devolucao"))
        apm = _dev_mes(cur, "faturamento_devolucao_avulsa", "coalesce(sum(vldevolucao),0)",
                       "coalesce(sum(vlcusto),0)", d0, d1,
                       escopo_where(rbac, "faturamento_devolucao_avulsa"))
    rows = []
    for am in sorted(set(vpm) | set(dpm) | set(apm)):
        b, ct = vpm.get(am, (0, 0))
        dv, cdv = dpm.get(am, (0, 0))
        dva, cdva = apm.get(am, (0, 0))
        vl = round(b - dv - dva, 2)
        rows.append({"AnoMes": am, "VendaLiquida": vl,
                     "LucroTotal": round(vl - (ct - cdv - cdva), 2)})
    return rows


def serie_positivacao(rbac, d0, d1, codusur=None, codsupervisores=None, codusurs=None):
    """Mês a mês no período: venda (líquida das devoluções do mês), clientes positivados e notas, com o
    MESMO mês do ano anterior ao lado (linha de comparação dos gráficos). `codusur` = um vendedor (cockpit);
    `codusurs` = os vendedores da tela Vendedores; `codsupervisores` = times (filtro do admin)."""
    w = escopo_where(rbac, "faturamento_vendas")
    if codusur is not None:
        w += f" AND faturamento_vendas.codusur = {int(codusur)}"
    if codusurs is not None:
        w += _in_frag(codusurs, "faturamento_vendas.codusur")
    if codsupervisores:
        w += f" AND faturamento_vendas.codsupervisor IN ({','.join(str(int(s)) for s in codsupervisores)})"
    a0 = menos_um_ano(date(d0.year, d0.month, 1))
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT to_char(date_trunc('month', dtsaida), 'YYYYMM')::int am, {VB},
                count(DISTINCT codcli) FILTER (WHERE codoper='S'),
                count(DISTINCT numtransvenda) FILTER (WHERE codoper='S')
            FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{w} GROUP BY 1""", (a0, d1))
        por_mes = {am: (float(v), int(cl or 0), int(nt or 0)) for am, v, cl, nt in cur.fetchall()}
    rows = []
    y, m = d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        am = y * 100 + m
        v, cl, nt = por_mes.get(am, (0.0, 0, 0))
        va, cla, _ = por_mes.get(am - 100, (None, None, None))
        rows.append({"AnoMes": am, "Venda": round(v, 2), "Clientes": cl, "Notas": nt,
                     "VendaAnoAnterior": round(va, 2) if va is not None else None,
                     "ClientesAnoAnterior": cla, "Parcial": (y, m) == (d1.year, d1.month) and d1.day < calendar.monthrange(y, m)[1]})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return rows


def sazonalidade(rbac):
    """[{Ano, MES, VendaLiquida}] dos últimos 24m."""
    d0, d1 = hoje_analitico() - timedelta(days=730), hoje_analitico()
    return [{"Ano": am // 100, "MES": am % 100, "VendaLiquida": r["VendaLiquida"]}
            for am, r in ((row["AnoMes"], row) for row in serie_mensal(rbac, d0, d1))]


def pareto_clientes(rbac, top=50):
    """Top N clientes por venda líquida 12m: [{CODCLI, CLIENTE, UF, Venda12m}]."""
    d0, d1 = periodo_sql("12m")
    wv = escopo_where(rbac, "faturamento_vendas")
    wd = escopo_where(rbac, "faturamento_devolucao")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codcli, max(cliente), max(uf), {VB} FROM faturamento_vendas "
                    f"WHERE dtsaida BETWEEN %s AND %s{wv} GROUP BY codcli", (d0, d1))
        rows = {cc: [cli, uf, float(b), 0.0] for cc, cli, uf, b in cur.fetchall()}
        cur.execute(f"SELECT codcli, {DEV} FROM faturamento_devolucao "
                    f"WHERE dtent BETWEEN %s AND %s{wd} GROUP BY codcli", (d0, d1))
        for cc, d in cur.fetchall():
            if cc in rows:
                rows[cc][3] += float(d)
    out = [{"CODCLI": cc, "CLIENTE": v[0], "UF": v[1], "Venda12m": round(v[2] - v[3], 2)}
           for cc, v in rows.items()]
    out.sort(key=lambda x: x["Venda12m"], reverse=True)
    return out[:top]


def yoy_dashboard(rbac, periodo=None):
    """{receita_liquida, lucro_bruto, positivacao_cliente, positivacao_mix}. Sem período: 12m vs 12m
    anterior (contrato antigo). Com período: (percentuais, info) contra o mesmo período do ano anterior."""
    with analytics_conn() as c:
        cur = c.cursor()
        if periodo:
            return yoy_periodo(cur, periodo, rbac)
        return _yoy4(cur, periodo_sql("12m"), periodo_sql("12m_anterior"), rbac)


def _in_frag(valores, col):
    """Fragmento ' AND col IN (...)' seguro. None → '' (sem filtro); vazio → impossível (-1)."""
    if valores is None:
        return ""
    ids = ",".join(str(int(v)) for v in valores)
    return f" AND {col} IN ({ids or '-1'})"


# ───────────────────────── Dashboard: top-clientes (por lucro/venda) ─────────────────────────
def top_clientes(rbac, metrica="lucro", limit=10, periodo="12m"):
    """Top N clientes por lucro/venda líquida 12m. Espelha api_dashboard_top_clientes:
    [{CODCLI, CLIENTE, UF, CODUSUR, Venda12m, Lucro12m}]. Venda líq = venda − devolução; lucro =
    (venda−dev) − (custo−custo_dev), somando devolução avulsa."""
    d0, d1 = periodo_sql(periodo)
    wv = escopo_where(rbac, "faturamento_vendas")
    wd = escopo_where(rbac, "faturamento_devolucao")
    wa = escopo_where(rbac, "faturamento_devolucao_avulsa")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"SELECT codcli, max(cliente), max(uf), max(codusur), {VB}, {CT} "
                    f"FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s{wv} "
                    f"GROUP BY codcli", (d0, d1))
        rows = {cc: {"CLIENTE": cli, "UF": uf, "CODUSUR": cu, "b": float(b), "ct": float(ct),
                     "dv": 0.0, "cdv": 0.0}
                for cc, cli, uf, cu, b, ct in cur.fetchall()}
        cur.execute(f"SELECT codcli, {DEV}, {CDEV} FROM faturamento_devolucao "
                    f"WHERE dtent BETWEEN %s AND %s{wd} GROUP BY codcli", (d0, d1))
        for cc, dv, cdv in cur.fetchall():
            if cc in rows:
                rows[cc]["dv"] += float(dv); rows[cc]["cdv"] += float(cdv)
        cur.execute(f"SELECT codcli, coalesce(sum(vldevolucao),0), coalesce(sum(vlcusto),0) "
                    f"FROM faturamento_devolucao_avulsa WHERE dtent BETWEEN %s AND %s{wa} "
                    f"GROUP BY codcli", (d0, d1))
        for cc, dv, cdv in cur.fetchall():
            if cc in rows:
                rows[cc]["dv"] += float(dv); rows[cc]["cdv"] += float(cdv)
    out = []
    for cc, v in rows.items():
        vl = round(v["b"] - v["dv"], 2)
        out.append({"CODCLI": cc, "CLIENTE": v["CLIENTE"], "UF": v["UF"], "CODUSUR": v["CODUSUR"],
                    "Venda12m": vl, "Lucro12m": round(vl - (v["ct"] - v["cdv"]), 2)})
    chave = "Lucro12m" if metrica == "lucro" else "Venda12m"
    out.sort(key=lambda x: x[chave], reverse=True)
    return out[:limit]




# ───────────────────────── nomes de depto sintéticos (demo) ─────────────────────────
# Nomes de departamento da demo. O seed (`_seed_demo/gerar.py:gen_deptos`) atribui os códigos em
# ordem crescente ([2,3,5,8,11,12,50] e depois 100+i) e dá a cada um o nome de `DEPTO_NOMES` NA MESMA
# ORDEM — e é esse nome que orienta o vocabulário das descrições ("OLEOS E AZEITES" → azeite, óleo,
# vinagre). O seed não grava o nome (gerar_fato grava "DEVOLUCAO"), então reproduzimos a lista aqui.
# ⚠️ Espelho de `gerar.DEPTO_NOMES`: gate `test_curva_abc.py::test_nomes_de_depto_da_demo_espelham_o_seed`.
# Até 09/2026 os rótulos eram temáticos por posição (`_DEPTO_TEMAS`), sem olhar o conteúdo — e o
# depto 117 (azeite, óleo de soja, vinagre) saía como "Automotivo" na Curva ABC, Categorias, Mix e Radar.
_DEPTO_NOMES_SEED = [
    "MERCEARIA DOCE", "MERCEARIA SALGADA", "LIMPEZA", "HIGIENE/PERFUMARIA", "BEBIDAS",
    "BISCOITOS", "MATINAIS", "LATICINIOS", "CONSERVAS", "DIVERSOS", "DESCARTAVEIS",
    "PET", "BAZAR", "CONFEITARIA", "CEREAIS", "TEMPEROS", "CAFE", "OLEOS E AZEITES",
    "MASSAS", "ENLATADOS",
]
# Sobra (deptos além dos 20 nomeados, que no seed viram "DEPTO 1xx" e têm descrição genérica):
# rótulos temáticos por posição, só para a tela não mostrar número.
_DEPTO_TEMAS = [
    "Utilidades", "Papelaria", "Festas", "Jardinagem", "Ferramentas", "Eletroportáteis",
    "Cama & Banho", "Brinquedos", "Calçados", "Vestuário", "Construção", "Tabacaria",
    "Hortifruti", "Padaria", "Frios", "Snacks", "Higiene do Lar", "Beleza", "Infantil", "Saúde",
]


def deptos_map_sintetico():
    """{'deptos': {codepto_str: nome}, 'secoes': {}} — nomes da demo (Categorias/Mix/Radar/ABC).
    Ordem crescente de código = ordem de geração do seed, então o i-ésimo código recebe o i-ésimo nome.
    Base com cadastro de departamento (PCDEPTO/PCSECAO, ex.: carga de planilha de cliente) usa os nomes dele."""
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT to_regclass('pcdepto'), to_regclass('pcsecao')")
        t_depto, t_secao = cur.fetchone()
        if t_depto:
            cur.execute("SELECT codepto, descricao FROM pcdepto")
            deptos = {str(cd): nm for cd, nm in cur.fetchall()}
            secoes = {}
            if t_secao:
                cur.execute("SELECT codsec, descricao FROM pcsecao")
                secoes = {str(cs): nm for cs, nm in cur.fetchall()}
            return {"deptos": deptos, "secoes": secoes}
        cur.execute("SELECT DISTINCT codepto FROM faturamento_vendas WHERE codepto IS NOT NULL ORDER BY codepto")
        cods = [cd for (cd,) in cur.fetchall()]
    n = len(_DEPTO_NOMES_SEED)
    deptos = {str(cd): (_DEPTO_NOMES_SEED[i] if i < n else _DEPTO_TEMAS[(i - n) % len(_DEPTO_TEMAS)])
              for i, cd in enumerate(cods)}
    return {"deptos": deptos, "secoes": {}}


# ───────────────────────── Mix abandonado (grão cliente×depto / cliente×fornecedor) ─────────────────────────
# GLOBAIS (sem RBAC): o recorte por cadastro é feito no app via carteira_idx. VENDA LIQUIDA≈VB,
# LUCRO≈venda−custo no grão (mesma simplificação de categorias). Chaves batem com clean_rows do DAX.
def _mix_agrupado(group_cols, agg_cols, where_extra, args):
    """Agrega faturamento 12m por group_cols; agg_cols = expressões agregadas EXTRA no SELECT (não
    entram no GROUP BY). Retorna as linhas cruas: (group_cols..., agg_cols..., ultima, venda, lucro)."""
    d0, _ = periodo_sql("12m")
    d1 = hoje_analitico()
    sel = group_cols + (", " + agg_cols if agg_cols else "")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT {sel},
                max(dtsaida) FILTER (WHERE codoper='S') ultima, {VB} venda, {LUCRO} lucro
            FROM faturamento_vendas
            WHERE dtsaida BETWEEN %s AND %s{where_extra}
            GROUP BY {group_cols}""", (d0, d1, *args))
        return cur.fetchall()


def mix_abandonado_raw(codepto=None, fornecedor=None):
    """Pares cliente×depto dos últimos 12m: [{CODCLI, CODEPTO, UltimaCompra, VendaCat12m, LucroCat12m}]."""
    we, args = "", []
    if codepto is not None:
        we += " AND codepto=%s"; args.append(int(codepto))
    if fornecedor is not None:
        we += " AND codfornecprinc=%s"; args.append(int(fornecedor))
    out = []
    for cc, cd, ultima, venda, lucro in _mix_agrupado("codcli, codepto", "", we, args):
        out.append({"CODCLI": cc, "CODEPTO": cd,
                    "UltimaCompra": ultima.isoformat() if ultima else None,
                    "VendaCat12m": float(venda), "LucroCat12m": float(lucro)})
    return out


def mix_cliente_deptos_raw(codcli):
    """Deptos de 1 cliente (12m): [{CODEPTO, UltimaCompra, VendaCat12m, LucroCat12m}]."""
    out = []
    for cd, ultima, venda, lucro in _mix_agrupado("codepto", "", " AND codcli=%s", (int(codcli),)):
        out.append({"CODEPTO": cd, "UltimaCompra": ultima.isoformat() if ultima else None,
                    "VendaCat12m": float(venda), "LucroCat12m": float(lucro)})
    return out


def mix_cliente_fornecedores_raw(codcli):
    """Fornecedores de 1 cliente (12m): [{CODFORNECPRINC, FORNECPRINC, UltimaCompra, VendaCat12m, LucroCat12m}]."""
    out = []
    for cf, fnome, ultima, venda, lucro in _mix_agrupado(
            "codfornecprinc", "max(fornecprinc)", " AND codcli=%s", (int(codcli),)):
        out.append({"CODFORNECPRINC": cf, "FORNECPRINC": fnome,
                    "UltimaCompra": ultima.isoformat() if ultima else None,
                    "VendaCat12m": float(venda), "LucroCat12m": float(lucro)})
    return out


# ───────────────────────── Radar (produtos sangrando / drills) ─────────────────────────
def produtos_map():
    """Índice {codprod_str: {descricao, codepto, codfornec, fornec_nome, venda_12m}} dos produtos
    vendidos nos últimos 12m. Espelha _carregar_produtos_map (linha de maior venda define atributos)."""
    d0, _ = periodo_sql("12m")
    d1 = hoje_analitico()
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codprod, max(descricao), max(codepto), max(codfornecprinc),
                max(fornecprinc), {VB} venda,
                (array_agg(descricao ORDER BY vlvenda DESC))[1] desc_top,
                (array_agg(codepto ORDER BY vlvenda DESC))[1] depto_top,
                (array_agg(codfornecprinc ORDER BY vlvenda DESC))[1] fornec_top,
                (array_agg(fornecprinc ORDER BY vlvenda DESC))[1] fnome_top
            FROM faturamento_vendas
            WHERE dtsaida BETWEEN %s AND %s AND codoper='S'
            GROUP BY codprod""", (d0, d1))
        idx = {}
        for row in cur.fetchall():
            cp = row[0]
            if cp is None:
                continue
            idx[str(int(cp))] = {"descricao": row[6] or row[1], "codepto": row[7] if row[7] is not None else row[2],
                                 "codfornec": row[8] if row[8] is not None else row[3],
                                 "fornec_nome": row[9] or row[4], "venda_12m": float(row[5])}
        return idx


def radar_board(dias, rbac=None, codclis=None):
    """(rec, ant, perdidos) por codprod: recente [hoje-dias, hoje] vs anterior [hoje-2d, hoje-dias).
    rec[cp]={'VendaRec','CliRec'}, ant[cp]={'VendaAnt','CliAnt'}, perdidos[cp]=int.
    Escopo via rbac e/ou codclis (espelha o rbac_frag do board — hoje sempre por CADASTRO)."""
    h = hoje_analitico()
    d_rec, d_ant = h - timedelta(days=dias), h - timedelta(days=2 * dias)
    d_mid = h - timedelta(days=dias)
    we = escopo_where(rbac, "faturamento_vendas") + _in_frag(codclis, "codcli")
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codprod, {VB} v, count(DISTINCT codcli) cli
            FROM faturamento_vendas WHERE codoper='S' AND dtsaida >= %s{we}
            GROUP BY codprod""", (d_rec,))
        rec = {cp: {"VendaRec": float(v), "CliRec": int(cli or 0)}
               for cp, v, cli in cur.fetchall() if cp is not None}
        cur.execute(f"""SELECT codprod, {VB} v, count(DISTINCT codcli) cli
            FROM faturamento_vendas WHERE codoper='S' AND dtsaida >= %s AND dtsaida < %s{we}
            GROUP BY codprod""", (d_ant, d_mid))
        ant = {cp: {"VendaAnt": float(v), "CliAnt": int(cli or 0)}
               for cp, v, cli in cur.fetchall() if cp is not None}
        # ⚠️ PERDIDOS de verdade: quem comprou o produto na janela ANTERIOR e cuja ULTIMA compra
        # DELE ficou antes da janela recente. NAO e `CliAnt - CliRec` (saldo de contagens) — se 20
        # clientes param e 20 novos entram, o saldo da zero e esconde os 20 que sairam. Medido no
        # BI real: 70,1% dos produtos do board subestimavam, escondendo 14.193 clientes no total,
        # e alguns mostravam ZERO com mais de 100 clientes parados.
        # Clientes que deixaram de comprar o produto pela régua do CICLO (atrasado + parou: mesma do
        # detalhe, do app e da Carteira). Conjunto por cliente, não saldo de contagens. Olha quem
        # comprou o produto nos últimos 12 meses.
        import pedido as _ped
        cur.execute(f"""SELECT codprod, codcli, dtsaida FROM faturamento_vendas
            WHERE codoper='S' AND qt > 0 AND dtsaida >= %s{we} GROUP BY codprod, codcli, dtsaida""",
                    (h - timedelta(days=730),))
        datas = {}
        for cp, cc, dt in cur.fetchall():
            if cp is not None and cc is not None:
                datas.setdefault((cp, cc), []).append(dt)
        perdidos = {}
        d12 = h - timedelta(days=365)
        for (cp, cc), ds in datas.items():
            if max(ds) < d12:
                continue
            if _ped.situacao_radar(ds, h, dias)[0] != 'ativo':
                perdidos[cp] = perdidos.get(cp, 0) + 1
    return rec, ant, perdidos


def _radar_por_cli(cur, f_prod, d_ini, d_fim, val_alias, qt_alias):
    """Agrupa por codcli a venda líq (VB) + QT numa janela [d_ini, d_fim). d_fim None = aberto."""
    cur.execute(f"""SELECT codcli, {VB} {val_alias}, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) {qt_alias}
        FROM faturamento_vendas
        WHERE {f_prod} AND dtsaida >= %s{' AND dtsaida < %s' if d_fim else ''}
        GROUP BY codcli""", (d_ini, *((d_fim,) if d_fim else ())))
    return {r[0]: {val_alias: float(r[1]), qt_alias: float(r[2])}
            for r in cur.fetchall() if r[0] is not None}


def radar_produto_detalhe(codprod, dias, codepto=None):
    """Formato consumido por _radar_detalhe_rows: {'cli':[...], 'rec':{...}, 'ant':{...}, 'canib':set}.
    GLOBAL (o recorte por cadastro é feito no app). cli agrupado por codcli (12m); rec/ant janelas."""
    h = hoje_analitico()
    d12 = h - timedelta(days=365)
    d_rec, d_ant, d_mid = h - timedelta(days=dias), h - timedelta(days=2 * dias), h - timedelta(days=dias)
    f_prod = f"codprod={int(codprod)}"
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codcli, max(dtsaida) FILTER (WHERE codoper='S') ultima,
                {VB} venda, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) qt
            FROM faturamento_vendas WHERE {f_prod} AND dtsaida >= %s
            GROUP BY codcli""", (d12,))
        cli = [{"CODCLI": r[0], "Ultima": r[1].isoformat() if r[1] else None,
                "Venda12m": float(r[2]), "Qt12m": float(r[3])}
               for r in cur.fetchall() if r[0] is not None]
        rec = {k: {"VendaRec": v["VendaRec"], "QtRec": v["QtRec"]}
               for k, v in _radar_por_cli(cur, f_prod, d_rec, None, "VendaRec", "QtRec").items()}
        ant = {k: {"VendaAnt": v["VendaAnt"], "QtAnt": v["QtAnt"]}
               for k, v in _radar_por_cli(cur, f_prod, d_ant, d_mid, "VendaAnt", "QtAnt").items()}
        canib = set()
        if codepto is not None:
            cur.execute(f"""SELECT DISTINCT codcli FROM faturamento_vendas
                WHERE codepto=%s AND codprod<>%s AND dtsaida >= %s""",
                        (int(codepto), int(codprod), d_rec))
            canib = {r[0] for r in cur.fetchall() if r[0] is not None}
        # dias de compra do produto por cliente (2 anos): o ritmo de cada um decide a situação
        cur.execute(f"""SELECT codcli, dtsaida FROM faturamento_vendas
            WHERE {f_prod} AND codoper='S' AND qt > 0 AND dtsaida >= %s GROUP BY codcli, dtsaida""",
                    (h - timedelta(days=730),))
        datas = {}
        for cc, dt in cur.fetchall():
            datas.setdefault(cc, []).append(dt)
    return {"cli": cli, "rec": rec, "ant": ant, "canib": canib, "datas": datas}


def radar_cliente_raw(codcli, dias):
    """Formato consumido por _radar_cliente_rows: {'prod':[...], 'rec':{...}, 'ant':{...}}.
    Fixa codcli, agrupa por codprod. GLOBAL (o app já valida cli_meta no escopo)."""
    h = hoje_analitico()
    d12 = h - timedelta(days=365)
    d_rec, d_ant, d_mid = h - timedelta(days=dias), h - timedelta(days=2 * dias), h - timedelta(days=dias)
    f_cli = f"codcli={int(codcli)}"
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codprod, max(dtsaida) FILTER (WHERE codoper='S') ultima,
                {VB} venda, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) qt
            FROM faturamento_vendas WHERE {f_cli} AND dtsaida >= %s
            GROUP BY codprod""", (d12,))
        prod = [{"CODPROD": r[0], "Ultima": r[1].isoformat() if r[1] else None,
                 "Venda12m": float(r[2]), "Qt12m": float(r[3])}
                for r in cur.fetchall() if r[0] is not None]
        rec = _radar_por_cli_prod(cur, f_cli, d_rec, None, "VendaRec", "QtRec")
        ant = _radar_por_cli_prod(cur, f_cli, d_ant, d_mid, "VendaAnt", "QtAnt")
        cur.execute(f"""SELECT codprod, dtsaida FROM faturamento_vendas
            WHERE {f_cli} AND codoper='S' AND qt > 0 AND dtsaida >= %s GROUP BY codprod, dtsaida""",
                    (h - timedelta(days=730),))
        datas = {}
        for cp, dt in cur.fetchall():
            datas.setdefault(cp, []).append(dt)
    return {"prod": prod, "rec": rec, "ant": ant, "datas": datas}


def _radar_por_cli_prod(cur, f_cli, d_ini, d_fim, val_alias, qt_alias):
    """Agrupa por codprod a venda líq + QT de UM cliente numa janela."""
    cur.execute(f"""SELECT codprod, {VB} {val_alias}, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) {qt_alias}
        FROM faturamento_vendas
        WHERE {f_cli} AND dtsaida >= %s{' AND dtsaida < %s' if d_fim else ''}
        GROUP BY codprod""", (d_ini, *((d_fim,) if d_fim else ())))
    return {r[0]: {val_alias: float(r[1]), qt_alias: float(r[2])}
            for r in cur.fetchall() if r[0] is not None}


# ───────────────────────── Curva ABC por time (Comercial) ─────────────────────────
def _abc_escopo(rbac, supervisores=None, vendedor=None, tab="faturamento_vendas", codcli=None):
    """Escopo por VENDA: RBAC da sessão + override ?supervisor=/?vendedor= (só admin/viewer —
    o app já zera os overrides para os demais) + ?codcli= (todo papel, restringe por último).
    Espelha `server._abc_escopo_frag`."""
    we = escopo_where(rbac, tab)
    if vendedor is not None:
        we += f" AND {tab}.codusur = {int(vendedor)}"
    elif supervisores:
        we += f" AND {tab}.codsupervisor IN ({','.join(str(int(s)) for s in supervisores)})"
    if codcli is not None:
        we += f" AND {tab}.codcli = {int(codcli)}"
    return we


def abc_produtos(rbac, supervisores=None, vendedor=None, periodo="12m", codcli=None):
    """Venda líq. + lucro + clientes distintos por codprod no escopo e na janela. Espelha a query
    DAX de `server._abc_full`: [{CODPROD, Venda, Lucro, Clientes}], só Venda > 0."""
    d0, _ = periodo_sql(periodo)
    we = _abc_escopo(rbac, supervisores, vendedor, codcli=codcli)
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT codprod, {VB} v, {LUCRO} l, count(DISTINCT codcli) FILTER (WHERE codoper='S') cli
            FROM faturamento_vendas WHERE dtsaida >= %s{we}
            GROUP BY codprod HAVING {VB} > 0""", (d0,))
        return [{"CODPROD": cp, "Venda": float(v), "Lucro": float(l), "Clientes": int(cli or 0)}
                for cp, v, l, cli in cur.fetchall() if cp is not None]


def abc_produto_detalhe(codprod, rbac, supervisores=None, vendedor=None, periodo="12m", codcli=None):
    """Drawer do item NO ESCOPO: série mensal SEMPRE 12m (venda, lucro, qt, clientes) + venda por
    vendedor NA JANELA escolhida. {'serie': [{AnoMes, Venda, Lucro, Qt, Clientes}],
    'vendedores': [{CODUSUR, Venda, Qt}]}."""
    d0, _ = periodo_sql("12m")
    d0p, _ = periodo_sql(periodo)
    we = _abc_escopo(rbac, supervisores, vendedor, codcli=codcli)
    f = f"codprod = {int(codprod)} AND dtsaida >= %s{we}"
    with analytics_conn() as c:
        cur = c.cursor()
        cur.execute(f"""SELECT {_AM_FAT} am, {VB} v, {LUCRO} l, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) q,
                count(DISTINCT codcli) FILTER (WHERE codoper='S') cli
            FROM faturamento_vendas WHERE {f} GROUP BY 1 ORDER BY 1""", (d0,))
        serie = [{"AnoMes": int(am), "Venda": float(v), "Lucro": float(l), "Qt": float(q), "Clientes": int(cli or 0)}
                 for am, v, l, q, cli in cur.fetchall() if am is not None]
        cur.execute(f"""SELECT codusur, {VB} v, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) q
            FROM faturamento_vendas WHERE {f} GROUP BY codusur HAVING {VB} > 0""", (d0p,))
        vendedores = [{"CODUSUR": cu, "Venda": float(v), "Qt": float(q)}
                      for cu, v, q in cur.fetchall() if cu is not None]
        # top 10 clientes do item na janela (Sollis 09/12/2026) + quantos compraram ao todo
        cur.execute(f"""WITH x AS (SELECT codcli, {VB} v, coalesce(sum(qt) FILTER (WHERE codoper='S'),0) q,
                                     max(dtsaida) FILTER (WHERE codoper='S') ult
                                FROM faturamento_vendas WHERE {f} AND codcli IS NOT NULL GROUP BY codcli HAVING {VB} > 0)
            SELECT x.codcli, coalesce(nullif(trim(p.cliente), ''), 'Cliente ' || x.codcli), x.v, x.q, x.ult, count(*) OVER ()
              FROM x LEFT JOIN pcclient p ON p.codcli = x.codcli
             ORDER BY x.v DESC, x.codcli LIMIT 10""", (d0p,))
        clientes, n_cli = [], 0
        for cc, nome, v, q, ult, n in cur.fetchall():
            n_cli = int(n)
            clientes.append({"CODCLI": int(cc), "Cliente": nome, "Venda": float(v), "Qt": float(q),
                             "Ultima": ult.isoformat() if ult else None})
    return {"serie": serie, "vendedores": vendedores, "clientes": clientes, "n_clientes": n_cli}
