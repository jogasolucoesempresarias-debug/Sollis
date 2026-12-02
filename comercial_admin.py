"""Preços e condições comerciais editáveis pelo administrador, com registro de TODA alteração.

- Preços: `preco_tabela` (a mesma que o pedido usa). A carga da planilha de preços enche a tabela; daqui
  o admin corrige, inclui produto que não estava na tabela ou desativa.
- Condições comerciais: `condicao_comercial` = os prazos que o vendedor escolhe no pedido, cada um com
  desconto próprio (o "à vista −5%" vira uma condição como as outras).
- Parâmetros: `parametro_comercial` (atacado, desconto máximo do vendedor…).
- Registro: `alteracao_log` (entidade, chave, campo, antes → depois, quem, quando, motivo). Nada muda
  sem deixar linha aqui.
"""
from decimal import Decimal, InvalidOperation

DDL = """
CREATE TABLE IF NOT EXISTS alteracao_log (
    id           SERIAL PRIMARY KEY,
    quando       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    usuario_id   INTEGER,
    usuario_nome TEXT,
    entidade     TEXT NOT NULL,          -- preco | condicao | parametro
    chave        TEXT NOT NULL,          -- codprod / id da condição / nome do parâmetro
    descricao    TEXT,                   -- produto / condição (para ler o registro sem cruzar tabelas)
    campo        TEXT NOT NULL,
    antes        TEXT,
    depois       TEXT,
    motivo       TEXT
);
CREATE INDEX IF NOT EXISTS ix_alteracao_log ON alteracao_log (entidade, chave, quando DESC);
CREATE TABLE IF NOT EXISTS condicao_comercial (
    id           SERIAL PRIMARY KEY,
    nome         TEXT NOT NULL UNIQUE,   -- como aparece no pedido: "30/60", "À vista"
    descricao    TEXT,
    desconto_pct NUMERIC(6,3) NOT NULL DEFAULT 0,
    ordem        INTEGER NOT NULL DEFAULT 100,
    ativo        BOOLEAN NOT NULL DEFAULT true
);
CREATE TABLE IF NOT EXISTS parametro_comercial (
    chave  TEXT PRIMARY KEY,
    valor  TEXT
);
"""

# Parâmetros com rótulo, tipo e padrão (o padrão vale enquanto ninguém mudou).
PARAMETROS = {
    'atacado_qtd_min':     {'rotulo': 'Atacado: quantidade mínima', 'tipo': 'numero', 'padrao': '4'},
    'atacado_unidade':     {'rotulo': 'Atacado: unidade da quantidade mínima', 'tipo': 'texto', 'padrao': 'BB'},
    'atacado_desconto_pct': {'rotulo': 'Atacado: desconto de referência (%)', 'tipo': 'numero', 'padrao': '7'},
    'desconto_max_pct':    {'rotulo': 'Desconto máximo do vendedor sobre a tabela (%) — acima disso o pedido chega marcado na fila',
                            'tipo': 'numero', 'padrao': '10'},
    'pedido_minimo':       {'rotulo': 'Pedido mínimo (R$) — 0 = sem mínimo', 'tipo': 'numero', 'padrao': '0'},
}

CAMPOS_PRECO = {'descricao': 'Produto', 'grupo': 'Grupo', 'varejo': 'Varejo', 'atacado': 'Atacado', 'ipi_pct': 'IPI %',
                'col_extra': 'Coluna extra da tabela', 'meta': 'Meta', 'ativo': 'Ativo'}
CAMPOS_COND = {'nome': 'Nome', 'descricao': 'Descrição', 'desconto_pct': 'Desconto %', 'ordem': 'Ordem', 'ativo': 'Ativa'}

CONDICOES_PADRAO = [('30', None, 0, 10), ('30/60', None, 0, 20), ('30/60/90', None, 0, 30), ('À vista', 'Desconto para pagamento à vista', 5, 40)]

_PRONTO = False


def garantir_tabelas(conn, prazos_antigos=None, desconto_avista=None):
    """Cria as tabelas e, na primeira vez, semeia as condições com os prazos que já existiam."""
    global _PRONTO
    if _PRONTO:
        return
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute(DDL)
        cur.execute("SELECT count(*) FROM condicao_comercial")
        if cur.fetchone()[0] == 0:
            if prazos_antigos:
                semente = [(p, None, (desconto_avista or 0) if 'vista' in p.lower() else 0, (i + 1) * 10)
                           for i, p in enumerate(prazos_antigos)]
            else:
                semente = CONDICOES_PADRAO
            cur.executemany("INSERT INTO condicao_comercial (nome, descricao, desconto_pct, ordem) VALUES (%s,%s,%s,%s) "
                            "ON CONFLICT (nome) DO NOTHING", semente)
    conn.commit()
    _PRONTO = True


def _txt(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return 'sim' if v else 'não'
    if isinstance(v, Decimal):
        v = v.normalize()
        return format(v, 'f')
    return str(v)


def _dec(v, campo, minimo=0):
    if v in (None, ''):
        return None
    try:
        d = Decimal(str(v).replace(',', '.'))
    except InvalidOperation:
        raise ValueError(f'{campo}: número inválido')
    if d < minimo:
        raise ValueError(f'{campo}: não pode ser negativo')
    return d


def registrar(cur, usuario, entidade, chave, descricao, campo, antes, depois, motivo=None):
    cur.execute("INSERT INTO alteracao_log (usuario_id, usuario_nome, entidade, chave, descricao, campo, antes, depois, motivo) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (usuario.get('id'), usuario.get('nome'), entidade, str(chave), descricao, campo, _txt(antes), _txt(depois),
                 (motivo or '').strip()[:500] or None))


# ───────────── preços ─────────────

def listar_precos(conn, catalogo_vendas):
    """Todos os produtos: os da tabela de preços + os do cadastro de vendas que não estão nela.
    `catalogo_vendas` = {codprod: {descricao, unidade, grupo, ultimo_preco, ultima_venda}}."""
    with conn.cursor() as cur:
        cur.execute("SELECT codprod, descricao, grupo, varejo, atacado, ipi_pct, regra_atacado, col_extra, meta, ativo, "
                    "atualizado_em FROM preco_tabela")
        cols = [c[0] for c in cur.description]
        tab = {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}
    out = []
    for cod in set(tab) | set(catalogo_vendas):
        t, v = tab.get(cod), catalogo_vendas.get(cod) or {}
        out.append({
            'codprod': cod, 'na_tabela': t is not None,
            'descricao': (t or {}).get('descricao') or v.get('descricao'), 'grupo': (t or {}).get('grupo') or v.get('grupo'),
            'unidade': v.get('unidade'),
            **{k: (float(t[k]) if t and t.get(k) is not None else None) for k in ('varejo', 'atacado', 'ipi_pct', 'col_extra', 'meta')},
            'ativo': bool(t['ativo']) if t else False,
            'ultimo_preco': v.get('ultimo_preco'), 'ultima_venda': v.get('ultima_venda'),
            'atualizado_em': t['atualizado_em'].isoformat() if t and t.get('atualizado_em') else None,
        })
    out.sort(key=lambda p: (not p['na_tabela'], (p['grupo'] or 'zz').lower(), (p['descricao'] or '').lower()))
    return out


def salvar_preco(conn, codprod, novos, usuario, motivo=None, descricao_padrao=None):
    """Grava os campos mudados do produto (cria a linha se ele não estava na tabela). Devolve os campos mudados."""
    limpos = {}
    for campo, v in (novos or {}).items():
        if campo not in CAMPOS_PRECO:
            continue
        rot = CAMPOS_PRECO[campo]
        if campo == 'ativo':
            limpos[campo] = bool(v) if not isinstance(v, str) else v.lower() in ('1', 'true', 'sim', 'on')
        elif campo in ('descricao', 'grupo'):
            limpos[campo] = (str(v or '').strip() or None)
        else:
            limpos[campo] = _dec(v, rot)
    if 'descricao' in limpos and not limpos['descricao']:
        raise ValueError('Informe o nome do produto')
    if limpos.get('ipi_pct') is not None and limpos['ipi_pct'] > 100:
        raise ValueError('IPI %: acima de 100')
    with conn.cursor() as cur:
        cur.execute("SELECT descricao, grupo, varejo, atacado, ipi_pct, col_extra, meta, ativo FROM preco_tabela "
                    "WHERE codprod = %s FOR UPDATE", (codprod,))
        r = cur.fetchone()
        atual = dict(zip(('descricao', 'grupo', 'varejo', 'atacado', 'ipi_pct', 'col_extra', 'meta', 'ativo'), r)) if r else None
        if atual is None:
            if not (limpos.get('descricao') or descricao_padrao):
                raise ValueError('Produto não encontrado')
            cur.execute("INSERT INTO preco_tabela (codprod, descricao, ativo) VALUES (%s,%s,false)",
                        (codprod, limpos.get('descricao') or descricao_padrao))
            registrar(cur, usuario, 'preco', codprod, limpos.get('descricao') or descricao_padrao, 'inclusão na tabela',
                      None, 'incluído', motivo)
            atual = {'descricao': limpos.get('descricao') or descricao_padrao, 'grupo': None, 'varejo': None, 'atacado': None,
                     'ipi_pct': Decimal(0), 'col_extra': None, 'meta': None, 'ativo': False}
            limpos.setdefault('ativo', True)
        mudou = []
        for campo, v in limpos.items():
            a = atual.get(campo)
            igual = (a is None and v is None) or (a is not None and v is not None and
                                                 (Decimal(str(a)) == v if isinstance(v, Decimal) else a == v))
            if igual:
                continue
            cur.execute(f"UPDATE preco_tabela SET {campo} = %s, atualizado_em = NOW() WHERE codprod = %s", (v, codprod))
            registrar(cur, usuario, 'preco', codprod, atual.get('descricao'), CAMPOS_PRECO[campo], a, v, motivo)
            mudou.append(campo)
    conn.commit()
    return mudou


# ───────────── condições e parâmetros ─────────────

def listar_condicoes(conn, so_ativas=False):
    with conn.cursor() as cur:
        cur.execute("SELECT id, nome, descricao, desconto_pct, ordem, ativo FROM condicao_comercial"
                    + (" WHERE ativo" if so_ativas else "") + " ORDER BY ordem, nome")
        return [{'id': i, 'nome': n, 'descricao': d, 'desconto_pct': float(p or 0), 'ordem': o, 'ativo': a}
                for i, n, d, p, o, a in cur.fetchall()]


def salvar_condicao(conn, cid, novos, usuario, motivo=None):
    """cid=None cria. Devolve (id, campos mudados)."""
    limpos = {}
    for campo, v in (novos or {}).items():
        if campo not in CAMPOS_COND:
            continue
        if campo == 'ativo':
            limpos[campo] = bool(v) if not isinstance(v, str) else v.lower() in ('1', 'true', 'sim', 'on')
        elif campo in ('nome', 'descricao'):
            limpos[campo] = str(v or '').strip()[:80] or None
        elif campo == 'ordem':
            limpos[campo] = int(v) if str(v or '').strip() else 100
        else:
            d = _dec(v, 'Desconto %') or Decimal(0)
            if d > 50:
                raise ValueError('Desconto %: acima de 50% — confira')
            limpos[campo] = d
    with conn.cursor() as cur:
        if cid is None:
            if not limpos.get('nome'):
                raise ValueError('Informe o nome da condição (ex.: 30/60/90/120)')
            cur.execute("SELECT 1 FROM condicao_comercial WHERE lower(nome) = lower(%s)", (limpos['nome'],))
            if cur.fetchone():
                raise ValueError('Já existe uma condição com esse nome')
            cur.execute("INSERT INTO condicao_comercial (nome, descricao, desconto_pct, ordem, ativo) VALUES (%s,%s,%s,%s,%s) "
                        "RETURNING id", (limpos['nome'], limpos.get('descricao'), limpos.get('desconto_pct') or 0,
                                         limpos.get('ordem') or 100, limpos.get('ativo', True)))
            cid = cur.fetchone()[0]
            registrar(cur, usuario, 'condicao', cid, limpos['nome'], 'criação', None,
                      f"{limpos['nome']} · desconto {limpos.get('desconto_pct') or 0}%", motivo)
            conn.commit()
            return cid, ['criacao']
        cur.execute("SELECT nome, descricao, desconto_pct, ordem, ativo FROM condicao_comercial WHERE id = %s FOR UPDATE", (cid,))
        r = cur.fetchone()
        if not r:
            raise LookupError('Condição não encontrada')
        atual = dict(zip(('nome', 'descricao', 'desconto_pct', 'ordem', 'ativo'), r))
        if 'nome' in limpos and not limpos['nome']:
            raise ValueError('Informe o nome da condição')
        mudou = []
        for campo, v in limpos.items():
            a = atual[campo]
            igual = (Decimal(str(a)) == v) if campo == 'desconto_pct' else (a == v)
            if igual:
                continue
            if campo == 'nome':
                cur.execute("SELECT 1 FROM condicao_comercial WHERE lower(nome) = lower(%s) AND id <> %s", (v, cid))
                if cur.fetchone():
                    raise ValueError('Já existe uma condição com esse nome')
            cur.execute(f"UPDATE condicao_comercial SET {campo} = %s WHERE id = %s", (v, cid))
            registrar(cur, usuario, 'condicao', cid, atual['nome'], CAMPOS_COND[campo], a, v, motivo)
            mudou.append(campo)
    conn.commit()
    return cid, mudou


def parametros(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT chave, valor FROM parametro_comercial")
        gravados = dict(cur.fetchall())
    return {k: {**m, 'valor': gravados.get(k, m['padrao'])} for k, m in PARAMETROS.items()}


def parametro_num(conn, chave):
    try:
        return float(parametros(conn)[chave]['valor'] or 0)
    except (TypeError, ValueError):
        return float(PARAMETROS[chave]['padrao'])


def salvar_parametros(conn, novos, usuario, motivo=None):
    atuais = parametros(conn)
    mudou = []
    with conn.cursor() as cur:
        for k, v in (novos or {}).items():
            if k not in PARAMETROS:
                continue
            v = str(v if v is not None else '').strip()
            if PARAMETROS[k]['tipo'] == 'numero':
                v = format(_dec(v, PARAMETROS[k]['rotulo']) or Decimal(0), 'f')
            if v == str(atuais[k]['valor']):
                continue
            cur.execute("INSERT INTO parametro_comercial (chave, valor) VALUES (%s,%s) "
                        "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor", (k, v))
            registrar(cur, usuario, 'parametro', k, PARAMETROS[k]['rotulo'], PARAMETROS[k]['rotulo'], atuais[k]['valor'], v, motivo)
            mudou.append(k)
    conn.commit()
    return mudou


def historico(conn, entidade=None, chave=None, limite=300):
    where, args = [], []
    if entidade:
        where.append("entidade = %s"); args.append(entidade)
    if chave is not None:
        where.append("chave = %s"); args.append(str(chave))
    with conn.cursor() as cur:
        cur.execute("SELECT quando, usuario_nome, entidade, chave, descricao, campo, antes, depois, motivo FROM alteracao_log"
                    + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY quando DESC, id DESC LIMIT %s",
                    args + [limite])
        return [{'quando': q.isoformat(), 'usuario': u, 'entidade': e, 'chave': c, 'descricao': d, 'campo': f,
                 'antes': a, 'depois': dp, 'motivo': m} for q, u, e, c, d, f, a, dp, m in cur.fetchall()]
