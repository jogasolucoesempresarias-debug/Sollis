"""Regras por cliente feitas pelo admin na ficha do cliente (Cadastros) — Sollis, 11/12/2026.

Duas regras, guardadas no banco do APP (com histórico, aparecem no Registro) e aplicadas na base analítica
NA HORA e de novo depois de toda carga (`reaplicar`), seja qual for a fonte da venda (planilha ou ERP):

* **Empresa do grupo** (`cliente_regra_interno`): venda para este cliente é transferência entre a Sollis e
  a Active (regular estoque), não venda comercial. As linhas saem de `faturamento_vendas` para
  `faturamento_vendas_interna` (mesmas colunas) — saem de TODAS as telas de uma vez e voltam se a regra
  for desligada.
* **Vendedor por linha de produto** (`cliente_regra_divisao`): o cliente tem outro vendedor numa divisão
  (ex.: os ácidos com um vendedor, o resto com o dono da carteira). As vendas daquela divisão vão para esse
  vendedor; o dono do cliente (carteira, app) não muda. Desligar devolve as vendas ao dono (régua carteira).

A troca de dono do cliente (carteira_dono) regrava TODAS as vendas dele para o novo dono: quem troca chama
`reaplicar(..., codcli)` em seguida para a exceção por divisão continuar valendo.
"""

DDL = """
CREATE TABLE IF NOT EXISTS cliente_regra_interno (
    codcli       INTEGER PRIMARY KEY,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cliente_regra_divisao (
    codcli       INTEGER NOT NULL,
    codepto      INTEGER NOT NULL,
    codusur      INTEGER NOT NULL,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (codcli, codepto)
);
CREATE TABLE IF NOT EXISTS cliente_regra_hist (
    id           SERIAL PRIMARY KEY,
    codcli       INTEGER NOT NULL,
    regra        TEXT NOT NULL,
    antes        TEXT,
    depois       TEXT,
    usuario_id   INTEGER,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_cliente_regra_hist ON cliente_regra_hist (codcli, em);
"""

LADO = 'faturamento_vendas_interna'


def garantir_tabelas(app):
    with app.cursor() as cur:
        cur.execute(DDL)
    app.commit()


def regras(app, codcli=None):
    """{'internos': {codcli}, 'divisoes': {codcli: {codepto: codusur}}} — todas, ou de um cliente."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codcli FROM cliente_regra_interno WHERE %s::int IS NULL OR codcli = %s", (codcli, codcli))
        internos = {c for (c,) in cur.fetchall()}
        cur.execute("SELECT codcli, codepto, codusur FROM cliente_regra_divisao WHERE %s::int IS NULL OR codcli = %s",
                    (codcli, codcli))
        div = {}
        for cc, dp, cu in cur.fetchall():
            div.setdefault(cc, {})[dp] = cu
    return {'internos': internos, 'divisoes': div}


def historico(app, codcli):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("""SELECT regra, antes, depois, usuario_nome, em FROM cliente_regra_hist
                       WHERE codcli = %s ORDER BY em DESC, id DESC""", (codcli,))
        return [{'regra': r, 'antes': a, 'depois': d, 'usuario': u, 'quando': e.isoformat()}
                for r, a, d, u, e in cur.fetchall()]


# ───────────────────────── base analítica ─────────────────────────
def _colunas(cur, tab):
    cur.execute("""SELECT column_name FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position""", (tab,))
    return [c for (c,) in cur.fetchall()]


def _garantir_lado(cur):
    """Tabela das vendas internas com as MESMAS colunas da de vendas (a carga pode criar coluna nova)."""
    principal = _colunas(cur, 'faturamento_vendas')
    lado = _colunas(cur, LADO)
    if lado and set(principal) - set(lado):
        for c in [c for c in principal if c not in lado]:
            cur.execute("""SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a
                           WHERE a.attrelid = 'public.faturamento_vendas'::regclass AND a.attname = %s""", (c,))
            cur.execute(f'ALTER TABLE public.{LADO} ADD COLUMN "{c}" {cur.fetchone()[0]}')
    elif not lado:
        cur.execute(f"CREATE TABLE public.{LADO} (LIKE public.faturamento_vendas)")
    return [c for c in principal]


def mover_internos(cur, codclis, para_fora=True):
    """Tira (para_fora) ou devolve as vendas desses clientes. Devolve quantas linhas mudaram de tabela."""
    codclis = [int(c) for c in codclis]
    if not codclis:
        return 0
    cols = ', '.join(f'"{c}"' for c in _garantir_lado(cur))
    de, para = ('faturamento_vendas', LADO) if para_fora else (LADO, 'faturamento_vendas')
    cur.execute(f"INSERT INTO public.{para} ({cols}) SELECT {cols} FROM public.{de} WHERE codcli = ANY(%s)", (codclis,))
    n = cur.rowcount
    cur.execute(f"DELETE FROM public.{de} WHERE codcli = ANY(%s)", (codclis,))
    return n


def aplicar_divisao(cur, codcli, codepto, codusur=None, regua='carteira'):
    """Vendas do cliente naquela divisão para `codusur`; None = de volta ao dono (só na régua carteira:
    na régua por linha, quem desfaz é a próxima carga). Devolve as linhas mudadas."""
    if codusur is None:
        if regua != 'carteira':
            return 0
        cur.execute("SELECT codusur1 FROM public.pcclient WHERE codcli = %s", (codcli,))
        r = cur.fetchone()
        codusur = r[0] if r else None
        if codusur is None:
            return 0
    cur.execute("""UPDATE public.faturamento_vendas SET codusur = %s,
                     codsupervisor = coalesce((SELECT codsupervisor FROM public.pcusuari WHERE codusur = %s), codsupervisor)
                   WHERE codcli = %s AND codepto = %s AND codusur IS DISTINCT FROM %s""",
                (codusur, codusur, codcli, codepto, codusur))
    return cur.rowcount


def reaplicar(app, ana, codcli=None, depois_da_carga=False):
    """Põe as regras de novo na base analítica. `depois_da_carga=True` SÓ logo depois de uma carga que regravou
    faturamento_vendas inteira (as vendas internas voltaram para ela): a tabela do lado recomeça do zero. Fora
    disso (troca de dono de `codcli`, produto reclassificado) a tabela do lado NÃO é tocada — zerá-la sumiria com
    as vendas internas até a carga seguinte. `ana` = base analítica (faz commit). Devolve (linhas fora, por divisão)."""
    rg = regras(app, codcli)
    with ana.cursor() as cur:
        if depois_da_carga:
            _garantir_lado(cur)
            cur.execute(f"TRUNCATE public.{LADO}")
        fora = mover_internos(cur, rg['internos'])
        n = 0
        for cc, ds in rg['divisoes'].items():
            for dp, cu in ds.items():
                n += aplicar_divisao(cur, cc, dp, cu)
    ana.commit()
    return fora, n


# ───────────────────────── gravar (admin) ─────────────────────────
def _hist(cur, codcli, regra, antes, depois, usuario):
    cur.execute("""INSERT INTO cliente_regra_hist (codcli, regra, antes, depois, usuario_id, usuario_nome)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (codcli, regra, antes, depois, usuario.get('id'), usuario.get('nome')))


def marcar_interno(app, ana, codcli, ligado, usuario):
    """Liga/desliga "empresa do grupo". Devolve quantas linhas de venda mudaram (None = já estava assim)."""
    garantir_tabelas(app)
    codcli = int(codcli)
    atual = codcli in regras(app, codcli)['internos']
    if atual == bool(ligado):
        return None
    try:
        with app.cursor() as cur, ana.cursor() as ac:
            if ligado:
                cur.execute("INSERT INTO cliente_regra_interno (codcli, usuario_nome) VALUES (%s,%s)",
                            (codcli, usuario.get('nome')))
            else:
                cur.execute("DELETE FROM cliente_regra_interno WHERE codcli = %s", (codcli,))
            _hist(cur, codcli, 'Empresa do grupo (não é venda)', 'sim' if atual else 'não',
                  'sim' if ligado else 'não', usuario)
            n = mover_internos(ac, [codcli], para_fora=bool(ligado))
        ana.commit()
        app.commit()
    except Exception:
        ana.rollback()
        app.rollback()
        raise
    return n


def definir_divisao(app, ana, codcli, codepto, codusur, usuario, nomes=None, regua='carteira'):
    """Vendedor da divisão `codepto` deste cliente (`codusur` None = volta ao dono da carteira).
    `nomes` {codusur: nome} e {('d', codepto): nome da divisão} para o histórico."""
    garantir_tabelas(app)
    codcli, codepto = int(codcli), int(codepto)
    codusur = int(codusur) if codusur not in (None, '') else None
    nomes = nomes or {}
    antes = regras(app, codcli)['divisoes'].get(codcli, {}).get(codepto)
    if antes == codusur:
        return None
    dnome = nomes.get(('d', codepto)) or f'divisão {codepto}'
    nome = lambda cu: 'dono da carteira' if cu is None else (nomes.get(cu) or f'vendedor {cu}')   # noqa: E731
    try:
        with app.cursor() as cur, ana.cursor() as ac:
            if codusur is None:
                cur.execute("DELETE FROM cliente_regra_divisao WHERE codcli = %s AND codepto = %s", (codcli, codepto))
            else:
                cur.execute("""INSERT INTO cliente_regra_divisao (codcli, codepto, codusur, usuario_nome) VALUES (%s,%s,%s,%s)
                               ON CONFLICT (codcli, codepto) DO UPDATE SET codusur = EXCLUDED.codusur,
                                 usuario_nome = EXCLUDED.usuario_nome, em = NOW()""",
                            (codcli, codepto, codusur, usuario.get('nome')))
            _hist(cur, codcli, f'Vendedor de {dnome}', nome(antes), nome(codusur), usuario)
            n = aplicar_divisao(ac, codcli, codepto, codusur, regua)
        ana.commit()
        app.commit()
    except Exception:
        ana.rollback()
        app.rollback()
        raise
    return n
