"""Equipe de vendas e metas do mês, mantidas na plataforma (tela "Equipe e metas", só admin).

Os vendedores vêm da planilha (carga noturna regrava `pcusuari` inteira). O que é decidido aqui fica no
banco do APP e é reaplicado depois de cada carga, como a troca de vendedor (carteira_dono.py):

* desativar  → `pcusuari.bloqueio = 'S'` na base analítica. É o sinal que o painel já usa para "fora do
               time": sai do ranking, da positivação, das metas e da lista de quem pode receber carteira.
               A carteira dele pode ser transferida para quem entrou no lugar (troca de vendedor por cliente).
* fora da meta → continua ativo, mas não recebe meta (gerente, balcão, escritório).
* vendedor novo → ganha código já (para receber carteira, meta e login antes de aparecer na planilha). O
               código entra no `codigo_map` pelo nome: quando a planilha trouxer o mesmo nome, a carga usa o
               MESMO código, e o cadastro daqui fica só como histórico.

Metas do mês: a meta padrão é a da tabela de preços (`preco_tabela.meta`, quantidade por vendedor por mês).
Aqui o admin ajusta por vendedor e mês (`meta_mensal`); célula sem ajuste = padrão; 0 = sem meta.
Metas por indicador (venda R$, clientes positivados, mix), como no painel de Metas da Multpel: `meta_indicador`,
por vendedor, mês e EMPRESA (Sollis, Active — "as duas" = soma); vazio ou 0 = sem meta.
"""
import unicodedata

DDL = """
CREATE TABLE IF NOT EXISTS vendedor_cadastro (
    codusur      INTEGER PRIMARY KEY,
    nome         TEXT,
    ativo        BOOLEAN NOT NULL DEFAULT TRUE,
    tem_meta     BOOLEAN NOT NULL DEFAULT TRUE,
    manual       BOOLEAN NOT NULL DEFAULT FALSE,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS vendedor_cadastro_hist (
    id           SERIAL PRIMARY KEY,
    codusur      INTEGER NOT NULL,
    acao         TEXT NOT NULL,
    detalhe      TEXT,
    usuario_id   INTEGER,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS meta_mensal (
    anomes       INTEGER NOT NULL,
    codusur      INTEGER NOT NULL,
    codprod      INTEGER NOT NULL,
    meta         NUMERIC(14,3) NOT NULL,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (anomes, codusur, codprod)
);
CREATE TABLE IF NOT EXISTS meta_mensal_hist (
    id           SERIAL PRIMARY KEY,
    anomes       INTEGER NOT NULL,
    codusur      INTEGER NOT NULL,
    codprod      INTEGER NOT NULL,
    antes        NUMERIC(14,3),
    depois       NUMERIC(14,3),
    usuario_id   INTEGER,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_meta_mensal_hist ON meta_mensal_hist (anomes, em);
-- metas do mês por vendedor nos indicadores do painel de Metas da Multpel (venda R$, clientes positivados,
-- mix de produtos). NULL = sem meta naquele indicador. Rentabilidade fica de fora: a base não tem custo.
-- POR EMPRESA (codfilial 1 = Sollis, 2 = Active — JV 09/12/2026): "as duas" = soma. codfilial 0 = meta
-- lançada antes da divisão (sem empresa); o editor avisa e, ao salvar o mês, ela é trocada pelas por empresa.
CREATE TABLE IF NOT EXISTS meta_indicador (
    anomes       INTEGER NOT NULL,
    codusur      INTEGER NOT NULL,
    codfilial    INTEGER NOT NULL DEFAULT 0,
    venda        NUMERIC(14,2),
    clientes     INTEGER,
    mix          INTEGER,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (anomes, codusur, codfilial)
);
CREATE TABLE IF NOT EXISTS meta_indicador_hist (
    id           SERIAL PRIMARY KEY,
    anomes       INTEGER NOT NULL,
    codusur      INTEGER NOT NULL,
    codfilial    INTEGER NOT NULL DEFAULT 0,
    indicador    TEXT NOT NULL,
    antes        NUMERIC(14,2),
    depois       NUMERIC(14,2),
    usuario_id   INTEGER,
    usuario_nome TEXT,
    em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_meta_indicador_hist ON meta_indicador_hist (anomes, em);
-- tabelas de antes de 09/12/2026 (sem empresa): ganham a coluna e a chave nova. Só olha o catálogo
-- (sem ALTER, sem trava) quando já migrou — este DDL roda a cada chamada.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                    AND table_name = 'meta_indicador' AND column_name = 'codfilial') THEN
        ALTER TABLE meta_indicador ADD COLUMN codfilial INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE meta_indicador DROP CONSTRAINT meta_indicador_pkey;
        ALTER TABLE meta_indicador ADD PRIMARY KEY (anomes, codusur, codfilial);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                    AND table_name = 'meta_indicador_hist' AND column_name = 'codfilial') THEN
        ALTER TABLE meta_indicador_hist ADD COLUMN codfilial INTEGER NOT NULL DEFAULT 0;
    END IF;
END $$;
"""


def garantir_tabelas(app):
    with app.cursor() as cur:
        cur.execute(DDL)
    app.commit()


def chave(txt):
    """Mesma normalização da carga da planilha (carga/planilha_vendas.chave): é por ela que o nome do
    vendedor criado aqui casa com o da planilha. Teste garante que as duas não divergem."""
    s = unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode()
    return " ".join(s.lower().split()).strip(" .-") or "."


def _hist(cur, codusur, acao, detalhe, usuario):
    cur.execute("""INSERT INTO vendedor_cadastro_hist (codusur, acao, detalhe, usuario_id, usuario_nome)
                   VALUES (%s,%s,%s,%s,%s)""",
                (codusur, acao, (detalhe or '')[:500] or None, usuario.get('id'), usuario.get('nome')))


def cadastro(app):
    """{codusur: {ativo, tem_meta, manual, nome}} do que foi decidido aqui."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codusur, ativo, tem_meta, manual, nome FROM vendedor_cadastro")
        return {cu: {'ativo': a, 'tem_meta': t, 'manual': m, 'nome': n} for cu, a, t, m, n in cur.fetchall()}


def inativos(app):
    return {cu for cu, v in cadastro(app).items() if not v['ativo']}


def fora_da_meta(app):
    """Quem não recebe meta: desativados e quem foi tirado da meta."""
    return {cu for cu, v in cadastro(app).items() if not v['ativo'] or not v['tem_meta']}


def _bloqueio(cur, codusur, ativo):
    cur.execute("UPDATE public.pcusuari SET bloqueio = %s WHERE codusur = %s", ('N' if ativo else 'S', codusur))


def _garantir_codigo_map(cur):
    cur.execute("CREATE TABLE IF NOT EXISTS public.codigo_map (tipo TEXT, chave TEXT, codigo INTEGER, "
                "PRIMARY KEY (tipo, chave))")


def criar(app, ana, nome, usuario):
    """Vendedor que ainda não está na planilha. Devolve o código. Nome já usado → ValueError."""
    nome = ' '.join(str(nome or '').split())
    if len(nome) < 2:
        raise ValueError('Informe o nome do vendedor')
    garantir_tabelas(app)
    k = chave(nome)
    with ana.cursor() as cur:
        _garantir_codigo_map(cur)
        cur.execute("SELECT codigo FROM public.codigo_map WHERE tipo = 'vendedor' AND chave = %s", (k,))
        r = cur.fetchone()
        if r:
            raise ValueError(f'Já existe um vendedor com esse nome (código {r[0]}). Para trazê-lo de volta, reative-o na lista.')
        cur.execute("SELECT codusur, nome FROM public.pcusuari")
        for cu, n in cur.fetchall():
            if n and chave(n) == k:
                raise ValueError(f'Já existe um vendedor com esse nome (código {cu}). Para trazê-lo de volta, reative-o na lista.')
        cur.execute("""SELECT greatest(
                         (SELECT max(codigo) FROM public.codigo_map WHERE tipo = 'vendedor'),
                         (SELECT max(codusur) FROM public.pcusuari))""")
        maior_ana = cur.fetchone()[0] or 0
    with app.cursor() as cur:
        cur.execute("SELECT max(codusur) FROM vendedor_cadastro")
        maior_app = cur.fetchone()[0] or 0
    cod = max(maior_ana, maior_app) + 1
    with ana.cursor() as cur:
        cur.execute("INSERT INTO public.codigo_map VALUES ('vendedor', %s, %s) ON CONFLICT DO NOTHING", (k, cod))
        cur.execute("SELECT min(codsupervisor) FROM public.pcsuperv")
        sup = cur.fetchone()[0]
        cur.execute("INSERT INTO public.pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) "
                    "VALUES (%s,%s,%s,'R','N') ON CONFLICT (codusur) DO NOTHING", (cod, nome, sup))
    with app.cursor() as cur:
        cur.execute("""INSERT INTO vendedor_cadastro (codusur, nome, ativo, tem_meta, manual, usuario_nome)
                       VALUES (%s,%s,TRUE,TRUE,TRUE,%s)""", (cod, nome, usuario.get('nome')))
        _hist(cur, cod, 'cadastrado', nome, usuario)
    ana.commit()
    app.commit()
    return cod


def alterar(app, ana, codusur, usuario, ativo=None, tem_meta=None, motivo=None):
    """Ativa/desativa e põe/tira da meta. Devolve o que mudou (lista de ações)."""
    garantir_tabelas(app)
    codusur = int(codusur)
    with ana.cursor() as cur:
        cur.execute("SELECT nome FROM public.pcusuari WHERE codusur = %s", (codusur,))
        if not cur.fetchone():
            raise LookupError('Vendedor não encontrado')
    atual = cadastro(app).get(codusur) or {'ativo': True, 'tem_meta': True}
    mudou = []
    novo_ativo = atual['ativo'] if ativo is None else bool(ativo)
    novo_meta = atual['tem_meta'] if tem_meta is None else bool(tem_meta)
    if novo_ativo != atual['ativo']:
        mudou.append('reativado' if novo_ativo else 'desativado')
    if novo_meta != atual['tem_meta']:
        mudou.append('voltou para a meta' if novo_meta else 'tirado da meta')
    if not mudou:
        return []
    with app.cursor() as cur:
        cur.execute("""INSERT INTO vendedor_cadastro (codusur, ativo, tem_meta, usuario_nome, em)
                       VALUES (%s,%s,%s,%s,NOW())
                       ON CONFLICT (codusur) DO UPDATE SET ativo = EXCLUDED.ativo, tem_meta = EXCLUDED.tem_meta,
                         usuario_nome = EXCLUDED.usuario_nome, em = NOW()""",
                    (codusur, novo_ativo, novo_meta, usuario.get('nome')))
        for acao in mudou:
            _hist(cur, codusur, acao, motivo, usuario)
    with ana.cursor() as cur:
        _bloqueio(cur, codusur, novo_ativo)
    ana.commit()
    app.commit()
    return mudou


def registrar(app, codusur, acao, detalhe, usuario):
    """Linha avulsa no histórico do vendedor (ex.: carteira transferida, acesso bloqueado)."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        _hist(cur, int(codusur), acao, detalhe, usuario)
    app.commit()


def historico(app, limite=200):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("""SELECT codusur, acao, detalhe, usuario_nome, em FROM vendedor_cadastro_hist
                       ORDER BY em DESC, id DESC LIMIT %s""", (limite,))
        return [{'codusur': cu, 'acao': a, 'detalhe': d, 'usuario': u, 'quando': e.isoformat()}
                for cu, a, d, u, e in cur.fetchall()]


def reaplicar(app, ana):
    """Depois de uma carga (que regrava pcusuari): vendedor criado aqui volta a existir e quem foi
    desativado volta a ficar bloqueado. Devolve (criados_de_novo, bloqueados)."""
    cad = cadastro(app)
    if not cad:
        return 0, 0
    criados = bloqueados = 0
    with ana.cursor() as cur:
        cur.execute("SELECT codusur FROM public.pcusuari WHERE codusur = ANY(%s)", (list(cad),))
        existem = {cu for (cu,) in cur.fetchall()}
        cur.execute("SELECT min(codsupervisor) FROM public.pcsuperv")
        sup = cur.fetchone()[0]
        for cu, v in cad.items():
            if cu not in existem:
                if not v['manual']:
                    continue          # saiu da planilha: não há o que reaplicar
                cur.execute("INSERT INTO public.pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) "
                            "VALUES (%s,%s,%s,'R',%s)", (cu, v['nome'] or f'Vendedor {cu}', sup, 'N' if v['ativo'] else 'S'))
                criados += 1
                if v['nome']:
                    _garantir_codigo_map(cur)
                    cur.execute("INSERT INTO public.codigo_map VALUES ('vendedor', %s, %s) ON CONFLICT DO NOTHING",
                                (chave(v['nome']), cu))
            elif not v['ativo']:
                _bloqueio(cur, cu, False)
                bloqueados += 1
    ana.commit()
    return criados, bloqueados


# ─────────────────────────────── Metas do mês ───────────────────────────────

def metas_do_mes(app, anomes):
    """{(codusur, codprod): meta} ajustadas para o mês (o que não está aqui usa a meta padrão)."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codusur, codprod, meta FROM meta_mensal WHERE anomes = %s", (int(anomes),))
        return {(cu, cp): float(m) for cu, cp, m in cur.fetchall()}


def meta_efetiva(ajustes, padrao, codusur, codprod):
    """Meta de um vendedor num produto: o ajuste do mês, senão a padrão da tabela (None = sem meta)."""
    if (codusur, codprod) in ajustes:
        return ajustes[(codusur, codprod)]
    return padrao.get(codprod)


def salvar_metas(app, anomes, alteracoes, usuario):
    """alteracoes: [{codusur, codprod, meta}] — meta None/'' volta ao padrão. Devolve quantas mudaram."""
    garantir_tabelas(app)
    anomes = int(anomes)
    if not (200001 <= anomes <= 209912 and 1 <= anomes % 100 <= 12):
        raise ValueError('Mês inválido')
    atuais = metas_do_mes(app, anomes)
    n = 0
    with app.cursor() as cur:
        for a in alteracoes:
            cu, cp = int(a['codusur']), int(a['codprod'])
            v = a.get('meta')
            if v in (None, ''):
                novo = None
            else:
                novo = round(float(str(v).replace(',', '.')), 3)
                if novo < 0:
                    raise ValueError('Meta não pode ser negativa')
            antes = atuais.get((cu, cp))
            if novo == antes:
                continue
            if novo is None:
                cur.execute("DELETE FROM meta_mensal WHERE anomes = %s AND codusur = %s AND codprod = %s", (anomes, cu, cp))
            else:
                cur.execute("""INSERT INTO meta_mensal (anomes, codusur, codprod, meta, usuario_nome, em)
                               VALUES (%s,%s,%s,%s,%s,NOW())
                               ON CONFLICT (anomes, codusur, codprod) DO UPDATE SET meta = EXCLUDED.meta,
                                 usuario_nome = EXCLUDED.usuario_nome, em = NOW()""",
                            (anomes, cu, cp, novo, usuario.get('nome')))
            cur.execute("""INSERT INTO meta_mensal_hist (anomes, codusur, codprod, antes, depois, usuario_id, usuario_nome)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""", (anomes, cu, cp, antes, novo, usuario.get('id'), usuario.get('nome')))
            n += 1
    app.commit()
    return n


def copiar_mes(app, de, para, usuario):
    """Os ajustes de `de` passam a valer em `para` (os de `para` são substituídos). Devolve quantos."""
    de_aj, para_aj = metas_do_mes(app, de), metas_do_mes(app, para)
    alt = [{'codusur': cu, 'codprod': cp, 'meta': None} for (cu, cp) in para_aj if (cu, cp) not in de_aj]
    alt += [{'codusur': cu, 'codprod': cp, 'meta': m} for (cu, cp), m in de_aj.items()]
    return salvar_metas(app, para, alt, usuario)


def historico_metas(app, anomes, limite=200):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("""SELECT codusur, codprod, antes, depois, usuario_nome, em FROM meta_mensal_hist
                       WHERE anomes = %s ORDER BY em DESC, id DESC LIMIT %s""", (int(anomes), limite))
        return [{'codusur': cu, 'codprod': cp, 'antes': None if a is None else float(a),
                 'depois': None if d is None else float(d), 'usuario': u, 'quando': e.isoformat()}
                for cu, cp, a, d, u, e in cur.fetchall()]


# ───────────────────────── Metas por indicador (venda, clientes, mix) ─────────────────────────
INDICADORES = ('venda', 'clientes', 'mix')


def metas_indicadores(app, anomes):
    """{codusur: {codfilial: {'venda': float|None, 'clientes': int|None, 'mix': int|None}}} do mês.
    codfilial 0 = meta antiga, sem empresa."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codusur, codfilial, venda, clientes, mix FROM meta_indicador WHERE anomes = %s", (int(anomes),))
        out = {}
        for cu, fil, v, c, m in cur.fetchall():
            out.setdefault(cu, {})[fil] = {'venda': None if v is None else float(v), 'clientes': c, 'mix': m}
        return out


def meta_no_escopo(metas_cu, codfilial=None):
    """Meta de UM vendedor na visão pedida: uma empresa → a meta dela; as duas (None) → a SOMA das empresas
    (+ a antiga, sem empresa). Clientes e mix também somam: no painel "as duas", cliente que compra das duas
    empresas conta nas duas (positivação por empresa), então meta e realizado andam na mesma régua."""
    metas_cu = metas_cu or {}
    if codfilial is not None:
        return dict(metas_cu.get(int(codfilial)) or {i: None for i in INDICADORES})
    out = {}
    for i in INDICADORES:
        vals = [m.get(i) for m in metas_cu.values() if m.get(i) is not None]
        out[i] = (round(sum(vals), 2) if i == 'venda' else int(sum(vals))) if vals else None
    return out


def _valor_meta(indicador, v):
    """Texto/número da tela → valor gravado. Vazio ou 0 = sem meta (None). Negativo → ValueError."""
    if v in (None, ''):
        return None
    try:
        x = float(str(v).replace(',', '.'))
    except ValueError:
        raise ValueError('Meta inválida') from None
    if x < 0:
        raise ValueError('Meta não pode ser negativa')
    if x == 0:
        return None
    return round(x, 2) if indicador == 'venda' else int(round(x))


def salvar_metas_indicadores(app, anomes, itens, usuario, limpar_sem_empresa=False):
    """itens: [{codusur, codfilial, venda, clientes, mix}] — o que vier é o valor novo de cada indicador
    informado (ausente = não mexe). codfilial obrigatório (> 0). `limpar_sem_empresa`: apaga as metas
    antigas, sem empresa, do mês (o editor por empresa as substitui). Tudo ou nada. Devolve quantos
    valores mudaram."""
    garantir_tabelas(app)
    anomes = int(anomes)
    if not (200001 <= anomes <= 209912 and 1 <= anomes % 100 <= 12):
        raise ValueError('Mês inválido')
    atuais = metas_indicadores(app, anomes)
    vazio = {i: None for i in INDICADORES}
    n = 0
    try:
        with app.cursor() as cur:
            def _grava(cu, fil, antes, novo):
                mudou = [ind for ind in INDICADORES if novo[ind] != antes[ind]]
                if not mudou:
                    return 0
                if all(novo[i] is None for i in INDICADORES):
                    cur.execute("DELETE FROM meta_indicador WHERE anomes = %s AND codusur = %s AND codfilial = %s",
                                (anomes, cu, fil))
                else:
                    cur.execute("""INSERT INTO meta_indicador (anomes, codusur, codfilial, venda, clientes, mix, usuario_nome, em)
                                   VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())
                                   ON CONFLICT (anomes, codusur, codfilial) DO UPDATE SET venda = EXCLUDED.venda,
                                     clientes = EXCLUDED.clientes, mix = EXCLUDED.mix,
                                     usuario_nome = EXCLUDED.usuario_nome, em = NOW()""",
                                (anomes, cu, fil, novo['venda'], novo['clientes'], novo['mix'], usuario.get('nome')))
                for ind in mudou:
                    cur.execute("""INSERT INTO meta_indicador_hist (anomes, codusur, codfilial, indicador, antes, depois,
                                     usuario_id, usuario_nome) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                                (anomes, cu, fil, ind, antes[ind], novo[ind], usuario.get('id'), usuario.get('nome')))
                return len(mudou)

            for it in itens:
                cu = int(it['codusur'])
                fil = int(it.get('codfilial') or 0)
                if fil <= 0:
                    raise ValueError('Empresa da meta não informada')
                antes = dict((atuais.get(cu) or {}).get(fil) or vazio)
                novo = dict(antes)
                for ind in INDICADORES:
                    if ind in it:
                        novo[ind] = _valor_meta(ind, it[ind])
                n += _grava(cu, fil, antes, novo)
            if limpar_sem_empresa:
                for cu, por_fil in atuais.items():
                    if 0 in por_fil:
                        n += _grava(cu, 0, dict(por_fil[0]), dict(vazio))
        app.commit()
    except Exception:
        app.rollback()
        raise
    return n
