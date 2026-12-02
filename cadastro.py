"""Cadastro do cliente: dado do ERP (carga do Athenas) + correções feitas na plataforma.

A carga noturna REGRAVA as tabelas do ERP (athenas_cliente) todo dia — uma correção gravada lá
sumiria no dia seguinte. Por isso a correção mora no banco do app (`cliente_cadastro`), por cima do
ERP: campo corrigido vale até alguém desfazer; campo não corrigido acompanha o ERP. Toda mudança
vai para o histórico (`cliente_cadastro_hist`) com quem, quando, antes e depois.

O nome do cliente na plataforma (o das análises) NÃO é editado aqui: ele vem da base de vendas e
amarra relatórios; "razão social" é o campo fiscal e pode ser corrigido.
"""
import json
import re

CAMPOS = ('razao_social', 'fantasia', 'cnpj', 'telefone', 'celular', 'whatsapp', 'email', 'contato',
          'endereco', 'bairro', 'cidade', 'uf', 'cep', 'observacao')
ROTULOS = {'razao_social': 'Razão social', 'fantasia': 'Nome fantasia', 'cnpj': 'CNPJ/CPF', 'telefone': 'Telefone',
           'celular': 'Celular', 'whatsapp': 'WhatsApp', 'email': 'E-mail', 'contato': 'Contato', 'endereco': 'Endereço', 'bairro': 'Bairro',
           'cidade': 'Cidade', 'uf': 'UF', 'cep': 'CEP', 'observacao': 'Observação'}

DDL = """
CREATE TABLE IF NOT EXISTS cliente_cadastro (
    codcli        INTEGER PRIMARY KEY,
    dados         JSONB NOT NULL DEFAULT '{}'::jsonb,
    atualizado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    usuario_id    INTEGER,
    usuario_nome  TEXT
);
CREATE TABLE IF NOT EXISTS cliente_cadastro_hist (
    id           SERIAL PRIMARY KEY,
    codcli       INTEGER NOT NULL,
    quando       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    usuario_id   INTEGER,
    usuario_nome TEXT,
    campo        TEXT NOT NULL,
    antes        TEXT,
    depois       TEXT
);
CREATE INDEX IF NOT EXISTS ix_cliente_cadastro_hist ON cliente_cadastro_hist (codcli, quando DESC);
"""

_PRONTO = False


def garantir_tabelas(conn):
    global _PRONTO
    if _PRONTO:
        return
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute(DDL)
    conn.commit()
    _PRONTO = True


def _so_digitos(v):
    return re.sub(r'\D', '', str(v or ''))


def numeros_fone(valor, ddd=None):
    """Telefones de um campo, limpos: [(DDD + número, 'movel' | 'fixo')].
    Tira 55 do país, zero e código de operadora da frente; celular no formato antigo (10 dígitos começando
    em 6–9 depois do DDD) ganha o 9; número sem DDD usa o `ddd` dado (de outro telefone do cliente).
    Aceita mais de um número no campo ("28 3522-1100 / 28 99988-7766")."""
    out = []
    for parte in re.split(r'[/;,|]|\s+(?:e|ou)\s+', str(valor or '')):
        d = _so_digitos(parte).lstrip('0')
        if not d:
            continue
        if len(d) in (12, 13):
            d = d[2:]                      # 55 do país ou código de operadora (0xx)
        if len(d) in (8, 9) and ddd:
            d = ddd + d
        if len(d) == 10 and d[2] in '6789':
            d = d[:2] + '9' + d[2:]        # celular antigo, sem o nono dígito
        if len(d) == 11 and d[2] == '9':
            out.append((d, 'movel'))
        elif len(d) == 10 and d[2] in '2345':
            out.append((d, 'fixo'))
    return out


def contato(cad):
    """Para os botões do app: {'ligar', 'whatsapp', 'whatsapp_de'} (só dígitos, com DDD, sem 55).
    WhatsApp = o campo WhatsApp do cadastro (vale até fixo: WhatsApp Business); sem ele, o primeiro CELULAR
    do celular ou do telefone. Telefone fixo não vira WhatsApp (o app mostra "Cadastrar WhatsApp")."""
    cad = cad or {}
    campos = ('whatsapp', 'celular', 'telefone')
    soltos = [n for k in campos for n in numeros_fone(cad.get(k))]
    ddd = soltos[0][0][:2] if soltos else None
    f = {k: numeros_fone(cad.get(k), ddd) for k in campos}
    zap, de = (f['whatsapp'][0][0], 'whatsapp') if f['whatsapp'] else (None, None)
    if not zap:
        for k in ('celular', 'telefone'):
            m = next((n for n, tipo in f[k] if tipo == 'movel'), None)
            if m:
                zap, de = m, k
                break
    ligar = next((n for k in ('celular', 'telefone', 'whatsapp') for n, _ in f[k]), None)
    return {'ligar': ligar, 'whatsapp': zap, 'whatsapp_de': de}


def normalizar(campo, valor):
    """Valor limpo para gravar (None = vazio). Levanta ValueError no que dá para checar."""
    v = re.sub(r'\s+', ' ', str(valor or '')).strip()
    if not v:
        return None
    if campo in ('telefone', 'celular', 'whatsapp'):
        ns = numeros_fone(v)
        if not ns:
            raise ValueError(f'{ROTULOS[campo]}: informe DDD + número')
        return ' / '.join(n for n, _ in ns)
    if campo in ('cnpj', 'cep'):
        d = _so_digitos(v)
        if campo == 'cnpj' and len(d) not in (11, 14):
            raise ValueError('CNPJ/CPF deve ter 14 ou 11 números')
        if campo == 'cep' and len(d) != 8:
            raise ValueError('CEP deve ter 8 números')
        return d
    if campo == 'uf':
        if not re.fullmatch(r'[A-Za-z]{2}', v):
            raise ValueError('UF tem 2 letras')
        return v.upper()
    if campo == 'email':
        partes = [p.strip().lower() for p in re.split(r'[;,\s]+', v) if p.strip()]
        for p in partes:
            if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', p):
                raise ValueError(f'E-mail inválido: {p}')
        return '; '.join(partes)
    return v[:300] if campo != 'observacao' else v[:1000]


def _erp(ac, codcli_lista=None):
    """{codcli: dados do ERP} (melhor registro entre as empresas). Vazio sem a carga do Athenas."""
    with ac.cursor() as cur:
        cur.execute("SELECT to_regclass('athenas_cliente')")
        if not cur.fetchone()[0]:
            return {}
        filtro, args = ("AND codcli = ANY(%s)", [list(codcli_lista)]) if codcli_lista is not None else ("", [])
        cur.execute(f"""SELECT DISTINCT ON (codcli) codcli, nome, fantasia, cnpj, telefone, celular, email, contato,
                               endereco, bairro, cidade, uf, cep
                        FROM athenas_cliente WHERE codcli IS NOT NULL {filtro}
                        ORDER BY codcli, (coalesce(telefone, '') <> '') DESC, empresa, cnpj, codpessoa""", args)
        linhas = cur.fetchall()
        # sem vínculo direto (o mesmo cliente com dois nomes na planilha): acha pelas próprias notas
        achados = {r[0] for r in linhas}
        faltam = [cc for cc in codcli_lista if cc not in achados] if codcli_lista is not None else None
        if faltam is None or faltam:
            filtro2, args2 = ("AND f.codcli = ANY(%s)", [faltam]) if faltam is not None else ("", [])
            cur.execute(f"""SELECT DISTINCT ON (f.codcli) f.codcli, a.nome, a.fantasia, a.cnpj, a.telefone, a.celular,
                                   a.email, a.contato, a.endereco, a.bairro, a.cidade, a.uf, a.cep
                            FROM faturamento_vendas f
                            JOIN athenas_nota n ON n.empresa = f.codfilial::int AND n.numero = f.numnota
                            JOIN athenas_cliente a ON a.empresa = n.empresa AND a.codpessoa = n.codpessoa
                            WHERE 1 = 1 {filtro2}
                            GROUP BY f.codcli, a.nome, a.fantasia, a.cnpj, a.telefone, a.celular, a.email, a.contato,
                                     a.endereco, a.bairro, a.cidade, a.uf, a.cep
                            ORDER BY f.codcli, count(*) DESC""", args2)
            linhas += [r for r in cur.fetchall() if r[0] not in achados]
        out = {}
        for r in linhas:
            (cc, nome, fant, cnpj, fone, cel, email, cont, end, bairro, cid, uf, cep) = r
            out[cc] = {'razao_social': nome, 'fantasia': fant, 'cnpj': cnpj, 'telefone': fone, 'celular': cel, 'whatsapp': None,
                       'email': email, 'contato': cont, 'endereco': end, 'bairro': bairro, 'cidade': cid,
                       'uf': uf, 'cep': cep, 'observacao': None}
            out[cc] = {k: (v.strip() if isinstance(v, str) and v.strip() else None) for k, v in out[cc].items()}
        return out


def _correcoes(conn, codcli_lista=None):
    with conn.cursor() as cur:
        if codcli_lista is None:
            cur.execute("SELECT codcli, dados, atualizado_em, usuario_nome FROM cliente_cadastro")
        else:
            cur.execute("SELECT codcli, dados, atualizado_em, usuario_nome FROM cliente_cadastro WHERE codcli = ANY(%s)",
                        (list(codcli_lista),))
        return {cc: {'dados': d or {}, 'em': em.isoformat() if em else None, 'por': por} for cc, d, em, por in cur.fetchall()}


def montar(erp, corr):
    """Cadastro final = correção por cima do ERP; diz quais campos foram corrigidos."""
    base = dict(erp or {k: None for k in CAMPOS})
    dados = (corr or {}).get('dados') or {}
    final = {k: (dados[k] if k in dados else base.get(k)) for k in CAMPOS}
    return {**final, 'corrigidos': sorted(dados), 'erp': {k: base.get(k) for k in CAMPOS},
            'corrigido_em': (corr or {}).get('em'), 'corrigido_por': (corr or {}).get('por')}


def obter(ac, conn, codcli):
    garantir_tabelas(conn)
    return montar(_erp(ac, [codcli]).get(codcli), _correcoes(conn, [codcli]).get(codcli))


def obter_varios(ac, conn, codcli_lista=None):
    """{codcli: cadastro final}. Sem lista = todos os que têm ERP ou correção."""
    garantir_tabelas(conn)
    erp, corr = _erp(ac, codcli_lista), _correcoes(conn, codcli_lista)
    chaves = set(codcli_lista) if codcli_lista is not None else set(erp) | set(corr)
    return {cc: montar(erp.get(cc), corr.get(cc)) for cc in chaves}


def salvar(ac, conn, codcli, novos, usuario):
    """Grava as correções. `novos` = {campo: valor}; valor igual ao do ERP desfaz a correção do campo;
    `None`/vazio apaga o campo (fica vazio mesmo que o ERP tenha). Devolve a lista de campos mudados."""
    garantir_tabelas(conn)
    atual = obter(ac, conn, codcli)
    erp = atual['erp']
    with conn.cursor() as cur:
        cur.execute("SELECT dados FROM cliente_cadastro WHERE codcli = %s FOR UPDATE", (codcli,))
        r = cur.fetchone()
        dados = dict(r[0] or {}) if r else {}
        mudou = []
        for campo, valor in (novos or {}).items():
            if campo not in CAMPOS:
                continue
            # campo que ninguém mexeu não passa pela validação (o ERP pode ter telefone sem DDD etc.)
            if re.sub(r'\s+', ' ', str(valor or '')).strip() == (atual[campo] or ''):
                continue
            v = normalizar(campo, valor)
            if v == atual[campo]:
                continue
            if v == erp.get(campo):
                dados.pop(campo, None)            # voltou ao que o ERP diz: deixa de ser correção
            else:
                dados[campo] = v
            mudou.append(campo)
            cur.execute("INSERT INTO cliente_cadastro_hist (codcli, usuario_id, usuario_nome, campo, antes, depois) "
                        "VALUES (%s,%s,%s,%s,%s,%s)",
                        (codcli, usuario.get('id'), usuario.get('nome'), campo, atual[campo], v))
        if mudou:
            cur.execute("""INSERT INTO cliente_cadastro (codcli, dados, atualizado_em, usuario_id, usuario_nome)
                           VALUES (%s,%s,NOW(),%s,%s)
                           ON CONFLICT (codcli) DO UPDATE SET dados = EXCLUDED.dados, atualizado_em = NOW(),
                               usuario_id = EXCLUDED.usuario_id, usuario_nome = EXCLUDED.usuario_nome""",
                        (codcli, json.dumps(dados, ensure_ascii=False), usuario.get('id'), usuario.get('nome')))
    conn.commit()
    return mudou


def remover_correcao(conn, codcli, campo, usuario, motivo='ERP atualizado'):
    """Tira a correção de um campo (passa a valer o ERP), com registro. Usada pela sincronia quando o
    ERP passou a ter o mesmo valor — mesmo que escrito de outro jeito (formatação)."""
    garantir_tabelas(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT dados FROM cliente_cadastro WHERE codcli = %s FOR UPDATE", (codcli,))
        r = cur.fetchone()
        dados = dict(r[0] or {}) if r else {}
        if campo not in dados:
            conn.rollback()
            return False
        antes = dados.pop(campo)
        cur.execute("UPDATE cliente_cadastro SET dados = %s, atualizado_em = NOW(), usuario_id = %s, usuario_nome = %s "
                    "WHERE codcli = %s", (json.dumps(dados, ensure_ascii=False), usuario.get('id'), usuario.get('nome'), codcli))
        cur.execute("INSERT INTO cliente_cadastro_hist (codcli, usuario_id, usuario_nome, campo, antes, depois) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", (codcli, usuario.get('id'), usuario.get('nome'), campo, antes,
                                                    f'(vale o ERP — {motivo})'))
    conn.commit()
    return True


def historico(conn, codcli, limite=50):
    garantir_tabelas(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT quando, usuario_nome, campo, antes, depois FROM cliente_cadastro_hist "
                    "WHERE codcli = %s ORDER BY quando DESC, id DESC LIMIT %s", (codcli, limite))
        return [{'quando': q.isoformat(), 'usuario': u, 'campo': c, 'rotulo': ROTULOS.get(c, c), 'antes': a, 'depois': d}
                for q, u, c, a, d in cur.fetchall()]
