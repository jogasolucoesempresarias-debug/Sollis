"""Ciclo do cliente novo entre a plataforma e o ERP (Athenas), pela chave CNPJ/CPF.

  1. Pré-cadastro: o cliente criado no app (pedido com cliente novo) vira `cliente_pre_cadastro`
     (status "aguardando"), um por documento — o 2º pedido do mesmo CNPJ reaproveita.
  2. O faturamento cadastra no ERP com os dados da gaveta (sem redigitar).
  3. Vínculo automático (carga noturna do Athenas ou "verificar agora"): achou no ERP um cliente com o
     mesmo documento → ele entra na base das análises com código (pcclient + `cliente_extra`, que
     sobrevive à recarga da planilha), o vendedor do pré-cadastro vira o dono na carteira, os pedidos
     ficam ligados ao cliente e o status vira "vinculado".
  4. Divergências: o que o vendedor mandou × o que ficou no ERP, campo a campo, para alguém decidir.
  5. "Atualizar no Athenas": correção feita na plataforma que o ERP passou a ter igual sai sozinha
     da lista (a correção vira redundante e é desfeita, com registro).

Sem integração de escrita no ERP: o cadastro lá continua manual — aqui se garante que nada é
redigitado, que a ligação acontece sozinha e que nenhuma diferença passa despercebida.
"""
import json
import re
import unicodedata

import cadastro as cad

DDL_APP = """
CREATE TABLE IF NOT EXISTS cliente_pre_cadastro (
    id            SERIAL PRIMARY KEY,
    documento     TEXT NOT NULL,           -- CNPJ (14) ou CPF (11), só dígitos; '' se o vendedor não informou
    dados         JSONB NOT NULL,          -- o que o vendedor cadastrou (campos do app)
    status        TEXT NOT NULL DEFAULT 'aguardando',   -- aguardando | vinculado | cancelado
    codusur       INTEGER,
    vendedor_nome TEXT,
    usuario_id    INTEGER,
    criado_em     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    codcli        INTEGER,
    erp_ref       TEXT,                    -- "empresa:código da pessoa no ERP"
    vinculado_em  TIMESTAMPTZ,
    divergencias  JSONB                    -- [{campo, rotulo, vendedor, erp, resolvido}]
);
CREATE INDEX IF NOT EXISTS ix_pre_cadastro_doc ON cliente_pre_cadastro (documento, status);
ALTER TABLE pedido ADD COLUMN IF NOT EXISTS pre_cadastro_id INTEGER;
"""
DDL_ANA = """
CREATE TABLE IF NOT EXISTS cliente_extra (
    codcli     INTEGER PRIMARY KEY,
    cliente    TEXT NOT NULL,
    documento  TEXT,
    codusur1   INTEGER,
    origem     TEXT,
    criado_em  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS codigo_map (tipo TEXT, chave TEXT, codigo INTEGER, PRIMARY KEY (tipo, chave));
"""

# o que o vendedor manda (app) ↔ campo do cadastro do ERP
MAPA = (('nome', 'razao_social'), ('fantasia', 'fantasia'), ('telefone', 'telefone'), ('email', 'email'),
        ('endereco', 'endereco'), ('bairro', 'bairro'), ('cidade', 'cidade'), ('uf', 'uf'), ('cep', 'cep'),
        ('contato', 'contato'))

_PRONTO_APP = False


def garantir_tabelas_app(conn):
    global _PRONTO_APP
    if _PRONTO_APP:
        return
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute(DDL_APP)
    conn.commit()
    _PRONTO_APP = True


def so_digitos(v):
    return re.sub(r'\D', '', str(v or ''))


def _norm(campo, v, completo=False):
    """Forma comparável. Telefone: por padrão só os últimos 8 dígitos (para APONTAR divergência sem
    alarme por DDD/9º dígito escrito diferente); `completo=True` compara DDD + número (para concluir que
    o ERP ficou igual à correção — senão uma correção de DDD sumiria)."""
    if v in (None, ''):
        return ''
    if campo in ('telefone', 'cep', 'cnpj', 'whatsapp', 'celular'):
        d = so_digitos(v)
        if campo in ('telefone', 'celular', 'whatsapp'):
            d = d[2:] if d.startswith('55') and len(d) > 11 else d      # sem o código do país
            d = d.lstrip('0')                                           # sem o 0 da operadora/DDD
            return d if completo else d[-8:]
        return d
    s = unicodedata.normalize('NFKD', str(v)).encode('ascii', 'ignore').decode().lower()
    return ' '.join(re.sub(r'[^a-z0-9@. ]', ' ', s).split())


# ───────────── 1. pré-cadastro ─────────────

def registrar_pre_cadastro(conn, pedido_id, cliente_novo, codusur, vendedor_nome, usuario_id):
    """Liga o pedido a um pré-cadastro (cria ou reaproveita o do mesmo documento em aberto). Devolve o id."""
    garantir_tabelas_app(conn)
    doc = so_digitos((cliente_novo or {}).get('cnpj'))
    with conn.cursor() as cur:
        pid = None
        if len(doc) in (11, 14):
            cur.execute("SELECT id FROM cliente_pre_cadastro WHERE documento = %s AND status = 'aguardando' ORDER BY id LIMIT 1",
                        (doc,))
            r = cur.fetchone()
            pid = r[0] if r else None
        if pid is None:
            cur.execute("INSERT INTO cliente_pre_cadastro (documento, dados, codusur, vendedor_nome, usuario_id) "
                        "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                        (doc, json.dumps(cliente_novo or {}, ensure_ascii=False), codusur, vendedor_nome, usuario_id))
            pid = cur.fetchone()[0]
        cur.execute("UPDATE pedido SET pre_cadastro_id = %s WHERE id = %s", (pid, pedido_id))
    conn.commit()
    return pid


def pre_cadastro_aberto(conn, documento):
    """Pré-cadastro em aberto do mesmo documento (aviso de duplicidade no app)."""
    garantir_tabelas_app(conn)
    doc = so_digitos(documento)
    if len(doc) not in (11, 14):
        return None
    with conn.cursor() as cur:
        cur.execute("SELECT id, dados->>'nome', vendedor_nome, criado_em FROM cliente_pre_cadastro "
                    "WHERE documento = %s AND status = 'aguardando' ORDER BY id LIMIT 1", (doc,))
        r = cur.fetchone()
    return {'id': r[0], 'nome': r[1], 'vendedor': r[2], 'criado_em': r[3].isoformat()} if r else None


def listar(conn, status=None):
    garantir_tabelas_app(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT p.id, p.documento, p.dados, p.status, p.codusur, p.vendedor_nome, p.criado_em, p.codcli, p.erp_ref, "
                    "p.vinculado_em, p.divergencias, (SELECT count(*) FROM pedido x WHERE x.pre_cadastro_id = p.id) "
                    "FROM cliente_pre_cadastro p" + (" WHERE p.status = %s" if status else "") + " ORDER BY p.criado_em DESC",
                    (status,) if status else ())
        out = []
        for (i, doc, dados, st, cu, vn, em, cc, ref, vem, div, npeds) in cur.fetchall():
            div = div or []
            out.append({'id': i, 'documento': doc, 'dados': dados or {}, 'status': st, 'codusur': cu, 'vendedor': vn,
                        'criado_em': em.isoformat(), 'codcli': cc, 'erp_ref': ref,
                        'vinculado_em': vem.isoformat() if vem else None, 'divergencias': div,
                        'divergencias_abertas': sum(1 for d in div if not d.get('resolvido')), 'pedidos': npeds})
    return out


def resolver_divergencia(conn, ana, codcli, campo, acao, usuario):
    """acao = 'manter_erp' (fica o do ERP) ou 'usar_vendedor' (vira correção na plataforma).
    A correção é gravada ANTES de dar a divergência por resolvida: se o valor do vendedor for inválido
    (ex.: telefone sem DDD), nada muda e o erro volta para a tela."""
    garantir_tabelas_app(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT id, divergencias FROM cliente_pre_cadastro WHERE codcli = %s AND status = 'vinculado' "
                    "ORDER BY vinculado_em DESC LIMIT 1", (codcli,))
        r = cur.fetchone()
    if not r:
        raise LookupError('Sem pré-cadastro vinculado a este cliente')
    pid, div = r[0], r[1] or []
    alvo = next((d for d in div if d['campo'] == campo and not d.get('resolvido')), None)
    if not alvo:
        raise LookupError('Divergência não encontrada (ou já resolvida)')
    if acao == 'usar_vendedor':
        cad.salvar(ana, conn, codcli, {alvo['campo_cadastro']: alvo['vendedor']}, usuario)   # ValueError sobe
    alvo['resolvido'] = acao
    with conn.cursor() as cur:
        cur.execute("UPDATE cliente_pre_cadastro SET divergencias = %s WHERE id = %s", (json.dumps(div, ensure_ascii=False), pid))
    conn.commit()
    return div


def vincular_manual(app, ana, pedido_id, codcli, usuario):
    """O faturamento ligou à mão o pedido de cliente novo a um cliente da base: fecha o pré-cadastro, liga os
    outros pedidos dele e grava documento → código (a sincronia nunca cria um 2º código para o mesmo cliente)."""
    garantir_tabelas_app(app)
    with app.cursor() as cur:
        cur.execute("SELECT p.id, p.documento FROM cliente_pre_cadastro p JOIN pedido x ON x.pre_cadastro_id = p.id "
                    "WHERE x.id = %s AND p.status = 'aguardando'", (pedido_id,))
        r = cur.fetchone()
        if not r:
            return False
        pre, doc = r
        cur.execute("UPDATE cliente_pre_cadastro SET status = 'vinculado', codcli = %s, vinculado_em = NOW(), "
                    "erp_ref = 'vínculo manual', divergencias = '[]' WHERE id = %s", (codcli, pre))
        cur.execute("SELECT cliente_nome FROM pedido WHERE id = %s", (pedido_id,))
        nome = cur.fetchone()[0]
        cur.execute("UPDATE pedido SET codcli = %s, cliente_nome = %s, atualizado_em = NOW() "
                    "WHERE pre_cadastro_id = %s AND codcli IS NULL", (codcli, nome, pre))
    app.commit()
    if len(doc) in (11, 14):
        with ana.cursor() as cur:
            cur.execute(DDL_ANA)
            cur.execute("INSERT INTO codigo_map VALUES ('cliente', %s, %s) ON CONFLICT DO NOTHING", ('doc:' + doc, codcli))
            cur.execute("SELECT to_regclass('athenas_cliente')")
            if cur.fetchone()[0]:
                cur.execute("UPDATE athenas_cliente SET codcli = %s WHERE cnpj = %s AND codcli IS NULL", (codcli, doc))
        ana.commit()
    return True


# ───────────── 3/4/5. sincronia ─────────────

def _novo_codigo(cur, documento):
    cur.execute("SELECT codigo FROM codigo_map WHERE tipo = 'cliente' AND chave = %s", ('doc:' + documento,))
    r = cur.fetchone()
    if r:
        return r[0]
    cur.execute("SELECT coalesce(max(codigo), 0) + 1 FROM codigo_map WHERE tipo = 'cliente'")
    cod = cur.fetchone()[0]
    cur.execute("SELECT coalesce(max(codcli), 0) + 1 FROM pcclient")
    cod = max(cod, cur.fetchone()[0])
    cur.execute("INSERT INTO codigo_map VALUES ('cliente', %s, %s)", ('doc:' + documento, cod))
    return cod


def garantir_clientes_extra(cur):
    """Recoloca em pcclient os clientes que nasceram de pré-cadastro (a carga da planilha regrava pcclient)."""
    cur.execute("SELECT to_regclass('cliente_extra')")
    if not cur.fetchone()[0]:
        return 0
    cur.execute("""INSERT INTO pcclient (codcli, cliente, fantasia, codusur1, bloqueio)
                   SELECT e.codcli, e.cliente, e.cliente, e.codusur1, 'N' FROM cliente_extra e
                   WHERE NOT EXISTS (SELECT 1 FROM pcclient p WHERE p.codcli = e.codcli)""")
    return cur.rowcount


def sincronizar(app, ana, usuario=None):
    """Roda os passos 3–5. `app` = conexão do banco do app; `ana` = banco analítico (com a carga do Athenas).
    Devolve um resumo. Idempotente: pode rodar quantas vezes quiser."""
    usuario = usuario or {'id': None, 'nome': 'Sincronia com o ERP'}
    garantir_tabelas_app(app)
    resumo = {'vinculados': 0, 'novos_na_base': 0, 'pedidos_ligados': 0, 'divergencias': 0, 'atualizados_no_erp': 0,
              'aguardando': 0}
    with ana.cursor() as cur:
        cur.execute(DDL_ANA)
        cur.execute("SELECT to_regclass('athenas_cliente')")
        tem_erp = bool(cur.fetchone()[0])
    ana.commit()
    if not tem_erp:
        return {**resumo, 'aviso': 'Sem carga do ERP: nada a sincronizar'}

    # pedido de cliente novo anterior ao pré-cadastro (ou que escapou dele): entra no ciclo também
    with app.cursor() as cur:
        cur.execute("SELECT id, cliente_novo, codusur, vendedor_nome, usuario_id FROM pedido "
                    "WHERE codcli IS NULL AND cliente_novo IS NOT NULL AND pre_cadastro_id IS NULL AND status <> 'cancelado'")
        orfaos = cur.fetchall()
    for ped, cn, cu, vn, uid in orfaos:
        registrar_pre_cadastro(app, ped, cn or {}, cu, vn, uid)

    with app.cursor() as cur:
        cur.execute("SELECT id, documento, dados, codusur FROM cliente_pre_cadastro WHERE status = 'aguardando'")
        pendentes = cur.fetchall()
    for pid, doc, dados, codusur in pendentes:
        dados = dados or {}
        if len(doc) not in (11, 14):
            resumo['aguardando'] += 1
            continue
        with ana.cursor() as cur:
            cur.execute("""SELECT empresa, codpessoa, codcli, nome, fantasia, telefone, celular, email, endereco, bairro,
                                  cidade, uf, cep, contato FROM athenas_cliente WHERE cnpj = %s
                           ORDER BY (codcli IS NOT NULL) DESC, empresa LIMIT 1""", (doc,))
            r = cur.fetchone()
            if not r:
                resumo['aguardando'] += 1
                continue
            (emp, codp, codcli, nome, fant, fone, cel, email, end, bairro, cid, uf, cep, cont) = r
            if codcli is None:
                codcli = _novo_codigo(cur, doc)
                nome_base = (dados.get('fantasia') or fant or nome or dados.get('nome') or 'Cliente').strip()
                cur.execute("INSERT INTO cliente_extra (codcli, cliente, documento, codusur1, origem) VALUES (%s,%s,%s,%s,%s) "
                            "ON CONFLICT (codcli) DO NOTHING", (codcli, nome_base, doc, codusur, f'pré-cadastro {pid}'))
                cur.execute("UPDATE athenas_cliente SET codcli = %s WHERE cnpj = %s AND codcli IS NULL", (codcli, doc))
                garantir_clientes_extra(cur)
                cur.execute("UPDATE pcclient SET municent = %s, estent = %s, telent = %s, telcelent = %s "
                            "WHERE codcli = %s", (cid, (uf or '')[:2] or None, fone, cel, codcli))
                resumo['novos_na_base'] += 1
            cur.execute("SELECT cliente FROM pcclient WHERE codcli = %s", (codcli,))
            rr = cur.fetchone()
            nome_cli = rr[0] if rr else (fant or nome)
        ana.commit()
        erp = {'razao_social': nome, 'fantasia': fant, 'telefone': cel or fone, 'email': email, 'endereco': end,
               'bairro': bairro, 'cidade': cid, 'uf': uf, 'cep': cep, 'contato': cont}
        divs = []
        for campo_app, campo_cad in MAPA:
            v_vend, v_erp = dados.get(campo_app), erp.get(campo_cad)
            if not v_vend:
                continue
            a, b = _norm(campo_app, v_vend), _norm(campo_app, v_erp)
            if a and a != b and not (campo_app == 'endereco' and b and (a in b or b in a)):
                divs.append({'campo': campo_app, 'campo_cadastro': campo_cad, 'rotulo': cad.ROTULOS.get(campo_cad, campo_cad),
                             'vendedor': str(v_vend), 'erp': v_erp, 'resolvido': None})
        with app.cursor() as cur:
            cur.execute("UPDATE cliente_pre_cadastro SET status = 'vinculado', codcli = %s, erp_ref = %s, vinculado_em = NOW(), "
                        "divergencias = %s WHERE id = %s", (codcli, f'{emp}:{codp}', json.dumps(divs, ensure_ascii=False), pid))
            cur.execute("UPDATE pedido SET codcli = %s, cliente_nome = %s, atualizado_em = NOW() "
                        "WHERE pre_cadastro_id = %s AND codcli IS NULL RETURNING id", (codcli, nome_cli, pid))
            ligados = [x[0] for x in cur.fetchall()]
            for ped in ligados:
                cur.execute("INSERT INTO pedido_evento (pedido_id, usuario_id, usuario_nome, evento, detalhe) VALUES (%s,%s,%s,%s,%s)",
                            (ped, usuario.get('id'), usuario.get('nome'), 'cliente_vinculado',
                             json.dumps({'codcli': codcli, 'cliente': nome_cli, 'origem': 'cadastro no ERP'}, ensure_ascii=False)))
        app.commit()
        resumo['vinculados'] += 1
        resumo['pedidos_ligados'] += len(ligados)
        resumo['divergencias'] += len(divs)

    # 5. correção da plataforma que o ERP passou a ter igual: sai da lista "atualizar no Athenas"
    cad.garantir_tabelas(app)
    corr = cad._correcoes(app)
    if corr:
        erp_todos = cad._erp(ana, list(corr))
        for codcli, x in corr.items():
            base = erp_todos.get(codcli) or {}
            for campo, v in list(x['dados'].items()):
                if campo == 'observacao' or not v:
                    continue
                if base.get(campo) and _norm(campo, v, completo=True) == _norm(campo, base.get(campo), completo=True):
                    if cad.remover_correcao(app, codcli, campo, {'id': None, 'nome': 'Sincronia com o ERP'}):
                        resumo['atualizados_no_erp'] += 1
    return resumo
