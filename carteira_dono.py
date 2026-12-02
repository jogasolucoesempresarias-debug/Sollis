"""Troca do vendedor (dono da carteira) feita na plataforma, por cima da planilha.

A carteira vem da aba "Clientes por Vendedor" da planilha (carga noturna). Aqui o admin/supervisor troca o
dono de um cliente sem esperar a planilha: a troca fica no banco do APP (`cliente_vendedor`, com histórico),
vale NA HORA na base analítica (pcclient e, com a régua "carteira", todas as vendas do cliente) e é
reaplicada pelas cargas. Quando a planilha passa a dizer o mesmo vendedor, a troca daqui deixa de ser
necessária e cai sozinha (como a correção de cadastro que o ERP já tem).
"""

DDL = """
CREATE TABLE IF NOT EXISTS cliente_vendedor (
    codcli       INTEGER PRIMARY KEY,
    codusur      INTEGER NOT NULL,
    antes        INTEGER,
    usuario_id   INTEGER,
    usuario_nome TEXT,
    motivo       TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cliente_vendedor_hist (
    id           SERIAL PRIMARY KEY,
    codcli       INTEGER NOT NULL,
    antes        INTEGER,
    depois       INTEGER,
    antes_nome   TEXT,
    depois_nome  TEXT,
    usuario_id   INTEGER,
    usuario_nome TEXT,
    motivo       TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_cliente_vendedor_hist ON cliente_vendedor_hist (codcli, em);
"""


def garantir_tabelas(app):
    with app.cursor() as cur:
        cur.execute(DDL)
    app.commit()


def regua(cur):
    """Régua do vendedor da última carga da planilha ('carteira' ou 'linha')."""
    cur.execute("SELECT to_regclass('public.carga_parametro')")
    if not cur.fetchone()[0]:
        return 'linha'
    cur.execute("SELECT valor FROM public.carga_parametro WHERE chave = 'regua_vendedor'")
    r = cur.fetchone()
    return r[0] if r else 'linha'


def _nomes(cur, codigos):
    cur.execute("SELECT codusur, nome FROM public.pcusuari WHERE codusur = ANY(%s)", (list(codigos),))
    return dict(cur.fetchall())


def aplicar(cur, trocas):
    """Grava as trocas {codcli: codusur} na base analítica (cursor dela). Com a régua 'carteira', as vendas
    do cliente acompanham o dono (é a mesma regra da carga)."""
    if not trocas:
        return 0
    com_vendas = regua(cur) == 'carteira'
    cur.execute("SELECT to_regclass('public.cliente_extra')")
    tem_extra = bool(cur.fetchone()[0])
    tabs = []
    for tab in ('faturamento_vendas', 'faturamento_devolucao', 'faturamento_devolucao_avulsa'):
        cur.execute("SELECT to_regclass(%s)", ('public.' + tab,))
        if cur.fetchone()[0]:
            tabs.append(tab)
    for codcli, codusur in trocas.items():
        cur.execute("UPDATE public.pcclient SET codusur1 = %s WHERE codcli = %s", (codusur, codcli))
        if tem_extra:
            cur.execute("UPDATE public.cliente_extra SET codusur1 = %s WHERE codcli = %s", (codusur, codcli))
        if com_vendas:
            for tab in tabs:
                cur.execute(f"""UPDATE public.{tab} SET codusur = %s,
                                codsupervisor = coalesce((SELECT codsupervisor FROM public.pcusuari WHERE codusur = %s), codsupervisor)
                                WHERE codcli = %s AND codusur IS DISTINCT FROM %s""", (codusur, codusur, codcli, codusur))
    return len(trocas)


def trocar(app, ana, codcli, codusur, usuario, motivo=None):
    """Troca o dono de `codcli` para `codusur`. Devolve {'antes', 'depois'} ou None se já era dele."""
    garantir_tabelas(app)
    codcli, codusur = int(codcli), int(codusur)
    with ana.cursor() as cur:
        cur.execute("SELECT 1 FROM public.pcusuari WHERE codusur = %s", (codusur,))
        if not cur.fetchone():
            raise ValueError('Vendedor não encontrado')
        cur.execute("SELECT codusur1 FROM public.pcclient WHERE codcli = %s", (codcli,))
        r = cur.fetchone()
        if not r:
            raise LookupError('Cliente não encontrado')
        antes = r[0]
        if antes == codusur:
            return None
        nomes = _nomes(cur, {antes, codusur} - {None})
        aplicar(cur, {codcli: codusur})
    with app.cursor() as cur:
        cur.execute("SELECT antes FROM cliente_vendedor WHERE codcli = %s", (codcli,))
        r = cur.fetchone()
        origem = r[0] if r else antes          # o vendedor da planilha (antes da primeira troca daqui)
        cur.execute("""INSERT INTO cliente_vendedor (codcli, codusur, antes, usuario_id, usuario_nome, motivo, em)
                       VALUES (%s,%s,%s,%s,%s,%s,NOW())
                       ON CONFLICT (codcli) DO UPDATE SET codusur = EXCLUDED.codusur, usuario_id = EXCLUDED.usuario_id,
                         usuario_nome = EXCLUDED.usuario_nome, motivo = EXCLUDED.motivo, em = NOW()""",
                    (codcli, codusur, origem, usuario.get('id'), usuario.get('nome'), (motivo or '').strip()[:300] or None))
        cur.execute("""INSERT INTO cliente_vendedor_hist (codcli, antes, depois, antes_nome, depois_nome, usuario_id,
                       usuario_nome, motivo) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (codcli, antes, codusur, nomes.get(antes), nomes.get(codusur), usuario.get('id'), usuario.get('nome'),
                     (motivo or '').strip()[:300] or None))
    ana.commit()
    app.commit()
    return {'antes': antes, 'depois': codusur}


def trocas(app):
    """{codcli: codusur} das trocas em vigor."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codcli, codusur FROM cliente_vendedor")
        return dict(cur.fetchall())


def reaplicar(app, ana, pode_cair=True):
    """Depois de uma carga: troca que a planilha já tem cai (fica no histórico); as outras são regravadas.
    `pode_cair` só na carga da PLANILHA (ela regrava o dono); a do Athenas não mexe no dono, então lá o
    "igual" é a própria troca e não pode derrubá-la. Devolve (reaplicadas, caíram)."""
    t = trocas(app)
    if not t:
        return 0, 0
    with ana.cursor() as cur:
        cur.execute("SELECT codcli, codusur1 FROM public.pcclient WHERE codcli = ANY(%s)", (list(t),))
        atual = dict(cur.fetchall())
        iguais = [cc for cc, cu in t.items() if atual.get(cc) == cu] if pode_cair else []
        manter = {cc: cu for cc, cu in t.items() if cc in atual and atual[cc] != cu}
        aplicar(cur, manter)
    with app.cursor() as cur:
        for cc in iguais:
            cur.execute("DELETE FROM cliente_vendedor WHERE codcli = %s", (cc,))
            cur.execute("""INSERT INTO cliente_vendedor_hist (codcli, antes, depois, usuario_nome, motivo)
                           VALUES (%s,%s,%s,'Carga da planilha','A planilha já tem este vendedor: a troca da plataforma não é mais necessária')""",
                        (cc, t[cc], t[cc]))
    ana.commit()
    app.commit()
    return len(manter), len(iguais)


def historico(app, codcli):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("""SELECT em, antes_nome, depois_nome, usuario_nome, motivo FROM cliente_vendedor_hist
                       WHERE codcli = %s ORDER BY em DESC, id DESC""", (codcli,))
        return [{'quando': e.isoformat(), 'antes': a, 'depois': d, 'usuario': u, 'motivo': m}
                for e, a, d, u, m in cur.fetchall()]


def em_vigor(app, codcli):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codusur, antes, usuario_nome, motivo, em FROM cliente_vendedor WHERE codcli = %s", (codcli,))
        r = cur.fetchone()
    if not r:
        return None
    return {'codusur': r[0], 'antes': r[1], 'usuario': r[2], 'motivo': r[3], 'em': r[4].isoformat()}
