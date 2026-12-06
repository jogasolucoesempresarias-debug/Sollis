"""Pedido do app do vendedor: cálculo de preço (puro) e gravação no banco do app.

O preço é SEMPRE recalculado aqui no servidor, a partir da tabela; da tela só vêm o produto, a
quantidade, o tipo de preço escolhido (varejo/atacado) e, se o vendedor mudou, o preço unitário.

Regras (cadastradas em `preco_tabela` + configuração, nada fixo por cliente):
- preço de referência do item = atacado (se escolhido e existir) senão varejo da tabela; produto fora
  da tabela usa o último preço pago pelo cliente, senão o último preço praticado na empresa;
- o vendedor pode mudar o preço; abaixo da referência vira "desconto concedido" (aparece em destaque);
- à vista: desconto percentual sobre os itens (padrão 5%);
- IPI do produto (percentual) somado por fora.
"""
import json
import uuid as _uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

STATUS = ('a_faturar', 'em_faturamento', 'faturado', 'parcial', 'cancelado')
ROTULO_STATUS = {'a_faturar': 'A faturar', 'em_faturamento': 'Em faturamento', 'faturado': 'Faturado',
                 'parcial': 'Faturado parcial', 'cancelado': 'Cancelado'}
# Ciclo do pedido (quem pode o quê):
#   a_faturar       vendedor edita/cancela · faturamento inicia, fatura ou cancela
#   em_faturamento  a nota está sendo emitida: vendedor só PEDE alteração · faturamento fatura ou devolve
#   parcial         faturamento fatura o restante (nova NF) ou cancela o faturamento
#   faturado        faturamento cancela o faturamento (NF cancelada) → volta para A faturar
#   cancelado       faturamento reativa
# Autorização de preço: item abaixo do LIMITE DE COMISSÃO da tabela (última coluna da tabela da Sollis) só
# vende com autorização da diretoria. O pedido entra com autorizacao='pendente' e ninguém inicia nem fatura
# até um administrador autorizar (fica no histórico). Editar recalcula: se ainda estiver abaixo, pede de novo.
ABERTOS = ('a_faturar', 'em_faturamento')

DDL = """
CREATE TABLE IF NOT EXISTS preco_tabela (
    codprod      INTEGER PRIMARY KEY,
    descricao    TEXT NOT NULL,
    grupo        TEXT,
    varejo       NUMERIC(14,4),
    atacado      NUMERIC(14,4),
    ipi_pct      NUMERIC(6,3) DEFAULT 0,
    regra_atacado TEXT,
    col_extra    NUMERIC(14,4),
    meta         NUMERIC(14,3),
    ativo        BOOLEAN DEFAULT true,
    atualizado_em TIMESTAMPTZ DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS pedido (
    id              SERIAL PRIMARY KEY,
    uuid            TEXT UNIQUE NOT NULL,
    empresa         SMALLINT NOT NULL DEFAULT 1,
    codcli          INTEGER,
    cliente_nome    TEXT NOT NULL,
    cliente_novo    JSONB,
    codusur         INTEGER,
    vendedor_nome   TEXT,
    usuario_id      INTEGER,
    prazo           TEXT,
    a_vista         BOOLEAN DEFAULT false,
    observacao      TEXT,
    subtotal        NUMERIC(14,2) NOT NULL DEFAULT 0,
    desconto_avista NUMERIC(14,2) NOT NULL DEFAULT 0,
    ipi             NUMERIC(14,2) NOT NULL DEFAULT 0,
    total           NUMERIC(14,2) NOT NULL DEFAULT 0,
    desconto_tabela NUMERIC(14,2) NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'a_faturar',
    nf              TEXT,
    faturado_em     TIMESTAMPTZ,
    cancel_motivo   TEXT,
    criado_em       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    atualizado_em   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_pedido_status ON pedido (status, criado_em);
CREATE INDEX IF NOT EXISTS ix_pedido_codusur ON pedido (codusur, criado_em);
CREATE INDEX IF NOT EXISTS ix_pedido_codcli ON pedido (codcli, criado_em);
CREATE TABLE IF NOT EXISTS pedido_item (
    id            SERIAL PRIMARY KEY,
    pedido_id     INTEGER NOT NULL REFERENCES pedido(id) ON DELETE CASCADE,
    ordem         INTEGER NOT NULL,
    codprod       INTEGER,
    descricao     TEXT NOT NULL,
    unidade       TEXT,
    qtd           NUMERIC(14,3) NOT NULL,
    tipo_preco    TEXT,
    preco_ref     NUMERIC(14,4),
    preco_unit    NUMERIC(14,4) NOT NULL,
    ipi_pct       NUMERIC(6,3) DEFAULT 0,
    total         NUMERIC(14,2) NOT NULL,
    qtd_faturada  NUMERIC(14,3)
);
CREATE INDEX IF NOT EXISTS ix_pedido_item_pedido ON pedido_item (pedido_id);
CREATE TABLE IF NOT EXISTS pedido_evento (
    id           SERIAL PRIMARY KEY,
    pedido_id    INTEGER NOT NULL REFERENCES pedido(id) ON DELETE CASCADE,
    quando       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    usuario_id   INTEGER,
    usuario_nome TEXT,
    evento       TEXT NOT NULL,
    detalhe      JSONB
);
CREATE INDEX IF NOT EXISTS ix_pedido_evento_pedido ON pedido_evento (pedido_id, quando);
ALTER TABLE pedido ADD COLUMN IF NOT EXISTS solicitacao TEXT;   -- pedido de alteração do vendedor em aberto
-- preço abaixo do limite de comissão da tabela: NULL · 'pendente' (trava o faturamento) · 'autorizada'
ALTER TABLE pedido ADD COLUMN IF NOT EXISTS autorizacao TEXT;
"""


def _d(v):
    if v is None:
        return None
    try:
        return Decimal(str(v).replace(',', '.')) if isinstance(v, str) else Decimal(str(v))
    except InvalidOperation:
        raise ValueError(f'Número inválido: {v}')


def _r2(v):
    return Decimal(v).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


# ───────────────────────── cálculo (puro) ─────────────────────────

def preco_referencia(tabela_item, tipo, ultimo_cliente=None, ultimo_geral=None):
    """(preço de referência, tipo efetivo). `tabela_item` = linha de preco_tabela ou None."""
    if tabela_item:
        if tipo == 'atacado' and tabela_item.get('atacado'):
            return _d(tabela_item['atacado']), 'atacado'
        if tabela_item.get('varejo'):
            return _d(tabela_item['varejo']), 'varejo'
    if ultimo_cliente:
        return _d(ultimo_cliente), 'ultimo_cliente'
    if ultimo_geral:
        return _d(ultimo_geral), 'ultimo_geral'
    return None, 'livre'


def calcular(itens, a_vista=False, desconto_avista_pct=5.0):
    """Recalcula o pedido. Cada item: {qtd, preco_ref, preco_unit (ou None = usa a ref), ipi_pct}.
    Devolve (itens com total/desconto, totais). Levanta ValueError em item inválido."""
    saida, subtotal, ipi, desc_tab = [], Decimal(0), Decimal(0), Decimal(0)
    for i, it in enumerate(itens, start=1):
        qtd = _d(it.get('qtd'))
        if qtd is None or qtd <= 0:
            raise ValueError(f'item {i}: quantidade inválida')
        ref = _d(it.get('preco_ref'))
        unit = _d(it.get('preco_unit')) if it.get('preco_unit') not in (None, '') else ref
        if unit is None or unit <= 0:
            raise ValueError(f'item {i}: informe o preço')
        total = _r2(qtd * unit)
        ipi_pct = _d(it.get('ipi_pct') or 0)
        subtotal += total
        ipi += total * ipi_pct / 100
        desconto = Decimal(0)
        if ref and unit < ref:
            desconto = _r2((ref - unit) * qtd)
            desc_tab += desconto
        saida.append({**it, 'qtd': qtd, 'preco_ref': ref, 'preco_unit': unit, 'ipi_pct': ipi_pct,
                      'total': total, 'desconto': desconto,
                      'desconto_pct': float(round((1 - unit / ref) * 100, 2)) if ref and unit < ref else 0.0})
    desc_av = _r2(subtotal * _d(desconto_avista_pct) / 100) if a_vista else Decimal(0)
    # IPI sobre o valor dos itens já com o desconto à vista (o desconto é comercial, na nota)
    fator = (subtotal - desc_av) / subtotal if subtotal else Decimal(1)
    ipi = _r2(ipi * fator)
    totais = {'subtotal': _r2(subtotal), 'desconto_avista': desc_av, 'ipi': ipi,
              'total': _r2(subtotal - desc_av + ipi), 'desconto_tabela': _r2(desc_tab)}
    return saida, totais


# ───────────────────────── banco de vendas (analítico) ─────────────────────────

def catalogo(aconn, tabela):
    """Produtos vendáveis: os do cadastro (com venda) + os da tabela de preços que nunca venderam.
    Cada um com unidade, grupo, preço de tabela e o último preço praticado na empresa."""
    with aconn.cursor() as cur:
        cur.execute("""
            WITH ult AS (
                SELECT DISTINCT ON (codprod) codprod, vlvenda / NULLIF(qt, 0) AS preco, dtsaida
                FROM faturamento_vendas WHERE codoper = 'S' AND qt > 0
                ORDER BY codprod, dtsaida DESC, numtransvenda DESC)
            SELECT p.codprod, p.descricao, p.embalagem, d.descricao, u.preco, u.dtsaida
            FROM pcprodut p LEFT JOIN pcdepto d ON d.codepto = p.codepto LEFT JOIN ult u ON u.codprod = p.codprod""")
        prods = {}
        for cod, desc, un, grupo, preco, dt in cur.fetchall():
            prods[cod] = {'codprod': cod, 'descricao': desc, 'unidade': un, 'grupo': grupo,
                          'ultimo_preco': float(preco) if preco else None, 'ultima_venda': dt.isoformat() if dt else None}
    for cod, t in tabela.items():
        p = prods.setdefault(cod, {'codprod': cod, 'descricao': t['descricao'], 'unidade': None,
                                   'grupo': t.get('grupo'), 'ultimo_preco': None, 'ultima_venda': None})
        p.update(varejo=float(t['varejo']) if t.get('varejo') else None,
                 atacado=float(t['atacado']) if t.get('atacado') else None,
                 ipi_pct=float(t.get('ipi_pct') or 0), regra_atacado=t.get('regra_atacado'),
                 limite=float(t['limite']) if t.get('limite') else None,   # limite de comissão (preço mínimo)
                 grupo_tabela=t.get('grupo'), na_tabela=True)
    for p in prods.values():
        p.setdefault('na_tabela', False)
        p.setdefault('ipi_pct', 0.0)
    return sorted(prods.values(), key=lambda p: (not p['na_tabela'], (p['descricao'] or '').lower()))


MIN_REPOSICOES = 3      # abaixo disso o produto é "esporádico" (sem ritmo confiável)
JANELA_RITMO_DIAS = 365  # o ritmo do produto olha só o último ano (o costume muda)

# Situação do produto pela razão dias desde a última reposição ÷ ritmo — a MESMA régua do cliente
# na Carteira (rfm.status_regua_personalizada): <1 no prazo · 1–2 no ponto · 2–3 atrasado · ≥3 parou.
SITUACOES = ('no_ponto', 'atrasado', 'no_prazo', 'esporadico', 'parou')


def situacao_produto(dias, ritmo):
    if not ritmo:
        return 'esporadico'
    razao = dias / ritmo
    if razao < 1:
        return 'no_prazo'
    if razao < 2:
        return 'no_ponto'
    if razao < 3:
        return 'atrasado'
    return 'parou'


# Radar de produtos: o cliente ainda compra AQUELE produto? Mesma régua do app (dias ÷ ritmo do cliente):
# comprando até 2× o ritmo (no prazo + no ponto), atrasado de 2× a 3×, parou a partir de 3×. Sem ritmo
# (menos de 3 reposições no ano), a janela do Radar faz o papel do ciclo: comprando até 1 janela,
# atrasado até 2, parou depois. Antes eram janelas fixas (parou ≥ 60 d, perdido ≥ 120 d) sem olhar o
# ciclo de ninguém — clientes com 92 e 105 dias caíam em "parou" e com 169 em "perdido".
RADAR_SITUACOES = ('ativo', 'atrasado', 'parou')


def situacao_radar(datas, hoje, janela=60):
    """(situação, dias sem comprar, ritmo) do cliente para um produto. `datas` = dias em que comprou."""
    datas = [d for d in (datas or []) if d]
    if not datas:
        return 'parou', None, None
    dias = max(0, (hoje - max(datas)).days)
    ritmo = ritmo_produto(datas, hoje)
    if ritmo:   # mesmos cortes de situacao_produto: razão < 2 ativo · < 3 atrasado · ≥ 3 parou
        razao = dias / ritmo
        return ('ativo' if razao < 2 else 'atrasado' if razao < 3 else 'parou'), dias, ritmo
    if dias <= janela:
        return 'ativo', dias, None
    return ('atrasado' if dias <= 2 * janela else 'parou'), dias, None


def ritmo_produto(datas, hoje):
    """Mediana dos intervalos entre reposições do último ano (notas a até 3 dias juntas), com no
    mínimo MIN_REPOSICOES reposições; senão None (esporádico)."""
    from statistics import median
    from rfm import juntar_reposicoes
    rep = [d for d in juntar_reposicoes(datas) if (hoje - d).days <= JANELA_RITMO_DIAS]
    if len(rep) < MIN_REPOSICOES:
        return None
    return max(7, round(median((rep[i + 1] - rep[i]).days for i in range(len(rep) - 1))))


def sugestoes(aconn, codcli, pedidos_app=None, hoje=None):
    """O que o cliente compra, produto a produto: última compra (data, preço, quantidade), ritmo de
    reposição (`ritmo_dias`, mediana do último ano) e a situação pela régua da Carteira.
    `pedidos_app` = {codprod: data} de pedidos do app ainda não refletidos na base de vendas: contam
    como reposição (o produto já pedido não volta a ser sugerido). A lista sai na ordem de uso:
    no ponto e atrasados primeiro (com a última quantidade), depois no prazo / esporádicos, e os que
    pararam por último (a tela os mostra numa seção de recuperação)."""
    from datetime import date as _date
    pedidos_app = pedidos_app or {}
    with aconn.cursor() as cur:
        cur.execute("SELECT max(dtsaida) FROM faturamento_vendas")
        ref = hoje or cur.fetchone()[0] or _date.today()
        cur.execute("""
            SELECT f.codprod, p.descricao, p.embalagem, f.dtsaida, sum(f.qt), sum(f.vlvenda)
            FROM faturamento_vendas f LEFT JOIN pcprodut p USING (codprod)
            WHERE f.codoper = 'S' AND f.codcli = %s AND f.qt > 0
            GROUP BY f.codprod, p.descricao, p.embalagem, f.dtsaida ORDER BY f.codprod, f.dtsaida""", (codcli,))
        por_prod = {}
        for cod, desc, un, dt, qt, venda in cur.fetchall():
            p = por_prod.setdefault(cod, {'codprod': cod, 'descricao': desc, 'unidade': un, 'datas': [], 'ult': None,
                                          'venda_12m': 0.0})
            p['datas'].append(dt)
            p['ult'] = (dt, qt, venda)
            if (ref - dt).days <= 365:
                p['venda_12m'] += float(venda or 0)
    out = []
    for p in por_prod.values():
        dt, qt, venda = p['ult']
        datas = list(p['datas'])
        pedido_em = pedidos_app.get(p['codprod'])
        if pedido_em and pedido_em > dt:
            datas.append(pedido_em)
        ultima = max(datas)
        ritmo = ritmo_produto(datas, ref)
        dias = (ref - ultima).days
        sit = situacao_produto(max(dias, 0), ritmo)
        out.append({'codprod': p['codprod'], 'descricao': p['descricao'], 'unidade': p['unidade'],
                    'ultima_compra': dt.isoformat(), 'ultima_qtd': float(qt),
                    'ultimo_preco': float(venda / qt) if qt else None,
                    'compras': len(datas), 'venda_12m': round(p['venda_12m'], 2), 'dias': (ref - dt).days,
                    'ritmo_dias': ritmo, 'situacao': sit, 'parou': sit == 'parou',
                    'sugerir': sit in ('no_ponto', 'atrasado'), 'pedido_app': pedido_em.isoformat() if pedido_em else None})
    ordem = {s: i for i, s in enumerate(SITUACOES)}
    out.sort(key=lambda s: (ordem[s['situacao']], -s['venda_12m'], s['descricao'] or ''))
    return out


# ───────────────────────── banco do app ─────────────────────────

_PRONTO = False


def garantir_tabelas(conn):
    """DDL uma vez por processo (DDL em laço trava o banco)."""
    global _PRONTO
    if _PRONTO:
        return
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute(DDL)
    conn.commit()
    _PRONTO = True


def tabela_precos(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT codprod, descricao, grupo, varejo, atacado, ipi_pct, regra_atacado, col_extra AS limite "
                    "FROM preco_tabela WHERE ativo")
        cols = [c[0] for c in cur.description]
        return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def abaixo_do_limite(itens, tabela):
    """Itens com preço abaixo do limite de comissão da tabela: [{descricao, preco_unit, limite}]."""
    out = []
    for it in itens:
        lim = (tabela.get(it.get('codprod')) or {}).get('limite')
        pu = it.get('preco_unit') if it.get('preco_unit') is not None else it.get('preco_ref')
        if lim and pu is not None and _d(pu) < _d(lim):
            out.append({'descricao': it.get('descricao'), 'preco_unit': float(_d(pu)), 'limite': float(_d(lim))})
    return out


def gravar(conn, cab, itens, totais, usuario):
    """Grava o pedido (idempotente pelo uuid: reenvio da fila devolve o mesmo pedido)."""
    u = cab.get('uuid') or str(_uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM pedido WHERE uuid = %s", (u,))
        r = cur.fetchone()
        if r:
            return r[0], False
        cur.execute("""INSERT INTO pedido (uuid, empresa, codcli, cliente_nome, cliente_novo, codusur,
                       vendedor_nome, usuario_id, prazo, a_vista, observacao, subtotal, desconto_avista,
                       ipi, total, desconto_tabela, autorizacao)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (u, cab['empresa'], cab.get('codcli'), cab['cliente_nome'],
                     json.dumps(cab['cliente_novo'], ensure_ascii=False) if cab.get('cliente_novo') else None,
                     cab.get('codusur'), cab.get('vendedor_nome'), usuario.get('id'), cab.get('prazo'),
                     bool(cab.get('a_vista')), cab.get('observacao'), totais['subtotal'],
                     totais['desconto_avista'], totais['ipi'], totais['total'], totais['desconto_tabela'],
                     'pendente' if cab.get('abaixo_limite') else None))
        pid = cur.fetchone()[0]
        cur.executemany("""INSERT INTO pedido_item (pedido_id, ordem, codprod, descricao, unidade, qtd,
                           tipo_preco, preco_ref, preco_unit, ipi_pct, total)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        [(pid, n, it.get('codprod'), it['descricao'], it.get('unidade'), it['qtd'],
                          it.get('tipo_preco'), it.get('preco_ref'), it['preco_unit'], it['ipi_pct'], it['total'])
                         for n, it in enumerate(itens, start=1)])
        cur.execute("INSERT INTO pedido_evento (pedido_id, usuario_id, usuario_nome, evento, detalhe) "
                    "VALUES (%s,%s,%s,'enviado',%s)",
                    (pid, usuario.get('id'), usuario.get('nome'), json.dumps({'total': str(totais['total'])})))
        if cab.get('abaixo_limite'):
            _evento(cur, pid, usuario, 'autorizacao_pedida', {'itens': cab['abaixo_limite']})
    conn.commit()
    return pid, True


def _linha(cur, r):
    d = dict(zip([c[0] for c in cur.description], r))
    for k, v in d.items():
        if isinstance(v, Decimal):
            d[k] = float(v)
        elif hasattr(v, 'isoformat'):
            d[k] = v.isoformat()
    return d


def listar(conn, codusur=None, status=None, codcli=None, limite=200):
    where, args = [], []
    if codusur is not None:
        where.append("codusur = %s"); args.append(codusur)
    if status:
        where.append("status = ANY(%s)"); args.append(list(status))
    if codcli is not None:
        where.append("codcli = %s"); args.append(codcli)
    sql = ("SELECT id, empresa, codcli, cliente_nome, codusur, vendedor_nome, prazo, a_vista, subtotal, total, "
           "desconto_tabela, status, nf, solicitacao, autorizacao, criado_em, faturado_em, "
           "(SELECT count(*) FROM pedido_item i WHERE i.pedido_id = pedido.id) AS itens FROM pedido"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY criado_em DESC LIMIT %s")
    with conn.cursor() as cur:
        cur.execute(sql, args + [limite])
        rows = [_linha(cur, r) for r in cur.fetchall()]
    for r in rows:
        r['status_rotulo'] = ROTULO_STATUS.get(r['status'], r['status'])
    return rows


def _nf_limpa(nf):
    """Número da NF como o faturamento digitou, sem espaços; vários números separados por vírgula."""
    partes = [p.strip().upper().replace(' ', '') for p in str(nf or '').replace(';', ',').split(',')]
    partes = [p for p in partes if p]
    if not partes:
        raise ValueError('Informe o número da nota fiscal')
    for p in partes:
        if len(p) > 20:
            raise ValueError(f'Número de nota inválido: {p}')
    return ', '.join(partes)


def _evento(cur, pid, usuario, evento, detalhe):
    cur.execute("INSERT INTO pedido_evento (pedido_id, usuario_id, usuario_nome, evento, detalhe) "
                "VALUES (%s,%s,%s,%s,%s)",
                (pid, usuario.get('id'), usuario.get('nome'), evento, json.dumps(detalhe, ensure_ascii=False)))


class PedidoAlterado(ValueError):
    """O pedido mudou depois que a pessoa abriu a tela (ex.: o vendedor editou enquanto a nota era emitida)."""


def _travar(cur, pid, permitidos, acao, versao=None):
    """Trava a linha do pedido e confere a situação. `versao` = o `atualizado_em` que a tela tinha quando abriu:
    se o pedido mudou desde então, recusa (PedidoAlterado) — ninguém fatura uma versão que não viu."""
    cur.execute("SELECT status, nf, atualizado_em FROM pedido WHERE id = %s FOR UPDATE", (pid,))
    r = cur.fetchone()
    if not r:
        raise LookupError('Pedido não encontrado')
    if versao and r[2] and r[2].isoformat() != versao:
        cur.execute("SELECT quando, usuario_nome, evento FROM pedido_evento WHERE pedido_id = %s ORDER BY quando DESC LIMIT 1", (pid,))
        ev = cur.fetchone()
        quem = f" por {ev[1]}" if ev and ev[1] else ''
        hora = ev[0].astimezone().strftime('%H:%M') if ev else ''
        raise PedidoAlterado(f"O pedido foi alterado{quem}{' às ' + hora if hora else ''}, depois que você abriu. "
                             "Confira itens e total (a tela foi atualizada) antes de continuar.")
    if r[0] not in permitidos:
        raise ValueError(f"Não dá para {acao}: o pedido está {ROTULO_STATUS.get(r[0], r[0]).lower()}")
    return r[0], r[1]


def _exigir_autorizacao(cur, pid, acao):
    cur.execute("SELECT autorizacao FROM pedido WHERE id = %s", (pid,))
    r = cur.fetchone()
    if r and r[0] == 'pendente':
        raise ValueError(f"Não dá para {acao}: há preço abaixo do limite de comissão e falta a autorização "
                         "de um administrador")


def autorizar(conn, pid, usuario, obs=None):
    """Administrador autoriza o preço abaixo do limite: o pedido segue para o faturamento."""
    with conn.cursor() as cur:
        _travar(cur, pid, ABERTOS, 'autorizar')
        cur.execute("SELECT autorizacao FROM pedido WHERE id = %s", (pid,))
        if cur.fetchone()[0] != 'pendente':
            raise ValueError('Este pedido não está aguardando autorização')
        cur.execute("UPDATE pedido SET autorizacao = 'autorizada', atualizado_em = NOW() WHERE id = %s", (pid,))
        _evento(cur, pid, usuario, 'preco_autorizado', {'obs': (obs or '').strip()[:300] or None})
    conn.commit()


def faturar(conn, pid, nf, usuario, qtds=None, versao=None):
    """Registra a nota. Em aberto: `qtds` = {item_id: qtd faturada} (sem ele = tudo). Parcial: é o
    complemento — `qtds` = quantidade desta NOVA nota (sem ele = o que falta); a NF se soma às anteriores.
    Tudo faturado → Faturado; senão Faturado parcial."""
    nf = _nf_limpa(nf)
    with conn.cursor() as cur:
        st, nf_antes = _travar(cur, pid, ABERTOS + ('parcial',), 'faturar', versao)
        _exigir_autorizacao(cur, pid, 'faturar')
        complemento = st == 'parcial'
        cur.execute("SELECT id, qtd, coalesce(qtd_faturada, 0) FROM pedido_item WHERE pedido_id = %s ORDER BY ordem", (pid,))
        itens = cur.fetchall()
        qtds = {int(k): v for k, v in (qtds or {}).items()}
        algum, completo = False, True
        for iid, qtd, ja in itens:
            falta = qtd - (ja if complemento else 0)
            q = _d(qtds.get(iid, falta))
            if q is None or q < 0:
                raise ValueError('Quantidade faturada inválida')
            if q > falta:
                raise ValueError('Quantidade faturada maior que a do pedido' + (' (já faturado antes)' if complemento else ''))
            total_item = (ja if complemento else 0) + q
            algum = algum or q > 0
            completo = completo and total_item >= qtd
            cur.execute("UPDATE pedido_item SET qtd_faturada = %s WHERE id = %s", (total_item, iid))
        if itens and not algum:
            raise ValueError('Nenhum item faturado' + ('' if complemento else ': para não faturar, cancele o pedido'))
        status = 'faturado' if completo else 'parcial'
        nf_final = ', '.join(x for x in (nf_antes, nf) if x) if complemento else nf
        # o pedido de alteração do vendedor NÃO some ao faturar: quem resolve é o faturamento, explicitamente
        cur.execute("UPDATE pedido SET status = %s, nf = %s, faturado_em = NOW(), atualizado_em = NOW() "
                    "WHERE id = %s", (status, nf_final, pid))
        _evento(cur, pid, usuario, 'complemento' if complemento else ('faturado' if completo else 'faturado_parcial'),
                {'nf': nf, 'status': status})
    conn.commit()
    return status


def iniciar_faturamento(conn, pid, usuario, versao=None):
    """O faturamento pegou o pedido para emitir a nota: o vendedor não edita mais (só pede alteração)."""
    with conn.cursor() as cur:
        _travar(cur, pid, ('a_faturar',), 'iniciar o faturamento', versao)
        _exigir_autorizacao(cur, pid, 'iniciar o faturamento')
        cur.execute("UPDATE pedido SET status = 'em_faturamento', atualizado_em = NOW() WHERE id = %s", (pid,))
        _evento(cur, pid, usuario, 'em_faturamento', {})
    conn.commit()


def devolver_para_fila(conn, pid, usuario):
    with conn.cursor() as cur:
        _travar(cur, pid, ('em_faturamento',), 'devolver para a fila')
        cur.execute("UPDATE pedido SET status = 'a_faturar', atualizado_em = NOW() WHERE id = %s", (pid,))
        _evento(cur, pid, usuario, 'devolvido_fila', {})
    conn.commit()


def cancelar(conn, pid, motivo, usuario, por_vendedor=False, versao=None):
    """Cancela o pedido EM ABERTO (o vendedor só enquanto está A faturar)."""
    motivo = (motivo or '').strip()
    if not motivo:
        raise ValueError('Informe o motivo do cancelamento')
    with conn.cursor() as cur:
        _travar(cur, pid, ('a_faturar',) if por_vendedor else ABERTOS, 'cancelar', versao)
        cur.execute("UPDATE pedido SET status = 'cancelado', cancel_motivo = %s, solicitacao = NULL, atualizado_em = NOW() "
                    "WHERE id = %s", (motivo[:500], pid))
        _evento(cur, pid, usuario, 'cancelado_vendedor' if por_vendedor else 'cancelado', {'motivo': motivo[:500]})
    conn.commit()


def cancelar_faturamento(conn, pid, motivo, usuario, versao=None):
    """NF cancelada (faltou item, erro de valor…): o pedido volta para A faturar, sem NF nem quantidades,
    e pode ser editado e faturado de novo. A NF cancelada fica no histórico."""
    motivo = (motivo or '').strip()
    if not motivo:
        raise ValueError('Informe o motivo (ex.: NF 13350 cancelada — faltou item)')
    with conn.cursor() as cur:
        st, nf = _travar(cur, pid, ('faturado', 'parcial'), 'cancelar o faturamento', versao)
        cur.execute("UPDATE pedido SET status = 'a_faturar', nf = NULL, faturado_em = NULL, atualizado_em = NOW() "
                    "WHERE id = %s", (pid,))
        cur.execute("UPDATE pedido_item SET qtd_faturada = NULL WHERE pedido_id = %s", (pid,))
        _evento(cur, pid, usuario, 'faturamento_cancelado', {'nf_cancelada': nf, 'estava': st, 'motivo': motivo[:500]})
    conn.commit()


def reativar(conn, pid, usuario):
    """Pedido cancelado por engano volta para A faturar."""
    with conn.cursor() as cur:
        _travar(cur, pid, ('cancelado',), 'reativar')
        cur.execute("UPDATE pedido SET status = 'a_faturar', cancel_motivo = NULL, atualizado_em = NOW() WHERE id = %s", (pid,))
        _evento(cur, pid, usuario, 'reativado', {})
    conn.commit()


def reabrir(conn, pid, usuario):
    """Compatibilidade: faturado/parcial → cancelar faturamento; cancelado → reativar."""
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM pedido WHERE id = %s", (pid,))
        r = cur.fetchone()
    if not r:
        raise LookupError('Pedido não encontrado')
    if r[0] == 'cancelado':
        return reativar(conn, pid, usuario)
    return cancelar_faturamento(conn, pid, 'reaberto', usuario)


def editar(conn, pid, cab, itens, totais, usuario):
    """O vendedor alterou o pedido ainda A faturar: troca itens e condições; o histórico guarda o antes."""
    with conn.cursor() as cur:
        _travar(cur, pid, ('a_faturar',), 'editar (o faturamento já pegou o pedido — peça a alteração a ele)')
        cur.execute("SELECT total, prazo, (SELECT count(*) FROM pedido_item WHERE pedido_id = %s) FROM pedido WHERE id = %s",
                    (pid, pid))
        tot_antes, prazo_antes, n_antes = cur.fetchone()
        cur.execute("""UPDATE pedido SET empresa = %s, prazo = %s, a_vista = %s, observacao = %s, subtotal = %s,
                       desconto_avista = %s, ipi = %s, total = %s, desconto_tabela = %s, autorizacao = %s,
                       atualizado_em = NOW() WHERE id = %s""",
                    (cab['empresa'], cab.get('prazo'), bool(cab.get('a_vista')), cab.get('observacao'), totais['subtotal'],
                     totais['desconto_avista'], totais['ipi'], totais['total'], totais['desconto_tabela'],
                     'pendente' if cab.get('abaixo_limite') else None, pid))
        cur.execute("DELETE FROM pedido_item WHERE pedido_id = %s", (pid,))
        cur.executemany("""INSERT INTO pedido_item (pedido_id, ordem, codprod, descricao, unidade, qtd, tipo_preco, preco_ref,
                           preco_unit, ipi_pct, total) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        [(pid, n, it.get('codprod'), it['descricao'], it.get('unidade'), it['qtd'], it.get('tipo_preco'),
                          it.get('preco_ref'), it['preco_unit'], it['ipi_pct'], it['total']) for n, it in enumerate(itens, start=1)])
        _evento(cur, pid, usuario, 'editado', {'total_antes': str(tot_antes), 'total': str(totais['total']),
                                               'itens_antes': n_antes, 'itens': len(itens),
                                               'prazo_antes': prazo_antes, 'prazo': cab.get('prazo')})
        if cab.get('abaixo_limite'):   # mudou o pedido: a autorização anterior não vale para os preços novos
            _evento(cur, pid, usuario, 'autorizacao_pedida', {'itens': cab['abaixo_limite']})
    conn.commit()


def solicitar_alteracao(conn, pid, mensagem, usuario):
    """Pedido já com o faturamento (em faturamento/faturado/parcial): o vendedor pede a mudança; a fila marca."""
    mensagem = (mensagem or '').strip()
    if not mensagem:
        raise ValueError('Escreva o que precisa mudar')
    with conn.cursor() as cur:
        _travar(cur, pid, ('em_faturamento', 'faturado', 'parcial'), 'pedir alteração')
        cur.execute("UPDATE pedido SET solicitacao = %s, atualizado_em = NOW() WHERE id = %s", (mensagem[:500], pid))
        _evento(cur, pid, usuario, 'alteracao_solicitada', {'mensagem': mensagem[:500]})
    conn.commit()


def resolver_solicitacao(conn, pid, usuario, resposta=None):
    with conn.cursor() as cur:
        cur.execute("UPDATE pedido SET solicitacao = NULL, atualizado_em = NOW() WHERE id = %s AND solicitacao IS NOT NULL "
                    "RETURNING id", (pid,))
        if not cur.fetchone():
            raise LookupError('Sem pedido de alteração em aberto')
        _evento(cur, pid, usuario, 'alteracao_resolvida', {'resposta': (resposta or '').strip()[:500] or None})
    conn.commit()


def completar_cliente(conn, pid, codcli, cliente_nome, usuario):
    """Cliente novo do app: o faturamento vincula ao cadastro (código da base) quando ele já existir."""
    with conn.cursor() as cur:
        cur.execute("UPDATE pedido SET codcli = %s, cliente_nome = %s, atualizado_em = NOW() WHERE id = %s "
                    "RETURNING id", (codcli, cliente_nome, pid))
        if not cur.fetchone():
            raise LookupError('Pedido não encontrado')
        _evento(cur, pid, usuario, 'cliente_vinculado', {'codcli': codcli, 'cliente': cliente_nome})
    conn.commit()


def analise(conn, d0, d1, codusur=None, codusurs=None, status=None, empresa=None, q=None, limite=500):
    """Pedidos do app no período (data do pedido, fuso de Brasília): cartões, semana a semana, por vendedor,
    produtos mais pedidos e a lista. `codusurs` = escopo do vendedor logado (ele + duplas)."""
    where = ["(p.criado_em AT TIME ZONE 'America/Sao_Paulo')::date BETWEEN %s AND %s"]
    args = [d0, d1]
    if codusur is not None:
        where.append("p.codusur = %s"); args.append(int(codusur))
    if codusurs is not None:
        where.append("p.codusur = ANY(%s)"); args.append([int(x) for x in codusurs])
    if status == 'aberto':
        where.append("p.status = ANY(%s)"); args.append(list(ABERTOS))
    elif status == 'autorizacao':
        where.append("p.autorizacao = 'pendente'")
    elif status in STATUS:
        where.append("p.status = %s"); args.append(status)
    if empresa:
        where.append("p.empresa = %s"); args.append(int(empresa))
    if q:
        q = q.strip()
        if q.isdigit():   # número: o pedido ou a NF exatos ("1" não traz a NF 13350)
            where.append("(p.id::text = %s OR %s = ANY(regexp_split_to_array(coalesce(p.nf, ''), '[^0-9]+')))")
            args += [q, q.lstrip('0') or '0']
        else:
            where.append("(p.cliente_nome ILIKE %s OR coalesce(p.nf, '') ILIKE %s)")
            args += [f'%{q}%', f'%{q}%']
    w = " AND ".join(where)
    with conn.cursor() as cur:
        cur.execute(f"""SELECT count(*), coalesce(sum(total), 0),
                count(*) FILTER (WHERE status IN ('faturado', 'parcial')),
                coalesce(sum(total) FILTER (WHERE status IN ('faturado', 'parcial')), 0),
                count(*) FILTER (WHERE status = ANY(%s)),
                coalesce(sum(total) FILTER (WHERE status = ANY(%s)), 0),
                count(*) FILTER (WHERE status = 'cancelado'),
                coalesce(sum(total) FILTER (WHERE status = 'cancelado'), 0),
                count(*) FILTER (WHERE autorizacao = 'pendente'),
                avg(EXTRACT(EPOCH FROM (faturado_em - criado_em)) / 86400) FILTER (WHERE faturado_em IS NOT NULL),
                coalesce(sum(desconto_tabela), 0), coalesce(sum(subtotal), 0),
                count(DISTINCT coalesce(codcli::text, cliente_nome)), count(*) FILTER (WHERE codcli IS NULL)
            FROM pedido p WHERE {w}""", [list(ABERTOS), list(ABERTOS)] + args)
        (n, valor, n_fat, v_fat, n_ab, v_ab, n_canc, v_canc, n_aut, dias_fat, desc, sub, n_cli, n_novos) = cur.fetchone()
        validos = n - n_canc
        # valor = o que entrou de fato (cancelado fica no cartão próprio), como o gráfico semana a semana
        kpis = {'pedidos': n, 'valor': float(valor - v_canc), 'ticket': float(valor - v_canc) / validos if validos else 0,
                'faturados': n_fat, 'valor_faturado': float(v_fat), 'pct_faturado': n_fat / validos if validos else None,
                'em_aberto': n_ab, 'valor_aberto': float(v_ab), 'cancelados': n_canc, 'valor_cancelado': float(v_canc),
                'aguardando_autorizacao': n_aut, 'dias_ate_faturar': round(float(dias_fat), 1) if dias_fat is not None else None,
                'desconto_tabela_pct': float(desc) / (float(sub) + float(desc)) if (sub or desc) else 0,
                'clientes': n_cli, 'clientes_novos': n_novos}
        cur.execute(f"""SELECT date_trunc('week', (p.criado_em AT TIME ZONE 'America/Sao_Paulo')::date)::date sem,
                count(*), coalesce(sum(total) FILTER (WHERE status <> 'cancelado'), 0)
            FROM pedido p WHERE {w} GROUP BY 1 ORDER BY 1""", args)
        semanas = [{'semana': s.isoformat(), 'pedidos': c, 'valor': float(v)} for s, c, v in cur.fetchall()]
        cur.execute(f"""SELECT p.codusur, max(p.vendedor_nome), count(*),
                coalesce(sum(total) FILTER (WHERE status <> 'cancelado'), 0),
                count(*) FILTER (WHERE status IN ('faturado', 'parcial')), count(*) FILTER (WHERE status = 'cancelado')
            FROM pedido p WHERE {w} GROUP BY p.codusur ORDER BY 4 DESC""", args)
        por_vendedor = [{'codusur': cu, 'vendedor': nm or '—', 'pedidos': c, 'valor': float(v), 'faturados': f,
                         'cancelados': cn, 'ticket': float(v) / (c - cn) if c - cn else 0} for cu, nm, c, v, f, cn in cur.fetchall()]
        cur.execute(f"""SELECT i.descricao, max(i.unidade), sum(i.qtd), sum(i.total), count(DISTINCT p.id)
            FROM pedido p JOIN pedido_item i ON i.pedido_id = p.id WHERE {w} AND p.status <> 'cancelado'
            GROUP BY i.descricao ORDER BY 4 DESC LIMIT 15""", args)
        produtos = [{'descricao': d, 'unidade': u, 'qtd': float(qt), 'valor': float(v), 'pedidos': np}
                    for d, u, qt, v, np in cur.fetchall()]
        cur.execute(f"""SELECT p.id, p.criado_em, p.empresa, p.codcli, p.cliente_nome, p.codusur, p.vendedor_nome, p.prazo,
                p.total, p.status, p.nf, p.autorizacao, p.solicitacao, p.faturado_em,
                (SELECT count(*) FROM pedido_item i WHERE i.pedido_id = p.id)
            FROM pedido p WHERE {w} ORDER BY p.criado_em DESC LIMIT %s""", args + [limite])
        cols = ['id', 'criado_em', 'empresa', 'codcli', 'cliente_nome', 'codusur', 'vendedor_nome', 'prazo', 'total',
                'status', 'nf', 'autorizacao', 'solicitacao', 'faturado_em', 'itens']
        lista = []
        for r in cur.fetchall():
            d = dict(zip(cols, r))
            d['total'] = float(d['total'])
            d['criado_em'] = d['criado_em'].isoformat()
            d['faturado_em'] = d['faturado_em'].isoformat() if d['faturado_em'] else None
            d['status_rotulo'] = ROTULO_STATUS.get(d['status'], d['status'])
            lista.append(d)
    return {'kpis': kpis, 'semanas': semanas, 'por_vendedor': por_vendedor, 'produtos': produtos, 'lista': lista}


def resumo_fila(conn):
    """Contagem e valor por status (para os cartões da fila)."""
    with conn.cursor() as cur:
        cur.execute("SELECT status, count(*), coalesce(sum(total), 0), min(criado_em) FROM pedido GROUP BY status")
        out = {s: {'qtd': 0, 'valor': 0.0, 'mais_antigo': None} for s in STATUS}
        for s, n, v, ant in cur.fetchall():
            out[s] = {'qtd': n, 'valor': float(v), 'mais_antigo': ant.isoformat() if ant else None}
        cur.execute("SELECT count(*) FROM pedido WHERE solicitacao IS NOT NULL")
        solicitacoes = cur.fetchone()[0]
    # o cartão "A faturar" inclui os que estão sendo emitidos (em faturamento)
    a, e = out['a_faturar'], out['em_faturamento']
    out['a_faturar'] = {'qtd': a['qtd'] + e['qtd'], 'valor': a['valor'] + e['valor'], 'em_faturamento': e['qtd'],
                        'mais_antigo': min(x for x in (a['mais_antigo'], e['mais_antigo']) if x) if (a['mais_antigo'] or e['mais_antigo']) else None}
    out['solicitacoes'] = solicitacoes
    return out


def obter(conn, pid):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM pedido WHERE id = %s", (pid,))
        r = cur.fetchone()
        if not r:
            return None
        ped = _linha(cur, r)
        cur.execute("SELECT * FROM pedido_item WHERE pedido_id = %s ORDER BY ordem", (pid,))
        ped['itens'] = [_linha(cur, x) for x in cur.fetchall()]
        cur.execute("SELECT quando, usuario_nome, evento, detalhe FROM pedido_evento WHERE pedido_id = %s "
                    "ORDER BY quando", (pid,))
        ped['eventos'] = [_linha(cur, x) for x in cur.fetchall()]
    ped['status_rotulo'] = ROTULO_STATUS.get(ped['status'], ped['status'])
    return ped
