"""
JOGA Analytics — Backend
Rode: python -X utf8 server.py
Acesse: http://localhost:5000
"""

import os
import re
import time
import json
import functools
import traceback
import secrets
import base64
from datetime import datetime, timedelta, timezone
import psycopg2
from psycopg2.extras import Json
import redis
import requests
import resend
from concurrent.futures import ThreadPoolExecutor
from flask import (
    Flask, Response, jsonify, send_from_directory,
    request, session, redirect, stream_with_context, g, has_request_context
)
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

load_dotenv()

# Resend (envio de email)
resend.api_key = os.getenv('RESEND_API_KEY', '')
RESEND_FROM = os.getenv('RESEND_FROM', 'onboarding@resend.dev')
CRON_HABILITADO = os.getenv('CRON_HABILITADO', 'false').lower() == 'true'

# static_folder=None: NÃO registra a rota automática do Flask. Com static_folder='.' o Flask
# criava `/./<path:filename>` servindo a RAIZ do projeto sem login (/./server.py, /./.env, etc).
# Os assets são servidos pela rota explícita `/static/<path>` (static_assets) e os HTML por
# send_from_directory('.', ...) nas rotas de cada página — nada depende da rota automática.
app = Flask(__name__, static_folder=None)

# ── Chave de sessão ──
# Em produção a SECRET_KEY é OBRIGATÓRIA. Antes havia um fallback fixo ('dev-secret-change-me'):
# se a variável faltasse no deploy, o app subia "funcionando" com chave pública e QUALQUER UM
# podia forjar um cookie de sessão de admin. Falha silenciosa em controle de acesso é pior que
# app fora do ar, então aqui ela derruba o boot.
_EM_PRODUCAO = os.getenv('FLASK_ENV', '').lower() == 'production'
_SECRET = os.getenv('SECRET_KEY', '')
if not _SECRET:
    if _EM_PRODUCAO:
        raise RuntimeError(
            'SECRET_KEY não definida. Em produção ela é obrigatória — sem ela os cookies de '
            'sessão seriam forjáveis. Defina a variável na stack (valor fixo, aleatório e longo; '
            'trocá-la desloga todos os usuários).'
        )
    _SECRET = 'dev-secret-change-me'
    print('[AVISO] SECRET_KEY ausente — usando chave de desenvolvimento. NUNCA em produção.')
app.secret_key = _SECRET

# ── Endurecimento do cookie de sessão ──
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,     # JS não lê o cookie (reduz roubo de sessão via XSS)
    SESSION_COOKIE_SAMESITE='Lax',    # não vai em requisição cross-site (anti-CSRF)
    # Secure só em produção: o dev local roda em HTTP e o flag impediria o login na própria
    # máquina. Em produção os domínios são TLS via Traefik.
    SESSION_COOKIE_SECURE=_EM_PRODUCAO,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)


@app.before_request
def _sessao_expira():
    """Antes a sessão não expirava nunca. Passa a durar 12h, renovando a cada uso — quem está
    trabalhando não é deslogado, quem esqueceu o navegador aberto perde a sessão."""
    session.permanent = True


CORS(app, supports_credentials=True)

# ── Config Power BI ──
from medidas_dax import reconstruir_medidas  # reconstrução das medidas RCA quando MEDIDAS=joga
import provider_sql  # modo DATA_SOURCE=postgres (lê os dados do banco analítico, não do Power BI)
CONFIG = {
    'tenant_id':     os.getenv('POWERBI_TENANT_ID', ''),
    'client_id':     os.getenv('POWERBI_CLIENT_ID', ''),
    'client_secret': os.getenv('POWERBI_CLIENT_SECRET', ''),
    'dataset_id':    os.getenv('POWERBI_DATASET_ID', ''),
    'group_id':      os.getenv('POWERBI_GROUP_ID', ''),
    # ── multi-fonte (produtização) ──
    # Sollis lê do banco analítico (carga do Athenas no formato Winthor). O caminho Power BI
    # segue no código, dormente, e sai rota a rota conforme cada tela for adaptada.
    'data_source':   os.getenv('DATA_SOURCE', 'postgres'),  # postgres | powerbi
    'medidas':       os.getenv('MEDIDAS', 'cliente'),       # cliente | joga (reconstrução própria)
}

# ── Redis (cache compartilhado entre workers) ──
_R = redis.Redis(
    host=os.getenv('REDIS_HOST', 'localhost'),
    port=int(os.getenv('REDIS_PORT', '6379')),
    decode_responses=True,
    socket_connect_timeout=2,
)

# Handle separado, com timeout curto de LEITURA, usado só no caminho do login.
# Motivo: o cliente acima não define socket_timeout — se o Redis aceitar a conexão e travar
# (sobrecarga, rede ruim), a chamada fica pendurada. Isso é tolerável num cache de dashboard,
# mas inaceitável no login, que passaria a não responder. Aqui a camada por IP é acessória:
# melhor perdê-la em 1s do que segurar a autenticação. O cache principal segue com a folga
# maior, porque lá há payloads grandes (carteira completa) que legitimamente demoram mais.
_R_LOGIN = redis.Redis(
    host=os.getenv('REDIS_HOST', 'localhost'),
    port=int(os.getenv('REDIS_PORT', '6379')),
    decode_responses=True,
    socket_connect_timeout=1,
    socket_timeout=1,
)
_CACHE_TTLS = {
    'dax_agregado':  3600,
    'dax_lista':      300,
    'metadata':     86400,
    'token_pbi':     3000,
}


def _cache_ns(key):
    """Prefixa TODA chave de cache com a FONTE DE DADOS.

    ⚠️ Sem isso, um Redis compartilhado entre modos serve dado de uma fonte para a outra. Foi um
    caso real (07/2026): rodar o app em modo demo (`DATA_SOURCE=postgres`, base sintética) gravou
    o mapa de vendedores da DEMO na mesma chave que a produção usa; na volta ao Power BI o cache
    respondeu com os 114 vendedores sintéticos e os códigos reais viraram "RCA 950" na tela.

    É a mesma família do que a rede de segurança do `execute_dax` já protege — dado de uma fonte
    aparecendo na outra — só que pela porta do cache, que aquela guarda não cobre. Em produção as
    stacks têm Redis próprio, então o estrago fica no ambiente local; mas é justamente ali que se
    valida antes de subir, e validação com dado errado é pior que validação nenhuma.

    O banco analítico entra na chave porque dois Postgres diferentes (demo × Winthor de um
    cliente) colidiriam do mesmo jeito."""
    fonte = CONFIG['data_source']
    if fonte == 'postgres':
        fonte += ':' + os.getenv('ANALYTICS_DB_NAME', 'joga_demo')
    emp = _empresa_req()
    ger = _geracao_cache()
    pre = f'{fonte}:g{ger}' if ger else fonte
    return f'{pre}:{key}' if not emp else f'{pre}:emp{emp}:{key}'


def _geracao_cache():
    """Geração do cache de dados. Trocar o vendedor (ou outra mudança que vale para tudo) INCREMENTA a
    geração em vez de só apagar chaves: um cálculo que já estava rodando antes da troca (a carteira leva
    ~13 s) grava na geração velha, que ninguém mais lê — senão ele regravava o dado antigo depois da limpeza."""
    if has_request_context() and 'geracao_cache' in g:
        return g.geracao_cache
    try:
        v = int(_R.get('multpel:cache:geracao') or 0)
    except (redis.RedisError, ValueError):
        v = 0
    if v != _GER_VISTA['v']:          # base mudou (carga/troca): o "hoje" da base também pode ter mudado
        _GER_VISTA['v'] = v
        provider_sql.esquecer_hoje()
    if has_request_context():
        g.geracao_cache = v
    return v


_GER_VISTA = {'v': None}


def _cache_ns_todas(padrao):
    """Padrões de chave para as duas empresas e para "as duas" (invalidação)."""
    fonte = CONFIG['data_source']
    if fonte == 'postgres':
        fonte += ':' + os.getenv('ANALYTICS_DB_NAME', 'joga_demo')
    return [f'{fonte}:{padrao}', f'{fonte}:emp*:{padrao}']


# ── filtro de empresa (Sollis × Active) ──
# O painel guarda a escolha no cookie `empresa` (1, 2 ou vazio = as duas). Vale só para LEITURA (GET) e
# nunca para o app do vendedor (cabeçalho X-App: vendas), que trabalha com as duas empresas.
def _empresa_req():
    if not has_request_context():
        return None
    if 'empresa_req' in g:
        return g.empresa_req
    emp = None
    v = (request.cookies.get('empresa') or '').strip()
    if v.isdigit() and request.method == 'GET' and request.headers.get('X-App') != 'vendas' \
            and not request.path.startswith(_SEM_FILTRO_EMPRESA):
        emp = int(v) if int(v) in _empresas_validas() else None
    g.empresa_req = emp
    return emp


# app do vendedor e telas de operação (fila, cadastros, admin, preços) trabalham sempre com as duas
_SEM_FILTRO_EMPRESA = ('/api/vendas/', '/vendas', '/api/faturamento', '/faturamento', '/api/cadastro', '/cadastros',
                       '/api/admin', '/admin')
_EMPRESAS = {'em': 0.0, 'v': {}}


def _empresas_validas():
    """{codfilial: nome} da base analítica (cache de 10 min)."""
    if time.time() - _EMPRESAS['em'] < 600:
        return _EMPRESAS['v']
    v = {}
    try:
        with provider_sql._conectar() as ac, ac.cursor() as cur:
            cur.execute("SELECT to_regclass('public.empresa')")
            if cur.fetchone()[0]:
                cur.execute("SELECT codfilial, nome FROM public.empresa ORDER BY codfilial")
                v = {int(str(c).strip()): n for c, n in cur.fetchall() if str(c).strip().isdigit()}
    except Exception as e:  # noqa: BLE001
        print(f"[empresa] lista indisponível ({e})")
    _EMPRESAS.update(em=time.time(), v=v)
    return v


provider_sql.EMPRESA_ATUAL = _empresa_req


def _cache_get(key):
    try:
        raw = _R.get(_cache_ns(key))
        return json.loads(raw) if raw else None
    except redis.RedisError:
        return None


def _cache_set(key, data, ttl_tipo='dax_agregado'):
    try:
        _R.setex(_cache_ns(key), _CACHE_TTLS[ttl_tipo], json.dumps(data, default=str))
    except redis.RedisError:
        pass


def cache_key_for_user(endpoint, params=None):
    sups = _session_supervisores()
    parts = [
        'multpel', endpoint,
        f"role={session.get('role', 'anon')}",
        f"usur={session.get('codusur', '-')}",
        f"supv={','.join(str(s) for s in sups) if sups else '-'}",
    ]
    if params:
        parts.append(json.dumps(params, sort_keys=True))
    return ':'.join(parts)


# ── Banco de dados ──
def get_db():
    return psycopg2.connect(
        host=os.getenv('DB_HOST', 'localhost'),
        port=os.getenv('DB_PORT', '5432'),
        dbname=os.getenv('DB_NAME', 'multpel_db'),
        user=os.getenv('DB_USER', 'postgres'),
        password=os.getenv('DB_PASSWORD', ''),
    )


# ── Config global (tabela multpel_config, chave/valor) ──
def _config_get(chave, default=None):
    """Lê um valor de multpel_config. Silencioso em erro → default (nunca derruba request).
    Fecha a conexão mesmo em erro (ex.: tabela ainda não migrada) pra não vazar conexão."""
    conn = None
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT valor FROM multpel_config WHERE chave = %s", (chave,))
        row = cur.fetchone()
        cur.close()
        return row[0] if row and row[0] is not None else default
    except Exception:
        return default
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _config_set(chave, valor):
    """Upsert de um valor em multpel_config."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO multpel_config (chave, valor, atualizado_em) VALUES (%s, %s, NOW()) "
        "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor, atualizado_em = NOW()",
        (chave, str(valor)),
    )
    conn.commit()
    cur.close()
    conn.close()


def _cobertura_limiar_pct():
    """Limiar de baixa performance (%) — configurável no Admin. Default 85 = o piso das faixas
    de nota (régua única de cobertura, João 29/09/2026; era 60)."""
    try:
        return float(_config_get('cobertura_limiar_pct', str(int(cob.LIMIAR_PADRAO))))
    except (TypeError, ValueError):
        return cob.LIMIAR_PADRAO


def _cobertura_coberto_dias():
    """Janela 'em dia' default (dias) — configurável, default 60 (régua única; era 30)."""
    try:
        return int(float(_config_get('cobertura_coberto_dias', str(cob.COBERTO_DIAS_PADRAO))))
    except (TypeError, ValueError):
        return cob.COBERTO_DIAS_PADRAO


# ── Decorators de autenticação ──
# Usuário desativado perde a sessão aberta NA HORA. Antes ela seguia viva (12h renovando a cada uso — e o
# app do vendedor, aberto todo dia, nunca expirava): vendedor que saiu continuava vendo a carteira.
_USUARIOS_OFF = 'multpel:usuarios_desativados'


def _marcar_acesso(user_id, ativo):
    try:
        if ativo is False:
            _R.sadd(_USUARIOS_OFF, int(user_id))
        elif ativo:
            _R.srem(_USUARIOS_OFF, int(user_id))
    except (redis.RedisError, TypeError, ValueError) as e:
        print(f"[acesso] marcar {user_id}: {e}")


def _acesso_revogado():
    uid = session.get('user_id')
    try:
        return bool(uid) and bool(_R.sismember(_USUARIOS_OFF, int(uid)))
    except (redis.RedisError, TypeError, ValueError):
        return False   # Redis fora: não derruba ninguém (o login continua checando `ativo`)


def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' in session and _acesso_revogado():
            session.clear()
        if 'user_id' not in session:
            if '/api/' in request.path:
                return jsonify({'ok': False, 'error': 'Não autenticado'}), 401
            return redirect('/login')
        if session.get('must_change_password') and request.path not in ('/trocar-senha', '/api/trocar-senha'):
            if '/api/' in request.path:
                return jsonify({'ok': False, 'error': 'Troque a senha antes de continuar', 'redirect': '/trocar-senha'}), 403
            return redirect('/trocar-senha')
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' in session and _acesso_revogado():
            session.clear()
        if 'user_id' not in session:
            return jsonify({'ok': False, 'error': 'Não autenticado'}), 401
        if session.get('role') != 'admin':
            return jsonify({'ok': False, 'error': 'Acesso negado'}), 403
        return f(*args, **kwargs)
    return decorated


# ── Áreas do sistema (Comercial × Compras) ──
# Duas coisas diferentes que se combinam:
#   MODULOS         → o que a EMPRESA comprou (env var da stack; uma instância por cliente)
#   multpel_users.areas → o que a PESSOA pode acessar
# O acesso real é a interseção. Assim, num cliente que só comprou o Estoque, todo usuário
# fica com 1 área efetiva e cai direto no Compras, sem nenhum caso especial no código.
# Sollis: só existe o Comercial (o módulo Compras não faz parte desta plataforma).
MODULOS = [m.strip() for m in os.getenv('MODULOS', 'comercial').split(',') if m.strip()]

AREAS_VALIDAS = ('comercial', 'compras')


def normalizar_areas(bruto):
    """Normaliza a coluna `areas` (JSONB) numa lista. Base legada/NULL/vazio → ['comercial'],
    que preserva o comportamento de antes da fusão: ninguém ganha Compras por acidente."""
    if isinstance(bruto, list):
        lista = [str(a).strip() for a in bruto if str(a).strip()]
    elif isinstance(bruto, str) and bruto.strip():
        try:
            lista = [str(a).strip() for a in json.loads(bruto)]
        except (ValueError, TypeError):
            lista = [a.strip() for a in bruto.split(',') if a.strip()]
    else:
        lista = []
    lista = [a for a in lista if a in AREAS_VALIDAS]
    return lista or ['comercial']


def areas_efetivas():
    """O que o usuário logado realmente enxerga: suas áreas ∩ os módulos contratados."""
    return [a for a in (session.get('areas') or []) if a in MODULOS]


def tem_area(area):
    return area in areas_efetivas()


def destino_pos_login():
    """Para onde mandar o usuário logado. Uma área só → direto pra ela (sem portal nem
    seletor). Duas áreas → respeita o 'fixar' do portal (area_padrao)."""
    efetivas = areas_efetivas()
    if not efetivas:
        return None                     # sem área contratada/liberada — chamador trata
    if len(efetivas) == 1:
        return '/estoque/' if efetivas[0] == 'compras' else '/'
    padrao = session.get('area_padrao') or 'portal'
    if padrao in ('comercial', 'compras'):
        return '/estoque/' if padrao == 'compras' else '/'
    return '/portal'


# ── Guarda de módulo do Comercial ──
# O Comercial tem ~92 rotas declaradas direto no app (não é blueprint), então não dá pra
# "não registrar". A guarda nega no request. Regra DENY BY DEFAULT: em vez de listar o que
# bloquear (e esquecer a rota nova de amanhã), listamos o pouco que é neutro e barramos o resto.
_ROTAS_NEUTRAS = {
    '/login', '/api/login', '/logout', '/health', '/portal', '/api/me',
    '/api/me/area-padrao', '/trocar-senha', '/api/trocar-senha', '/api/status',
    '/multpel-logo.png',
    # /uso (adoção da ferramenta) é administrativa como o /admin: não pertence a área nenhuma.
    # Sem estar aqui, a guarda a trataria como página do Comercial e ela sairia 404 em instância
    # só-Compras e 403 para o admin sem a área comercial — quebrando justamente para quem deve
    # abrir. Quem protege é o @admin_required. (`/api/admin/uso` já entra por _PREFIXOS_NEUTROS.)
    '/uso',
}

# Administração do sistema NÃO pertence a nenhuma área: a tela gerencia usuários das duas
# (é lá que se libera a área Compras, o comprador vinculado e os relatórios de Compras).
# Tratá-la como página do Comercial travava em 403 o admin que só tem Compras — que ficaria
# sem conseguir administrar o próprio sistema. Quem protege aqui é o @admin_required.
_PREFIXOS_NEUTROS = ('/admin', '/api/admin/')

# Metadados (mapas de vendedor/supervisor/comprador) alimentam os campos do Admin, então um
# admin sem a área Comercial precisa deles. Mas são @login_required, não @admin_required —
# liberar o prefixo para todos deixaria um usuário comum de Compras listar a força de vendas.
# Por isso a exceção é condicional: admin sempre, os demais só com a área Comercial.
_PREFIXO_METADADOS = '/api/_internal/'


def _rota_neutra(p):
    return p in _ROTAS_NEUTRAS or p.startswith(_PREFIXOS_NEUTROS)


@app.before_request
def _guard_comercial():
    """Duas checagens para as rotas do Comercial, na ordem certa:

    1) MÓDULO — a empresa contratou o Comercial? Se não, a rota nem existe (404).
    2) ÁREA   — este usuário tem acesso ao Comercial? Se não, 403.

    O (2) é indispensável: as ~92 rotas do Comercial só tinham @login_required, então um
    usuário exclusivo de Compras abria /carteira normalmente. O lado do Estoque já barrava
    pelo guard do blueprint; aqui é o espelho que faltava.
    """
    p = request.path
    if _rota_neutra(p) or p.startswith('/static/') or p.startswith('/estoque'):
        return

    # 1) Módulo não contratado nesta instância
    if 'comercial' not in MODULOS:
        # A raiz é o endereço que o usuário digita. Num cliente que só tem Compras ela deve
        # levar ao produto, não a um 404 — 404 na home passa impressão de sistema quebrado.
        if p == '/':
            return redirect('/estoque/' if 'compras' in MODULOS else '/login')
        if '/api/' in p:
            return jsonify({'ok': False, 'error': 'Módulo Comercial não contratado'}), 404
        return Response('Módulo Comercial não contratado', status=404)

    # 2) Usuário sem a área Comercial (só decide para quem já está logado; quem não está cai
    #    no login_required de cada rota, que trata redirect/401).
    if 'user_id' in session and not tem_area('comercial'):
        # Metadados liberados para admin (precisa deles para editar usuários do Comercial).
        if p.startswith(_PREFIXO_METADADOS) and session.get('role') == 'admin':
            return
        if p == '/':
            destino = destino_pos_login()
            if destino and destino != '/':
                return redirect(destino)
        if '/api/' in p:
            return jsonify({'ok': False, 'error': 'Sem acesso ao módulo Comercial'}), 403
        return Response('Sem acesso ao módulo Comercial', status=403)


# ── Power BI: token cacheado ──
def get_token_cached():
    cached = _cache_get('multpel:pbi:token')
    if cached:
        return cached
    url = f"https://login.microsoftonline.com/{CONFIG['tenant_id']}/oauth2/v2.0/token"
    resp = requests.post(url, data={
        'grant_type': 'client_credentials',
        'client_id': CONFIG['client_id'],
        'client_secret': CONFIG['client_secret'],
        'scope': 'https://analysis.windows.net/powerbi/api/.default'
    }, timeout=30)
    resp.raise_for_status()
    token = resp.json()['access_token']
    _cache_set('multpel:pbi:token', token, 'token_pbi')
    return token


def execute_dax(token, query, dataset_id=None):
    # Rede de segurança da produtização: em modo BD, NENHUMA query deve chegar ao Power BI. Um
    # endpoint ainda não branchado (ex.: drill de cliente) falha ALTO aqui e degrada pra vazio via
    # o try/except do chamador — em vez de vazar dado REAL do cliente numa instância de demo.
    if CONFIG['data_source'] == 'postgres':
        raise RuntimeError('execute_dax em modo postgres — endpoint não branchado (não bater no BI do cliente)')
    if CONFIG['medidas'] == 'joga':          # cliente sem medidas no BI → traz a reconstrução JOGA
        query = reconstruir_medidas(query)
    ds = dataset_id or CONFIG['dataset_id']
    url = (
        f"https://api.powerbi.com/v1.0/myorg/groups/"
        f"{CONFIG['group_id']}/datasets/{ds}/executeQueries"
    )
    headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}
    body = {'queries': [{'query': query}], 'serializerSettings': {'includeNulls': True}}
    resp = requests.post(url, json=body, headers=headers, timeout=120)
    resp.raise_for_status()
    return resp.json()


def retry_dax(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ultima = None
        for tent in range(3):
            try:
                return fn(*args, **kwargs)
            except requests.HTTPError as e:
                ultima = e
                code = e.response.status_code
                msg = (e.response.text or '').lower()
                if 'refresh' in msg or 'processing' in msg:
                    time.sleep(30)
                elif code in (401, 502, 503, 504):
                    time.sleep(2 ** tent)
                else:
                    raise
        raise ultima
    return wrapper


def executar_dax_paralelo(queries: dict) -> dict:
    token = get_token_cached()

    @retry_dax
    def _run(q):
        return execute_dax(token, q)

    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {nome: ex.submit(_run, q) for nome, q in queries.items()}
        return {nome: f.result() for nome, f in futures.items()}


def clean_rows(rows):
    result = []
    for row in rows:
        clean = {}
        for k, v in row.items():
            short_key = k.split('[')[-1].rstrip(']') if '[' in k else k
            clean[short_key] = v
        result.append(clean)
    return result


def _csv_linha(valores):
    out = []
    for v in valores:
        if v is None:
            out.append('')
        else:
            s = str(v).replace('"', '""')
            if ';' in s or '"' in s or '\n' in s:
                s = f'"{s}"'
            out.append(s)
    return ';'.join(out) + '\n'


# Preâmbulo de TODO CSV: BOM UTF-8 + dica de separador. O "sep=;" força o Excel a abrir
# em colunas em QUALQUER máquina (independe do separador de listas das configs regionais).
# O Excel consome essa 1ª linha (não vira dado). Ambos os helpers de linha usam ';'.
CSV_PREAMBULO = '﻿sep=;\n'


def _csv_linha_br(valores):
    """Versão BR de _csv_linha: separador ;, decimal vírgula (Excel pt-BR não
    confunde ponto/vírgula). Para campos numéricos, troca '.' por ',' no decimal."""
    out = []
    for v in valores:
        if v is None:
            out.append('')
        elif isinstance(v, bool):
            out.append('1' if v else '0')
        elif isinstance(v, (int, float)):
            # Garante 2 casas decimais pra valores fracionários (lucro/venda)
            if isinstance(v, float):
                s = f'{v:.2f}'.replace('.', ',')
            else:
                s = str(v)
            out.append(s)
        else:
            s = str(v).replace('"', '""')
            if ';' in s or '"' in s or '\n' in s:
                s = f'"{s}"'
            out.append(s)
    return ';'.join(out) + '\n'


# ── RBAC ──
def _session_supervisores():
    """Lista de codsupervisores (int) do usuário logado. Suporta o novo
    session['codsupervisores'] (lista, supervisor multi-área) e o legado
    session['codsupervisor'] (único). Retorna [] se não houver."""
    lista = session.get('codsupervisores')
    if lista:
        out = []
        for s in lista:
            try:
                out.append(int(s))
            except (TypeError, ValueError):
                pass
        if out:
            return sorted(set(out))
    single = session.get('codsupervisor')
    if single:
        try:
            return [int(single)]
        except (TypeError, ValueError):
            return []
    return []


def _como_lista_supervisores(valor):
    """Normaliza int único / lista / None → list[int] ordenada e sem duplicatas."""
    if valor is None:
        return []
    if isinstance(valor, (list, tuple)):
        out = []
        for x in valor:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                pass
        return sorted(set(out))
    try:
        return [int(valor)]
    except (TypeError, ValueError):
        return []


def aplicar_rbac_dax():
    """Fragmento DAX a concatenar via && em FILTER, conforme RBAC.
    Supervisor multi-área → CODSUPERVISOR IN {a,b,c} (via _frag_supervisores)."""
    if session.get('role') == 'admin':
        return ""
    if session.get('codusur'):
        return f"FATURAMENTO_VENDAS[CODUSUR] = {int(session['codusur'])}"
    return _frag_supervisores('FATURAMENTO_VENDAS', _session_supervisores())


def _rbac_sql():
    """RBAC atual como dict pro provider_sql (modo DATA_SOURCE=postgres). Espelha aplicar_rbac_dax."""
    return {'role': session.get('role'), 'codusur': session.get('codusur'),
            'codusurs': _meus_codusur() if session.get('codusur') is not None else None,
            'supervisores': _session_supervisores()}


def _nome_norm(s):
    import unicodedata
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode()
    return ' '.join(s.lower().split())


def _duplas():
    """{codusur da dupla: [codusur dos membros]}. Dupla = vendedor cujo nome junta dois ("Ana/Beto"):
    a carteira é compartilhada; cada membro vê os clientes dela e a meta conta para quem tirou o pedido."""
    vmap = _carregar_vendedores_map() or {}
    por_nome = {_nome_norm(v.get('nome')): int(k) for k, v in vmap.items() if '/' not in str(v.get('nome') or '')}
    out = {}
    for k, v in vmap.items():
        nome = str(v.get('nome') or '')
        if '/' in nome:
            membros = [por_nome[_nome_norm(p)] for p in nome.split('/') if _nome_norm(p) in por_nome]
            if membros:
                out[int(k)] = membros
    return out


def _meus_codusur():
    """Códigos que o vendedor logado enxerga: o dele + as duplas de que faz parte."""
    cu = session.get('codusur')
    if cu is None:
        return []
    try:
        cu = int(cu)
    except (TypeError, ValueError):
        return []
    return [cu] + sorted(d for d, membros in _duplas().items() if cu in membros)


def rbac_devol_dax():
    """Fragmento RBAC pra colar em FILTER(FATURAMENTO_DEVOLUCAO, ...).
    Sem isso, devoluções vão da empresa toda → valores negativos absurdos pro vendedor."""
    if session.get('role') == 'admin':
        return ""
    if session.get('codusur'):
        return f"FATURAMENTO_DEVOLUCAO[CODUSUR] = {int(session['codusur'])}"
    return _frag_supervisores('FATURAMENTO_DEVOLUCAO', _session_supervisores())


def rbac_devol_av_dax():
    """Fragmento RBAC pra colar em FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, ...)."""
    if session.get('role') == 'admin':
        return ""
    if session.get('codusur'):
        return f"FATURAMENTO_DEVOLUCAO_AVULSA[CODUSUR] = {int(session['codusur'])}"
    return _frag_supervisores('FATURAMENTO_DEVOLUCAO_AVULSA', _session_supervisores())


# ── Helper temporal ──
def _range_dax(tipo, tabela: str, coluna: str):
    """Traduz o token 'range:AAAA-MM-DD:AAAA-MM-DD' num filtro de intervalo FECHADO.
    Retorna None se `tipo` não for um range (aí o chamador segue no fluxo normal).

    Existe pro YoY mensal (MTD vs mesmo MTD do ano anterior): como as janelas dependem do
    último dia COM DADO no BI, elas não cabem nos períodos nomeados. Passando por aqui,
    expr_venda_liquida_rca/expr_lucro_rca e todo o RBAC funcionam sem alteração."""
    if not isinstance(tipo, str) or not tipo.startswith('range:'):
        return None
    _, ini, fim = tipo.split(':')

    def _d(s):
        a, m, d = s.split('-')
        return f'DATE({int(a)},{int(m)},{int(d)})'

    c = f'{tabela}[{coluna}]'
    return f"{c} >= {_d(ini)} && {c} <= {_d(fim)}"


def filtro_periodo(tipo: str) -> str:
    r = _range_dax(tipo, 'FATURAMENTO_VENDAS', 'DTSAIDA')
    if r:
        return r
    if tipo == 'mes_atual':
        return "MONTH(FATURAMENTO_VENDAS[DTSAIDA])=MONTH(TODAY()) && YEAR(FATURAMENTO_VENDAS[DTSAIDA])=YEAR(TODAY())"
    if tipo == 'mes_anterior':
        return ("FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(EOMONTH(TODAY(), -2)+1, 0) "
                "&& FATURAMENTO_VENDAS[DTSAIDA] <= EOMONTH(TODAY(), -1)")
    if tipo == 'ytd':
        return "YEAR(FATURAMENTO_VENDAS[DTSAIDA])=YEAR(TODAY())"
    if tipo == 'ano_anterior':
        return "YEAR(FATURAMENTO_VENDAS[DTSAIDA])=YEAR(TODAY())-1"
    if tipo == '12m':
        return "FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)"
    if tipo == '12m_anterior':
        return "FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -24) && FATURAMENTO_VENDAS[DTSAIDA] < EDATE(TODAY(), -12)"
    if tipo == '24m':
        return "FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -24)"
    ano, mes = tipo.split('-')
    return f"YEAR(FATURAMENTO_VENDAS[DTSAIDA])={int(ano)} && MONTH(FATURAMENTO_VENDAS[DTSAIDA])={int(mes)}"


def filtro_periodo_devol(tipo: str) -> str:
    """Mesmo que filtro_periodo, mas pra FATURAMENTO_DEVOLUCAO via DTENT (alinha RCA)."""
    r = _range_dax(tipo, 'FATURAMENTO_DEVOLUCAO', 'DTENT')
    if r:
        return r
    if tipo == 'mes_atual':
        return "MONTH(FATURAMENTO_DEVOLUCAO[DTENT])=MONTH(TODAY()) && YEAR(FATURAMENTO_DEVOLUCAO[DTENT])=YEAR(TODAY())"
    if tipo == 'mes_anterior':
        return ("FATURAMENTO_DEVOLUCAO[DTENT] >= EDATE(EOMONTH(TODAY(), -2)+1, 0) "
                "&& FATURAMENTO_DEVOLUCAO[DTENT] <= EOMONTH(TODAY(), -1)")
    if tipo == 'ytd':
        return "YEAR(FATURAMENTO_DEVOLUCAO[DTENT])=YEAR(TODAY())"
    if tipo == 'ano_anterior':
        return "YEAR(FATURAMENTO_DEVOLUCAO[DTENT])=YEAR(TODAY())-1"
    if tipo == '12m':
        return "FATURAMENTO_DEVOLUCAO[DTENT] >= EDATE(TODAY(), -12)"
    if tipo == '12m_anterior':
        return "FATURAMENTO_DEVOLUCAO[DTENT] >= EDATE(TODAY(), -24) && FATURAMENTO_DEVOLUCAO[DTENT] < EDATE(TODAY(), -12)"
    if tipo == '24m':
        return "FATURAMENTO_DEVOLUCAO[DTENT] >= EDATE(TODAY(), -24)"
    ano, mes = tipo.split('-')
    return f"YEAR(FATURAMENTO_DEVOLUCAO[DTENT])={int(ano)} && MONTH(FATURAMENTO_DEVOLUCAO[DTENT])={int(mes)}"


def filtro_periodo_devol_av(tipo: str) -> str:
    """Mesmo que filtro_periodo, mas pra FATURAMENTO_DEVOLUCAO_AVULSA via DTENT."""
    r = _range_dax(tipo, 'FATURAMENTO_DEVOLUCAO_AVULSA', 'DTENT')
    if r:
        return r
    if tipo == 'mes_atual':
        return "MONTH(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])=MONTH(TODAY()) && YEAR(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])=YEAR(TODAY())"
    if tipo == 'mes_anterior':
        return ("FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EDATE(EOMONTH(TODAY(), -2)+1, 0) "
                "&& FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] <= EOMONTH(TODAY(), -1)")
    if tipo == 'ytd':
        return "YEAR(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])=YEAR(TODAY())"
    if tipo == 'ano_anterior':
        return "YEAR(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])=YEAR(TODAY())-1"
    if tipo == '12m':
        return "FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EDATE(TODAY(), -12)"
    if tipo == '12m_anterior':
        return "FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EDATE(TODAY(), -24) && FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] < EDATE(TODAY(), -12)"
    if tipo == '24m':
        return "FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EDATE(TODAY(), -24)"
    ano, mes = tipo.split('-')
    return f"YEAR(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])={int(ano)} && MONTH(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])={int(mes)}"


def _frag_supervisores(tabela, supervisores):
    """Fragmento DAX '<tabela>[CODSUPERVISOR] IN {a,b,c}' ou '' se lista vazia/None.
    Usado como override de filtro de supervisor selecionado no Dashboard (admin/viewer)."""
    if not supervisores:
        return ""
    ids = ", ".join(str(int(s)) for s in supervisores)
    return f"{tabela}[CODSUPERVISOR] IN {{{ids}}}"


def _construir_filtro_3tabelas(periodo='mes_atual', supervisores=None):
    """Retorna (f_vendas, f_devol, f_devol_av) com filtro temporal + RBAC pra cada tabela.
    Pra usar em CALCULATE/FILTER quando a métrica envolve devoluções (VL/Lucro alinhado RCA).
    `supervisores` (lista) adiciona CODSUPERVISOR IN {...} em cada tabela (override admin)."""
    base_v = filtro_periodo(periodo)
    base_d = filtro_periodo_devol(periodo)
    base_da = filtro_periodo_devol_av(periodo)
    rbac_v = aplicar_rbac_dax()
    rbac_d = rbac_devol_dax()
    rbac_da = rbac_devol_av_dax()
    f_v = f"{base_v} && {rbac_v}" if rbac_v else base_v
    f_d = f"{base_d} && {rbac_d}" if rbac_d else base_d
    f_da = f"{base_da} && {rbac_da}" if rbac_da else base_da
    sup_v = _frag_supervisores('FATURAMENTO_VENDAS', supervisores)
    sup_d = _frag_supervisores('FATURAMENTO_DEVOLUCAO', supervisores)
    sup_da = _frag_supervisores('FATURAMENTO_DEVOLUCAO_AVULSA', supervisores)
    if sup_v:  f_v = f"{f_v} && {sup_v}"
    if sup_d:  f_d = f"{f_d} && {sup_d}"
    if sup_da: f_da = f"{f_da} && {sup_da}"
    return (f_v, f_d, f_da)


def expr_venda_liquida_rca(periodo, supervisores=None):
    """Expressão DAX escalar [VENDA LIQUIDA] alinhada com RCA (F.3) + RBAC nas 3 tabelas.
    VL = BRUTA(DTSAIDA) - DEVOL(DTENT) - DEVOL_AV(DTENT)."""
    f_v, f_d, f_da = _construir_filtro_3tabelas(periodo, supervisores)
    return (
        f"(CALCULATE([VENDA BRUTA], FILTER(FATURAMENTO_VENDAS, {f_v}))"
        f" - CALCULATE([TOTAL DEVOLUCAO], FILTER(FATURAMENTO_DEVOLUCAO, {f_d}))"
        f" - CALCULATE([TOTAL DEVOLUCAO AVULSA], FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da})))"
    )


def expr_lucro_rca(periodo, supervisores=None):
    """Expressão DAX escalar [LUCRO TOTAL] alinhada com RCA (F.4) + RBAC nas 3 tabelas.
    LUCRO = VL - (CUSTO - CUSTO_DEVOL_DTENT - CUSTO_DEVOL_AV_DTENT)."""
    f_v, f_d, f_da = _construir_filtro_3tabelas(periodo, supervisores)
    vl = (
        f"(CALCULATE([VENDA BRUTA], FILTER(FATURAMENTO_VENDAS, {f_v}))"
        f" - CALCULATE([TOTAL DEVOLUCAO], FILTER(FATURAMENTO_DEVOLUCAO, {f_d}))"
        f" - CALCULATE([TOTAL DEVOLUCAO AVULSA], FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da})))"
    )
    custo = (
        f"(CALCULATE([CUSTO TOTAL], FILTER(FATURAMENTO_VENDAS, {f_v}))"
        f" - CALCULATE([CUSTO TOTAL DEVOLUCAO], FILTER(FATURAMENTO_DEVOLUCAO, {f_d}))"
        f" - CALCULATE([CUSTO TOTAL DEVOLUCAO AVULSA], FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da})))"
    )
    return f"({vl} - {custo})"


def log_request(rota, parametros=None, duracao_ms=None, erro=None):
    """Persiste em multpel_log. Silencioso em erro pra não derrubar request."""
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO multpel_log (usuario_id, rota, parametros, duracao_ms, erro) "
            "VALUES (%s, %s, %s, %s, %s)",
            (session.get('user_id'), rota, json.dumps(parametros) if parametros else None, duracao_ms, erro)
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception:
        pass


def _log_background(rota, duracao_ms=None, erro=None):
    """Variante de log_request fora de request context (sem session). Usado pelo prewarm."""
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO multpel_log (usuario_id, rota, parametros, duracao_ms, erro) "
            "VALUES (%s, %s, %s, %s, %s)",
            (None, rota, None, duracao_ms, erro)
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception:
        pass


# ── Registro de TODA gravação (POST/PUT/PATCH/DELETE) — "quem mexeu em quê" ──
# Um ponto só, como o registro de downloads: pega também as rotas que ainda não existem. Os históricos
# de cada área (cadastro, vendedor, preços, pedidos, usuários) guardam o antes/depois; este guarda a AÇÃO
# (quem, quando, rota, resultado e o que foi enviado, sem senha/token).
_REG_DDL = """
CREATE TABLE IF NOT EXISTS registro_acao (
    id           BIGSERIAL PRIMARY KEY,
    quando       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    usuario_id   INTEGER,
    usuario_nome TEXT,
    role         TEXT,
    metodo       TEXT,
    rota         TEXT,
    status       INTEGER,
    corpo        JSONB,
    ip           TEXT
);
CREATE INDEX IF NOT EXISTS ix_registro_acao_quando ON registro_acao (quando DESC);"""
_REG_PRONTO = False
_REG_FORA = ('/api/login', '/api/me/tema')   # login já tem registro próprio; tema é preferência visual
_REG_SENSIVEL = re.compile(r'senha|password|token|secret|api_?key|hash', re.I)


def _corpo_seguro(v, nivel=0):
    if nivel > 6:
        return '…'
    if isinstance(v, dict):
        return {k: ('***' if _REG_SENSIVEL.search(str(k)) else _corpo_seguro(x, nivel + 1)) for k, x in v.items()}
    if isinstance(v, list):
        return [_corpo_seguro(x, nivel + 1) for x in v[:60]] + (['…'] if len(v) > 60 else [])
    if isinstance(v, str):
        return v[:500]
    return v


@app.after_request
def _registrar_acao(resp):
    global _REG_PRONTO
    try:
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and request.path.startswith('/api/') \
                and not request.path.startswith(_REG_FORA):
            corpo = request.get_json(silent=True)
            if corpo is None and request.form:
                corpo = dict(request.form)
            corpo = _corpo_seguro(corpo) if corpo is not None else None
            txt = json.dumps(corpo, default=str, ensure_ascii=False) if corpo is not None else None
            if txt and len(txt) > 8000:
                corpo = {'_resumo': txt[:8000]}
            conn = get_db()
            try:
                with conn, conn.cursor() as cur:
                    if not _REG_PRONTO:
                        cur.execute(_REG_DDL)
                        _REG_PRONTO = True
                    cur.execute("INSERT INTO registro_acao (usuario_id, usuario_nome, role, metodo, rota, status, corpo, ip) "
                                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                (session.get('user_id'), session.get('nome'), session.get('role'), request.method,
                                 request.path, resp.status_code, Json(corpo) if corpo is not None else None,
                                 _ip_do_request()))
            finally:
                conn.close()
    except Exception as e:  # noqa: BLE001 — registro nunca derruba a resposta
        print(f"[registro] {request.path}: {e}")
    return resp


@app.after_request
def _log_download(resp):
    """Registra QUALQUER download num ponto só (pedido do diretor 07/2026: saber quem usa).

    Existem **33 pontos** que devolvem `Content-Disposition` entre Comercial e Compras — Excel,
    PDF, CSV, planilha do Winthor, fichas 360°. Instrumentar um a um seria frágil e esqueceria os
    próximos; o hook pega todos, inclusive os que ainda não existem.

    Registra só o CAMINHO, nunca o conteúdo nem os filtros: a tela /uso mede adoção ("essa
    ferramenta pegou?"), não vigia o que a pessoa consultou.

    ⚠️ Roda em TODA resposta do app. Nada aqui pode levantar — um erro de log derrubaria o
    download que já estava pronto. Por isso o try/except abraça tudo e o `resp` volta sempre.
    """
    try:
        if 200 <= resp.status_code < 300 and session.get('user_id'):
            disp = resp.headers.get('Content-Disposition') or ''
            if 'attachment' in disp.lower():
                log_request(f'export:{request.path}')
    except Exception:
        pass
    return resp


_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def _normalizar_emails_cc(lista, email_principal=None, limite=5):
    """Normaliza lista de CC: strip, lowercase, dedup, remove principal, limita.
    Levanta ValueError em formato inválido. Retorna lista de strings."""
    if lista is None:
        return []
    if not isinstance(lista, list):
        raise ValueError('email_cc deve ser lista')
    saida = []
    vistos = set()
    if email_principal:
        vistos.add(email_principal.strip().lower())
    for item in lista:
        e = (item or '').strip().lower() if isinstance(item, str) else ''
        if not e:
            continue
        if not _EMAIL_RE.match(e):
            raise ValueError(f'email inválido: {item}')
        if e in vistos:
            continue
        vistos.add(e)
        saida.append(e)
        if len(saida) >= limite:
            break
    return saida


SEGMENTOS_RFM_VALIDOS = {
    'champions', 'loyal', 'cant_lose', 'at_risk',
    'new', 'potential_loyalist', 'lost', 'hibernating',
}


def _normalizar_segmentos_rfm(entrada):
    """Patch K: aceita string comma-separated ou lista. Retorna string canônica
    (ex: 'champions,loyal') ou '' se vazio. Filtra valores fora de SEGMENTOS_RFM_VALIDOS."""
    if not entrada:
        return ''
    if isinstance(entrada, str):
        items = [s.strip() for s in entrada.split(',') if s.strip()]
    elif isinstance(entrada, list):
        items = [str(s).strip() for s in entrada if s]
    else:
        return ''
    validos = [s for s in items if s in SEGMENTOS_RFM_VALIDOS]
    return ','.join(sorted(set(validos)))


# ══════════════════════════════════════════════════════════════════════
# Proteção do login contra força bruta
#
# Duas camadas com papéis distintos:
#   • CONTA (Postgres) — proteção principal. Sobrevive a queda/restart do Redis.
#   • IP    (Redis)    — camada de volume, descartável: se o Redis cair, degrada sozinha
#                        sem derrubar o login, porque a proteção que importa é a de cima.
#
# O bloqueio é TEMPORÁRIO e escalona (15min → 1h → 4h). Bloqueio permanente até um admin
# destravar seria pior: qualquer um poderia travar usuários legítimos de propósito só errando
# a senha deles — vira negação de serviço e enxurrada de chamado no suporte.
# ══════════════════════════════════════════════════════════════════════

# Hash descartável de uma senha aleatória. Serve só para gastar, no caminho "e-mail não
# existe", o mesmo tempo que o hash de um usuário real gastaria (ver login_post).
_HASH_ISCA = generate_password_hash(secrets.token_urlsafe(16))


def _cfg_int(chave, default):
    try:
        return max(1, int(_config_get(chave, default)))
    except (TypeError, ValueError):
        return default


def _ip_do_request():
    """IP real do cliente. Atrás de Traefik/Cloudflare o remote_addr é o do proxy, então o
    X-Forwarded-For (1º da cadeia) é quem identifica o cliente."""
    xff = request.headers.get('X-Forwarded-For', '')
    if xff:
        return xff.split(',')[0].strip()[:45]
    return (request.remote_addr or '')[:45]


def _login_bloqueio_restante(bloqueado_ate):
    """Segundos restantes de bloqueio, ou 0 se liberado."""
    if not bloqueado_ate:
        return 0
    restante = (bloqueado_ate - datetime.now()).total_seconds()
    return int(restante) if restante > 0 else 0


def _chave_ip(ip):
    return f'multpel:login:ip:{ip}'


def _login_ip_excedido(ip):
    """Só CONSULTA o contador do IP — não incrementa.

    ⚠️ Conta apenas tentativas que FALHARAM (ver _login_ip_falha). Contar todo login faria o
    contador estourar num escritório atrás de um único IP (NAT corporativo): a partir do 21º
    acesso legítimo do dia, a empresa inteira ficaria de fora. O sinal de ataque é erro
    repetido, não uso normal.

    Fail-open: sem Redis devolve False e a trava por conta (Postgres) assume sozinha."""
    if not ip or app.config.get('TESTING'):
        # Em teste a camada de IP fica fora: a suíte exercita senha errada de propósito, de um
        # "IP" único, e estouraria o contador derrubando todos os testes seguintes. A proteção
        # que importa (por conta, no Postgres) continua ativa e testada.
        return False
    try:
        n = _R_LOGIN.get(_chave_ip(ip))
        return int(n or 0) > _cfg_int('login_max_por_ip', 50)
    except Exception:      # noqa: BLE001 — inclui timeout/rede, não só RedisError
        return False


def _login_ip_falha(ip):
    """Incrementa o contador do IP. Chamado só quando a tentativa falhou."""
    if not ip or app.config.get('TESTING'):
        return
    try:
        n = _R_LOGIN.incr(_chave_ip(ip))
        if n == 1:
            _R_LOGIN.expire(_chave_ip(ip), _cfg_int('login_bloqueio_min', 15) * 60)
    except Exception:      # noqa: BLE001
        pass


def _login_ip_ok(ip):
    """Login válido limpa o contador: se alguém do escritório acertou a senha, aquele IP não
    está sob ataque e não deve carregar os erros de digitação dos colegas."""
    if not ip:
        return
    try:
        _R_LOGIN.delete(_chave_ip(ip))
    except Exception:      # noqa: BLE001
        pass


def _login_registrar_falha(user_id, email, ip):
    """Incrementa o contador da conta e bloqueia ao atingir o limite, com castigo crescente."""
    max_tent = _cfg_int('login_max_tentativas', 5)
    base_min = _cfg_int('login_bloqueio_min', 15)
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE multpel_users SET tentativas_falhas = COALESCE(tentativas_falhas, 0) + 1 "
            "WHERE id = %s RETURNING tentativas_falhas, COALESCE(bloqueios_seguidos, 0)",
            (user_id,)
        )
        linha = cur.fetchone()
        if linha and linha[0] >= max_tent:
            rodada = linha[1]                      # 0 no 1º bloqueio, 1 no 2º, ...
            minutos = base_min * (4 ** min(rodada, 2))   # 15min → 1h → 4h (teto)
            cur.execute(
                "UPDATE multpel_users SET bloqueado_ate = %s, tentativas_falhas = 0, "
                "bloqueios_seguidos = COALESCE(bloqueios_seguidos, 0) + 1 WHERE id = %s",
                (datetime.now() + timedelta(minutes=minutos), user_id)
            )
            conn.commit()
            _log_login(user_id, email, ip, f'bloqueado:{minutos}min')
            return minutos * 60
        conn.commit()
    finally:
        cur.close()
        conn.close()
    _log_login(user_id, email, ip, 'senha_incorreta')
    return 0


def _login_registrar_sucesso(user_id):
    """Login válido zera o contador e o escalonamento — quem acerta não carrega histórico."""
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE multpel_users SET tentativas_falhas = 0, bloqueado_ate = NULL, "
            "bloqueios_seguidos = 0 WHERE id = %s", (user_id,)
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()


def _log_login(user_id, email, ip, evento):
    """Rastro de tentativa de login. Nunca derruba o login se o log falhar."""
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO multpel_log (usuario_id, rota, parametros, ip) VALUES (%s, %s, %s, %s)",
            (user_id, f'login:{evento}', json.dumps({'email': email}), ip)
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception:
        pass


def _msg_bloqueio(segundos):
    minutos = max(1, round(segundos / 60))
    if minutos < 60:
        quando = f'{minutos} minuto(s)'
    else:
        quando = f'{round(minutos / 60, 1)} hora(s)'
    return f'Muitas tentativas. Tente novamente em {quando}.'


def _normalizar_relatorios_estoque(entrada):
    """Relatórios do módulo Compras: o módulo não existe nesta plataforma, então nunca há
    nenhum. A coluna `relatorios_estoque` segue no banco (vazia) para não mexer no schema."""
    return []


def _validar_area_compras(areas, relatorios_estoque):
    """Impede o estado inconsistente de marcar relatórios de Compras para quem não tem a área
    (o cron tentaria gerar um relatório que o usuário não pode nem abrir). Devolve msg ou None."""
    if relatorios_estoque and 'compras' not in (areas or []):
        return 'Relatórios de Compras exigem acesso à área Compras'
    return None


def _normalizar_codsupervisores(entrada):
    """Aceita lista, int único ou CSV string → list[int] ordenada e sem duplicatas.
    Usado no CRUD de usuários (supervisor multi-área)."""
    if isinstance(entrada, str):
        entrada = [s.strip() for s in entrada.split(',') if s.strip()]
    return _como_lista_supervisores(entrada)


def _ler_usuario(usuario_id):
    """Carrega 1 user do multpel_users por id. Retorna dict ou None."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, nome, email, role, codusur, codsupervisor, telefone, ativo, "
        "cron_enabled, cron_horario, cron_frequencia, email_cc, segmentos_rfm, codsupervisores, "
        "email_proximo_pedido, email_alerta_cobertura, areas, codcomprador, relatorios_estoque "
        "FROM multpel_users WHERE id = %s",
        (usuario_id,)
    )
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row:
        return None
    # Multi-área: lista normalizada (legado single → [single])
    sups = _como_lista_supervisores(row[13]) or _como_lista_supervisores(row[5])
    return {
        'id': row[0], 'nome': row[1], 'email': row[2], 'role': row[3],
        'codusur': row[4], 'codsupervisor': row[5], 'telefone': row[6], 'ativo': row[7],
        'cron_enabled': row[8], 'cron_horario': row[9], 'cron_frequencia': row[10],
        'email_cc': row[11] if row[11] is not None else [],
        'segmentos_rfm': row[12] or '',
        'codsupervisores': sups,
        'email_proximo_pedido': bool(row[14]),
        'email_alerta_cobertura': bool(row[15]),
        'areas': normalizar_areas(row[16]),
        'codcomprador': row[17],
        'relatorios_estoque': row[18] if row[18] is not None else [],
    }


def _gerar_relatorio_para_usuario(usuario):
    """Gera (csv_bytes, [(filename_pdf, pdf_bytes), ...], total) filtrados pelo escopo do usuário.
    - vendedor → 1 PDF ordenado por Lucro 12m desc.
    - supervisor multi-área → 1 PDF por área (vendedores em ordem alfabética).
    - admin/viewer → 1 PDF da carteira inteira.
    O CSV é sempre 1 só (combinado, cobre todas as áreas)."""
    import re
    from datetime import date as _date

    # Escopo de CADASTRO do destinatário (a sessão é simulada em enviar_relatorio_email)
    clientes = _carteira_no_escopo()
    seg = usuario.get('segmentos_rfm') or None
    role = usuario.get('role')
    nome_user = usuario.get('nome') or 'user'
    data_iso = _date.today().isoformat()

    _NOMES_SEG = {
        'champions': 'Campeões', 'loyal': 'Fiéis', 'cant_lose': 'Não Perder',
        'at_risk': 'Em Risco', 'potential_loyalist': 'Promissores',
        'new': 'Novos', 'hibernating': 'Inativos', 'lost': 'Perdidos',
    }
    filtros_seg = ''
    if seg:
        nomes = [_NOMES_SEG.get(s, s) for s in seg.split(',') if s]
        filtros_seg = f" · Segmentos: {', '.join(nomes)}"

    def _slug(s):
        return re.sub(r'[\\/:*?"<>|]+', '', str(s)).strip()[:40] or 'area'

    def _args(extra):
        a = {'modo': 'personalizada', 'limit': 100000, 'offset': 0, '_interno': True}
        if seg:
            a['segmento'] = seg
        a.update(extra)
        return a

    pdfs = []  # [(filename, bytes)]

    if role == 'vendedor' and usuario.get('codusur') is not None:
        rows = _filtrar_carteira(clientes, _args({'vendedor': str(usuario['codusur']),
                                                  'sort': 'lucro_12m', 'dir': 'desc'}))['rows']
        pdf = _gerar_pdf_carteira(rows, filtros_resumo=f"Relatório de {nome_user}{filtros_seg}")
        pdfs.append((f"carteira_{_slug(nome_user)}_{data_iso}.pdf", pdf))
        csv_rows = rows

    elif role == 'supervisor' and usuario.get('codsupervisores'):
        sup_map = _carregar_supervisores_map()
        for area in usuario['codsupervisores']:
            rows = _filtrar_carteira(clientes, _args({'time': str(area),
                                                      'sort': 'vendedor', 'dir': 'asc'}))['rows']
            area_nome = (sup_map.get(str(area)) or {}).get('nome') or f'Time {area}'
            pdf = _gerar_pdf_carteira(rows, filtros_resumo=f"Área: {area_nome} · {nome_user}{filtros_seg}")
            pdfs.append((f"carteira_{_slug(area_nome)}_{data_iso}.pdf", pdf))
        # CSV combinado: a carteira já é a união das áreas (RBAC), ordena por vendedor A→Z
        csv_rows = _filtrar_carteira(clientes, _args({'sort': 'vendedor', 'dir': 'asc'}))['rows']

    else:
        # admin/viewer → carteira inteira (raro por email)
        rows = _filtrar_carteira(clientes, _args({'sort': 'receita_perdida', 'dir': 'desc'}))['rows']
        pdf = _gerar_pdf_carteira(rows, filtros_resumo=f"Relatório de {nome_user}{filtros_seg}")
        pdfs.append((f"carteira_{_slug(nome_user)}_{data_iso}.pdf", pdf))
        csv_rows = rows

    # CSV (1 só, combinado)
    cabecalho = ['CodCli', 'Cliente', 'Cidade', 'UF', 'Vendedor', 'Telefone',
                 'R(dias)', 'Segmento', 'Venda12m', 'MediaVenda12m', 'ReceitaPerdidaProj']
    csv_lines = [CSV_PREAMBULO + _csv_linha(cabecalho).rstrip('\n')]
    for c in csv_rows:
        v = c.get('venda_12m') or 0
        csv_lines.append(_csv_linha([
            c.get('codcli'), c.get('cliente'), c.get('cidade'), c.get('uf'),
            c.get('vendedor'), c.get('telefone'),
            c.get('recencia_dias'), c.get('segmento'),
            v, round(v / 12, 2), c.get('receita_perdida_proj'),
        ]).rstrip('\n'))
    csv_bytes = ('\n'.join(csv_lines) + '\n').encode('utf-8')

    # Anexo extra opcional: "Lista do Dia" (Próximo Pedido) — clientes vencidos do escopo
    # do usuário + top 5 produtos a oferecer. Escopado por vendedor/área = leve.
    if usuario.get('email_proximo_pedido'):
        # Hoje + vencidos 1-15 dias (16+ o diretor não quer — mesma regra da tela). Relatório
        # único ordenado de hoje pra frente (atraso crescente): hoje (0), 1d, 2d... 15d.
        due = [c for c in _clientes_proximo_pedido(clientes, 'vencidos') if (c.get('dias_atraso') or 0) <= 15]
        due.sort(key=lambda c: c.get('dias_atraso') or 0)
        due = due[:200]
        prods = _top_produtos_varios([c['codcli'] for c in due], 5) if due else {}
        pp_head = ['CodCli', 'Cliente', 'Cidade', 'UF', 'Vendedor', 'Telefone', 'UltimaCompra',
                   'Ciclo', 'Previsao', 'DiasAtraso', 'Status', 'Venda12m', 'ReceitaEmRisco', 'Top5Produtos']
        pp_lines = [CSV_PREAMBULO + _csv_linha(pp_head).rstrip('\n')]
        for c in due:
            tp = ' | '.join(p['descricao'] for p in prods.get(c['codcli'], []))
            pp_lines.append(_csv_linha([
                c.get('codcli'), c.get('cliente'), c.get('cidade'), c.get('uf'), c.get('vendedor'),
                c.get('telefone'), c.get('ultima_compra'), c.get('ciclo_pessoal'),
                c.get('proximo_pedido_previsto'), c.get('dias_atraso'), c.get('status_personalizada'),
                c.get('venda_12m') or 0, c.get('receita_perdida_proj') or 0, tp,
            ]).rstrip('\n'))
        pp_bytes = ('\n'.join(pp_lines) + '\n').encode('utf-8')
        pdfs.append((f"lista_do_dia_{_slug(nome_user)}_{data_iso}.csv", pp_bytes))

    return csv_bytes, pdfs, len(csv_rows)


def enviar_relatorio_email(usuario_id):
    """Pipeline completo: lê user → gera PDF+CSV filtrados → envia via Resend.
    Retorna {ok, message_id?, error?, clientes_no_anexo?}."""
    if not resend.api_key:
        return {'ok': False, 'error': 'RESEND_API_KEY não configurado'}

    user = _ler_usuario(usuario_id)
    if not user:
        return {'ok': False, 'error': f'Usuário {usuario_id} não encontrado'}
    if not user.get('email'):
        return {'ok': False, 'error': f'Usuário {usuario_id} sem email'}
    if not user.get('ativo'):
        return {'ok': False, 'error': f'Usuário {usuario_id} desativado'}

    # Cron roda em background SEM request HTTP. Funções como _carregar_carteira_full
    # usam session.get() pra RBAC e cache_key_for_user. Simula contexto com a session
    # do próprio usuário pra RBAC filtrar corretamente (e o cache não colidir entre users).
    with app.test_request_context():
        session['user_id'] = user['id']
        session['role'] = user.get('role')
        session['codusur'] = user.get('codusur')
        session['codsupervisores'] = user.get('codsupervisores') or []   # multi-área → união no RBAC
        session['codsupervisor'] = user.get('codsupervisor')
        try:
            csv_bytes, pdfs, count = _gerar_relatorio_para_usuario(user)
        except Exception as e:
            return {'ok': False, 'error': f'Falha ao gerar relatório: {e}'}

    from datetime import date as _date
    data_iso = _date.today().isoformat()
    base_nome = f"carteira_{user.get('nome','user').replace(' ','_').lower()}_{data_iso}"

    n_pdfs = len(pdfs)
    plural_pdf = f"{n_pdfs} PDFs (1 por área)" if n_pdfs > 1 else "1 PDF (visual)"

    # Descrição dos filtros aplicados (em vez do genérico "modo de classificação")
    _NOMES_SEG = {
        'champions': 'Campeões', 'loyal': 'Fiéis', 'cant_lose': 'Não Perder',
        'at_risk': 'Em Risco', 'potential_loyalist': 'Promissores',
        'new': 'Novos', 'hibernating': 'Inativos', 'lost': 'Perdidos',
    }
    seg = user.get('segmentos_rfm') or ''
    if seg:
        seg_txt = ', '.join(_NOMES_SEG.get(s, s) for s in seg.split(',') if s)
    else:
        seg_txt = 'Carteira completa (todos os segmentos)'
    areas_li = ''
    if user.get('role') == 'supervisor' and user.get('codsupervisores'):
        sup_map = _carregar_supervisores_map()
        nomes_areas = ', '.join((sup_map.get(str(a)) or {}).get('nome') or f'Time {a}'
                                for a in user['codsupervisores'])
        areas_li = f"  <li>Áreas: {nomes_areas}</li>\n"

    html = f"""<html><body style="font-family:Arial,sans-serif;color:#0a0e17;">
<h2 style="color:#38bdf8;">JOGA Analytics</h2>
<p>Olá <strong>{user.get('nome')}</strong>,</p>
<p>Segue seu relatório de carteira atualizado em {_date.today().strftime('%d/%m/%Y')}.</p>
<ul>
  <li><strong>{count}</strong> clientes na sua carteira</li>
{areas_li}  <li>Segmentos: {seg_txt}</li>
</ul>
<p>Anexos: {plural_pdf} + 1 CSV (Excel-compatível).</p>
<p style="color:#94a3b8;font-size:12px;">Email automatizado — JOGA Analytics</p>
</body></html>"""

    # Patch J — sanitiza lista de CC (remove principal duplicado, valida formato, limita)
    try:
        emails_cc = _normalizar_emails_cc(user.get('email_cc') or [], user['email'])
    except ValueError:
        emails_cc = []  # CC inválido no banco não bloqueia o envio principal

    attachments = [
        {'filename': fname, 'content': base64.b64encode(pdf_b).decode()}
        for (fname, pdf_b) in pdfs
    ]
    attachments.append({'filename': base_nome + '.csv', 'content': base64.b64encode(csv_bytes).decode()})

    payload = {
        'from': RESEND_FROM,
        'to': [user['email']],
        'subject': f"JOGA Analytics — Carteira {_date.today().strftime('%d/%m/%Y')}",
        'html': html,
        'attachments': attachments,
    }
    if emails_cc:
        payload['cc'] = emails_cc

    try:
        resp = resend.Emails.send(payload)
        message_id = resp.get('id') if isinstance(resp, dict) else getattr(resp, 'id', None)
        _log_background(f'email:enviado:user{usuario_id}', duracao_ms=None)
        total_bytes = sum(len(p) for _, p in pdfs) + len(csv_bytes)
        return {'ok': True, 'message_id': message_id, 'clientes_no_anexo': count,
                'anexos_kb': round(total_bytes / 1024, 1),
                'pdfs': n_pdfs,
                'destinatarios_total': 1 + len(emails_cc)}
    except Exception as e:
        erro_str = str(e)[:500]
        _log_background(f'email:erro:user{usuario_id}', erro=erro_str)
        return {'ok': False, 'error': erro_str}


def enviar_alerta_cobertura_email(usuario_id):
    """Alerta de baixa performance de cobertura. Calcula o placar NO ESCOPO do destinatário
    (admin/diretor → empresa; supervisor → suas áreas) e envia digest de Times e RCAs abaixo
    do limiar, pior→melhor. Retorna {ok, ...} ou {ok: False, error}. Não envia se não houver
    ninguém abaixo do limiar (silêncio = tudo em dia)."""
    if not resend.api_key:
        return {'ok': False, 'error': 'RESEND_API_KEY não configurado'}

    user = _ler_usuario(usuario_id)
    if not user:
        return {'ok': False, 'error': f'Usuário {usuario_id} não encontrado'}
    if not user.get('email') or not user.get('ativo'):
        return {'ok': False, 'error': f'Usuário {usuario_id} sem email ou desativado'}

    coberto_dias = _cobertura_coberto_dias()
    limiar_pct = _cobertura_limiar_pct()

    # Simula a sessão do destinatário para _carteira_no_escopo() recortar corretamente (RBAC).
    with app.test_request_context():
        session['user_id'] = user['id']
        session['role'] = user.get('role')
        session['codusur'] = user.get('codusur')
        session['codsupervisores'] = user.get('codsupervisores') or []
        session['codsupervisor'] = user.get('codsupervisor')
        try:
            clientes = _carteira_no_escopo()
            niveis = cob.agregar_niveis(clientes, coberto_dias=coberto_dias)
            baixos = cob.times_rcas_abaixo(niveis, limiar_pct, ignorar=_gerencial_nao_pessoas(niveis))
        except Exception as e:
            return {'ok': False, 'error': f'Falha ao calcular cobertura: {e}'}

    if not baixos['times'] and not baixos['vendedores']:
        return {'ok': True, 'skipped': 'nada abaixo do limiar'}

    from datetime import date as _date
    emp = niveis['empresa']

    def _pct(v):
        return f"{(v or 0) * 100:.1f}%".replace('.', ',')

    def _brl(v):
        return f"R$ {(v or 0):,.0f}".replace(',', '.')

    def _linhas(itens, rotulo):
        if not itens:
            return f"<p style='color:#94a3b8;'>Nenhum {rotulo} abaixo do limiar. 👏</p>"
        li = ''.join(
            f"<tr><td style='padding:4px 8px;'>{(g.get('nome') or '')}"
            + (" <span style='color:#94a3b8;'>(amostra pequena)</span>" if g.get('amostra_pequena') else "")
            + f"</td><td style='padding:4px 8px;text-align:center;color:#dc2626;font-weight:bold;'>{_pct(g['cobertura_clientes'])}</td>"
            f"<td style='padding:4px 8px;text-align:center;'>{g['clientes_cobertos']}</td>"
            f"<td style='padding:4px 8px;text-align:center;color:#94a3b8;'>{g['total_clientes']}</td>"
            f"<td style='padding:4px 8px;text-align:right;'>{_brl(g['receita_em_risco'])}</td></tr>"
            for g in itens
        )
        return (
            f"<h3 style='color:#0a0e17;margin:14px 0 4px;'>{rotulo} abaixo de {limiar_pct:.0f}% "
            f"({len(itens)})</h3>"
            "<table style='border-collapse:collapse;width:100%;font-size:13px;'>"
            "<tr style='background:#1e293b;color:#fff;'>"
            "<th style='padding:5px 8px;text-align:left;'>Nome</th>"
            "<th style='padding:5px 8px;'>Cobertura</th>"
            "<th style='padding:5px 8px;'>Positivados (&le;" + str(coberto_dias) + "d)</th>"
            "<th style='padding:5px 8px;'>Carteira (total)</th>"
            "<th style='padding:5px 8px;text-align:right;'>Receita perdida acumulada</th></tr>"
            f"{li}</table>"
        )

    html = f"""<html><body style="font-family:Arial,sans-serif;color:#0a0e17;">
<h2 style="color:#dc2626;">⚠ Alerta de Cobertura de Carteira</h2>
<p>Olá <strong>{user.get('nome')}</strong>, em {_date.today().strftime('%d/%m/%Y')} há
<strong>{len(baixos['times'])} time(s)</strong> e <strong>{len(baixos['vendedores'])} RCA(s)</strong>
abaixo do limiar de <strong>{limiar_pct:.0f}%</strong> de cobertura (compra ≤ {coberto_dias} dias).</p>
<p style="background:#f1f5f9;padding:10px;border-radius:6px;">
  <strong>Empresa (seu escopo):</strong> cobertura {_pct(emp['cobertura_clientes'])} por clientes ·
  {_pct(emp['cobertura_valor'])} por valor · receita perdida acumulada <strong>{_brl(emp['receita_em_risco'])}</strong>.
</p>
<p style="color:#475569;font-size:12px;">
  <strong>Como ler:</strong> <em>Cobertura</em> = % da carteira que <strong>comprou</strong> nos últimos
  {coberto_dias} dias (positivados). <em>Positivados</em> = clientes que compraram na janela;
  <em>Carteira (total)</em> = universo do time/RCA. Ex.: cobertura 30% de 584 = ~175 positivados,
  ~409 sem positivação.
</p>
{_linhas(baixos['times'], 'Times')}
{_linhas(baixos['vendedores'], 'RCAs / Vendedores')}
<p style="color:#94a3b8;font-size:12px;margin-top:16px;">Ordenado do pior para o melhor. Acesse o painel
Gerencial para o detalhamento por faixa. Email automatizado — JOGA Analytics.</p>
</body></html>"""

    try:
        emails_cc = _normalizar_emails_cc(user.get('email_cc') or [], user['email'])
    except ValueError:
        emails_cc = []

    payload = {
        'from': RESEND_FROM,
        'to': [user['email']],
        'subject': f"⚠ Cobertura abaixo de {limiar_pct:.0f}% — {_date.today().strftime('%d/%m/%Y')}",
        'html': html,
    }
    if emails_cc:
        payload['cc'] = emails_cc

    try:
        resp = resend.Emails.send(payload)
        message_id = resp.get('id') if isinstance(resp, dict) else getattr(resp, 'id', None)
        _log_background(f'alerta_cobertura:enviado:user{usuario_id}')
        return {'ok': True, 'message_id': message_id,
                'times_abaixo': len(baixos['times']), 'rcas_abaixo': len(baixos['vendedores'])}
    except Exception as e:
        erro_str = str(e)[:500]
        _log_background(f'alerta_cobertura:erro:user{usuario_id}', erro=erro_str)
        return {'ok': False, 'error': erro_str}


# ── Rotas: páginas estáticas ──
@app.route('/static/<path:filename>')
def static_assets(filename):
    """Serve arquivos do diretório static/ (drill-cliente.css, drill-cliente.js, etc).
    Necessário porque o Flask foi configurado com static_folder='.' (raiz)."""
    return send_from_directory('static', filename)


@app.route('/login', methods=['GET'])
def login_page():
    if 'user_id' in session and not session.get('must_change_password'):
        return redirect(destino_pos_login() or '/')
    return send_from_directory('.', 'login.html')


@app.route('/health')
def health():
    """Liveness check pro Docker/Traefik. Sem auth, retorna 200 quando o processo está up.
    Informa os módulos ativos — com uma instância por cliente, é o jeito mais rápido de
    conferir remotamente o que aquela instalação está servindo."""
    return jsonify({'ok': True, 'service': 'joga-analytics', 'modulos': MODULOS}), 200


@app.route('/trocar-senha', methods=['GET'])
def trocar_senha_page():
    if 'user_id' not in session:
        return redirect('/login')
    return send_from_directory('.', 'trocar-senha.html')


def _navegacao_interna():
    """True quando a pessoa chegou clicando DENTRO do painel (Portal, seletor de área, menu).

    `Sec-Fetch-Site` é o sinal direto do navegador (endereço digitado/favorito = 'none'); o
    `Referer` do mesmo host cobre navegador sem Fetch Metadata e o F5, que reenvia o referer
    original. Sem nenhum dos dois, é abertura."""
    from urllib.parse import urlparse
    if request.headers.get('Sec-Fetch-Site') in ('same-origin', 'same-site'):
        return True
    ref = request.headers.get('Referer') or ''
    return bool(ref) and urlparse(ref).netloc == request.host


@app.route('/')
@login_required
def index_page():
    # Quem não tem a área Comercial (ex.: cliente que só comprou o Estoque, ou usuário só de
    # compras) não pode cair aqui — manda pro destino dele em vez de mostrar um 403 seco.
    if not tem_area('comercial'):
        destino = destino_pos_login()
        if destino and destino != '/':
            return redirect(destino)
        return Response('Sem acesso ao módulo Comercial', status=403)
    # ⚠️ A raiz também honra o "fixar" do Portal — mas SÓ para mandar a Compras (09/2026).
    #
    # O que estava quebrado: `destino_pos_login()` é a fonte única do destino e respeita o
    # `area_padrao`, mas esta rota não a consultava para quem tem a área Comercial. Como o cookie
    # dura 12h e é `permanent`, fechar o navegador não derruba a sessão: ao reabrir, a aba volta
    # em `/`, o login não acontece, e a pessoa caía no Comercial mesmo tendo fixado
    # "Gestão de Estoque" no Portal. O item de menu "Escolher e fixar a área padrão" prometia
    # uma coisa que este caminho desfazia.
    #
    # ⚠️ **Só o `/estoque/`, nunca o `/portal`.** O default da coluna é `'portal'`
    # (`init_db.py`), então honrar o `area_padrao` inteiro faria quem NUNCA fixou nada — a
    # maioria — passar a receber a tela de escolha no lugar do dashboard. Seria consertar o caso
    # de quem escolheu criando incômodo para quem não pediu nada. Quem fixou Comercial ou não
    # fixou segue exatamente como antes.
    #
    # 🩹 **O padrão vale só para ABRIR, nunca para navegar** (14/09/2026). A 1ª versão
    # redirecionava toda requisição a `/` — e `/` é o endereço de TODO caminho para o Comercial
    # (card do Portal, seletor de área, "Dashboard" do menu). Quem fixou Gestão de Estoque ficou
    # sem conseguir entrar no Comercial por clique nenhum. Regra do Gabriel: "o padrão é só pra
    # abrir, a pessoa pode visitar a página que quiser".
    if destino_pos_login() == '/estoque/' and not _navegacao_interna():
        return redirect('/estoque/')
    return send_from_directory('.', 'index.html')


@app.route('/portal')
@login_required
def portal_page():
    """Tela de escolha de área. Só faz sentido com 2 áreas efetivas — com uma só, manda direto
    (o próprio portal.html também redireciona, mas resolver no servidor evita o piscar)."""
    destino = destino_pos_login()
    if destino is None:
        return Response('Usuário sem área liberada. Procure o administrador.', status=403)
    if len(areas_efetivas()) < 2:
        return redirect(destino)
    return send_from_directory('.', 'portal.html')


@app.route('/api/me/area-padrao', methods=['PUT'])
@login_required
def set_area_padrao():
    """Grava o 'fixar' do portal: 'portal' (perguntar sempre) | 'comercial' | 'compras'."""
    valor = (request.get_json() or {}).get('area_padrao', 'portal')
    if valor not in ('portal',) + AREAS_VALIDAS:
        return jsonify({'ok': False, 'error': 'Área inválida'}), 400
    # Não deixa fixar numa área que o usuário não acessa (viraria um loop de redirect).
    if valor in AREAS_VALIDAS and valor not in areas_efetivas():
        return jsonify({'ok': False, 'error': 'Você não tem acesso a essa área'}), 403
    conn = get_db()
    cur = conn.cursor()
    cur.execute("UPDATE multpel_users SET area_padrao = %s WHERE id = %s", (valor, session['user_id']))
    conn.commit()
    cur.close()
    conn.close()
    session['area_padrao'] = valor
    return jsonify({'ok': True, 'area_padrao': valor})


@app.route('/api/me/tema', methods=['PUT'])
@login_required
def set_tema():
    """Preferência de tema do usuário: 'escuro' (padrão) ou 'claro'. Persistida no banco para
    seguir a pessoa em qualquer máquina; o localStorage cuida da aplicação instantânea."""
    valor = (request.get_json() or {}).get('tema', 'escuro')
    if valor not in ('escuro', 'claro'):
        return jsonify({'ok': False, 'error': 'Tema inválido'}), 400
    conn = get_db()
    cur = conn.cursor()
    cur.execute("UPDATE multpel_users SET tema = %s WHERE id = %s", (valor, session['user_id']))
    conn.commit()
    cur.close()
    conn.close()
    session['tema'] = valor
    return jsonify({'ok': True, 'tema': valor})


# ── Auth API ──
@app.route('/api/login', methods=['POST'])
def login_post():
    data = request.get_json() or {}
    email = data.get('email', '').strip().lower()
    senha = data.get('senha', '')
    if not email or not senha:
        return jsonify({'ok': False, 'error': 'Preencha e-mail e senha'}), 400

    ip = _ip_do_request()
    # Camada de volume: barra o atacante antes mesmo de tocar no banco.
    if _login_ip_excedido(ip):
        _log_login(None, email, ip, 'ip_bloqueado')
        return jsonify({'ok': False, 'error': _msg_bloqueio(_cfg_int('login_bloqueio_min', 15) * 60)}), 429

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, nome, password_hash, role, ativo, codusur, codsupervisor, must_change_password, codsupervisores, "
        "areas, area_padrao, codcomprador, bloqueado_ate, tema, pode_parametrizar "
        "FROM multpel_users WHERE email = %s", (email,)
    )
    user = cur.fetchone()
    cur.close()
    conn.close()
    if not user:
        # Gasta o mesmo tempo de um hash real. Sem isso, e-mail inexistente responde na hora e
        # e-mail válido demora o check_password_hash — a diferença permite descobrir por
        # cronometragem quais contas existem.
        check_password_hash(_HASH_ISCA, senha)
        _login_ip_falha(ip)
        _log_login(None, email, ip, 'email_inexistente')
        return jsonify({'ok': False, 'error': 'E-mail ou senha inválidos'}), 401
    # ⚠️ TUPLA POSICIONAL: coluna nova entra no SELECT **e** aqui. Um lado só desloca todos
    # os campos seguintes sem levantar erro — o mesmo modo de falha da foto do estoque.
    (uid, nome, pw_hash, role, ativo, codusur, codsupervisor, mcp, codsupervisores,
     areas, area_padrao, codcomprador, bloqueado_ate, tema, pode_parametrizar) = user
    if not ativo:
        return jsonify({'ok': False, 'error': 'Conta desativada'}), 403

    # Bloqueio vale antes de conferir a senha: durante a janela nem a senha correta entra —
    # é o que impede continuar adivinhando.
    restante = _login_bloqueio_restante(bloqueado_ate)
    if restante:
        _log_login(uid, email, ip, 'tentativa_durante_bloqueio')
        return jsonify({'ok': False, 'error': _msg_bloqueio(restante)}), 429

    if not check_password_hash(pw_hash, senha):
        _login_ip_falha(ip)
        bloqueou = _login_registrar_falha(uid, email, ip)
        if bloqueou:
            return jsonify({'ok': False, 'error': _msg_bloqueio(bloqueou)}), 429
        return jsonify({'ok': False, 'error': 'E-mail ou senha inválidos'}), 401

    _login_registrar_sucesso(uid)
    _login_ip_ok(ip)
    _log_login(uid, email, ip, 'sucesso')
    # Supervisor multi-área: lista normalizada (legado single → [single]); session guarda
    # a lista + o 1º elemento em codsupervisor (compatibilidade com qualquer caminho legado).
    sups = _como_lista_supervisores(codsupervisores) or _como_lista_supervisores(codsupervisor)
    session['user_id']              = uid
    session['nome']                 = nome
    session['role']                 = role
    session['codusur']              = codusur
    session['codsupervisores']      = sups
    session['codsupervisor']        = sups[0] if sups else None
    session['must_change_password'] = bool(mcp)
    session['areas']                = normalizar_areas(areas)
    session['area_padrao']          = area_padrao or 'portal'
    session['codcomprador']         = codcomprador   # filtro default do Compras (não é trava)
    session['tema']                 = tema or 'escuro'
    # Quem pode gravar a régua OFICIAL do ⚙ Parâmetros do Compras. Vai na sessão junto do
    # `role` (e não numa consulta por request) porque é lido no POST /estoque/api/params.
    session['pode_parametrizar']    = bool(pode_parametrizar)
    if mcp:
        return jsonify({'ok': True, 'redirect': '/trocar-senha'})
    destino = destino_pos_login()
    if destino is None:
        session.clear()
        return jsonify({'ok': False, 'error': 'Usuário sem área liberada. Procure o administrador.'}), 403
    return jsonify({'ok': True, 'redirect': destino})


@app.route('/api/trocar-senha', methods=['POST'])
@login_required
def trocar_senha_post():
    data = request.get_json() or {}
    nova = data.get('nova', '')
    confirma = data.get('confirma', '')
    if len(nova) < 6:
        return jsonify({'ok': False, 'error': 'Senha deve ter no mínimo 6 caracteres'}), 400
    if nova != confirma:
        return jsonify({'ok': False, 'error': 'Confirmação não bate com a nova senha'}), 400
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "UPDATE multpel_users SET password_hash = %s, must_change_password = false WHERE id = %s",
        (generate_password_hash(nova), session['user_id'])
    )
    conn.commit()
    cur.close()
    conn.close()
    session['must_change_password'] = False
    # Respeita as áreas do usuário, como o login faz. Cravar '/' aqui mandava todo mundo pro
    # Comercial depois da troca obrigatória — quem tinha as duas áreas nunca via o portal no
    # primeiro acesso, e quem só tinha Compras entrava por um redirect a mais.
    return jsonify({'ok': True, 'redirect': destino_pos_login() or '/'})


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


@app.route('/api/me')
@login_required
def me():
    return jsonify({
        'ok': True,
        'nome': session.get('nome'),
        'role': session.get('role'),
        'codusur': session.get('codusur'),
        'codsupervisor': session.get('codsupervisor'),
        'codsupervisores': _session_supervisores(),
        # Front usa isto pra montar o seletor de área e esconder o menu do que não é liberado.
        'areas': areas_efetivas(),
        'area_padrao': session.get('area_padrao') or 'portal',
        'codcomprador': session.get('codcomprador'),
        'modulos': MODULOS,
        'tema': session.get('tema') or 'escuro',
        # ⚙ Parâmetros do Compras: quem vê o botão "Salvar como padrão da empresa".
        # O front esconder o botão é conveniência; quem barra de verdade é o 403 do POST.
        'pode_parametrizar': bool(session.get('pode_parametrizar')),
        # Base sem custo (planilha/ERP sem custo confiável): o cabeçalho esconde lucro e margem.
        'sem_custo': os.getenv('SEM_CUSTO', '1') == '1',
        # Fabricante: o "fornecedor" do produto vendido é a própria divisão (filtro repetido).
        'sem_fornecedor': os.getenv('SEM_FORNECEDOR', '1') == '1',
        # Um supervisor só: filtro e coluna de time não dizem nada — o cabeçalho esconde.
        'um_supervisor': _um_supervisor(),
        # Filtro Sollis × Active: só aparece com mais de uma empresa na base.
        'empresas': [{'codigo': k, 'nome': n} for k, n in sorted(_empresas_validas().items())],
        'empresa': _empresa_req(),
    })


_UM_SUP = {'em': 0.0, 'v': False}


def _um_supervisor():
    """True quando os vendedores estão todos num time só (cache de 10 min; erro = mostra o filtro)."""
    if time.time() - _UM_SUP['em'] < 600:
        return _UM_SUP['v']
    try:
        with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
            cur.execute("SELECT COUNT(DISTINCT codsupervisor) FROM pcusuari WHERE codsupervisor IS NOT NULL")
            _UM_SUP['v'] = (cur.fetchone()[0] or 0) <= 1
    except Exception as e:  # noqa: BLE001
        print(f"[me] times indisponíveis ({e})")
        _UM_SUP['v'] = False
    _UM_SUP['em'] = time.time()
    return _UM_SUP['v']


@app.route('/api/status')
def status():
    """Saúde do sistema: Redis + token PBI cacheado."""
    redis_ok = False
    try:
        _R.ping()
        redis_ok = True
    except redis.RedisError:
        pass
    token_cached = bool(_cache_get('multpel:pbi:token')) if redis_ok else False
    pbi_configured = all(CONFIG.values())
    return jsonify({
        'ok': True,
        'redis': 'ok' if redis_ok else 'down',
        'pbi_token': 'cached' if token_cached else 'cold',
        'pbi_configured': pbi_configured,
    })


def _get_dataset_refresh(dataset_id=None, cache_key='multpel:pbi:refresh'):
    """Última atualização CONCLUÍDA de um dataset via refresh history do Power BI (mesmo método
    do projeto MultpelEstoque). Retorna {'end','end_fmt','in_progress'} ou None (degrada
    silenciosamente). Cache Redis 5min. `dataset_id`/`cache_key` permitem consultar o dataset
    META (separado do RCA) sem colidir de cache."""
    from datetime import datetime, timezone, timedelta
    ds = dataset_id or CONFIG['dataset_id']
    key = cache_key
    cached = _cache_get(key)
    if cached is not None:
        return cached or None
    out = None
    try:
        token = get_token_cached()
        url = (f"https://api.powerbi.com/v1.0/myorg/groups/{CONFIG['group_id']}"
               f"/datasets/{ds}/refreshes?$top=10")
        resp = requests.get(url, headers={'Authorization': f'Bearer {token}'}, timeout=30)
        resp.raise_for_status()
        rows = resp.json().get('value', [])
        in_progress = any(not r.get('endTime')
                          and (r.get('status') or '').lower() in ('unknown', 'inprogress', 'notstarted')
                          for r in rows)
        last = next((r for r in rows if r.get('status') == 'Completed' and r.get('endTime')), None)
        dtloc = None
        if last:
            s = (last['endTime'] or '').replace('Z', '').split('.')[0]  # descarta fração de seg
            try:
                dt = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
                try:
                    from zoneinfo import ZoneInfo
                    dtloc = dt.astimezone(ZoneInfo('America/Sao_Paulo'))
                except Exception:
                    dtloc = dt.astimezone(timezone(timedelta(hours=-3)))  # Brasil é UTC-3 o ano todo
            except ValueError:
                dtloc = None
        if dtloc:
            out = {'end': dtloc.isoformat(),
                   'end_fmt': dtloc.strftime('%d/%m/%Y %H:%M'),
                   'in_progress': in_progress}
    except Exception as e:
        print(f"[pbi] refresh history indisponível ({e})")
    _cache_set(key, out or False, 'dax_lista')  # 300s; False = 'consultado, sem dado'
    return out


@app.route('/api/pbi/refresh')
@login_required
def api_pbi_refresh():
    """Data/hora da última atualização do dataset Power BI (pra exibir no topo do painel)."""
    return jsonify({'ok': True, 'refresh': _get_dataset_refresh()})


# ──────────────────────────────────────────────────────────────────────
# Dashboard Executivo — 6 endpoints
# Todos: @login_required + cache Redis 1h + RBAC aplicado (quando faz sentido)
# ──────────────────────────────────────────────────────────────────────


def _construir_filtro(periodo='mes_atual', supervisores=None):
    """Combina filtro temporal + RBAC (+ override de supervisores) pra usar em CALCULATE/FILTER."""
    base = filtro_periodo(periodo)
    rbac = aplicar_rbac_dax()
    f = f"{base} && {rbac}" if rbac else base
    sup = _frag_supervisores('FATURAMENTO_VENDAS', supervisores)
    return f"{f} && {sup}" if sup else f


def _supervisores_filtro():
    """Lê ?supervisor=CSV de códigos e retorna lista de ints — SÓ pra admin/viewer.
    Pra outros roles retorna None (o param é ignorado; RBAC da sessão já trava o escopo).
    Evita que vendedor/supervisor logado amplie acesso passando ?supervisor=X."""
    if session.get('role') not in ('admin', 'viewer'):
        return None
    raw = request.args.get('supervisor', '').strip()
    if not raw:
        return None
    ids = []
    for parte in raw.split(','):
        parte = parte.strip()
        if not parte:
            continue
        try:
            ids.append(int(parte))
        except (TypeError, ValueError):
            continue
    return sorted(set(ids)) or None


def _filtro_rbac_only():
    """Só fragmento RBAC (sem temporal). Vazio se admin."""
    return aplicar_rbac_dax()


def _primeira_linha(payload):
    """Pega a primeira linha do resultado executeQueries (estrutura padrão Power BI)."""
    try:
        return payload['results'][0]['tables'][0]['rows'][0]
    except (KeyError, IndexError):
        return {}


def _todas_linhas(payload):
    """Pega todas as linhas (sem clean_rows). Use clean_rows pra normalizar chaves."""
    try:
        return payload['results'][0]['tables'][0]['rows']
    except (KeyError, IndexError):
        return []


def _sup_cache_key(supervisores):
    """Componente de cache key pro filtro de supervisores (ordenado, '-' se vazio)."""
    return ','.join(str(s) for s in supervisores) if supervisores else '-'


def _yoy_query(supervisores=None):
    """DAX do YoY — SEMPRE recalculado 12m vs 12m_anterior alinhado RCA (Patch F.3),
    pra ser idêntico aos cards e à mesma conta global/por-supervisor (só muda o escopo).
    Não usa as medidas nativas [Crescimento Ano a Ano ...] porque elas usam a venda
    líquida antiga (devolução por DTSAIDA) que diverge ~1-2% do RCA do cliente, além de
    não aceitarem filtro de supervisor. Retorna 8 valores (atual+anterior das 4 métricas).
    `supervisores=None` → janela pura (+ RBAC da sessão); com lista → adiciona CODSUPERVISOR IN."""
    vl_at = expr_venda_liquida_rca('12m', supervisores)
    vl_an = expr_venda_liquida_rca('12m_anterior', supervisores)
    lu_at = expr_lucro_rca('12m', supervisores)
    lu_an = expr_lucro_rca('12m_anterior', supervisores)
    f_at = _construir_filtro('12m', supervisores)
    f_an = _construir_filtro('12m_anterior', supervisores)
    return f"""EVALUATE {{(
        {vl_at},
        {vl_an},
        {lu_at},
        {lu_an},
        CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_at})),
        CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_an})),
        CALCULATE([TOTAL MIX], FILTER(FATURAMENTO_VENDAS, {f_at})),
        CALCULATE([TOTAL MIX], FILTER(FATURAMENTO_VENDAS, {f_an}))
    )}}"""


def _yoy_parse(row):
    """Transforma a linha do _yoy_query (8 valores atual/anterior) no dict de 4 percentuais."""
    def g(i):
        v = row.get(f'[Value{i}]')
        return v if v is not None else 0

    def yoy(atual, ant):
        return ((atual - ant) / ant) if ant else None

    return {
        'receita_liquida':     yoy(g(1), g(2)),
        'lucro_bruto':         yoy(g(3), g(4)),
        'positivacao_cliente': yoy(g(5), g(6)),
        'positivacao_mix':     yoy(g(7), g(8)),
    }


# ── YoY MENSAL (cards do Dashboard) ────────────────────────────────────────
# Os cards mostram o MÊS ATUAL, então o % embaixo deles tem que comparar MÊS com MÊS.
# Antes vinha do _yoy_query (12m vs 12m): um número que mal se mexe (a janela troca 1 dia
# de 365 por vez) e que chegou a ficar com o SINAL TROCADO em relação ao mês — jul/26
# marcava -6,7% no card enquanto o mês estava +10,6%. O 12m vs 12m continua vivo no
# gráfico YoY (/api/dashboard/yoy), onde o rótulo diz o que ele é.
MESES_ABREV = ('jan', 'fev', 'mar', 'abr', 'mai', 'jun',
               'jul', 'ago', 'set', 'out', 'nov', 'dez')


def _corte_dados():
    """Último dia COM DADO em FATURAMENTO_VENDAS (não TODAY()).

    O BI roda com atraso — em 20/07/26 o MAX(DTSAIDA) era 18/07. Ancorar em TODAY()
    compararia 18 dias deste ano contra 20 do ano passado e derrubaria o YoY ~10pp de
    graça. Cache curto: passa a valer assim que o dataset atualiza."""
    from datetime import date as _date
    key = 'multpel:corte_dados'
    cached = _cache_get(key)
    if cached:
        try:
            return _date.fromisoformat(cached)
        except (TypeError, ValueError):
            pass
    row = _primeira_linha(retry_dax(execute_dax)(
        get_token_cached(), 'EVALUATE ROW("d", MAX(FATURAMENTO_VENDAS[DTSAIDA]))'))
    bruto = row.get('[d]')
    if not bruto:
        return None
    corte = _date.fromisoformat(str(bruto)[:10])
    _cache_set(key, corte.isoformat(), 'dax_lista')
    return corte


def _expr_clientes_novos_mes(f_atual):
    """Clientes NOVOS no mês corrente: compraram no mês (no escopo do filtro/RBAC) e NUNCA antes.
    ⚠️ Não usar a medida [TOTAL CLIENTES NOVO] do BI: decodificada em 24/09/2026, ela é igual ao
    total de clientes distintos (set/26: 2.745 "novos" × 2.748 positivados). "Nunca antes" =
    sem compra no histórico do fato (desde jan/2024, a empresa inteira — novo para a EMPRESA) E,
    quando o cadastro tem a data da 1ª compra (PCCLIENT[DTPRIMCOMPRA], vazia em ~14 mil), ela não
    é anterior ao mês (pega quem comprou antes de 2024 e voltou). Medido: ago/26 84 · set/26 66."""
    ini = "EOMONTH(TODAY(), -1) + 1"
    return (
        "COUNTROWS(EXCEPT(EXCEPT("
        f"CALCULATETABLE(DISTINCT(FATURAMENTO_VENDAS[CODCLI]), {f_atual}), "
        "CALCULATETABLE(DISTINCT(FATURAMENTO_VENDAS[CODCLI]), "
        f"FILTER(ALL(FATURAMENTO_VENDAS), FATURAMENTO_VENDAS[DTSAIDA] < {ini}))), "
        "CALCULATETABLE(DISTINCT(PCCLIENT[CODCLI]), FILTER(ALL(PCCLIENT), "
        f"NOT ISBLANK(PCCLIENT[DTPRIMCOMPRA]) && PCCLIENT[DTPRIMCOMPRA] < {ini})))) + 0"
    )


def _janelas_yoy_mes():
    """Janelas do YoY mensal: (mês corrente 1→corte) vs (mesmo mês do ano anterior, 1→corte).

    Comparação por DIA DO MÊS — é a régua que o diretor consegue conferir na mão contra o
    RCA. Retorna None quando a comparação não é honesta:
      - sem corte (dataset vazio);
      - corte fora do mês corrente (virou o mês e o BI ainda não carregou nada) — aí o card
        mostra R$ 0 e qualquer % seria ruído.
    O dia é clampado ao fim do mês do ano anterior (29/02 → 28/02 em ano não bissexto)."""
    import calendar
    from datetime import date as _date
    corte = _corte_dados()
    hoje = _date.today()
    if corte is None or (corte.year, corte.month) != (hoje.year, hoje.month):
        return None
    ano, mes, dia = corte.year, corte.month, corte.day
    dia_ant = min(dia, calendar.monthrange(ano - 1, mes)[1])
    return {
        'atual':    (_date(ano, mes, 1), _date(ano, mes, dia)),
        'anterior': (_date(ano - 1, mes, 1), _date(ano - 1, mes, dia_ant)),
    }


def _dias_uteis_entre(ini, fim):
    """Dias úteis (seg-sex) no intervalo fechado. Só informativo — vai no tooltip do card
    pra explicar distorção de calendário (jul/26 teve 13 dias úteis até o dia 18; jul/25, 14)."""
    from datetime import timedelta as _td
    return sum(1 for n in range((fim - ini).days + 1) if (ini + _td(n)).weekday() < 5)


def _yoy_mes_query(janelas, supervisores=None):
    """Mesma estrutura do _yoy_query (8 valores), mas nas janelas MTD em vez de 12m."""
    t_at = f"range:{janelas['atual'][0].isoformat()}:{janelas['atual'][1].isoformat()}"
    t_an = f"range:{janelas['anterior'][0].isoformat()}:{janelas['anterior'][1].isoformat()}"
    f_at = _construir_filtro(t_at, supervisores)
    f_an = _construir_filtro(t_an, supervisores)
    return f"""EVALUATE {{(
        {expr_venda_liquida_rca(t_at, supervisores)},
        {expr_venda_liquida_rca(t_an, supervisores)},
        {expr_lucro_rca(t_at, supervisores)},
        {expr_lucro_rca(t_an, supervisores)},
        CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_at})),
        CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_an})),
        CALCULATE([TOTAL MIX], FILTER(FATURAMENTO_VENDAS, {f_at})),
        CALCULATE([TOTAL MIX], FILTER(FATURAMENTO_VENDAS, {f_an}))
    )}}"""


def _yoy_mes_meta(janelas):
    """Contexto do YoY mensal pro frontend: rótulo curto do card + detalhe do tooltip."""
    (ia, fa), (ip, fp) = janelas['atual'], janelas['anterior']
    du_at, du_an = _dias_uteis_entre(ia, fa), _dias_uteis_entre(ip, fp)
    return {
        'rotulo':      f"vs {MESES_ABREV[ip.month - 1]}/{ip.year % 100:02d}",
        'periodo':     f"{ia.day:02d}–{fa.day:02d}/{MESES_ABREV[ia.month - 1]}/{ia.year % 100:02d} "
                       f"vs {ip.day:02d}–{fp.day:02d}/{MESES_ABREV[ip.month - 1]}/{ip.year % 100:02d}",
        'dias_uteis':  du_at,
        'dias_uteis_anterior': du_an,
    }


_PERIODOS = ('mes_atual', 'mes_anterior', '3m', '6m', 'ytd', '12m', 'ano_anterior', '24m')


def _periodo_req(padrao):
    """?periodo= validado (o mesmo seletor em todas as telas: static/periodo.js). Inválido → padrão."""
    p = (request.args.get('periodo') or padrao).strip()
    if p in _PERIODOS:
        return p
    m = re.fullmatch(r'range:(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})', p)
    if m and m.group(1) <= m.group(2):
        try:
            datetime.strptime(m.group(1), '%Y-%m-%d'); datetime.strptime(m.group(2), '%Y-%m-%d')
            return p
        except ValueError:
            pass
    return padrao


@app.route('/api/dashboard/kpis')
@login_required
def api_dashboard_kpis():
    sup = _supervisores_filtro()
    periodo = _periodo_req('mes_atual')
    key = cache_key_for_user('dashboard:kpis:v2', {'supervisor': _sup_cache_key(sup), 'periodo': periodo})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        resp = provider_sql.dashboard_kpis(_rbac_sql(), periodo)
        _cache_set(key, resp, 'dax_agregado')
        return jsonify(resp)

    f_atual = _construir_filtro('mes_atual', sup)
    # Patch G.2: VL e LUCRO alinhados RCA c/ RBAC nas 3 tabelas (vendedor/supervisor logado).
    # MARGEM e TICKET MEDIO recalculados em Python a partir do VL alinhado.
    vl_rca   = expr_venda_liquida_rca('mes_atual', sup)
    lucro_rca = expr_lucro_rca('mes_atual', sup)

    queries = {
        'primarios': f"""EVALUATE {{(
            {vl_rca},
            {lucro_rca},
            CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[NUMTRANSVENDA]), {f_atual})
        )}}""",
        'secundarios': f"""EVALUATE {{(
            CALCULATE([TOTAL MIX], {f_atual}),
            {_expr_clientes_novos_mes(f_atual)},
            CALCULATE([VALOR MEDIO PESO], {f_atual}),
            CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), {f_atual})
        )}}""",
        'yoy': _yoy_query(sup),
    }
    # YoY MENSAL (o % que vai embaixo dos cards de mês). None = comparação não honesta
    # (virada de mês sem carga no BI) → o frontend mostra '—' em vez de um número inventado.
    janelas = _janelas_yoy_mes()
    if janelas:
        queries['yoy_mes'] = _yoy_mes_query(janelas, sup)

    resultados = executar_dax_paralelo(queries)

    p = _primeira_linha(resultados['primarios'])
    s = _primeira_linha(resultados['secundarios'])
    y = _primeira_linha(resultados['yoy'])

    def _vals(row, n=4):
        return [row.get(f'[Value{i}]') for i in range(1, n+1)]

    vp = _vals(p, 3)
    vs = _vals(s)

    vl_val   = vp[0] or 0
    lucro_val = vp[1] or 0
    num_pedidos = vp[2] or 0
    margem_val   = (lucro_val / vl_val) if vl_val else 0
    ticket_val   = (vl_val / num_pedidos) if num_pedidos else 0

    resp = {
        'ok': True,
        'primarios': {
            'venda_liquida':  vl_val,
            'lucro_total':    lucro_val,
            'margem':         margem_val,
            'ticket_medio':   ticket_val,
        },
        'secundarios': {
            'total_mix':              vs[0],
            'clientes_novos':         vs[1],
            'valor_medio_peso':       vs[2],
            'clientes_positivados':   vs[3],
        },
        # 12m vs 12m — mantido pro gráfico YoY e por compatibilidade de contrato.
        'yoy': _yoy_parse(y),
        # Mês vs mesmo período do mês do ano anterior — é este que alimenta os cards.
        'yoy_mes': _yoy_parse(_primeira_linha(resultados['yoy_mes'])) if janelas else None,
        'yoy_mes_info': _yoy_mes_meta(janelas) if janelas else None,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/dashboard/serie')
@login_required
def api_dashboard_serie():
    periodo = request.args.get('periodo', '12m')
    sup = _supervisores_filtro()
    key = cache_key_for_user('dashboard:serie', {'periodo': periodo, 'supervisor': _sup_cache_key(sup)})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':
        rows = provider_sql.serie_mensal(_rbac_sql(), *provider_sql.periodo_sql(periodo))
        hoje = provider_sql.hoje_analitico()
        # mês em andamento (a base ainda não chegou ao fim dele): a tela marca com * em vez de parecer queda
        parcial = hoje.year * 100 + hoje.month if (hoje + timedelta(days=1)).month == hoje.month else None
        resp = {'ok': True, 'rows': rows, 'parcial': parcial}
        _cache_set(key, resp, 'dax_agregado')
        return jsonify(resp)

    # Patch G.2: 3 queries paralelas (vendas + devolução + devolução avulsa)
    # com RBAC nas 3 tabelas, merge por AnoMes em Python. Alinha RCA.
    f_v, f_d, f_da = _construir_filtro_3tabelas(periodo, sup)

    queries = {
        'vendas': f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS, {f_v}),
    "Bruta", [VENDA BRUTA],
    "Custo", [CUSTO TOTAL]
)""",
        'devol': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO, {f_d}),
    "Devol", [TOTAL DEVOLUCAO],
    "CDevol", [CUSTO TOTAL DEVOLUCAO]
)""",
        'devol_av': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA],
    "CDevolA", [CUSTO TOTAL DEVOLUCAO AVULSA]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=3)

    def _dtent_para_am(s):
        if not s: return None
        try: s = str(s)[:10]; return int(s[:4]) * 100 + int(s[5:7])
        except (ValueError, IndexError): return None

    # AnoMes → (bruta, custo)
    vendas_por_mes = {}
    for r in clean_rows(_todas_linhas(resultados['vendas'])):
        am = r.get('AnoMes')
        if am is None: continue
        vendas_por_mes[int(am)] = (r.get('Bruta') or 0, r.get('Custo') or 0)

    # AnoMes (via DTENT) → (devol, custo_devol)
    devol_por_mes = {}
    for r in clean_rows(_todas_linhas(resultados['devol'])):
        am = _dtent_para_am(r.get('DTENT'))
        if am is None: continue
        d, cd = devol_por_mes.get(am, (0, 0))
        devol_por_mes[am] = (d + (r.get('Devol') or 0), cd + (r.get('CDevol') or 0))

    devol_av_por_mes = {}
    for r in clean_rows(_todas_linhas(resultados['devol_av'])):
        am = _dtent_para_am(r.get('DTENT'))
        if am is None: continue
        d, cd = devol_av_por_mes.get(am, (0, 0))
        devol_av_por_mes[am] = (d + (r.get('DevolA') or 0), cd + (r.get('CDevolA') or 0))

    # Merge — universo de AnoMes vem das vendas (cada mês com transação real)
    todos_meses = sorted(set(vendas_por_mes.keys()) | set(devol_por_mes.keys()) | set(devol_av_por_mes.keys()))
    rows = []
    for am in todos_meses:
        b, ct = vendas_por_mes.get(am, (0, 0))
        dv, cdv = devol_por_mes.get(am, (0, 0))
        dva, cdva = devol_av_por_mes.get(am, (0, 0))
        vl = round(b - dv - dva, 2)
        lucro = round(vl - (ct - cdv - cdva), 2)
        rows.append({'AnoMes': am, 'VendaLiquida': vl, 'LucroTotal': lucro})

    resp = {'ok': True, 'rows': rows}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/dashboard/yoy')
@login_required
def api_dashboard_yoy():
    """YoY. Sem filtro: medidas nativas globais. Com supervisor(es): recalcula 12m vs 12m_anterior (RCA).
    ?periodo= (modo BD): o período escolhido no Dashboard contra o mesmo período do ano anterior — o
    gráfico acompanha o filtro, como os cards (antes ficava sempre em 12m e "não mexia")."""
    sup = _supervisores_filtro()
    periodo = _periodo_req(None) if request.args.get('periodo') else None
    key = cache_key_for_user('dashboard:yoy', {'supervisor': _sup_cache_key(sup), 'periodo': periodo or '12m'})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':
        if periodo:
            yoy, info = provider_sql.yoy_dashboard(_rbac_sql(), periodo)
            resp = {'ok': True, 'yoy': yoy, 'info': info}
        else:
            resp = {'ok': True, 'yoy': provider_sql.yoy_dashboard(_rbac_sql())}
        _cache_set(key, resp, 'dax_agregado')
        return jsonify(resp)

    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, _yoy_query(sup))
    row = _primeira_linha(payload)
    resp = {'ok': True, 'yoy': _yoy_parse(row)}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/dashboard/pareto')
@login_required
def api_dashboard_pareto():
    """Top N clientes por venda 12m. Frontend desenha cumulative."""
    try:
        top = max(5, min(int(request.args.get('top', 50)), 200))
    except (TypeError, ValueError):
        top = 50
    sup = _supervisores_filtro()
    key = cache_key_for_user('dashboard:pareto', {'top': top, 'supervisor': _sup_cache_key(sup)})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':
        rows = provider_sql.pareto_clientes(_rbac_sql(), top)
        resp = {'ok': True, 'rows': rows, 'top': top}
        _cache_set(key, resp, 'dax_agregado')
        return jsonify(resp)

    # Patch G.2: 2 queries paralelas (bruta + devoluções por CODCLI), merge em Python.
    f_v, f_d, f_da = _construir_filtro_3tabelas('12m', sup)

    queries = {
        'vendas': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FATURAMENTO_VENDAS[CLIENTE],
    FATURAMENTO_VENDAS[UF],
    FILTER(FATURAMENTO_VENDAS, {f_v}),
    "Bruta", [VENDA BRUTA]
)""",
        'devol': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[CODCLI],
    FILTER(FATURAMENTO_DEVOLUCAO, {f_d}),
    "Devol", [TOTAL DEVOLUCAO]
)""",
        'devol_av': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[CODCLI],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=3)

    devol_por_cli = {}
    for r in clean_rows(_todas_linhas(resultados['devol'])):
        cc = r.get('CODCLI')
        if cc is None: continue
        devol_por_cli[int(cc)] = devol_por_cli.get(int(cc), 0) + (r.get('Devol') or 0)
    for r in clean_rows(_todas_linhas(resultados['devol_av'])):
        cc = r.get('CODCLI')
        if cc is None: continue
        devol_por_cli[int(cc)] = devol_por_cli.get(int(cc), 0) + (r.get('DevolA') or 0)

    rows_completos = []
    for r in clean_rows(_todas_linhas(resultados['vendas'])):
        cc = r.get('CODCLI')
        b = r.get('Bruta') or 0
        d = devol_por_cli.get(int(cc), 0) if cc is not None else 0
        vl = round(b - d, 2)
        rows_completos.append({
            'CODCLI':  cc,
            'CLIENTE': r.get('CLIENTE'),
            'UF':      r.get('UF'),
            'Venda12m': vl,
        })

    rows_completos.sort(key=lambda x: x['Venda12m'], reverse=True)
    rows = rows_completos[:top]
    resp = {'ok': True, 'rows': rows, 'top': top}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _carregar_sazonalidade(role='admin', codusur=None, codsupervisor=None, supervisores=None):
    """Carrega sazonalidade 24m. Aceita role/usur/supv explícitos pra permitir prewarm
    sem request context. `supervisores` (lista) = override de filtro selecionado (admin/viewer).
    Cache key compatível com cache_key_for_user."""
    # RBAC supervisor como lista (multi-área). codsupervisor aceita int único OU lista.
    rbac_sups = _como_lista_supervisores(codsupervisor)

    key = ':'.join([
        'multpel', 'dashboard:sazonalidade',
        f"role={role or 'anon'}",
        f"usur={codusur if codusur is not None else '-'}",
        f"supv={','.join(str(s) for s in rbac_sups) if rbac_sups else '-'}",
        f"supsel={_sup_cache_key(supervisores)}",
    ])
    cached = _cache_get(key)
    if cached:
        return cached

    if CONFIG['data_source'] == 'postgres':
        resp = {'ok': True, 'rows': provider_sql.sazonalidade(
            {'role': role, 'codusur': codusur, 'supervisores': rbac_sups})}
        _cache_set(key, resp, 'dax_agregado')
        return resp

    # Patch G.2: RBAC nas 3 tabelas. Aceita params explícitos (prewarm sem session).
    def _rbac_frag(tabela, col):
        if role == 'admin': return ''
        if codusur is not None:        return f" && {tabela}[{col}] = {int(codusur)}"
        frag = _frag_supervisores(tabela, rbac_sups)
        return f" && {frag}" if frag else ''
    rbac_v   = _rbac_frag('FATURAMENTO_VENDAS', 'CODUSUR')
    rbac_d   = _rbac_frag('FATURAMENTO_DEVOLUCAO', 'CODUSUR')
    rbac_da  = _rbac_frag('FATURAMENTO_DEVOLUCAO_AVULSA', 'CODUSUR')
    sup_v  = _frag_supervisores('FATURAMENTO_VENDAS', supervisores)
    sup_d  = _frag_supervisores('FATURAMENTO_DEVOLUCAO', supervisores)
    sup_da = _frag_supervisores('FATURAMENTO_DEVOLUCAO_AVULSA', supervisores)
    if sup_v:  rbac_v  = f"{rbac_v} && {sup_v}"
    if sup_d:  rbac_d  = f"{rbac_d} && {sup_d}"
    if sup_da: rbac_da = f"{rbac_da} && {sup_da}"
    f_v  = f"FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -24){rbac_v}"
    f_d  = f"FATURAMENTO_DEVOLUCAO[DTENT] >= EDATE(TODAY(), -24){rbac_d}"
    f_da = f"FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EDATE(TODAY(), -24){rbac_da}"

    queries = {
        'vendas': f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[Ano],
    CALENDARIO[MES],
    FILTER(FATURAMENTO_VENDAS, {f_v}),
    "Bruta", [VENDA BRUTA]
)""",
        'devol': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO, {f_d}),
    "Devol", [TOTAL DEVOLUCAO]
)""",
        'devol_av': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=3)

    def _dtent_para_ano_mes(s):
        if not s: return (None, None)
        try: s = str(s)[:10]; return (int(s[:4]), int(s[5:7]))
        except (ValueError, IndexError): return (None, None)

    # (Ano, Mes) → bruta
    vendas_por_am = {}
    for r in clean_rows(_todas_linhas(resultados['vendas'])):
        ano = r.get('Ano')
        mes = r.get('MES')
        if ano is None or mes is None: continue
        vendas_por_am[(int(ano), int(mes))] = r.get('Bruta') or 0

    # (Ano, Mes) → devolução
    devol_por_am = {}
    for r in clean_rows(_todas_linhas(resultados['devol'])):
        ano, mes = _dtent_para_ano_mes(r.get('DTENT'))
        if ano is None: continue
        devol_por_am[(ano, mes)] = devol_por_am.get((ano, mes), 0) + (r.get('Devol') or 0)
    for r in clean_rows(_todas_linhas(resultados['devol_av'])):
        ano, mes = _dtent_para_ano_mes(r.get('DTENT'))
        if ano is None: continue
        devol_por_am[(ano, mes)] = devol_por_am.get((ano, mes), 0) + (r.get('DevolA') or 0)

    rows = []
    for (ano, mes) in sorted(set(vendas_por_am.keys()) | set(devol_por_am.keys())):
        b = vendas_por_am.get((ano, mes), 0)
        d = devol_por_am.get((ano, mes), 0)
        rows.append({'Ano': ano, 'MES': mes, 'VendaLiquida': round(b - d, 2)})

    resp = {'ok': True, 'rows': rows}
    _cache_set(key, resp, 'dax_agregado')
    return resp


@app.route('/api/dashboard/sazonalidade')
@login_required
def api_dashboard_sazonalidade():
    """Venda mensal x ano (últimos 24m). Frontend pivota mes/ano."""
    return jsonify(_carregar_sazonalidade(
        role=session.get('role'),
        codusur=session.get('codusur'),
        codsupervisor=_session_supervisores(),  # RBAC multi-área (lista)
        supervisores=_supervisores_filtro(),
    ))


@app.route('/api/dashboard/top-clientes')
@login_required
def api_dashboard_top_clientes():
    """Top N clientes por lucro/venda nos últimos 12m."""
    metrica = request.args.get('metrica', 'lucro')
    try:
        limit = max(3, min(int(request.args.get('limit', 10)), 100))
    except (TypeError, ValueError):
        limit = 10

    if metrica not in ('lucro', 'venda'):
        metrica = 'lucro'

    sup = _supervisores_filtro()
    periodo = _periodo_req('12m')
    key = cache_key_for_user('dashboard:top-clientes', {'metrica': metrica, 'limit': limit, 'supervisor': _sup_cache_key(sup),
                                                        'periodo': periodo})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.top_clientes(_rbac_sql(), metrica, limit, periodo)
        resp = {'ok': True, 'rows': rows, 'metrica': metrica}
        _cache_set(key, resp, 'dax_agregado')
        return jsonify(resp)

    # Patch G.2: 2 queries paralelas (vendas + devoluções por CODCLI), merge em Python.
    f_v, f_d, f_da = _construir_filtro_3tabelas('12m', sup)

    queries = {
        'vendas': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FATURAMENTO_VENDAS[CLIENTE],
    FATURAMENTO_VENDAS[UF],
    FATURAMENTO_VENDAS[CODUSUR],
    FILTER(FATURAMENTO_VENDAS, {f_v}),
    "Bruta", [VENDA BRUTA],
    "Custo", [CUSTO TOTAL]
)""",
        'devol': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[CODCLI],
    FILTER(FATURAMENTO_DEVOLUCAO, {f_d}),
    "Devol", [TOTAL DEVOLUCAO],
    "CDevol", [CUSTO TOTAL DEVOLUCAO]
)""",
        'devol_av': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[CODCLI],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {f_da}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA],
    "CDevolA", [CUSTO TOTAL DEVOLUCAO AVULSA]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=3)

    # CODCLI → (devol, custo_devol) somando avulsa
    devol_por_cli = {}
    for r in clean_rows(_todas_linhas(resultados['devol'])):
        cc = r.get('CODCLI')
        if cc is None: continue
        d, cd = devol_por_cli.get(int(cc), (0, 0))
        devol_por_cli[int(cc)] = (d + (r.get('Devol') or 0), cd + (r.get('CDevol') or 0))
    for r in clean_rows(_todas_linhas(resultados['devol_av'])):
        cc = r.get('CODCLI')
        if cc is None: continue
        d, cd = devol_por_cli.get(int(cc), (0, 0))
        devol_por_cli[int(cc)] = (d + (r.get('DevolA') or 0), cd + (r.get('CDevolA') or 0))

    rows_completos = []
    for r in clean_rows(_todas_linhas(resultados['vendas'])):
        cc = r.get('CODCLI')
        b = r.get('Bruta') or 0
        ct = r.get('Custo') or 0
        dv, cdv = devol_por_cli.get(int(cc), (0, 0)) if cc is not None else (0, 0)
        vl = round(b - dv, 2)
        lucro = round(vl - (ct - cdv), 2)
        rows_completos.append({
            'CODCLI':  cc,
            'CLIENTE': r.get('CLIENTE'),
            'UF':      r.get('UF'),
            'CODUSUR': r.get('CODUSUR'),
            'Venda12m': vl,
            'Lucro12m': lucro,
        })

    sort_key = 'Lucro12m' if metrica == 'lucro' else 'Venda12m'
    rows_completos.sort(key=lambda x: x[sort_key], reverse=True)
    rows = rows_completos[:limit]
    resp = {'ok': True, 'rows': rows, 'metrica': metrica}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


# ──────────────────────────────────────────────────────────────────────
# Carteira RFM — 6 endpoints + helper interno
# Schema PCCLIENT validado em 2026-05-23 (passo 3b plano Onda B):
#   CLIENTE, FANTASIA, MUNICENT (cidade entrega), MUNICCOB (cidade cobr.),
#   ESTENT (UF), TELCOB (preferencial), TELENT (fallback), BLOQUEIO, CODUSUR1
# ──────────────────────────────────────────────────────────────────────

import rfm  # módulo puro de RFM
import evolucao_carteira as evol
import cobertura as cob  # módulo puro de Cobertura de Carteira (página Gerencial)
import positivacao  # módulo puro de positivação por RCA (tela Vendedores + cockpit)
import recuperacao as recup  # módulo puro: carteira em risco × recuperada (página /recuperacao)
import potencial  # módulo puro: potencial de positivação (dinheiro na mesa, camada b)
import performance_comercial  # módulo puro: nota 0–10 por vendedor (página /performance)
import plano_cliente as plano  # módulo puro: plano de ação por cliente (CRM leve, 29/09/2026)
import tratativas as trat  # módulo puro: o histórico das tratativas para o líder (Multpel 26/11; Sollis 09/12/2026)

# Códigos que não são vendedor de verdade (transferência, técnico) e saem das listas de vendedor.
# Era fixo {999, 900, 4, 272} — os códigos da Multpel; noutro cliente esses códigos são vendedores de verdade. Vem do .env.
VENDEDORES_TECNICOS = {int(x) for x in os.getenv('VENDEDORES_TECNICOS', '').replace(' ', '').split(',') if x.isdigit()}


@app.route('/carteira')
@login_required
def carteira_page():
    return send_from_directory('.', 'carteira.html')


# ⚠️ Aqui existiu o TIME_DEMO — mascarador de nomes de vendedor/supervisor, da época em que a
# apresentação rodava sobre a base REAL da Multpel. Removido em 08/2026: a demo hoje tem base
# própria (`joga_demo`, sintética, DATA_SOURCE=postgres), então não há nome real a esconder.
# Um flag global de mascaramento só voltaria como risco (alguém esquece ligado em produção e
# o cliente vê nomes falsos por 24h de cache); se um dia for preciso de novo, faça por env var.


def _carregar_supervisores_map():
    """Retorna {codsupervisor_str: {nome, tipo}} via PCSUPERV. Cache 24h.
    37 supervisores reais com nomes (pessoas + canais como DIRETORIA, TELEMARKETING, BALCÃO MULTPEL, etc)."""
    key = 'multpel:supervisores_map:v1'
    cached = _cache_get(key)
    if cached:
        return cached
    if CONFIG['data_source'] == 'postgres':
        mapa = provider_sql.supervisores_map()
        _cache_set(key, mapa, 'metadata')
        return mapa
    query = """EVALUATE
SUMMARIZECOLUMNS(
    PCSUPERV[CODSUPERVISOR],
    PCSUPERV[NOME],
    PCSUPERV[TIPOSUPERVISOR]
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))
    mapa = {}
    for r in rows:
        cs = r.get('CODSUPERVISOR')
        if cs is None:
            continue
        mapa[str(cs)] = {
            'nome': r.get('NOME') or f'Time {cs}',
            'tipo': r.get('TIPOSUPERVISOR'),
        }
    _cache_set(key, mapa, 'metadata')
    return mapa


def _carregar_vendedores_map():
    """Retorna {codusur_str: {nome, codsupervisor, tipo, cidade, estado, bloqueio}}.
    Cache Redis 24h. Exclui técnicos (999/900/4/272) automaticamente.
    BLOQUEIO/CIDADE/ESTADO vêm pra permitir filtros downstream (ranking exclui BLOQUEIO='S'
    sempre; tela /vendedores permite filtrar por estado)."""
    key = 'multpel:vendedores_map:v2'  # v2: incluiu BLOQUEIO/CIDADE/ESTADO
    cached = _cache_get(key)
    if cached:
        return cached
    if CONFIG['data_source'] == 'postgres':
        mapa = provider_sql.vendedores_map(VENDEDORES_TECNICOS)
        _cache_set(key, mapa, 'metadata')
        return mapa
    query = """EVALUATE
SUMMARIZECOLUMNS(
    PCUSUARI[CODUSUR],
    PCUSUARI[NOME],
    PCUSUARI[CODSUPERVISOR],
    PCUSUARI[TIPOVEND],
    PCUSUARI[CIDADE],
    PCUSUARI[ESTADO],
    PCUSUARI[BLOQUEIO]
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))
    mapa = {}
    for r in rows:
        codusur = r.get('CODUSUR')
        if codusur is None or codusur in VENDEDORES_TECNICOS:
            continue
        mapa[str(codusur)] = {
            'nome':           r.get('NOME') or f'RCA {codusur}',
            'codsupervisor':  r.get('CODSUPERVISOR'),
            'tipo':           r.get('TIPOVEND'),
            'cidade':         r.get('CIDADE'),
            'estado':         r.get('ESTADO'),
            'bloqueio':       r.get('BLOQUEIO'),
        }
    _cache_set(key, mapa, 'metadata')
    return mapa


def pode_acessar_vendedor(codusur_alvo):
    """True se user logado pode ver dados do codusur_alvo.
    - admin/viewer: sempre
    - vendedor: só o próprio codusur
    - supervisor: só se codusur_alvo estiver no time (CODSUPERVISOR igual)
    Demais: False.
    """
    role = session.get('role')
    if role in ('admin', 'viewer'):
        return True
    if role == 'vendedor':
        try:
            return int(codusur_alvo) in set(_meus_codusur())
        except (TypeError, ValueError):
            return False
    if role == 'supervisor':
        meus_sups = _session_supervisores()
        if not meus_sups:
            return False
        vmap = _carregar_vendedores_map()
        v = vmap.get(str(codusur_alvo))
        if not v:
            return False
        try:
            return int(v.get('codsupervisor') or 0) in set(meus_sups)
        except (TypeError, ValueError):
            return False
    return False


@app.route('/api/_internal/vendedores-map')
@login_required
def api_vendedores_map():
    mapa = _carregar_vendedores_map()
    return jsonify({'ok': True, 'vendedores': mapa})


@app.route('/api/_internal/supervisores-map')
@login_required
def api_supervisores_map():
    """{codsupervisor_str: {nome, tipo}}. Cache 24h. Usado em selects de filtro de Time."""
    return jsonify({'ok': True, 'supervisores': _carregar_supervisores_map()})


@app.route('/api/_internal/supervisores-ativos')
@login_required
def api_supervisores_ativos():
    """Códigos de supervisor que têm CLIENTE na carteira (mesma régua da tela /carteira:
    `times_ativos`). Diferente do supervisores-map (PCSUPERV inteiro): exclui códigos
    'fantasma' sem carteira por trás. Usado no Admin pra listar só áreas atribuíveis."""
    ativos = sorted({c['codsupervisor'] for c in _carteira_no_escopo()
                     if c.get('codsupervisor') is not None})
    return jsonify({'ok': True, 'ativos': ativos})


@app.route('/api/_internal/clientes-busca')
@login_required
def api_clientes_busca():
    """Type-ahead de cliente DENTRO do escopo do usuário (usa _carteira_no_escopo → RBAC de
    graça: cliente fora do cadastro simplesmente não aparece). Casa por trecho do nome/fantasia
    OU código. Ordena por venda 12m desc. Compartilhado por Mix e Radar (busca por cliente)."""
    q = (request.args.get('q') or '').strip().lower()
    so_digitos = q.isdigit()   # número → busca por CÓDIGO; texto → busca por NOME
    try:
        limit = max(1, min(int(request.args.get('limit', 20)), 50))
    except (TypeError, ValueError):
        limit = 20

    clientes = _carteira_no_escopo()
    out = []
    for c in clientes:
        if q:
            cod = str(c.get('codcli') or '')
            if so_digitos:
                # Código: PREFIXO (não "no meio") → "222" acha 222/2225, não 12227.
                if not cod.startswith(q):
                    continue
            else:
                nome = (c.get('cliente') or '').lower()
                fant = (c.get('fantasia') or '').lower()
                if q not in nome and q not in fant:
                    continue
        out.append({
            'codcli':    c.get('codcli'),
            'cliente':   c.get('cliente') or f"Cliente #{c.get('codcli')}",
            'cidade':    c.get('cidade'),
            'uf':        c.get('uf'),
            'vendedor':  c.get('vendedor'),
            'codusur':   c.get('codusur'),
            'time':      c.get('time'),
            'telefone':  c.get('telefone'),
            'venda_12m': c.get('venda_12m') or 0,
        })
    if so_digitos and q:
        # Código exato primeiro, depois prefixos por venda desc.
        out.sort(key=lambda x: (str(x['codcli']) != q, -(x['venda_12m'] or 0)))
    else:
        out.sort(key=lambda x: x['venda_12m'], reverse=True)
    return jsonify({'ok': True, 'total': len(out), 'clientes': out[:limit]})


def _construir_filtro_carteira(extra_dax=None):
    """Concatena RBAC + filtro extra opcional (já com sintaxe DAX)."""
    rbac = aplicar_rbac_dax()
    partes = [p for p in (extra_dax, rbac) if p]
    return ' && '.join(partes) if partes else None


def _normalizar_cidades(clientes):
    """Normaliza nomes de cidade duplicados/truncados do DB.

    PCCLIENT.MUNICENT vem com:
    - Truncamentos a 15 chars: 'CAMPOS DOS GOYT', 'CACHOEIRO DE IT', 'BOM JESUS DO NO'
    - Versões completas: 'CAMPOS DOS GOYTACAZES', 'CACHOEIRO DE ITAPEMIRIM'
    - Typos: 'ITAPEMIRIRM' (R extra) coexistindo com 'ITAPEMIRIM'

    Estratégia em 2 passes:
    A) Prefix collapse: 'A' é prefixo de 'B' (mesmo UF) e B[len(A)] NÃO é espaço
       (= truncamento mid-word, não nome diferente) → 'A' vira 'B'.
    B) Fuzzy match: cidades sobreviventes do pass A com similaridade >= 0.92 no
       mesmo UF → variante mais frequente vence (typos colapsam pra forma canônica).

    Modifica clientes in-place. Retorna mapping pra log/debug."""
    from collections import Counter, defaultdict
    from difflib import SequenceMatcher

    contador = Counter()
    for c in clientes:
        cidade = (c.get('cidade') or '').strip()
        uf = (c.get('uf') or '').strip().upper()
        if cidade and uf:
            contador[(uf, cidade)] += 1

    por_uf = defaultdict(list)
    for (uf, cidade), n in contador.items():
        por_uf[uf].append((cidade, n))

    mapping = {}  # (uf, origem) → canonica

    # PASS 1 — fuzzy match (typos). Roda PRIMEIRO pra collapse não inflar contador
    # do prefix-collapse downstream. Ex: 'ITAPEMIRIM' vs 'ITAPEMIRIRM' (1 char diff) →
    # mais popular absorve o typo. Depois 'IT' achará só 1 candidato canônico.
    for uf, lista in por_uf.items():
        nomes_ord = sorted(lista, key=lambda x: -x[1])  # mais popular primeiro
        for i, (a, _) in enumerate(nomes_ord):
            for b, _ in nomes_ord[i + 1:]:
                if (uf, b) in mapping:
                    continue
                if abs(len(a) - len(b)) <= 3 and min(len(a), len(b)) >= 6:
                    ratio = SequenceMatcher(None, a, b).ratio()
                    if ratio >= 0.92:
                        mapping[(uf, b)] = a  # 'a' (mais popular) vence

    # Recalcula popularidade pós-pass1 (typos já mergeados)
    pop_pos1 = Counter()
    for (uf, cidade), n in contador.items():
        destino = mapping.get((uf, cidade), cidade)
        pop_pos1[(uf, destino)] += n

    # PASS 2 — prefix collapse (truncamentos mid-word).
    # Desempate por MAIOR POPULARIDADE (não maior tamanho) — assim 'CACHOEIRO DE IT'
    # cai pra 'CACHOEIRO DE ITAPEMIRIM' (mais clientes) e não pra typo 'ITAPEMIRIRM'.
    for uf, lista in por_uf.items():
        nomes = [c for c, _ in lista]
        # Só considera "destinos canônicos" (não mergeados pela pass 1) como candidatos longos
        canonicas = [c for c in nomes if (uf, c) not in mapping]
        for curta in nomes:
            if (uf, curta) in mapping:
                continue  # já mergeado pela pass 1
            melhor = None
            melhor_pop = -1
            for longa in canonicas:
                if (len(longa) > len(curta)
                        and longa.startswith(curta)
                        and not longa[len(curta)].isspace()):
                    pop_l = pop_pos1[(uf, longa)]
                    if pop_l > melhor_pop or (pop_l == melhor_pop and len(longa) > (len(melhor) if melhor else 0)):
                        melhor = longa
                        melhor_pop = pop_l
            if melhor:
                mapping[(uf, curta)] = melhor

    # Aplica
    for c in clientes:
        cidade = (c.get('cidade') or '').strip()
        uf = (c.get('uf') or '').strip().upper()
        if (uf, cidade) in mapping:
            c['cidade'] = mapping[(uf, cidade)]

    return mapping


_RE_CLIENTE_GENERICO = re.compile(r'^\s*CONSUMIDOR\s+FINAL', re.I)


def _eh_cliente_generico(nome):
    """Cadastro genérico de balcão ("CONSUMIDOR FINAL"): não é cliente que se liga, visita ou
    recupera. Medido 25/09/2026: o codcli 1 fatura R$ 2,2 mi/12m (2,4% da empresa) em 26 mil
    notas por 29 vendedores e aparecia como CHAMPION classe A na Carteira."""
    return bool(nome) and bool(_RE_CLIENTE_GENERICO.match(str(nome)))


def _clientes_genericos():
    """{codcli} dos cadastros genéricos — gravado pelo _finalizar_carteira."""
    cached = _cache_get('multpel:clientes_genericos:v1')
    if cached is None:
        _carregar_carteira_full()
        cached = _cache_get('multpel:clientes_genericos:v1') or []
    return {int(c) for c in cached}


def _clientes_excluidos():
    """{codcli: (data da exclusão, codusur do cadastro)} — cadastro EXCLUÍDO no Winthor
    (`PCCLIENT[DTEXCLUSAO]`).

    Pedido do João (20/10/2026): o JULIANO #29 tinha 46 na Carteira e 41 na força de vendas — os 5
    a mais foram excluídos em 26/06 como "CLIENTE NAO COMPRA MAIS". Medido: 16.795 excluídos no
    cadastro, 223 na carteira de 24 meses, 39 na base de cobertura. A RÉGUA NÃO MUDA (dono =
    CODUSUR1); o excluído só sai da base, e pela DATA (ver `_dono_em`).

    ⚠️ Consulta à parte, não coluna nova na `meta` da carteira: aquela já está no limite em que o
    executeQueries trunca a resposta. ⚠️ Falha degrada para {} (o excluído volta a aparecer) e NÃO
    é cacheada — a próxima carga tenta de novo."""
    from datetime import date as _date
    key = 'multpel:clientes_excluidos:v1'
    cached = _cache_get(key)
    if cached is None:
        try:
            if CONFIG['data_source'] == 'postgres':
                rows = provider_sql.clientes_excluidos()
            else:
                payload = retry_dax(execute_dax)(get_token_cached(), """EVALUATE
SELECTCOLUMNS(FILTER(PCCLIENT, NOT ISBLANK(PCCLIENT[DTEXCLUSAO])),
    "CODCLI", PCCLIENT[CODCLI], "CODUSUR1", PCCLIENT[CODUSUR1], "DTEXCLUSAO", PCCLIENT[DTEXCLUSAO])""")
                erro = (payload.get('results') or [{}])[0].get('error')
                if erro:            # o Power BI devolve 200 com o erro dentro (e às vezes meia resposta)
                    raise RuntimeError(erro)
                rows = clean_rows(_todas_linhas(payload))
        except Exception as e:
            print(f'[CARTEIRA] clientes excluídos indisponíveis: {e}')
            return {}
        cached = [[int(r['CODCLI']), str(r['DTEXCLUSAO'])[:10],
                   int(r['CODUSUR1']) if r.get('CODUSUR1') is not None else None]
                  for r in rows if r.get('CODCLI') is not None and r.get('DTEXCLUSAO')]
        _cache_set(key, cached, 'metadata')
    return {int(c): (_date.fromisoformat(d), u) for c, d, u in cached}


def _dono_em(fim, dono_atual):
    """Dono (cadastro) de cada cliente no dia `fim`, para as contas de MÊS PASSADO.

    `dono_atual` vem da carteira, que já não tem os excluídos. Aqui eles voltam enquanto ainda
    não tinham sido excluídos: o JULIANO carregou os 5 na base até 26/06/2026, e a Evolução tem
    de mostrar a cobertura dele subindo quando ele limpou a carteira — não reescrever o passado
    como se ele nunca os tivesse tido."""
    out = dict(dono_atual)
    gen = _clientes_genericos()
    for c, (dt, u) in _clientes_excluidos().items():
        if dt > fim and c not in out and c not in gen:
            out[c] = u
    return out


def _sem_excluidos_ate(dono, fim):
    """Tira de um mapa {codcli: dono} quem já estava excluído no dia `fim` — para a foto mensal
    do cadastro (`carteira_foto`), que até 10/2026 gravou os excluídos junto."""
    excl = _clientes_excluidos()
    return {c: u for c, u in dono.items() if not (c in excl and excl[c][0] <= fim)}


def _finalizar_carteira(clientes, key):
    """Enriquece a carteira (vendedor/time), normaliza cidades, cacheia e devolve.
    Compartilhado pelos caminhos DAX e postgres.
    ⚠️ Tira os cadastros genéricos (CONSUMIDOR FINAL): a carteira é análise POR CLIENTE. A
    VENDA deles segue nos totais (Dashboard, Categorias, Curva ABC de produtos).
    ⚠️ Tira também os EXCLUÍDOS no Winthor (`_clientes_excluidos`), pelo mesmo motivo e com a
    mesma consequência: somem da carteira de HOJE e de tudo que lê dela (Carteira, Gerencial,
    Próximo Pedido, busca), a venda deles segue nos totais. Contas de mês passado os trazem de
    volta até a data da exclusão (`_dono_em`)."""
    genericos = [c.get('codcli') for c in clientes if _eh_cliente_generico(c.get('cliente'))]
    _cache_set('multpel:clientes_genericos:v1', [g for g in genericos if g is not None], 'metadata')  # TTL > carteira: a lista nunca some antes dela
    fora = set(genericos) | set(_clientes_excluidos())
    if fora:
        clientes = [c for c in clientes if c.get('codcli') not in fora]
    vendedores = _carregar_vendedores_map()
    supervisores = _carregar_supervisores_map()
    for c in clientes:
        cu = c.get('codusur')
        if cu is not None:
            v = vendedores.get(str(cu))
            if v:
                c['vendedor'] = v.get('nome') or f'RCA {cu}'
                cs = v.get('codsupervisor')
                c['codsupervisor'] = cs
                sup = supervisores.get(str(cs)) if cs is not None else None
                c['time'] = (sup.get('nome') if sup else f'Time {cs}') if cs is not None else None
            else:
                c['vendedor'] = f'RCA {cu}'
                c['codsupervisor'] = None
                c['time'] = None
        else:
            c['vendedor'] = None
            c['codsupervisor'] = None
            c['time'] = None

    norm_map = _normalizar_cidades(clientes)
    if norm_map:
        print(f"[CARTEIRA] Normalizou {len(norm_map)} cidades: {list(norm_map.items())[:5]}...")

    _cache_set(key, clientes, 'dax_agregado')
    return clientes


def _carregar_carteira_full():
    """Roda 6 queries DAX em paralelo, processa via rfm.calcular_clientes(),
    retorna a carteira GLOBAL (todos os clientes, métricas TOTAIS — sem filtro de venda).

    O recorte por usuário NÃO é feito aqui: use sempre _carteira_no_escopo(), que filtra
    pelo CADASTRO (CODUSUR1 → vendedor → supervisor). Cache compartilhado entre todos os
    usuários (1 entrada global). NÃO expor esta função direto nos endpoints."""
    key = 'multpel:carteira:full:global:v4'  # v3: sem cadastros genéricos (CONSUMIDOR FINAL) · v4: sem os excluídos
    cached = _cache_get(key)
    if cached:
        return cached

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        snap, datas, meta = provider_sql.carteira_dados()
        _aplicar_correcoes_meta(meta)   # cadastro corrigido na plataforma vale por cima do ERP
        clientes = rfm.calcular_clientes(snap, datas, meta)
        return _finalizar_carteira(clientes, key)

    # Carteira global: sem RBAC de venda. Isolamento é por cadastro em _carteira_no_escopo().
    rbac_frag = ""

    # 7 queries em paralelo (snapshot quebrado em 2 pra evitar estourar 1.3GB):
    # - snapshot_rec: só recência (universo 24m)
    # - snapshot_freqmon: só freq+monetary (universo 12m, subset)
    # - 4 chunks de datas (12m em 4 trimestres)
    # - meta (PCCLIENT)
    queries = {
        'snapshot_rec': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -24){rbac_frag}),
    "UltimaCompra", MAX(FATURAMENTO_VENDAS[DTSAIDA])
)""",
        'snapshot_freqmon': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
    "Compras12m", DISTINCTCOUNT(FATURAMENTO_VENDAS[NUMNOTA]),
    "Lucro12m",   [LUCRO TOTAL],
    "Venda12m",   [VENDA LIQUIDA]
)""",
        # ATENÇÃO: NÃO adicionar mais colunas aqui sem cuidado. O executeQueries trunca a
        # resposta por tamanho (~41k clientes × colunas). Com 4 colunas de telefone caía pra
        # ~40.735 linhas → ~260 clientes ativos vinham SEM cadastro (nome/cidade/vendedor em
        # branco). Mantemos só 2 telefones (TELCELENT celular + TELENT ~97% cobertura).
        'meta': """EVALUATE
SUMMARIZECOLUMNS(
    PCCLIENT[CODCLI], PCCLIENT[CLIENTE], PCCLIENT[FANTASIA],
    PCCLIENT[MUNICENT], PCCLIENT[MUNICCOB], PCCLIENT[ESTENT],
    PCCLIENT[TELCELENT], PCCLIENT[TELENT],
    PCCLIENT[CODUSUR1], PCCLIENT[BLOQUEIO]
)""",
    }
    # Chunking datas: 4 trimestres
    chunks = [(-3, 0), (-6, -3), (-9, -6), (-12, -9)]
    for idx, (ini, fim) in enumerate(chunks, start=1):
        fim_clausula = "" if fim == 0 else f" && FATURAMENTO_VENDAS[DTSAIDA] < EDATE(TODAY(), {fim})"
        queries[f'datas_t{idx}'] = f"""EVALUATE
SELECTCOLUMNS(
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), {ini}){fim_clausula}{rbac_frag}),
    "CodCli", FATURAMENTO_VENDAS[CODCLI],
    "Data",   FATURAMENTO_VENDAS[DTSAIDA]
)"""

    resultados = _executar_dax_paralelo_n(queries, max_workers=7)

    # Processa snapshot: merge rec (24m) + freqmon (12m). Clientes em rec mas
    # não em freqmon = hibernating (compraram 12-24m atrás, nada nos últimos 12m).
    from datetime import date as _date, datetime as _dt
    rec_rows = clean_rows(_todas_linhas(resultados['snapshot_rec']))
    freqmon_rows = clean_rows(_todas_linhas(resultados['snapshot_freqmon']))
    freqmon_idx = {r['CODCLI']: r for r in freqmon_rows if r.get('CODCLI') is not None}

    snapshot_rows = []
    hoje = _date.today()
    for r in rec_rows:
        cc = r.get('CODCLI')
        if cc is None:
            continue
        ultima = r.get('UltimaCompra')
        ultima_str = str(ultima)[:10] if ultima else None
        try:
            dias = (hoje - _date.fromisoformat(ultima_str)).days if ultima_str else None
        except ValueError:
            dias = None
        fm = freqmon_idx.get(cc, {})
        snapshot_rows.append({
            'CODCLI':         cc,
            'UltimaCompra':   ultima_str,
            'DiasSemComprar': dias if dias is not None else 999,
            'Compras12m':     fm.get('Compras12m') or 0,
            'Lucro12m':       fm.get('Lucro12m')   or 0.0,
            'Venda12m':       fm.get('Venda12m')   or 0.0,
        })

    # Processa datas concatenando 4 chunks → dict {codcli: [datas]}
    datas_por_cliente = {}
    for idx in range(1, 5):
        rows = clean_rows(_todas_linhas(resultados[f'datas_t{idx}']))
        for r in rows:
            cc = r.get('CodCli')
            d = r.get('Data')
            if cc is None or d is None:
                continue
            datas_por_cliente.setdefault(cc, []).append(d)

    # Processa meta
    meta_rows = clean_rows(_todas_linhas(resultados['meta']))
    meta_por_cliente = {}
    for r in meta_rows:
        cc = r.get('CODCLI')
        if cc is None:
            continue
        meta_por_cliente[cc] = {
            'cliente':   r.get('CLIENTE'),
            'fantasia':  r.get('FANTASIA'),
            'cidade':    r.get('MUNICENT') or r.get('MUNICCOB'),
            'uf':        r.get('ESTENT'),
            # Prefere celular (TELCELENT) p/ o vendedor ligar/WhatsApp; cai p/ entrega (TELENT,
            # ~97% de cobertura). Só 2 colunas de telefone pra não truncar a resposta (ver acima).
            'telefone':  (r.get('TELCELENT') or r.get('TELENT') or '').strip() or None,
            'codusur1':  r.get('CODUSUR1'),
            'bloqueio':  r.get('BLOQUEIO'),
        }
    _aplicar_correcoes_meta(meta_por_cliente)   # cadastro corrigido na plataforma vale por cima do ERP

    # Enriquece via módulo puro rfm.py
    clientes = rfm.calcular_clientes(snapshot_rows, datas_por_cliente, meta_por_cliente)

    return _finalizar_carteira(clientes, key)


def _classes_abc_clientes():
    """Curva ABC de CLIENTES (item 1 do pedido de 09/2026) — regra única: a classe do INÍCIO do
    mês (Pareto da venda líquida dos 12 meses fechados anteriores; ver positivacao.py).
    Devolve {'ref': mês fechado, 'atual': {codcli: classe no início do mês corrente},
    'fechado': {codcli: classe no início do mês fechado}}. Zero query nova: caches de venda e
    devolução mensal por cliente."""
    ref = positivacao.mes_fechado(_hoje_ref())
    key = f'multpel:classes_abc_clientes:{ref}:v2'  # v2: sem cadastros genéricos
    cached = _cache_get(key)
    if cached is None:
        gen = _clientes_genericos()
        vm = {c: v for c, v in _carregar_venda_mensal_por_cliente().items() if c not in gen}
        dm = _carregar_devolucao_mensal_por_cliente()
        cached = {
            'ref': ref,
            'atual': positivacao.classes_abc(positivacao.venda_12m_ate(vm, dm, ref)),
            'fechado': positivacao.classes_abc(
                positivacao.venda_12m_ate(vm, dm, positivacao.mes_add(ref, -1))),
        }
        _cache_set(key, cached, 'dax_agregado')
    return {'ref': cached['ref'],
            'atual': {int(c): k for c, k in cached['atual'].items()},
            'fechado': {int(c): k for c, k in cached['fechado'].items()}}


def _com_classe_abc(clientes):
    """Grava `classe_abc` (início do mês corrente) em cada cliente. Falha no cálculo não derruba a
    Carteira: o cliente fica sem classe (None) e o filtro por classe simplesmente não casa."""
    try:
        mapa = _classes_abc_clientes()['atual']
    except Exception as e:
        print(f'[CARTEIRA] classe ABC indisponível: {e}')
        mapa = {}
    for c in clientes:
        c['classe_abc'] = mapa.get(c.get('codcli'))
    return clientes


def _carteira_no_escopo():
    """Carteira GLOBAL recortada pelo escopo de CADASTRO do usuário logado (CODUSUR1).
    É a ÚNICA porta que os endpoints devem usar — garante o isolamento em Python:
    - admin/viewer  → tudo
    - vendedor      → clientes cujo CODUSUR1 == seu codusur (registrados nele)
    - supervisor    → clientes cujo CODUSUR1 pertence a uma de suas áreas
    - supervisor sem área / role desconhecido → []
    Métricas são as TOTAIS do cliente (a carteira full é global, sem filtro de venda)."""
    clientes = _com_classe_abc(_carregar_carteira_full())
    role = session.get('role')
    if role in ('admin', 'viewer'):
        return clientes
    codusur = session.get('codusur')
    if codusur is not None:
        meus = set(_meus_codusur())
        return [c for c in clientes if c.get('codusur') in meus]
    sups = set(_session_supervisores())
    if sups:
        return [c for c in clientes if c.get('codsupervisor') in sups]
    return []


def _frag_codcli_cadastro():
    """Fragmento DAX que restringe FATURAMENTO_VENDAS aos clientes do escopo de CADASTRO
    do usuário (pra agregados que não dá pra filtrar em memória, ex.: Categorias).
    Retorna (frag, ok):
    - admin/viewer → ('', True): sem restrição (agrega tudo).
    - escopo vazio → (' && FALSE()', True): nada (supervisor sem clientes de cadastro).
    - escopo ≤2500 → ' && CODCLI IN {...}'.
    - escopo >2500 mas complemento ≤2500 → ' && NOT(CODCLI IN {complemento})'.
    - ambos >2500 (raríssimo) → ('', False): caller deve usar fallback (RBAC de venda)."""
    role = session.get('role')
    if role in ('admin', 'viewer'):
        return ('', True)
    escopo = {c['codcli'] for c in _carteira_no_escopo() if c.get('codcli') is not None}
    if not escopo:
        return (' && FALSE()', True)
    if len(escopo) <= 2500:
        lista = ', '.join(str(c) for c in sorted(escopo))
        return (f' && FATURAMENTO_VENDAS[CODCLI] IN {{{lista}}}', True)
    todos = {c['codcli'] for c in _carregar_carteira_full() if c.get('codcli') is not None}
    complemento = todos - escopo
    if len(complemento) <= 2500:
        lista = ', '.join(str(c) for c in sorted(complemento))
        return (f' && NOT(FATURAMENTO_VENDAS[CODCLI] IN {{{lista}}})', True)
    return ('', False)


def _executar_dax_paralelo_n(queries: dict, max_workers: int = 4) -> dict:
    """Versão de executar_dax_paralelo com max_workers configurável."""
    token = get_token_cached()

    @retry_dax
    def _run(q):
        return execute_dax(token, q)

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {nome: ex.submit(_run, q) for nome, q in queries.items()}
        return {nome: f.result() for nome, f in futures.items()}


@app.route('/api/carteira/rfm')
@login_required
def api_carteira_rfm():
    modo = request.args.get('modo', 'personalizada')
    if modo not in ('fixa', 'personalizada'):
        modo = 'personalizada'

    clientes = _carteira_no_escopo()
    agg = rfm.agregar_distribuicoes(clientes, modo=modo)
    matriz = rfm.matriz_rf(clientes)
    histograma = rfm.histograma_recencia(clientes)

    # Listas de vendedores/times/UFs/cidades distintos QUE EFETIVAMENTE aparecem na carteira.
    # Frontend usa pra popular dropdowns só com itens relevantes (evita "0 clientes").
    vendedores_ativos = sorted({c['codusur'] for c in clientes if c.get('codusur') is not None})
    times_ativos      = sorted({c['codsupervisor'] for c in clientes if c.get('codsupervisor') is not None})
    ufs_ativas        = sorted({(c.get('uf') or '').upper() for c in clientes if c.get('uf')})
    # Cidades: {nome_normalizado: uf} → frontend faz cascata UF→Cidade
    cidades_ativas    = sorted({(c.get('cidade') or '', (c.get('uf') or '').upper()) for c in clientes if c.get('cidade')})
    cidades_payload   = [{'cidade': c[0], 'uf': c[1]} for c in cidades_ativas]

    # Tuplas únicas (vendedor, time, UF, cidade) pra cross-filter dos 4 dropdowns no frontend.
    # Ex: usuário escolhe vendedor → outras 3 listas filtram pra mostrar só o que esse vendedor atende.
    # Sort None-safe: clientes sem codusur/codsupervisor de cadastro geram None → não dá
    # pra comparar None < int direto. Chave coage None p/ ordenar sem estourar TypeError.
    cross_tuples = sorted(
        {(
            c.get('codusur'),
            c.get('codsupervisor'),
            (c.get('uf') or '').upper() or None,
            c.get('cidade') or None,
        ) for c in clientes},
        key=lambda t: (t[0] is None, t[0] or 0, t[1] is None, t[1] or 0, t[2] or '', t[3] or ''),
    )
    cross_filter_tuples = [
        {'codusur': t[0], 'codsupervisor': t[1], 'uf': t[2], 'cidade': t[3]}
        for t in cross_tuples
    ]

    return jsonify({
        'ok': True,
        'modo': modo,
        **agg,
        'matriz_rf': matriz,
        'histograma_recencia': histograma,
        'vendedores_ativos':   vendedores_ativos,
        'times_ativos':        times_ativos,
        'ufs_ativas':          ufs_ativas,
        'cidades_ativas':      cidades_payload,
        'cross_filter_tuples': cross_filter_tuples,
    })


def _carregar_venda_mensal_por_cliente(role=None, codusur=None, codsupervisor=None):
    """Cache: {codcli: {anomes: venda_bruta}} dos últimos 24 meses, GLOBAL (todos os clientes,
    sem filtro de venda). O recorte por usuário é feito pelos endpoints via os codclis do
    escopo de cadastro (carteira). Params mantidos por compatibilidade, mas ignorados.

    IMPORTANTE: retorna VENDA BRUTA (por DTSAIDA), NÃO líquida — devolução em função irmã."""
    key = 'multpel:venda_mensal_por_cliente:global:v4'
    cached = _cache_get(key)
    if cached:
        return {int(cc): {int(am): v for am, v in meses.items()}
                for cc, meses in cached.items()}

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        por_cliente = provider_sql.venda_mensal_por_cliente()
        _cache_set(key, por_cliente, 'dax_agregado')
        return por_cliente

    rbac_frag = ""  # global: sem filtro de venda

    # Janela 24m (em vez de 12m) cobre comparativo YoY do drill mensal sem nova query.
    # Usa medida [VENDA BRUTA] do PBI (não SUM(VLVENDA) raw) pra alinhar com regras de
    # bonificação/desconto definidas pelo BI deles.
    query = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EOMONTH(TODAY(), -24) + 1{rbac_frag}),
    "Bruta", [VENDA BRUTA]
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))
    por_cliente = {}
    for r in rows:
        cc = r.get('CODCLI')
        am = r.get('AnoMes')
        v = r.get('Bruta') or 0
        if cc is None or am is None or v <= 0:
            continue
        por_cliente.setdefault(int(cc), {})[int(am)] = v
    _cache_set(key, por_cliente, 'dax_agregado')
    return por_cliente


def _carregar_devolucao_mensal_por_cliente(role=None, codusur=None, codsupervisor=None):
    """Cache 1h: {codcli: {anomes: devolucao}} dos últimos 12 meses.

    Filtra por FATURAMENTO_DEVOLUCAO[DTENT] (data em que a devolução entrou no sistema)
    pra alinhar com o relatório RCA do ERP. Inclui DEVOLUCAO + DEVOLUCAO_AVULSA.

    Usado junto com _carregar_venda_mensal_por_cliente: líquida = bruta - devolucao.
    GLOBAL (todos os clientes, sem filtro de venda); recorte por usuário é feito nos endpoints."""
    key = 'multpel:devolucao_mensal_por_cliente:global:v2'
    cached = _cache_get(key)
    if cached:
        return {int(cc): {int(am): v for am, v in meses.items()}
                for cc, meses in cached.items()}

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        por_cliente = provider_sql.devolucao_mensal_por_cliente()
        _cache_set(key, por_cliente, 'dax_agregado')
        return por_cliente

    rbac_dev = ""    # global: sem filtro de venda
    rbac_devav = ""

    # 2 queries em paralelo (devolução normal + avulsa). Janela 24m cobre YoY do drill.
    # AnoMes não pode ser expressão dentro de SUMMARIZECOLUMNS → agregamos por (CODCLI, DTENT)
    # e processamos AnoMes em Python (YEAR*100+MONTH).
    queries = {
        'dev': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[CODCLI],
    FATURAMENTO_DEVOLUCAO[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO, FATURAMENTO_DEVOLUCAO[DTENT] >= EOMONTH(TODAY(), -24) + 1{rbac_dev}),
    "Devol", [TOTAL DEVOLUCAO]
)""",
        'devav': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[CODCLI],
    FATURAMENTO_DEVOLUCAO_AVULSA[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EOMONTH(TODAY(), -24) + 1{rbac_devav}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=2)

    def _dtent_para_anomes(dtent_str):
        """Aceita string ISO ou datetime, retorna int YYYYMM."""
        if not dtent_str:
            return None
        s = str(dtent_str)[:10]  # 'YYYY-MM-DD...'
        try:
            return int(s[:4]) * 100 + int(s[5:7])
        except (ValueError, IndexError):
            return None

    por_cliente = {}
    for r in clean_rows(_todas_linhas(resultados['dev'])):
        cc = r.get('CODCLI')
        am = _dtent_para_anomes(r.get('DTENT'))
        v = r.get('Devol') or 0
        if cc is None or am is None or v <= 0:
            continue
        por_cliente.setdefault(int(cc), {})
        por_cliente[int(cc)][am] = por_cliente[int(cc)].get(am, 0) + v
    for r in clean_rows(_todas_linhas(resultados['devav'])):
        cc = r.get('CODCLI')
        am = _dtent_para_anomes(r.get('DTENT'))
        v = r.get('DevolA') or 0
        if cc is None or am is None or v <= 0:
            continue
        por_cliente.setdefault(int(cc), {})
        por_cliente[int(cc)][am] = por_cliente[int(cc)].get(am, 0) + v
    _cache_set(key, por_cliente, 'dax_agregado')
    return por_cliente


def _meses_ultimos_12():
    """Lista de 12 ints AnoMes terminando no mês corrente (incluso). Ex: hoje em Mai/26
    retorna [202506, 202507, ..., 202605]."""
    from datetime import date
    hoje = date.today()
    meses = []
    y, m = hoje.year, hoje.month
    # Inclui mês corrente + 11 anteriores
    for _ in range(12):
        meses.append(y * 100 + m)
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    meses.reverse()
    return meses


@app.route('/api/carteira/receita-positivacao-12m')
@login_required
def api_carteira_receita_positivacao_12m():
    """Receita líquida + clientes únicos por mês (últimos 12m), filtrado pelos mesmos
    params que /api/carteira/clientes.

    Estratégia HÍBRIDA pra bater EXATO com relatório RCA do cliente:
    - Filtros SIMPLES (time/vendedor/uf — existem em FAT_VENDAS direto): DAX direto.
      Alinha 100% com RCA pois filtra pela transação (não por carteira do cliente atual).
    - Filtros COMPLEXOS (cidade/segmento/busca — vêm de PCCLIENT): in-memory com codclis.
      Aceita ~1% de diferença vs RCA (mas explicada: histórico vs presente).

    LÍQUIDA = BRUTA(DTSAIDA) - DEVOLUÇÃO(DTENT) em ambos os caminhos."""
    # Carteira por CADASTRO: sempre via in-memory (soma os mapas mensais GLOBAIS pelos
    # codclis do escopo de cadastro do usuário → números TOTAIS do cliente). O caminho
    # DAX-direto (por transação/venda) deixou de ser usado pra manter coerência com a
    # nova definição da carteira.
    return _chart_receita_via_in_memory(request.args)


def _chart_receita_via_dax_direto(args):
    """Caminho que alinha 100% com RCA — filtra na DAX por CODSUPERVISOR/CODUSUR/UF
    da própria transação (FAT_VENDAS e FAT_DEVOLUCAO)."""
    rbac = aplicar_rbac_dax()
    rbac_frag = f" && {rbac}" if rbac else ""
    # Patch G.1: RBAC pras devoluções (sem isso vendedor/supervisor logado pega devol da empresa toda)
    rbac_dev = rbac_devol_dax()
    rbac_dev_frag = f" && {rbac_dev}" if rbac_dev else ""
    rbac_devav = rbac_devol_av_dax()
    rbac_devav_frag = f" && {rbac_devav}" if rbac_devav else ""

    # Monta filtros DAX-side a partir de args.
    # FAT_VENDAS e FAT_DEVOLUCAO e FAT_DEVOLUCAO_AVULSA todas tem CODSUPERVISOR/CODUSUR/UF.
    extra_vendas = ""
    extra_devol = ""
    extra_devol_av = ""
    if args.get('time'):
        try:
            cs = int(args['time'])
            extra_vendas   += f" && FATURAMENTO_VENDAS[CODSUPERVISOR] = {cs}"
            extra_devol    += f" && FATURAMENTO_DEVOLUCAO[CODSUPERVISOR] = {cs}"
            extra_devol_av += f" && FATURAMENTO_DEVOLUCAO_AVULSA[CODSUPERVISOR] = {cs}"
        except (TypeError, ValueError):
            pass
    if args.get('vendedor'):
        try:
            cu = int(args['vendedor'])
            extra_vendas   += f" && FATURAMENTO_VENDAS[CODUSUR] = {cu}"
            extra_devol    += f" && FATURAMENTO_DEVOLUCAO[CODUSUR] = {cu}"
            extra_devol_av += f" && FATURAMENTO_DEVOLUCAO_AVULSA[CODUSUR] = {cu}"
        except (TypeError, ValueError):
            pass
    if args.get('uf'):
        ufs = [u.strip().upper() for u in args['uf'].split(',') if u.strip()]
        if len(ufs) == 1:
            extra_vendas   += f' && FATURAMENTO_VENDAS[UF] = "{ufs[0]}"'
            extra_devol_av += f' && FATURAMENTO_DEVOLUCAO_AVULSA[UF] = "{ufs[0]}"'
        elif len(ufs) > 1:
            ufs_dax = ', '.join(f'"{u}"' for u in ufs)
            extra_vendas   += f' && FATURAMENTO_VENDAS[UF] IN {{{ufs_dax}}}'
            extra_devol_av += f' && FATURAMENTO_DEVOLUCAO_AVULSA[UF] IN {{{ufs_dax}}}'
        # FAT_DEVOLUCAO não tem UF — filtra via CODCLI da carteira_full
        if ufs:
            clientes_full = _carregar_carteira_full()
            codclis_uf = {c['codcli'] for c in clientes_full
                          if (c.get('uf') or '').upper() in ufs}
            if codclis_uf and len(codclis_uf) <= 2500:
                lista = ', '.join(str(c) for c in sorted(codclis_uf))
                extra_devol += f" && FATURAMENTO_DEVOLUCAO[CODCLI] IN {{{lista}}}"
            elif codclis_uf:
                all_cc = {c['codcli'] for c in clientes_full if c.get('codcli') is not None}
                complemento = all_cc - codclis_uf
                if len(complemento) <= 2500:
                    lista = ', '.join(str(c) for c in sorted(complemento))
                    extra_devol += f" && NOT(FATURAMENTO_DEVOLUCAO[CODCLI] IN {{{lista}}})"

    queries = {
        'bruta_pos': f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EOMONTH(TODAY(), -12) + 1{rbac_frag}{extra_vendas}),
    "Bruta", [VENDA BRUTA],
    "Clientes", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI])
)""",
        'devol': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO, FATURAMENTO_DEVOLUCAO[DTENT] >= EOMONTH(TODAY(), -12) + 1{rbac_dev_frag}{extra_devol}),
    "Devol", [TOTAL DEVOLUCAO]
)""",
        'devol_av': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EOMONTH(TODAY(), -12) + 1{rbac_devav_frag}{extra_devol_av}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=3)

    # Agregar venda+positivação por mês
    por_mes_bruta = {}
    por_mes_clientes = {}
    for r in clean_rows(_todas_linhas(resultados['bruta_pos'])):
        am = r.get('AnoMes')
        if am is None: continue
        por_mes_bruta[int(am)] = r.get('Bruta') or 0
        por_mes_clientes[int(am)] = r.get('Clientes') or 0

    # Agregar devoluções por mês (a partir do DTENT)
    def _dtent_para_am(s):
        if not s: return None
        try: s = str(s)[:10]; return int(s[:4]) * 100 + int(s[5:7])
        except (ValueError, IndexError): return None

    por_mes_devol = {}
    for r in clean_rows(_todas_linhas(resultados['devol'])):
        am = _dtent_para_am(r.get('DTENT'))
        if am is None: continue
        por_mes_devol[am] = por_mes_devol.get(am, 0) + (r.get('Devol') or 0)
    for r in clean_rows(_todas_linhas(resultados['devol_av'])):
        am = _dtent_para_am(r.get('DTENT'))
        if am is None: continue
        por_mes_devol[am] = por_mes_devol.get(am, 0) + (r.get('DevolA') or 0)

    meses = _meses_ultimos_12()
    rows = []
    for am in meses:
        rows.append({
            'AnoMes': am,
            'VendaLiquida': round(por_mes_bruta.get(am, 0) - por_mes_devol.get(am, 0), 2),
            'ClientesUnicos': por_mes_clientes.get(am, 0),
        })
    return jsonify({'ok': True, 'rows': rows})


def _chart_receita_via_in_memory(args):
    """Soma os mapas mensais GLOBAIS pelos codclis do escopo de CADASTRO (números totais)."""
    clientes_full = _carteira_no_escopo()
    args_filt = dict(args)
    args_filt['limit'] = 100000
    args_filt['offset'] = 0
    args_filt['_interno'] = True
    resultado = _filtrar_carteira(clientes_full, args_filt)
    codclis_filtrados = {c['codcli'] for c in resultado['rows'] if c.get('codcli') is not None}

    venda_mensal = _carregar_venda_mensal_por_cliente()
    devol_mensal = _carregar_devolucao_mensal_por_cliente()
    meses = _meses_ultimos_12()

    rows = []
    for am in meses:
        total_bruta = 0.0
        total_devol = 0.0
        clientes_unicos = 0
        for cc in codclis_filtrados:
            b = venda_mensal.get(cc, {}).get(am, 0)
            d = devol_mensal.get(cc, {}).get(am, 0)
            if b > 0:
                total_bruta += b
                clientes_unicos += 1
            if d > 0:
                total_devol += d
        rows.append({
            'AnoMes': am,
            'VendaLiquida': round(total_bruta - total_devol, 2),
            'ClientesUnicos': clientes_unicos,
        })

    return jsonify({'ok': True, 'rows': rows})


@app.route('/api/carteira/mes/<int:anomes>')
@login_required
def api_carteira_mes(anomes):
    """Detalhe de 1 mês: resumo + top 10 clientes + top 5 deptos + comparativos
    (vs mês anterior + vs mesmo mês ano anterior). Usado pelo drill do bar chart.
    Aceita filtros geo (UF/cidade/vendedor/time) — drill respeita o contexto da tela."""
    if anomes < 200001 or anomes > 209912:
        return jsonify({'ok': False, 'error': 'anomes inválido (esperado YYYYMM)'}), 400

    # Aplica filtros via in-memory pra obter codclis filtrados.
    # Estratégia dinâmica IN/NOT IN — limite prático DAX IN clause ~2500 items.
    # - Sem filtros (codclis == total) → sem filtro DAX (comportamento natural).
    # - codclis_filtrados <= 2500 → CODCLI IN {lista_filtrados}.
    # - complemento <= 2500 → NOT(CODCLI IN {lista_complemento}). Cobre UF=ES (7132
    #   codclis, complemento 1589) e casos similares onde filtro pega maioria da base.
    # - Ambos > 2500 → DAX sem filtro extra (raríssimo: filtro que pega 'meio' da base).
    # Escopo de CADASTRO do usuário (rbac_frag abaixo segue como rede de segurança).
    clientes_full = _carteira_no_escopo()
    args_filt = dict(request.args)
    args_filt['limit'] = 100000
    args_filt['offset'] = 0
    args_filt['_interno'] = True   # libera cap de 1000
    resultado = _filtrar_carteira(clientes_full, args_filt)
    codclis_filtrados = {c['codcli'] for c in resultado['rows'] if c.get('codcli') is not None}
    total_base_codclis = {c['codcli'] for c in clientes_full if c.get('codcli') is not None}
    total_base = len(total_base_codclis)

    n_filt = len(codclis_filtrados)
    if not codclis_filtrados or n_filt == total_base:
        codcli_frag = ''
        filtros_aplicados = False
    elif n_filt <= 2500:
        lista = ', '.join(str(c) for c in sorted(codclis_filtrados))
        codcli_frag = f" && FATURAMENTO_VENDAS[CODCLI] IN {{{lista}}}"
        filtros_aplicados = True
    elif (total_base - n_filt) <= 2500:
        # Usa complemento — economiza tamanho da query DAX
        complemento = total_base_codclis - codclis_filtrados
        lista = ', '.join(str(c) for c in sorted(complemento))
        codcli_frag = f" && NOT(FATURAMENTO_VENDAS[CODCLI] IN {{{lista}}})"
        filtros_aplicados = True
    else:
        codcli_frag = ''
        filtros_aplicados = False

    # Cache key inclui anomes + tem filtro aplicado (pra não misturar drill filtrado/sem filtro)
    key_params = {'anomes': anomes, 'filtros': sorted(args_filt.items()) if filtros_aplicados else 'none'}
    key = cache_key_for_user('carteira:mes', key_params)
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        return _carteira_mes_postgres(anomes, codclis_filtrados if filtros_aplicados else None,
                                      filtros_aplicados, key)

    ano = anomes // 100
    mes = anomes % 100
    rbac = aplicar_rbac_dax()
    rbac_frag = f" && {rbac}" if rbac else ""
    # Patch G.1: RBAC pras devoluções (vendedor/supervisor logado)
    rbac_dev = rbac_devol_dax()
    rbac_dev_frag = f" && {rbac_dev}" if rbac_dev else ""
    rbac_devav = rbac_devol_av_dax()
    rbac_devav_frag = f" && {rbac_devav}" if rbac_devav else ""

    # Filtros usam YEAR/MONTH em DTSAIDA (CALENDARIO[Ano] não funciona dentro de FILTER(FATURAMENTO_VENDAS))
    def _f(a, m):
        return f"YEAR(FATURAMENTO_VENDAS[DTSAIDA])={a} && MONTH(FATURAMENTO_VENDAS[DTSAIDA])={m}{rbac_frag}{codcli_frag}"

    f_atual = _f(ano, mes)
    if mes == 1:
        mes_ant, ano_ant = 12, ano - 1
    else:
        mes_ant, ano_ant = mes - 1, ano
    f_mes_ant = _f(ano_ant, mes_ant)
    f_yoy = _f(ano - 1, mes)

    # Apenas as queries que NÃO foram migradas pra in-memory:
    # - Top clientes / Top deptos: continuam via DAX (uso [VENDA LIQUIDA] do PBI — pode
    #   ter pequena diferença vs RCA mas é ranking ordenado, não soma absoluta)
    # - Lucro total + ticket médio + clientes únicos + vendedores: vem do DAX
    # - VENDA TOTAL: calculada in-memory abaixo (bruta DTSAIDA - devol DTENT) pra alinhar com RCA
    queries = {
        'resumo': f"""EVALUATE {{(
            CALCULATE([LUCRO TOTAL], FILTER(FATURAMENTO_VENDAS, {f_atual})),
            CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_atual})),
            CALCULATE([TICKET MEDIO], FILTER(FATURAMENTO_VENDAS, {f_atual})),
            CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODUSUR]), FILTER(FATURAMENTO_VENDAS, {f_atual}))
        )}}""",
        'top_clientes': f"""EVALUATE
TOPN(10,
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODCLI],
        FATURAMENTO_VENDAS[CLIENTE],
        FATURAMENTO_VENDAS[UF],
        FATURAMENTO_VENDAS[CODUSUR],
        FILTER(FATURAMENTO_VENDAS, {f_atual}),
        "Venda", [VENDA LIQUIDA],
        "Lucro", [LUCRO TOTAL]
    ),
    [Venda], DESC
)
ORDER BY [Venda] DESC""",
        'top_deptos': f"""EVALUATE
TOPN(5,
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODEPTO],
        FILTER(FATURAMENTO_VENDAS, {f_atual}),
        "Venda", [VENDA LIQUIDA]
    ),
    [Venda], DESC
)
ORDER BY [Venda] DESC""",
        'top_produtos': f"""EVALUATE
TOPN(20,
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODPROD],
        PCPRODUT[DESCRICAO],
        FILTER(FATURAMENTO_VENDAS, {f_atual}),
        "Venda", [VENDA LIQUIDA],
        "QtVenda", SUM(FATURAMENTO_VENDAS[QT])
    ),
    [Venda], DESC
)
ORDER BY [Venda] DESC""",
        'cli_mes_ant': f"""EVALUATE {{(
            CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_mes_ant}))
        )}}""",
        'cli_yoy': f"""EVALUATE {{(
            CALCULATE(DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]), FILTER(FATURAMENTO_VENDAS, {f_yoy}))
        )}}""",
    }

    resultados = _executar_dax_paralelo_n(queries, max_workers=6)

    # ── VENDA TOTAL + LUCRO TOTAL — estratégia híbrida pra alinhar com RCA ──
    # Detecta tipo de filtros: só time/vendedor/uf = pode rodar DAX direto (= RCA).
    # Cidade/segmento/busca = precisa via in-memory codclis (~1% off mas aceitável).
    filtros_complexos_drill = any(request.args.get(k) for k in ('cidade', 'segmento', 'status', 'busca'))

    am_atual   = ano * 100 + mes
    am_mes_ant = ano_ant * 100 + mes_ant
    am_yoy     = (ano - 1) * 100 + mes

    lucro_alinhado_atual = None  # só preenchido no caminho DAX direto

    if filtros_complexos_drill:
        # Caminho in-memory (cidade/segmento/busca aplicados via codclis_filtrados)
        venda_mensal = _carregar_venda_mensal_por_cliente()
        devol_mensal = _carregar_devolucao_mensal_por_cliente()
        codclis_para_somar = codclis_filtrados if codclis_filtrados else (
            set(venda_mensal.keys()) | set(devol_mensal.keys())
        )
        def _vl_mes(am):
            b = sum(venda_mensal.get(cc, {}).get(am, 0) for cc in codclis_para_somar)
            d = sum(devol_mensal.get(cc, {}).get(am, 0) for cc in codclis_para_somar)
            return round(b - d, 2)
        venda_total_atual = _vl_mes(am_atual)
        venda_ma          = _vl_mes(am_mes_ant)
        venda_ya          = _vl_mes(am_yoy)
    else:
        # Caminho DAX direto — filtros simples aplicados direto na transação. Bate com RCA.
        extra_vendas_drill = ""
        extra_devol_drill = ""
        extra_devol_av_drill = ""
        if request.args.get('time'):
            try:
                cs = int(request.args['time'])
                extra_vendas_drill   += f" && FATURAMENTO_VENDAS[CODSUPERVISOR] = {cs}"
                extra_devol_drill    += f" && FATURAMENTO_DEVOLUCAO[CODSUPERVISOR] = {cs}"
                extra_devol_av_drill += f" && FATURAMENTO_DEVOLUCAO_AVULSA[CODSUPERVISOR] = {cs}"
            except (TypeError, ValueError): pass
        if request.args.get('vendedor'):
            try:
                cuf = int(request.args['vendedor'])
                extra_vendas_drill   += f" && FATURAMENTO_VENDAS[CODUSUR] = {cuf}"
                extra_devol_drill    += f" && FATURAMENTO_DEVOLUCAO[CODUSUR] = {cuf}"
                extra_devol_av_drill += f" && FATURAMENTO_DEVOLUCAO_AVULSA[CODUSUR] = {cuf}"
            except (TypeError, ValueError): pass
        if request.args.get('uf'):
            ufs = [u.strip().upper() for u in request.args['uf'].split(',') if u.strip()]
            if len(ufs) == 1:
                extra_vendas_drill   += f' && FATURAMENTO_VENDAS[UF] = "{ufs[0]}"'
                extra_devol_av_drill += f' && FATURAMENTO_DEVOLUCAO_AVULSA[UF] = "{ufs[0]}"'
            elif len(ufs) > 1:
                ufs_dax = ', '.join(f'"{u}"' for u in ufs)
                extra_vendas_drill   += f' && FATURAMENTO_VENDAS[UF] IN {{{ufs_dax}}}'
                extra_devol_av_drill += f' && FATURAMENTO_DEVOLUCAO_AVULSA[UF] IN {{{ufs_dax}}}'

        def _venda_lucro_mes_dax(a, m):
            """1 query DAX consolidada por mês — devolve (vl, lucro_alinhado).
            VL    = BRUTA(DTSAIDA) - DEVOL(DTENT) - DEVOL_AV(DTENT)
            LUCRO = VL - (CUSTO_TOTAL(DTSAIDA) - CUSTO_DEVOL(DTENT) - CUSTO_DEVOL_AV(DTENT))
            Bate centavo a centavo com RCA (validado com sup 17 Abr/26: R$ 520.326,87)."""
            fv_mes = f"YEAR(FATURAMENTO_VENDAS[DTSAIDA])={a} && MONTH(FATURAMENTO_VENDAS[DTSAIDA])={m}{rbac_frag}{extra_vendas_drill}"
            fd_mes = f"YEAR(FATURAMENTO_DEVOLUCAO[DTENT])={a} && MONTH(FATURAMENTO_DEVOLUCAO[DTENT])={m}{rbac_dev_frag}{extra_devol_drill}"
            fda_mes = f"YEAR(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])={a} && MONTH(FATURAMENTO_DEVOLUCAO_AVULSA[DTENT])={m}{rbac_devav_frag}{extra_devol_av_drill}"
            q = f"""EVALUATE {{(
                CALCULATE([VENDA BRUTA], FILTER(FATURAMENTO_VENDAS, {fv_mes})),
                CALCULATE([TOTAL DEVOLUCAO], FILTER(FATURAMENTO_DEVOLUCAO, {fd_mes})),
                CALCULATE([TOTAL DEVOLUCAO AVULSA], FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {fda_mes})),
                CALCULATE([CUSTO TOTAL], FILTER(FATURAMENTO_VENDAS, {fv_mes})),
                CALCULATE([CUSTO TOTAL DEVOLUCAO], FILTER(FATURAMENTO_DEVOLUCAO, {fd_mes})),
                CALCULATE([CUSTO TOTAL DEVOLUCAO AVULSA], FILTER(FATURAMENTO_DEVOLUCAO_AVULSA, {fda_mes}))
            )}}"""
            token = get_token_cached()
            payload = retry_dax(execute_dax)(token, q)
            r = _primeira_linha(payload)
            b   = r.get('[Value1]') or 0
            dv  = r.get('[Value2]') or 0
            dva = r.get('[Value3]') or 0
            ct  = r.get('[Value4]') or 0
            cdv = r.get('[Value5]') or 0
            cda = r.get('[Value6]') or 0
            vl    = round(b - dv - dva, 2)
            lucro = round(vl - (ct - cdv - cda), 2)
            return (vl, lucro)

        # 3 meses em paralelo (cada um é 1 query DAX só)
        qs_meses = {
            'atual':   (ano, mes),
            'mes_ant': (ano_ant, mes_ant),
            'yoy':     (ano - 1, mes),
        }
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = {k: ex.submit(_venda_lucro_mes_dax, a, m) for k, (a, m) in qs_meses.items()}
            res_meses = {k: f.result() for k, f in futs.items()}
        venda_total_atual, lucro_alinhado_atual = res_meses['atual']
        venda_ma,          _                    = res_meses['mes_ant']
        venda_ya,          _                    = res_meses['yoy']

    # Resumo — lucro alinhado quando DAX direto disponível (bate RCA centavo a centavo).
    # Senão fallback p/ [LUCRO TOTAL] do DAX (in-memory, ~1% off).
    r = _primeira_linha(resultados['resumo'])
    resumo = {
        'venda_total':       venda_total_atual,
        'lucro_total':       lucro_alinhado_atual if lucro_alinhado_atual is not None else (r.get('[Value1]') or 0),
        'clientes_unicos':   r.get('[Value2]') or 0,
        'ticket_medio':      r.get('[Value3]') or 0,
        'vendedores_ativos': r.get('[Value4]') or 0,
    }

    # Comparativos
    cli_ma = (_primeira_linha(resultados['cli_mes_ant'])).get('[Value1]') or 0
    cli_ya = (_primeira_linha(resultados['cli_yoy'])).get('[Value1]') or 0

    def _pct(atual, anterior):
        if anterior and anterior > 0:
            return (atual - anterior) / anterior
        return None

    comparativo = {
        'venda_vs_mes_anterior_pct':    _pct(resumo['venda_total'], venda_ma),
        'clientes_vs_mes_anterior_pct': _pct(resumo['clientes_unicos'], cli_ma),
        'venda_vs_ano_anterior_pct':    _pct(resumo['venda_total'], venda_ya),
        'clientes_vs_ano_anterior_pct': _pct(resumo['clientes_unicos'], cli_ya),
        'venda_mes_anterior':           venda_ma,
        'venda_ano_anterior':           venda_ya,
    }

    # Top clientes — enriquece com nome vendedor via mapa
    vendedores = _carregar_vendedores_map()
    top_clientes = []
    for r in clean_rows(_todas_linhas(resultados['top_clientes'])):
        cu = r.get('CODUSUR')
        v_meta = vendedores.get(str(cu)) if cu is not None else None
        top_clientes.append({
            'codcli':   r.get('CODCLI'),
            'cliente':  r.get('CLIENTE'),
            'uf':       r.get('UF'),
            'codusur':  cu,
            'vendedor': (v_meta.get('nome') if v_meta else None) or (f'RCA {cu}' if cu else '—'),
            'venda':    r.get('Venda') or 0,
            'lucro':    r.get('Lucro') or 0,
        })

    # Top deptos — enriquece com nome via deptos_map
    deptos_map = _carregar_deptos_map().get('deptos', {})
    total_venda = resumo['venda_total'] or 1
    top_deptos = []
    for r in clean_rows(_todas_linhas(resultados['top_deptos'])):
        cd = r.get('CODEPTO')
        v = r.get('Venda') or 0
        top_deptos.append({
            'codepto':   cd,
            'nome':      deptos_map.get(str(cd), f'Depto {cd}' if cd else '—'),
            'venda':     v,
            'share_pct': v / total_venda if total_venda else 0,
        })

    # Top produtos — descrição vem do relacionamento FATURAMENTO_VENDAS[CODPROD] → PCPRODUT
    top_produtos = []
    for r in clean_rows(_todas_linhas(resultados['top_produtos'])):
        cp = r.get('CODPROD')
        ds = r.get('DESCRICAO') or (f'Produto {cp}' if cp else '—')
        v = r.get('Venda') or 0
        qt = r.get('QtVenda') or 0
        top_produtos.append({
            'codprod':    cp,
            'descricao':  ds,
            'venda':      v,
            'quantidade': qt,
            'share_pct':  v / total_venda if total_venda else 0,
        })

    MESES_PT = ['Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']
    resp = {
        'ok':                True,
        'anomes':            anomes,
        'nome_mes':          f"{MESES_PT[mes-1]}/{str(ano)[2:]}",
        'resumo':            resumo,
        'comparativo':       comparativo,
        'top_clientes':      top_clientes,
        'top_deptos':        top_deptos,
        'top_produtos':      top_produtos,
        'filtros_aplicados': filtros_aplicados,  # frontend mostra badge "filtrado"
        'codclis_no_filtro': len(codclis_filtrados) if filtros_aplicados else None,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _carteira_mes_postgres(anomes, codclis, filtros_aplicados, key):
    """Drill de 1 mês em modo BD: peças do provider (VB-based) + mesma enriquecimento do caminho DAX."""
    d = provider_sql.carteira_mes(anomes, codclis, _rbac_sql())
    ano, mes = anomes // 100, anomes % 100
    resumo = d['resumo']

    def _pct(a, b):
        return ((a - b) / b) if (b and b > 0) else None

    comparativo = {
        'venda_vs_mes_anterior_pct':    _pct(resumo['venda_total'], d['venda_ma']),
        'clientes_vs_mes_anterior_pct': _pct(resumo['clientes_unicos'], d['cli_ma']),
        'venda_vs_ano_anterior_pct':    _pct(resumo['venda_total'], d['venda_ya']),
        'clientes_vs_ano_anterior_pct': _pct(resumo['clientes_unicos'], d['cli_ya']),
        'venda_mes_anterior':           d['venda_ma'],
        'venda_ano_anterior':           d['venda_ya'],
    }
    vendedores = _carregar_vendedores_map()
    top_clientes = []
    for r in d['top_clientes']:
        cu = r.get('CODUSUR')
        vm = vendedores.get(str(cu)) if cu is not None else None
        top_clientes.append({
            'codcli': r.get('CODCLI'), 'cliente': r.get('CLIENTE'), 'uf': r.get('UF'), 'codusur': cu,
            'vendedor': (vm.get('nome') if vm else None) or (f'RCA {cu}' if cu else '—'),
            'venda': r.get('Venda') or 0, 'lucro': r.get('Lucro') or 0,
        })
    deptos_map = _carregar_deptos_map().get('deptos', {})
    tv = resumo['venda_total'] or 1
    top_deptos = [{'codepto': r.get('CODEPTO'),
                   'nome': deptos_map.get(str(r.get('CODEPTO')), f"Depto {r.get('CODEPTO')}" if r.get('CODEPTO') else '—'),
                   'venda': r.get('Venda') or 0, 'share_pct': (r.get('Venda') or 0) / tv if tv else 0}
                  for r in d['top_deptos']]
    top_produtos = [{'codprod': r.get('CODPROD'),
                     'descricao': r.get('DESCRICAO') or (f"Produto {r.get('CODPROD')}" if r.get('CODPROD') else '—'),
                     'venda': r.get('Venda') or 0, 'quantidade': r.get('QtVenda') or 0,
                     'share_pct': (r.get('Venda') or 0) / tv if tv else 0}
                    for r in d['top_produtos']]
    MESES_PT = ['Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']
    resp = {
        'ok': True, 'anomes': anomes, 'nome_mes': f"{MESES_PT[mes-1]}/{str(ano)[2:]}",
        'resumo': resumo, 'comparativo': comparativo, 'top_clientes': top_clientes,
        'top_deptos': top_deptos, 'top_produtos': top_produtos,
        'filtros_aplicados': filtros_aplicados,
        'codclis_no_filtro': len(codclis) if (filtros_aplicados and codclis) else None,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _filtrar_carteira(clientes, args, vendedor_forcado=None):
    """Filtra/ordena/pagina lista de clientes. Função pura — sem Flask.

    Args:
        clientes: lista de dicts (já cacheada de _carregar_carteira_full)
        args: dict-like com chaves segmento/status/modo/vendedor/busca/sort/dir/limit/offset
        vendedor_forcado: se passado (int), sobrescreve args['vendedor'] — usado por
                          /api/vendedor/<codusur>/carteira pra travar o filtro.

    Retorna: dict {ok, total, offset, limit, rows}.
    """
    segmento = args.get('segmento')
    status_filtro = args.get('status')
    modo = args.get('modo', 'personalizada')
    vendedor = vendedor_forcado if vendedor_forcado is not None else args.get('vendedor')
    uf = args.get('uf')
    busca = (args.get('busca') or '').strip().lower()
    sort = args.get('sort', 'lucro_perdido')
    direction = args.get('dir', 'desc')
    try:
        # Cap de 1000 protege endpoint exposto ao user (/api/carteira/clientes).
        # Callers internos que precisam de TODOS os filtrados (chart receita+positivação,
        # drill mensal, CSV/PDF export) passam limit=100000 + flag _interno=True.
        limit_max = 100000 if args.get('_interno') else 1000
        limit = max(1, min(int(args.get('limit', 100)), limit_max))
        offset = max(0, int(args.get('offset', 0)))
    except (TypeError, ValueError):
        limit, offset = 100, 0

    status_key = 'status_personalizada' if modo == 'personalizada' else 'status_fixa'
    cidade = args.get('cidade')
    time = args.get('time')
    # Filtro "dias sem comprar" — recencia_dias >= dias_min (mín.) e <= dias_max (máx.).
    # dias_max é usado pelo deep-link de faixa do painel Gerencial (ex.: 31-45 → min=31, max=45).
    dias_min = None
    if args.get('dias_min') not in (None, ''):
        try:
            dias_min = max(0, int(args['dias_min']))
        except (TypeError, ValueError):
            dias_min = None
    dias_max = None
    if args.get('dias_max') not in (None, ''):
        try:
            dias_max = max(0, int(args['dias_max']))
        except (TypeError, ValueError):
            dias_max = None

    # Aplica todos os filtros (geo + drill + busca) num único pass.
    # Cards/donut e tabela compartilham o mesmo resultado (single source of truth).
    # Margem 12m (lead, 10/2026) calculada aqui e não no cache: vale também para a carteira já
    # cacheada antes do deploy, sem subir a chave (e sem refazer as 7 queries do BI).
    for c in clientes:
        c['margem_12m'] = rfm.margem(c.get('lucro_12m'), c.get('venda_12m'))
    filtrados = clientes
    if uf:
        ufs = {u.strip().upper() for u in uf.split(',') if u.strip()}
        filtrados = [c for c in filtrados if (c.get('uf') or '').upper() in ufs]
    if cidade:
        cidades_set = {c.strip().upper() for c in cidade.split(',') if c.strip()}
        filtrados = [c for c in filtrados if (c.get('cidade') or '').upper() in cidades_set]
    if vendedor is not None and vendedor != '':
        try:
            vu = int(vendedor)
            filtrados = [c for c in filtrados if c['codusur'] == vu]
        except (TypeError, ValueError):
            pass
    if time is not None and time != '':
        try:
            tu = int(time)
            filtrados = [c for c in filtrados if c.get('codsupervisor') == tu]
        except (TypeError, ValueError):
            pass
    if segmento:
        segs = {s.strip() for s in segmento.split(',') if s.strip()}
        filtrados = [c for c in filtrados if c['segmento'] in segs]
    classe = args.get('classe')
    if classe:
        cls = {s.strip().upper() for s in classe.split(',') if s.strip()}
        filtrados = [c for c in filtrados if c.get('classe_abc') in cls]
    if status_filtro:
        sts = {s.strip() for s in status_filtro.split(',') if s.strip()}
        filtrados = [c for c in filtrados if c[status_key] in sts]
    if busca:
        # Estendido: também procura em codcli, codusur, nome do vendedor e nome do time
        filtrados = [c for c in filtrados
                     if (c.get('cliente') or '').lower().find(busca) >= 0
                     or (c.get('cidade') or '').lower().find(busca) >= 0
                     or str(c.get('codcli') or '').find(busca) >= 0
                     or str(c.get('codusur') or '').find(busca) >= 0
                     or (c.get('vendedor') or '').lower().find(busca) >= 0
                     or (c.get('time') or '').lower().find(busca) >= 0]
    if dias_min is not None:
        # Clientes sem compra (recencia_dias None) ficam de fora — só conta quem tem histórico
        filtrados = [c for c in filtrados
                     if c.get('recencia_dias') is not None and c['recencia_dias'] >= dias_min]
    if dias_max is not None:
        filtrados = [c for c in filtrados
                     if c.get('recencia_dias') is not None and c['recencia_dias'] <= dias_max]

    sort_map = {
        'lucro_perdido':   'lucro_perdido_proj',
        'receita_perdida': 'receita_perdida_proj',
        'lucro_12m':       'lucro_12m',
        'venda_12m':       'venda_12m',
        'media_venda':     'venda_12m',   # média = venda_12m/12 → mesma ordenação relativa
        'recencia':        'recencia_dias',
        'frequencia':      'frequencia_12m',
        'cliente':         'cliente',
        'vendedor':        'vendedor',   # nome do vendedor (ordenação alfabética)
        'prioridade':      'prioridade_contato',  # aba Próximo Pedido (valor × atraso)
        'proximo_pedido':  'proximo_pedido_previsto',
        'atraso':          'dias_atraso',
        'ciclo':           'ciclo_pessoal',
        'ultima_compra':   'ultima_compra',
        'margem':          'margem_12m',
    }
    reverse = (direction == 'desc')

    def _sort_key(v):
        # Texto: normaliza acento + minúscula → ordem alfabética "humana" (ÁLVARO ~ ALVARO).
        if isinstance(v, str):
            import unicodedata
            return unicodedata.normalize('NFKD', v).encode('ascii', 'ignore').decode().casefold()
        return v or 0

    if sort == 'status':
        # Severidade (não alfabético): ok < normal < atencao < urgente
        _rank = {'ok': 0, 'normal': 1, 'atencao': 2, 'urgente': 3}
        filtrados = sorted(filtrados, key=lambda c: _rank.get(c.get(status_key), -1), reverse=reverse)
    elif sort == 'margem':
        # "Sem margem" (sem venda) vai SEMPRE para o fim — no desc a chave genérica abaixo o poria
        # no topo, e a tabela abriria com uma página de "—".
        com = sorted((c for c in filtrados if c.get('margem_12m') is not None),
                     key=lambda c: c['margem_12m'], reverse=reverse)
        filtrados = com + [c for c in filtrados if c.get('margem_12m') is None]
    else:
        sort_attr = sort_map.get(sort, 'lucro_perdido_proj')
        filtrados = sorted(filtrados, key=lambda c: (c.get(sort_attr) is None, _sort_key(c.get(sort_attr))), reverse=reverse)

    total = len(filtrados)
    # Conta segmentos do conjunto FILTRADO (antes de paginar) — alimenta cards + donut
    segmentos_count = {}
    for c in filtrados:
        s = c.get('segmento') or 'unknown'
        segmentos_count[s] = segmentos_count.get(s, 0) + 1

    rows = filtrados[offset:offset + limit]
    return {
        'ok': True,
        'total': total,
        'offset': offset,
        'limit': limit,
        'rows': rows,
        'segmentos': segmentos_count,
        # dos "ativos 24m", quantos compraram nos últimos 12 meses — é a base do Gerencial ("compra em até
        # 365 dias"); sem isso a mesma carteira aparecia com 24 aqui e 14 lá (06/12/2026)
        'compraram_12m': sum(1 for c in filtrados if (c.get('frequencia_12m') or 0) > 0),
        'pracas': _carteira_por_praca(filtrados, nivel='cidade' if uf else 'uf'),
    }


def _carteira_por_praca(filtrados, nivel='uf'):
    """Carteira por PRAÇA do conjunto FILTRADO (pedido do João Victor 09/2026: "segmentação por
    praça, respeitando os filtros acima"). Praça = UF do cadastro (decisão do Gabriel); com uma UF
    filtrada desce para CIDADE, senão o gráfico teria uma fatia só. Mesma passada dos segmentos e
    mesmo conjunto — clicar em "Perdidos" mostra ONDE estão os perdidos, que é o valor da coisa.
    Três medidas por praça porque contagem e R$ discordam: 40 perdidos numa cidade podem valer
    mais que 200 noutra. Ordenado por clientes desc."""
    acc = {}
    for c in filtrados:
        k = (c.get(nivel) or '').strip().upper() or '—'
        p = acc.get(k)
        if p is None:
            p = acc[k] = {'praca': k, 'clientes': 0, 'venda_12m': 0.0, 'receita_perdida': 0.0}
        p['clientes'] += 1
        p['venda_12m'] += c.get('venda_12m') or 0
        p['receita_perdida'] += c.get('receita_perdida_proj') or 0
    itens = sorted(acc.values(), key=lambda x: (-x['clientes'], x['praca']))
    for p in itens:
        p['venda_12m'] = round(p['venda_12m'], 2)
        p['receita_perdida'] = round(p['receita_perdida'], 2)
    return {'nivel': nivel, 'itens': itens}


@app.route('/api/carteira/clientes')
@login_required
def api_carteira_clientes():
    """Filtra/ordena/pagina a carteira já enriquecida (em memória sobre cache)."""
    clientes = _carteira_no_escopo()
    resp = _filtrar_carteira(clientes, request.args)
    _marcar_pedido_app(resp.get('rows') or [])
    return jsonify(resp)


def _marcar_pedido_app(rows):
    """Pedido do app MAIS NOVO que a última compra da base vai junto da linha (`pedido_app`).
    A venda da análise vem da base de notas (planilha/ERP, carga da madrugada): o pedido tirado e faturado
    hoje só vira venda lá depois da carga — até lá a carteira mostrava "644 dias sem comprar" para quem
    acabou de comprar (06/12/2026). Os números (dias, venda 12m) seguem da base; o pedido aparece como aviso."""
    cods = [r['codcli'] for r in rows if r.get('codcli') is not None]
    if not cods:
        return
    try:
        c = _db_app()
        try:
            with c.cursor() as cur:
                cur.execute("""SELECT DISTINCT ON (codcli) codcli, id, status, coalesce(faturado_em, criado_em)::date, total
                               FROM pedido WHERE codcli = ANY(%s) AND status <> 'cancelado'
                               ORDER BY codcli, coalesce(faturado_em, criado_em) DESC""", (cods,))
                ped = {r[0]: r[1:] for r in cur.fetchall()}
        finally:
            c.close()
    except Exception as e:  # noqa: BLE001
        print(f'[CARTEIRA] pedidos do app: {e}')
        return
    for i, r in enumerate(rows):
        p = ped.get(r.get('codcli'))
        if not p:
            continue
        pid, st, dia, total = p
        if r.get('ultima_compra') and dia.isoformat() <= str(r['ultima_compra'])[:10]:
            continue                                         # a base já tem venda igual ou mais nova
        rows[i] = {**r, 'pedido_app': {'id': pid, 'status': st, 'data': dia.isoformat(), 'total': float(total or 0),
                                       'faturado': st in ('faturado', 'parcial')}}   # cópia: não suja o cache


def _clientes_proximo_pedido(clientes, janela='vencidos', dias_janela=3):
    """Filtra a carteira pra lista de Próximo Pedido: só clientes COM ciclo (previsíveis)
    e dentro da janela de contato. Não pagina/ordena (isso fica no _filtrar_carteira).
    - janela='hoje'     → vence exatamente hoje (dias_atraso == 0)
    - janela='atrasados'→ já passou (dias_atraso > 0)
    - janela='vencidos' → no ponto ou atrasado (dias_atraso >= 0) [default]
    - janela='proximos' → vence dentro de `dias_janela` dias OU já vencido (dias_atraso >= -N)
    """
    out = []
    for c in clientes:
        if c.get('ciclo_pessoal') is None or c.get('proximo_pedido_previsto') is None:
            continue  # sem ciclo (1 compra) → não previsível, fica de fora
        da = c.get('dias_atraso')
        if da is None:
            continue
        if janela == 'hoje' and da != 0:
            continue
        if janela == 'atrasados' and da <= 0:
            continue
        if janela == 'vencidos' and da < 0:
            continue
        if janela == 'proximos' and da < -abs(int(dias_janela)):
            continue
        # UI (novas): a ligar nos próximos 7 dias (vence de amanhã até +7, ainda não venceu)
        if janela == 'proximos7' and not (-7 <= da <= -1):
            continue
        # UI: janela acionável = hoje + vencido de 1 a 15 dias (relatório único; 16+ fica de fora)
        if janela == 'vencido15' and not (0 <= da <= 15):
            continue
        out.append(c)
    return out


@app.route('/api/carteira/positivacao-abc')
@login_required
def api_carteira_positivacao_abc():
    """Card "Positivação por curva ABC" da Carteira: mês fechado + mês corrente até o dia de hoje
    comparado com o mesmo dia do mês anterior. Obedece aos MESMOS filtros da tabela (escopo =
    _filtrar_carteira), mas sem o filtro de classe (o card mostra as três)."""
    args = {k: v for k, v in request.args.items() if k != 'classe'}
    args.update({'limit': 100000, 'offset': 0, '_interno': True})
    escopo = {c['codcli'] for c in _filtrar_carteira(_carteira_no_escopo(), args)['rows']
              if c.get('codcli') is not None}
    cls = _classes_abc_clientes()
    ref = cls['ref']
    hoje = _hoje_ref()
    atual = positivacao.anomes_de(hoje)
    vm = _carregar_venda_mensal_por_cliente()
    compraram_ref = {c for c, pm in vm.items() if (pm.get(ref) or 0) > 0}
    resp = {'ok': True, 'mes_fechado': ref,
            'fechado': positivacao.positivacao_por_classe(cls['fechado'], escopo, compraram_ref),
            'regra': 'classe do início do mês = Pareto 80/95 da venda líquida dos 12 meses fechados anteriores'}
    # Mês corrente até o dia N × mesmo dia do mês anterior (precisa do dado diário). Opcional:
    # se o carregamento diário falhar, o card mostra só o mês fechado.
    try:
        dia = hoje.day
        ini_at, ini_ref = f'{atual // 100:04d}-{atual % 100:02d}-', f'{ref // 100:04d}-{ref % 100:02d}-'
        ate_at, ate_ref = set(), set()
        for c, d, _u, _v in _carregar_compras_dia():
            if d.startswith(ini_at) and int(d[8:10]) <= dia:
                ate_at.add(c)
            elif d.startswith(ini_ref) and int(d[8:10]) <= dia:
                ate_ref.add(c)
        resp['parcial'] = {
            'dia': dia, 'mes': atual,
            'atual': positivacao.positivacao_por_classe(cls['atual'], escopo, ate_at),
            'anterior_mesmo_dia': positivacao.positivacao_por_classe(cls['fechado'], escopo, ate_ref),
        }
    except Exception as e:
        print(f'[CARTEIRA] positivação parcial indisponível: {e}')
        resp['parcial'] = None
    return jsonify(resp)


def _proximo_elegiveis(clientes, janela, dias_janela, trat=None):
    """Lista do dia com o PLANO DE AÇÃO aplicado — fonte única da tela, do CSV e do PDF (antes os
    exports ignoravam retorno e tratativa e saíam diferentes da tela). Devolve
    (elegiveis, na_janela, resumos, vazio).
    - RETORNO AGENDADO de hoje/atrasado e PEDIDO QUE NÃO FATUROU entram em "A ligar hoje" em
      destaque, mesmo fora da previsão do ciclo (João 29/09 e 08/10/2026);
    - PEDIDO FEITO aguardando faturar sai de TODA janela — o pedido existe, só a NF não saiu;
      `tratativa=aguardando` lista só esses (independe da janela)."""
    resumos = _plano_resumos(clientes)
    vazio = plano.resumo([], _hoje_ref())
    pl = lambda c: resumos.get(c['codcli']) or vazio
    if trat == 'aguardando':
        sel = [c for c in clientes if pl(c)['aguardando']]
        return sel, sel, resumos, vazio
    elegiveis = _clientes_proximo_pedido(clientes, janela, dias_janela)
    if janela == 'hoje':
        ja = {c['codcli'] for c in elegiveis}
        elegiveis = elegiveis + [c for c in clientes if c['codcli'] not in ja and pl(c)['destaque']]
    # pedido do app A faturar = pedido feito (mesma regra do "aguardando faturar" do plano)
    abertos = _clientes_com_pedido_aberto()
    elegiveis = [c for c in elegiveis if not pl(c)['aguardando'] and c['codcli'] not in abertos]
    na_janela = elegiveis
    if trat in ('com', 'sem'):
        elegiveis = [c for c in elegiveis if bool(pl(c)['n']) == (trat == 'com')]
    return elegiveis, na_janela, resumos, vazio


@app.route('/api/carteira/proximo-pedido')
@login_required
def api_carteira_proximo_pedido():
    """Aba Próximo Pedido: lista diária priorizada de clientes a contatar (previsão pelo
    ciclo de compra). Reusa a carteira cacheada + RBAC; sem DAX novo. Produtos vêm no
    endpoint lazy /api/carteira/cliente/<id>/produtos ao expandir."""
    clientes = _carteira_no_escopo()
    janela = request.args.get('janela', 'vencido15')
    try:
        dias_janela = int(request.args.get('dias', 3))
    except (TypeError, ValueError):
        dias_janela = 3
    elegiveis, na_janela, resumos, vazio = _proximo_elegiveis(
        clientes, janela, dias_janela, request.args.get('tratativa'))
    pl = lambda c: resumos.get(c['codcli']) or vazio

    # Reusa filtros (time/vendedor/uf/busca) + paginação; ordena por prioridade desc por padrão.
    args = dict(request.args)
    args.setdefault('sort', 'prioridade')
    args.setdefault('dir', 'desc')
    resp = _filtrar_carteira(elegiveis, args)
    resp['janela'] = janela
    # cópia por linha (a carteira vem de cache — não pendurar o plano no objeto compartilhado);
    # o retorno de hoje sobe para o TOPO, o resto mantém a ordem escolhida
    resp['rows'] = sorted(({**r, 'plano': resumos.get(r['codcli']) or vazio} for r in resp['rows']),
                          key=lambda r: not r['plano']['destaque'])

    # Cards (acima da tabela): universo de VENCIDOS — independente da janela selecionada,
    # mas respeitando filtros geo (time/vendedor/uf/cidade/busca). Reusa _filtrar_carteira
    # só pros filtros geo (tudo em memória sobre a carteira já cacheada).
    geo = {'limit': 100000, 'offset': 0, '_interno': True}
    for k in ('time', 'vendedor', 'uf', 'cidade', 'busca'):
        v = request.args.get(k)
        if v:
            geo[k] = v
    # 16+ dias vencido o diretor NÃO quer → fora dos cards também (janela acionável = -7 a +15)
    # quem já tem PEDIDO FEITO aguardando faturar não é "a ligar" — fora dos cards de janela também
    base_all = [c for c in clientes if c.get('ciclo_pessoal') is not None
                and c.get('dias_atraso') is not None and c['dias_atraso'] <= 15
                and not pl(c)['aguardando']]
    base = _filtrar_carteira(base_all, geo)['rows']
    acionaveis = [c for c in base if c['dias_atraso'] >= 0]  # hoje + vencidos 1-15
    top = max(acionaveis, key=lambda c: c.get('prioridade_contato') or 0, default=None)
    na_janela_geo = _filtrar_carteira(na_janela, geo)['rows']
    resp['cards'] = {
        # tratativa: quantos clientes da janela (com os filtros de time/vendedor/busca) têm registro
        # no acompanhamento atual — o "quem recebeu tratativa" que o gestor pediu
        'na_janela':     len(na_janela_geo),
        'com_tratativa': sum(1 for c in na_janela_geo if pl(c)['n']),
        'retornos_hoje': sum(1 for c in _filtrar_carteira(
            [c for c in clientes if pl(c)['retorno_situacao'] in ('hoje', 'atrasado')], geo)['rows']),
        # pedido feito: os que aguardam faturar (fora da lista) e os que passaram do prazo sem NF
        'aguardando_faturar': sum(1 for c in _filtrar_carteira(
            [c for c in clientes if pl(c)['aguardando']], geo)['rows']),
        'pedido_nao_faturou': sum(1 for c in _filtrar_carteira(
            [c for c in clientes if (pl(c)['pedido'] or {}).get('situacao') == 'nao_faturou'], geo)['rows']),
        'hoje':          sum(1 for c in base if c['dias_atraso'] == 0),
        'proximos7':     sum(1 for c in base if -7 <= c['dias_atraso'] <= -1),
        'vencido15':     sum(1 for c in base if 1 <= c['dias_atraso'] <= 15),
        'receita_risco': round(sum(c.get('receita_perdida_proj') or 0 for c in acionaveis), 2),
        'maior_oportunidade': ({
            'codcli':        top['codcli'],
            'cliente':       top.get('cliente'),
            'receita_risco': top.get('receita_perdida_proj') or 0,
        } if top else None),
    }
    return jsonify(resp)


def _top_produtos_cliente(codcli, limit=10):
    """Top N produtos (12m) de um cliente: descrição + qtd + venda. Padrão do drill.
    Cacheado por cliente. NÃO checa escopo — caller deve validar via _carteira_no_escopo."""
    limit = max(1, min(int(limit), 50))
    key = cache_key_for_user(f'carteira:produtos:{codcli}:{limit}')
    cached = _cache_get(key)
    if cached is not None:
        return cached
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        out = provider_sql.top_produtos_cliente(codcli, limit)
        _cache_set(key, out, 'dax_lista')
        return out
    q = f"""EVALUATE
TOPN({limit},
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODPROD],
        PCPRODUT[DESCRICAO],
        FILTER(FATURAMENTO_VENDAS,
            FATURAMENTO_VENDAS[CODCLI] = {int(codcli)}
            && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
        "Venda", [VENDA LIQUIDA],
        "Qt", SUM(FATURAMENTO_VENDAS[QT])
    ),
    [Venda], DESC
)
ORDER BY [Venda] DESC"""
    token = get_token_cached()
    rows = clean_rows(_todas_linhas(retry_dax(execute_dax)(token, q)))
    out = []
    for r in rows:
        cp = r.get('CODPROD')
        if cp is None:
            continue
        out.append({
            'codprod':   cp,
            'descricao': r.get('DESCRICAO') or f'Produto {cp}',
            'qt_12m':    r.get('Qt') or 0,
            'venda_12m': r.get('Venda') or 0,
        })
    _cache_set(key, out, 'dax_lista')
    return out


def _top_produtos_varios(codclis, limit_por_cliente=5):
    """Top N produtos por cliente em UMA query (CODCLI IN). Pra email/lote — escopado por
    vendedor/área é leve (teste: 628 clientes → 7.874 linhas/2s). Cap em 300 clientes pra
    não estourar o teto de 100k linhas do Power BI. Retorna {codcli: [{descricao,venda_12m}]}."""
    ids_int = [int(c) for c in codclis if c is not None][:300]
    if not ids_int:
        return {}
    ids = ", ".join(str(c) for c in ids_int)
    q = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FATURAMENTO_VENDAS[CODPROD],
    PCPRODUT[DESCRICAO],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[CODCLI] IN {{{ids}}}
        && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "Venda", [VENDA LIQUIDA]
)"""
    token = get_token_cached()
    rows = clean_rows(_todas_linhas(retry_dax(execute_dax)(token, q)))
    por_cli = {}
    for r in rows:
        cc = r.get('CODCLI')
        cp = r.get('CODPROD')
        if cc is None or cp is None:
            continue
        por_cli.setdefault(int(cc), []).append({
            'descricao': r.get('DESCRICAO') or f'Produto {cp}',
            'venda_12m': r.get('Venda') or 0,
        })
    out = {}
    for cc, lst in por_cli.items():
        lst.sort(key=lambda x: x['venda_12m'], reverse=True)
        out[cc] = lst[:limit_por_cliente]
    return out


# ══════════════ Plano de ação por cliente (CRM leve — João, 29/09/2026; PLANO_MELHORIAS §12) ══════════════
# Tabela no banco de LOGIN (como metas e config). O escopo é a MESMA porta das telas: quem enxerga
# o cliente na lista registra (`_carteira_no_escopo`); fora dele, 404 sem dado.
_PLANO_DDL = """
CREATE TABLE IF NOT EXISTS cliente_plano (
    id          SERIAL PRIMARY KEY,
    codcli      INTEGER NOT NULL,
    data_acao   DATE NOT NULL,
    status      VARCHAR(30) NOT NULL,
    descricao   TEXT,
    autor_id    INTEGER,
    autor_nome  VARCHAR(120),
    criado_em   TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_cliente_plano_codcli ON cliente_plano (codcli, criado_em);
-- 05/10/2026: criado_em sem fuso mostrava 3 h adiantado (banco em UTC) — mesma correção do
-- multpel_log; guardado por tipo, reaplicar não converte duas vezes. + exclusão lógica.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_name = 'cliente_plano' AND column_name = 'criado_em'
                  AND data_type = 'timestamp without time zone') THEN
        ALTER TABLE cliente_plano
            ALTER COLUMN criado_em TYPE TIMESTAMPTZ
            USING criado_em AT TIME ZONE current_setting('TimeZone');
    END IF;
END $$;
ALTER TABLE cliente_plano ADD COLUMN IF NOT EXISTS excluido_em TIMESTAMPTZ;
ALTER TABLE cliente_plano ADD COLUMN IF NOT EXISTS excluido_por INTEGER;"""
_PLANO_DDL_OK = False


def _plano_conn():
    """Conexão do banco de login com a tabela garantida (tabela nova que falta falha CALADA)."""
    global _PLANO_DDL_OK
    conn = get_db()
    if not _PLANO_DDL_OK:
        with conn, conn.cursor() as cur:
            cur.execute(_PLANO_DDL)
        _PLANO_DDL_OK = True
    return conn


def _plano_registros(codclis):
    """{codcli: [registro]} — todos os registros (atuais e anteriores) desses clientes."""
    ids = sorted({int(c) for c in codclis if c is not None})
    if not ids:
        return {}
    conn = _plano_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, codcli, data_acao, status, descricao, autor_id, autor_nome, criado_em "
                        "FROM cliente_plano WHERE codcli = ANY(%s) AND excluido_em IS NULL", (ids,))
            out = {}
            for i, cc, d, st, de, ai, an, cr in cur.fetchall():
                out.setdefault(cc, []).append({'id': i, 'data_acao': d, 'status': st, 'descricao': de,
                                               'autor_id': ai, 'autor_nome': an, 'criado_em': cr})
            return out
    finally:
        conn.close()


def _plano_resumos(clientes):
    """{codcli: resumo} do acompanhamento ATUAL (depois da última compra) — só de quem tem registro."""
    regs = _plano_registros([c.get('codcli') for c in clientes])
    if not regs:
        return {}
    hoje = _hoje_ref()
    ult = {c.get('codcli'): c.get('ultima_compra') for c in clientes}
    return {cc: plano.resumo(plano.separar(rs, ult.get(cc))[0], hoje) for cc, rs in regs.items()}


def _plano_resumos_codclis(codclis):
    """O mesmo, a partir só dos códigos (a última compra sai da carteira global)."""
    alvo = {int(c) for c in codclis if c is not None}
    return _plano_resumos([c for c in _carregar_carteira_full() if c.get('codcli') in alvo])


def _plano_cliente_no_escopo(codcli):
    return next((c for c in _carteira_no_escopo() if c.get('codcli') == codcli), None)


@app.route('/api/plano/<int:codcli>', methods=['GET', 'POST'])
@login_required
def api_plano_cliente(codcli):
    """GET: acompanhamento atual + anteriores + opções de status. POST: novo registro
    {status, data_acao?, descricao?}. Fora do escopo → 404 (não revela o cliente)."""
    cli = _plano_cliente_no_escopo(codcli)
    if cli is None:
        return jsonify({'ok': False, 'error': 'Cliente não encontrado na sua carteira'}), 404
    hoje = _hoje_ref()
    if request.method == 'POST':
        limpo, erro = plano.validar(request.get_json(silent=True) or {}, hoje)
        if erro:
            return jsonify({'ok': False, 'error': erro}), 400
        uid = session.get('user_id')
        conn = _plano_conn()
        try:
            with conn, conn.cursor() as cur:
                cur.execute("INSERT INTO cliente_plano (codcli, data_acao, status, descricao, autor_id, autor_nome) "
                            "VALUES (%s,%s,%s,%s,%s,%s)",
                            (codcli, limpo['data_acao'], limpo['status'], limpo['descricao'] or None,
                             uid if isinstance(uid, int) else None, (session.get('nome') or '')[:120] or None))
        finally:
            conn.close()
    return _plano_resposta(codcli, cli, hoje)


def _plano_resposta(codcli, cli, hoje):
    """Payload do modal: atual + anteriores, cada registro com `pode_excluir` para quem está vendo."""
    regs = _plano_registros([codcli]).get(codcli, [])
    uid = session.get('user_id')
    admin = session.get('role') == 'admin'
    agora = datetime.now(timezone.utc)
    for r in regs:
        r['pode_excluir'] = plano.pode_excluir(r, uid if isinstance(uid, int) else None, admin, agora)
    atual, anteriores = plano.separar(regs, cli.get('ultima_compra'))
    return jsonify({'ok': True, 'codcli': codcli, 'cliente': cli.get('cliente'),
                    'ultima_compra': cli.get('ultima_compra'),
                    'status_opcoes': [{'codigo': s, 'rotulo': r} for s, r in plano.STATUS],
                    'atual': [plano.serializar(r) for r in atual],
                    'anteriores': [plano.serializar(r) for r in anteriores],
                    'resumo': plano.resumo(atual, hoje), 'hoje': hoje.isoformat()})


@app.route('/api/plano/<int:codcli>/<int:reg_id>', methods=['DELETE'])
@login_required
def api_plano_excluir(codcli, reg_id):
    """Exclui (LOGICAMENTE) um registro preenchido errado — pedido do Gabriel, 05/10/2026. O autor
    exclui o próprio em até 24 h; admin, qualquer um. O rastro fica (excluido_em/excluido_por) e vai
    para o multpel_log: o plano existe para o gestor ver o que foi feito."""
    cli = _plano_cliente_no_escopo(codcli)
    if cli is None:
        return jsonify({'ok': False, 'error': 'Cliente não encontrado na sua carteira'}), 404
    reg = next((r for r in _plano_registros([codcli]).get(codcli, []) if r['id'] == reg_id), None)
    if reg is None:
        return jsonify({'ok': False, 'error': 'Registro não encontrado'}), 404
    uid = session.get('user_id')
    uid = uid if isinstance(uid, int) else None
    if not plano.pode_excluir(reg, uid, session.get('role') == 'admin', datetime.now(timezone.utc)):
        return jsonify({'ok': False, 'error': 'Só quem registrou pode excluir, e até 24 h depois'}), 403
    conn = _plano_conn()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE cliente_plano SET excluido_em = NOW(), excluido_por = %s "
                        "WHERE id = %s AND codcli = %s AND excluido_em IS NULL", (uid, reg_id, codcli))
    finally:
        conn.close()
    log_request('plano:excluido', {'codcli': codcli, 'id': reg_id, 'status': reg['status'],
                                   'autor_id': reg.get('autor_id')})
    return _plano_resposta(codcli, cli, _hoje_ref())


@app.route('/api/plano/resumo', methods=['POST'])
@login_required
def api_plano_resumo():
    """Selos em LOTE para as linhas visíveis de uma lista ({codclis: [...]}) — uma chamada por
    tela, não uma por cliente. Só devolve cliente do escopo (o resto some calado)."""
    pedidos = set()
    for c in ((request.get_json(silent=True) or {}).get('codclis') or [])[:2000]:
        try:
            pedidos.add(int(c))
        except (TypeError, ValueError):
            continue
    clientes = [c for c in _carteira_no_escopo() if c.get('codcli') in pedidos]
    res = _plano_resumos(clientes)
    vazio = plano.resumo([], _hoje_ref())
    return jsonify({'ok': True, 'resumos': {str(c['codcli']): res.get(c['codcli']) or vazio for c in clientes}})


# ═════════════ Tratativas — o histórico do CRM leve para o líder (26/11/2026) ═════════════
# Regras em tratativas.py. Fonte: `cliente_plano` (o que foi feito) × `_carregar_compras_dia` (o que
# o cliente comprou — a MESMA base da Recuperação, então "comprou" quer dizer a mesma coisa nas duas).
_TRAT_MEMO = {'chave': None, 'idx': None}


def _trat_registros(codcli=None):
    """Todos os registros (inclusive excluídos) com o papel e o RCA de quem registrou."""
    conn = _plano_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT p.id, p.codcli, p.data_acao, p.status, p.descricao, p.autor_id, p.autor_nome,
                                  p.criado_em, p.excluido_em, p.excluido_por, u.role, u.codusur
                             FROM cliente_plano p LEFT JOIN multpel_users u ON u.id = p.autor_id
                            WHERE (%s::int IS NULL OR p.codcli = %s)""", (codcli, codcli))
            cols = ('id', 'codcli', 'data_acao', 'status', 'descricao', 'autor_id', 'autor_nome',
                    'criado_em', 'excluido_em', 'excluido_por', 'autor_role', 'autor_codusur')
            return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def _trat_compras_idx():
    """Compras por cliente × dia, indexadas uma vez por processo enquanto a base não muda."""
    compras = _carregar_compras_dia()
    chave = (len(compras), tuple(compras[-1]) if compras else None)
    if _TRAT_MEMO['chave'] != chave:
        _TRAT_MEMO['idx'] = trat.indexar_compras(compras)
        _TRAT_MEMO['chave'] = chave
    return _TRAT_MEMO['idx']


def _trat_escopo():
    """None = tudo (admin/viewer); senão o conjunto de clientes da carteira do usuário."""
    if session.get('role') in ('admin', 'viewer'):
        return None
    return {c['codcli'] for c in _carteira_no_escopo() if c.get('codcli') is not None}


def _trat_cli_map():
    return {c['codcli']: c for c in _carregar_carteira_full() if c.get('codcli') is not None}


def _trat_reg_json(r, cli):
    c = cli.get(r['codcli']) or {}
    return {'id': r['id'], 'codcli': r['codcli'], 'cliente': c.get('cliente') or f"Cliente {r['codcli']}",
            'vendedor_atual': c.get('vendedor'), 'status': r['status'],
            'rotulo': plano.ROTULO.get(r['status'], r['status']), 'dia': r['dia'].isoformat(),
            'data_acao': str(r.get('data_acao') or '')[:10], 'autor': r.get('autor_nome') or '—',
            'descricao': r.get('descricao') or '', 'faixa': r.get('faixa'),
            'dias_sem_compra': r.get('dias_sem_compra'),
            'comprou': r.get('comprou') if r.get('janela_ok') else None}


@app.route('/tratativas')
@login_required
def tratativas_page():
    return send_from_directory('.', 'tratativas.html')


@app.route('/api/tratativas')
@login_required
def api_tratativas():
    """Painel das tratativas. ?dias=30|60|90|0 (0 = desde o 1º registro) · ?supervisor= (time do
    cliente, carteira atual) · ?autor= (id de quem registrou). Escopo: o da carteira do usuário."""
    from datetime import date
    try:
        dias = int(request.args.get('dias', trat.PERIODO_PADRAO))
    except (TypeError, ValueError):
        dias = trat.PERIODO_PADRAO
    dias = dias if dias in trat.PERIODOS else trat.PERIODO_PADRAO
    hoje = _hoje_ref()
    try:
        todos = _trat_registros()
    except Exception as e:                                     # noqa: BLE001
        return jsonify({'ok': False, 'error': f'Banco das tratativas indisponível ({e})'}), 503
    escopo = _trat_escopo()
    cli = _trat_cli_map()
    if escopo is not None:
        todos = [r for r in todos if r['codcli'] in escopo]
    excluidos = [r for r in todos if r.get('excluido_em')]
    validos = trat.deduplicar([r for r in todos if not r.get('excluido_em')])
    # opções dos filtros saem ANTES do recorte por time/pessoa (senão o filtro esconde as outras opções)
    sups = _carregar_supervisores_map()
    times = sorted({(cli.get(r['codcli']) or {}).get('codsupervisor') for r in validos} - {None}, key=str)
    opcoes = {'times': [{'cod': t, 'nome': (sups.get(str(t)) or {}).get('nome') or f'Time {t}'} for t in times],
              'autores': sorted(({'id': r['autor_id'], 'nome': r.get('autor_nome') or '—'}
                                 for r in {r['autor_id']: r for r in validos if r.get('autor_id') is not None}.values()),
                                key=lambda a: a['nome'])}
    sup = request.args.get('supervisor')
    if sup not in (None, ''):
        validos = [r for r in validos if str((cli.get(r['codcli']) or {}).get('codsupervisor')) == str(sup)]
    autor = request.args.get('autor')
    if autor not in (None, ''):
        validos = [r for r in validos if str(r.get('autor_id')) == str(autor)]
    idx = _trat_compras_idx()
    trat.enriquecer(validos, idx, hoje)
    for r in excluidos:
        r['dia'] = trat.dia_local(r['criado_em'])
    inicio = (hoje - timedelta(days=dias)) if dias else date.min
    periodo = [r for r in validos if r['dia'] > inicio]
    res = trat.resumo(periodo, validos, idx, hoje)
    res['kpis']['excluidos'] = sum(1 for r in excluidos if r['dia'] > inicio)
    feed = sorted(periodo, key=lambda r: (r['criado_em'], r['id']), reverse=True)[:200]
    return jsonify({
        'ok': True, 'hoje': hoje.isoformat(), 'dias': dias,
        'inicio': (inicio.isoformat() if dias else (min((r['dia'] for r in validos), default=hoje)).isoformat()),
        'janela': trat.JANELA_CONV, 'prazo_faturar': trat.PRAZO_FATURAR, 'faixas': list(trat.FAIXAS),
        'status_opcoes': [{'codigo': s, 'rotulo': r} for s, r in plano.STATUS], 'acoes': list(trat.ACOES),
        'opcoes': opcoes, 'kpis': res['kpis'], 'conversao': res['conversao'], 'status': res['status'],
        'autores': res['autores'], 'semanas': res['semanas'],
        'retornos_pendentes': [{**_trat_reg_json(x['reg'], cli), 'marcado': x['marcado'].isoformat(),
                                'dias_atraso': x['dias_atraso']} for x in res['retornos_pendentes']],
        'transferencias_pendentes': [{**_trat_reg_json(x['reg'], cli), 'vezes': x['n'], 'dias': x['dias']}
                                     for x in res['transferencias_pendentes']],
        'feed': [_trat_reg_json(r, cli) for r in feed],
    })


@app.route('/api/tratativas/cliente/<int:codcli>')
@login_required
def api_tratativas_cliente(codcli):
    """Linha do tempo de UM cliente: tratativas + notas dos últimos 12 meses + trocas de vendedor.
    Fora do escopo → 404 (não revela o cliente). Tratativa excluída só aparece para o admin."""
    c = _plano_cliente_no_escopo(codcli)
    if c is None:
        return jsonify({'ok': False, 'error': 'Cliente não encontrado na sua carteira'}), 404
    hoje = _hoje_ref()
    regs = _trat_registros(codcli)
    hist = []
    try:
        conn = get_db()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(_CARTEIRA_FOTO_DDL)
                cur.execute("SELECT anomes, codusur FROM carteira_foto WHERE codcli = %s ORDER BY anomes", (codcli,))
                hist = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:                                     # noqa: BLE001
        print(f'[tratativas] carteira_foto indisponível ({e}).')
    nomes = {k: v.get('nome') for k, v in (_carregar_vendedores_map() or {}).items()}
    ev = trat.linha_do_tempo(regs, _trat_compras_idx(), codcli, hist, nomes, hoje - timedelta(days=365),
                             mostrar_excluidos=session.get('role') == 'admin')
    return jsonify({'ok': True, 'codcli': codcli, 'cliente': c.get('cliente'), 'vendedor': c.get('vendedor'),
                    'ultima_compra': c.get('ultima_compra'), 'recencia_dias': c.get('recencia_dias'),
                    'ciclo': c.get('ciclo_pessoal'), 'venda_12m': c.get('venda_12m'), 'eventos': ev})


@app.route('/api/carteira/cliente/<int:codcli>/produtos')
@login_required
def api_carteira_cliente_produtos(codcli):
    """Lazy: top N produtos do cliente pra aba Próximo Pedido (oferecer na ligação).
    Guarda de escopo igual ao drill — não revela produto de cliente fora da carteira."""
    try:
        limit = int(request.args.get('limit', 10))
    except (TypeError, ValueError):
        limit = 10
    clientes = _carteira_no_escopo()
    if not any(c['codcli'] == codcli for c in clientes):
        return jsonify({'ok': False, 'error': 'Cliente não encontrado na sua carteira'}), 404
    return jsonify({'ok': True, 'codcli': codcli, 'produtos': _top_produtos_cliente(codcli, limit)})


@app.route('/api/carteira/cliente/<int:codcli>')
@login_required
def api_carteira_cliente(codcli):
    """Drill 360°: dados do cliente + histórico mensal 12m + top 5 categorias."""
    key = cache_key_for_user(f'carteira:cliente:{codcli}')
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    # Cliente vem do escopo de CADASTRO do usuário — serve de guarda: se não está no
    # escopo dele, retorna 404 (não revela/abre cliente de fora da carteira dele).
    clientes = _carteira_no_escopo()
    cliente = next((c for c in clientes if c['codcli'] == codcli), None)
    if not cliente:
        return jsonify({'ok': False, 'error': 'Cliente não encontrado na sua carteira'}), 404

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        historico, deptos_rows = provider_sql.carteira_cliente_detalhe(codcli)
        return _finalizar_carteira_cliente(codcli, cliente, historico, deptos_rows, key)

    # Histórico do drill = TOTAL do cliente (sem filtro de venda) — coerente com a
    # carteira por cadastro: o cliente é meu, mostro tudo dele.
    rbac_frag = ""
    rbac_d_frag = ""
    rbac_da_frag = ""

    queries = {
        'hist_vendas': f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[CODCLI] = {codcli}
        && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
    "Bruta", [VENDA BRUTA],
    "Custo", [CUSTO TOTAL]
)""",
        'hist_devol': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO,
        FATURAMENTO_DEVOLUCAO[CODCLI] = {codcli}
        && FATURAMENTO_DEVOLUCAO[DTENT] >= EDATE(TODAY(), -12){rbac_d_frag}),
    "Devol", [TOTAL DEVOLUCAO],
    "CDevol", [CUSTO TOTAL DEVOLUCAO]
)""",
        'hist_devol_av': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO_AVULSA[DTENT],
    FILTER(FATURAMENTO_DEVOLUCAO_AVULSA,
        FATURAMENTO_DEVOLUCAO_AVULSA[CODCLI] = {codcli}
        && FATURAMENTO_DEVOLUCAO_AVULSA[DTENT] >= EDATE(TODAY(), -12){rbac_da_frag}),
    "DevolA", [TOTAL DEVOLUCAO AVULSA],
    "CDevolA", [CUSTO TOTAL DEVOLUCAO AVULSA]
)""",
        # Top deptos — apenas vendas (devoluções costumam ser concentradas e impactam pouco no ranking)
        'deptos': f"""EVALUATE
TOPN(5,
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODEPTO],
        FILTER(FATURAMENTO_VENDAS,
            FATURAMENTO_VENDAS[CODCLI] = {codcli}
            && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
        "VendaLiquida", [VENDA LIQUIDA],
        "LucroTotal",   [LUCRO TOTAL]
    ),
    [VendaLiquida], DESC
)""",
    }
    try:
        resultados = _executar_dax_paralelo_n(queries, max_workers=4)
        hist_vendas_rows = clean_rows(_todas_linhas(resultados['hist_vendas']))
        hist_devol_rows = clean_rows(_todas_linhas(resultados['hist_devol']))
        hist_devol_av_rows = clean_rows(_todas_linhas(resultados['hist_devol_av']))
        deptos_rows = clean_rows(_todas_linhas(resultados['deptos']))
    except Exception as e:
        hist_vendas_rows, hist_devol_rows, hist_devol_av_rows, deptos_rows = [], [], [], []

    # Merge histórico mensal: AnoMes → (bruta, custo, devol, c_devol, devol_av, c_devol_av)
    def _dtent_para_am(s):
        if not s: return None
        try: s = str(s)[:10]; return int(s[:4]) * 100 + int(s[5:7])
        except (ValueError, IndexError): return None

    historico_dict = {}  # am → {b, ct, dv, cdv, dva, cdva}
    for r in hist_vendas_rows:
        am = r.get('AnoMes')
        if am is None: continue
        historico_dict.setdefault(int(am), {'b': 0, 'ct': 0, 'dv': 0, 'cdv': 0, 'dva': 0, 'cdva': 0})
        historico_dict[int(am)]['b']  = r.get('Bruta') or 0
        historico_dict[int(am)]['ct'] = r.get('Custo') or 0
    for r in hist_devol_rows:
        am = _dtent_para_am(r.get('DTENT'))
        if am is None: continue
        historico_dict.setdefault(am, {'b': 0, 'ct': 0, 'dv': 0, 'cdv': 0, 'dva': 0, 'cdva': 0})
        historico_dict[am]['dv']  += r.get('Devol') or 0
        historico_dict[am]['cdv'] += r.get('CDevol') or 0
    for r in hist_devol_av_rows:
        am = _dtent_para_am(r.get('DTENT'))
        if am is None: continue
        historico_dict.setdefault(am, {'b': 0, 'ct': 0, 'dv': 0, 'cdv': 0, 'dva': 0, 'cdva': 0})
        historico_dict[am]['dva']  += r.get('DevolA') or 0
        historico_dict[am]['cdva'] += r.get('CDevolA') or 0

    historico = []
    for am in sorted(historico_dict.keys()):
        d = historico_dict[am]
        vl = round(d['b'] - d['dv'] - d['dva'], 2)
        lucro = round(vl - (d['ct'] - d['cdv'] - d['cdva']), 2)
        historico.append({'AnoMes': am, 'VendaLiquida': vl, 'LucroTotal': lucro})

    return _finalizar_carteira_cliente(codcli, cliente, historico, deptos_rows, key)


def _finalizar_carteira_cliente(codcli, cliente, historico, deptos_rows, key):
    """Pós-processamento compartilhado do drill 360° (DAX e postgres): enriquece deptos com nome
    textual, monta a resposta e cacheia. `deptos_rows` = [{CODEPTO, VendaLiquida, LucroTotal}]."""
    deptos_nomes = _carregar_deptos_map()['deptos']
    deptos = []
    for r in deptos_rows:
        cd = r.get('CODEPTO')
        nome = deptos_nomes.get(str(cd)) if cd is not None else None
        deptos.append({
            'codepto':      cd,
            'nome':         nome or (f'Depto {cd}' if cd is not None else '(sem depto)'),
            'tem_nome':     bool(nome),
            'VendaLiquida': r.get('VendaLiquida') or 0,
            'LucroTotal':   r.get('LucroTotal') or 0,
        })
    resp = {
        'ok':         True,
        'cliente':    cliente,
        'historico':  historico,
        'deptos':     deptos,
        # Mantém 'categorias' como alias temporário pra compatibilidade do frontend antigo
        'categorias': deptos,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _slug_export(texto):
    """Limpa um pedaço de nome de arquivo: remove caracteres inválidos, colapsa espaços, corta em 40."""
    import re
    s = re.sub(r'[\\/:*?"<>|]+', '', str(texto))
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:40]


def _nome_arquivo_export(ext):
    """Monta o nome do arquivo de export a partir dos filtros ativos (vendedor, time, uf, cidade),
    resolvidos pra nome legível + data. Ex: 'JOSE JUNIOR_TIME RJ_BA_ILHEUS_2026-06-09.pdf'.
    Sem nenhum desses 4 filtros → 'carteira_todos_<data>.<ext>'."""
    from datetime import date as _date

    def _nomes_por_codigo(valor, mapa):
        nomes = []
        for cod in str(valor).split(','):
            cod = cod.strip()
            if not cod:
                continue
            item = mapa.get(cod)
            nomes.append(item.get('nome') if item and item.get('nome') else cod)
        return '+'.join(nomes)

    def _valores(valor):
        return '+'.join(v.strip() for v in str(valor).split(',') if v.strip())

    partes = []
    if request.args.get('vendedor'):
        partes.append(_nomes_por_codigo(request.args['vendedor'], _carregar_vendedores_map()))
    if request.args.get('time'):
        partes.append(_nomes_por_codigo(request.args['time'], _carregar_supervisores_map()))
    if request.args.get('uf'):
        partes.append(_valores(request.args['uf']))
    if request.args.get('cidade'):
        partes.append(_valores(request.args['cidade']))

    data = _date.today().isoformat()
    partes_limpas = [_slug_export(p) for p in partes if _slug_export(p)]
    base = '_'.join(partes_limpas) if partes_limpas else 'carteira_todos'
    return f"{base}_{data}.{ext}"


def _content_disposition(nome):
    """Header Content-Disposition com filename ASCII (fallback) + filename* UTF-8 (RFC 5987),
    pra acentos/espaços sobreviverem em qualquer navegador."""
    from urllib.parse import quote
    ascii_fallback = nome.encode('ascii', 'ignore').decode('ascii').strip() or 'carteira.bin'
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(nome)}"


@app.route('/api/carteira/csv')
@login_required
def api_carteira_csv():
    """Export CSV streaming. Reutiliza _filtrar_carteira pra cobrir TODOS os filtros
    (multi-status, multi-segmento, uf, cidade, time, busca codusur/vendedor, etc)."""
    from datetime import date as _date
    modo = request.args.get('modo', 'personalizada')

    clientes = _carteira_no_escopo()
    status_key = 'status_personalizada' if modo == 'personalizada' else 'status_fixa'

    # Usa _filtrar_carteira passando limit alto pra pegar TUDO (sem paginação)
    args_csv = dict(request.args)
    args_csv['limit'] = 100000
    args_csv['offset'] = 0
    args_csv['_interno'] = True   # libera cap de 1000 — exporta TUDO mesmo
    args_csv['sort'] = 'receita_perdida'  # ordena por receita perdida desc
    args_csv['dir'] = 'desc'
    resultado = _filtrar_carteira(clientes, args_csv)
    filtrados = resultado['rows']

    cabecalho = [
        'CodCli', 'Cliente', 'Fantasia', 'Cidade', 'UF',
        'CodUsur', 'Vendedor', 'CodSupervisor', 'Supervisor', 'Telefone',
        'UltimaCompra', 'RecenciaDias', 'Frequencia12m', 'CicloPessoal',
        'Venda12m', 'MediaVenda12m', 'Lucro12m', 'Margem12m(%)', 'ReceitaPerdidaProj', 'LucroPerdidoProj',
        'Segmento', 'R', 'F', 'M', 'Bloqueio',
    ]

    def gerar():
        yield CSV_PREAMBULO  # BOM UTF-8
        yield _csv_linha(cabecalho)
        for c in filtrados:
            venda = c.get('venda_12m') or 0
            yield _csv_linha([
                c.get('codcli'),
                c.get('cliente'),
                c.get('fantasia'),
                c.get('cidade'),
                c.get('uf'),
                c.get('codusur'),
                c.get('vendedor'),
                c.get('codsupervisor'),
                c.get('time'),
                c.get('telefone'),
                c.get('ultima_compra'),
                c.get('recencia_dias'),
                c.get('frequencia_12m'),
                c.get('ciclo_pessoal'),
                venda,
                round(venda / 12, 2),  # MediaVenda12m
                c.get('lucro_12m'),
                round(c['margem_12m'] * 100, 1) if c.get('margem_12m') is not None else None,
                c.get('receita_perdida_proj'),
                c.get('lucro_perdido_proj'),
                c.get('segmento'),
                c.get('r'),
                c.get('f'),
                c.get('m'),
                c.get('bloqueio'),
            ])

    nome = _nome_arquivo_export('csv')
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _gerar_pdf_carteira(filtrados, filtros_resumo=''):
    """Gera PDF da carteira filtrada. Retorna bytes do PDF.
    Colunas: CodCli · Cliente · Cidade/UF · Vendedor · R · Segmento · Telefone · Venda 12m · Média Venda ·
    Margem 12m."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2*cm, rightMargin=1.2*cm,
        topMargin=1.2*cm, bottomMargin=1.5*cm,
        title=f"Carteira JOGA {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    story.append(Paragraph('<b>JOGA Analytics</b> — Carteira', titulo_style))
    story.append(Paragraph(f"Gerado em {_date.today().strftime('%d/%m/%Y')} · {len(filtrados)} clientes" + (f" · {filtros_resumo}" if filtros_resumo else ''), sub_style))
    story.append(Spacer(1, 0.3*cm))

    header, linhas = _linhas_pdf_carteira(filtrados)
    data = [header] + linhas
    tbl = Table(data, repeatRows=1, colWidths=[1.5*cm, 5.5*cm, 3.6*cm, 3.6*cm, 1.5*cm, 2.4*cm, 3*cm, 2.4*cm, 2.4*cm, 1.8*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 7),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (4,0), (4,-1), 'CENTER'),
        ('ALIGN',      (7,0), (9,-1), 'RIGHT'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 4),
        ('RIGHTPADDING',(0,0), (-1,-1), 4),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


def _linhas_pdf_carteira(filtrados):
    """(cabeçalho, linhas) da tabela do PDF da Carteira — separado do reportlab para ser testável."""
    header = ['CodCli', 'Cliente', 'Cidade/UF', 'Vendedor', 'R (dias)', 'Segmento', 'Telefone',
              'Venda 12m', 'Média Venda', 'Margem 12m']
    NOME_SEG_PT = {
        'champions': 'Campeões', 'loyal': 'Fiéis', 'cant_lose': 'Não Perder', 'at_risk': 'Em Risco',
        'potential_loyalist': 'Promissores', 'new': 'Novos', 'hibernating': 'Inativos', 'lost': 'Perdidos',
    }
    linhas = []
    for c in filtrados:
        venda = c.get('venda_12m') or 0
        m = c.get('margem_12m')
        if m is None and 'margem_12m' not in c:
            m = rfm.margem(c.get('lucro_12m'), c.get('venda_12m'))
        linhas.append([
            c.get('codcli') or '',
            (c.get('cliente') or '')[:42],
            f"{(c.get('cidade') or '')[:20]}/{c.get('uf') or ''}",
            (c.get('vendedor') or '')[:22],
            c.get('recencia_dias') or '',
            NOME_SEG_PT.get(c.get('segmento') or '', c.get('segmento') or ''),
            c.get('telefone') or '',
            f"R$ {venda:,.0f}".replace(',', '.'),
            f"R$ {(venda/12):,.0f}".replace(',', '.'),
            '—' if m is None else f"{m * 100:.1f}%".replace('.', ','),
        ])
    return header, linhas


def _gerar_pdf_proximo_pedido(filtrados, filtros_resumo=''):
    """PDF da Lista do Dia (Próximo Pedido). Colunas: Cliente · Cidade/UF · Telefone ·
    Últ.compra · Ciclo · Previsão · Atraso · Status · Venda 12m · Receita perdida acumulada."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2*cm, rightMargin=1.2*cm, topMargin=1.2*cm, bottomMargin=1.5*cm,
        title=f"Proximo Pedido JOGA {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    story.append(Paragraph('<b>JOGA Analytics</b> — Lista do Dia (Próximo Pedido)', titulo_style))
    story.append(Paragraph(f"Gerado em {_date.today().strftime('%d/%m/%Y')} · {len(filtrados)} clientes a contatar" + (f" · {filtros_resumo}" if filtros_resumo else ''), sub_style))
    story.append(Spacer(1, 0.3*cm))

    STATUS_PT = {'ok': 'No prazo', 'normal': 'Normal', 'atencao': 'Atenção', 'urgente': 'Urgente'}
    header = ['Cliente', 'Vendedor', 'Cidade/UF', 'Telefone', 'Últ.compra', 'Ciclo', 'Previsão', 'Atraso', 'Status', 'Venda 12m', 'Rec. perdida acum.']
    data = [header]
    for c in filtrados:
        venda = c.get('venda_12m') or 0
        risco = c.get('receita_perdida_proj') or 0
        da = c.get('dias_atraso')
        atraso_txt = 'hoje' if da == 0 else (f"{da}d" if da is not None else '—')
        data.append([
            (c.get('cliente') or '')[:34],
            (c.get('vendedor') or '—')[:18],
            f"{(c.get('cidade') or '')[:14]}/{c.get('uf') or ''}",
            c.get('telefone') or '—',
            c.get('ultima_compra') or '—',
            f"{c.get('ciclo_pessoal') or ''}d",
            c.get('proximo_pedido_previsto') or '—',
            atraso_txt,
            STATUS_PT.get(c.get('status_personalizada') or '', c.get('status_personalizada') or ''),
            f"R$ {venda:,.0f}".replace(',', '.'),
            f"R$ {risco:,.0f}".replace(',', '.'),
        ])
    tbl = Table(data, repeatRows=1, colWidths=[5.0*cm, 2.6*cm, 2.7*cm, 2.7*cm, 2*cm, 1.1*cm, 2*cm, 1.4*cm, 1.8*cm, 2.2*cm, 2.4*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 7),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (4,0), (7,-1), 'CENTER'),
        ('ALIGN',      (8,0), (9,-1), 'RIGHT'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 4),
        ('RIGHTPADDING',(0,0), (-1,-1), 4),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


@app.route('/api/carteira/proximo-pedido/pdf')
@login_required
def api_carteira_proximo_pedido_pdf():
    """PDF da Lista do Dia — mesma janela/filtros da tabela, SEMPRE ordenado por data de
    previsão crescente (agenda cronológica de ligação), ignorando o sort da tela."""
    from datetime import date as _date
    clientes = _carteira_no_escopo()
    janela = request.args.get('janela', 'vencido15')
    try:
        dias_janela = int(request.args.get('dias', 3))
    except (TypeError, ValueError):
        dias_janela = 3
    elegiveis = _proximo_elegiveis(clientes, janela, dias_janela, request.args.get('tratativa'))[0]
    args = dict(request.args)
    args.update({'limit': 100000, 'offset': 0, '_interno': True,
                 'sort': 'proximo_pedido', 'dir': 'asc'})
    filtrados = _filtrar_carteira(elegiveis, args)['rows']

    parts = [f"Janela: {janela}"]
    for k, lbl in (('time', 'Time'), ('vendedor', 'Vendedor'), ('uf', 'UF'), ('busca', 'Busca')):
        if request.args.get(k):
            parts.append(f"{lbl}: {request.args.get(k)}")
    pdf = _gerar_pdf_proximo_pedido(filtrados, ' · '.join(parts))
    from flask import Response
    return Response(pdf, mimetype='application/pdf', headers={
        'Content-Disposition': f'attachment; filename="{_nome_arquivo_proximo("pdf")}"'
    })


def _nome_arquivo_proximo(ext):
    """Nome do arquivo da Lista do Dia conforme filtros aplicados (códigos → nomes).
    Ex: proximo_hoje_AFONSO_ES_SUL_MANOEL_DE_SOUZA_2026-06-30.csv"""
    from datetime import date as _date
    partes = [_slug_export(request.args.get('janela') or 'vencido15')]
    time_filt = request.args.get('time')
    vendedor = request.args.get('vendedor')
    uf = request.args.get('uf')
    busca = request.args.get('busca')
    if time_filt:
        s = _carregar_supervisores_map().get(str(time_filt))
        partes.append(_slug_export(s.get('nome') if s else f'Sup{time_filt}'))
    if vendedor:
        v = _carregar_vendedores_map().get(str(vendedor))
        partes.append(_slug_export(v.get('nome') if v else f'RCA{vendedor}'))
    if uf:
        partes.append(_slug_export(uf))
    if busca:
        partes.append(_slug_export(f'busca-{busca}'))
    partes_limpas = [p.replace(' ', '_') for p in partes if p]
    base = '_'.join(['proximo'] + partes_limpas)
    return f"{base}_{_date.today().isoformat()}.{ext}"


@app.route('/api/carteira/proximo-pedido/csv')
@login_required
def api_carteira_proximo_pedido_csv():
    """CSV da Lista do Dia — mesma janela/filtros da tabela, nome conforme filtros."""
    clientes = _carteira_no_escopo()
    janela = request.args.get('janela', 'vencido15')
    try:
        dias_janela = int(request.args.get('dias', 3))
    except (TypeError, ValueError):
        dias_janela = 3
    elegiveis = _proximo_elegiveis(clientes, janela, dias_janela, request.args.get('tratativa'))[0]
    args = dict(request.args)
    args.update({'limit': 100000, 'offset': 0, '_interno': True})
    args.setdefault('sort', 'prioridade')
    args.setdefault('dir', 'desc')
    rows = _filtrar_carteira(elegiveis, args)['rows']

    head = ['CodCli', 'Cliente', 'Vendedor', 'Cidade', 'UF', 'Telefone', 'UltimaCompra', 'Ciclo',
            'Previsao', 'DiasAtraso', 'Status', 'Venda12m', 'ReceitaEmRisco']
    linhas = [CSV_PREAMBULO + _csv_linha(head).rstrip('\n')]
    for c in rows:
        linhas.append(_csv_linha([
            c.get('codcli'), c.get('cliente'), c.get('vendedor'), c.get('cidade'), c.get('uf'), c.get('telefone'),
            c.get('ultima_compra'), c.get('ciclo_pessoal'), c.get('proximo_pedido_previsto'),
            c.get('dias_atraso'), c.get('status_personalizada'),
            c.get('venda_12m') or 0, c.get('receita_perdida_proj') or 0,
        ]).rstrip('\n'))
    csv_bytes = ('\n'.join(linhas) + '\n').encode('utf-8')
    from flask import Response
    return Response(csv_bytes, mimetype='text/csv; charset=utf-8', headers={
        'Content-Disposition': f'attachment; filename="{_nome_arquivo_proximo("csv")}"'
    })


@app.route('/api/carteira/pdf')
@login_required
def api_carteira_pdf():
    """Export PDF da carteira filtrada — colunas pedidas pelo diretor."""
    from datetime import date as _date

    clientes = _carteira_no_escopo()
    args_pdf = dict(request.args)
    args_pdf['limit'] = 100000
    args_pdf['offset'] = 0
    args_pdf['_interno'] = True   # libera cap de 1000
    args_pdf['sort'] = args_pdf.get('sort', 'receita_perdida')
    args_pdf['dir'] = args_pdf.get('dir', 'desc')
    resultado = _filtrar_carteira(clientes, args_pdf)
    filtrados = resultado['rows']

    # Resumo de filtros pra cabeçalho do PDF
    parts = []
    if request.args.get('time'):     parts.append(f"Time: {request.args.get('time')}")
    if request.args.get('vendedor'): parts.append(f"Vendedor: {request.args.get('vendedor')}")
    if request.args.get('uf'):       parts.append(f"UF: {request.args.get('uf')}")
    if request.args.get('cidade'):   parts.append(f"Cidade: {request.args.get('cidade')}")
    if request.args.get('segmento'): parts.append(f"Segmento: {request.args.get('segmento')}")
    if request.args.get('status'):   parts.append(f"Status: {request.args.get('status')}")
    if request.args.get('busca'):    parts.append(f"Busca: {request.args.get('busca')}")
    filtros_resumo = ' · '.join(parts)

    pdf_bytes = _gerar_pdf_carteira(filtrados, filtros_resumo=filtros_resumo)
    nome = _nome_arquivo_export('pdf')
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


@app.route('/api/carteira/evolucao')
@login_required
def api_carteira_evolucao():
    """Clientes positivados (únicos) por mês nos últimos N meses."""
    try:
        meses = max(3, min(int(request.args.get('meses', 12)), 24))
    except (TypeError, ValueError):
        meses = 12
    key = cache_key_for_user('carteira:evolucao', {'meses': meses})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.carteira_evolucao(meses, _rbac_sql())
    else:
        rbac = aplicar_rbac_dax()
        rbac_frag = f" && {rbac}" if rbac else ""
        query = f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -{meses}){rbac_frag}),
    "ClientesUnicos", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]),
    "Compras",        DISTINCTCOUNT(FATURAMENTO_VENDAS[NUMNOTA])
)
ORDER BY CALENDARIO[AnoMes]"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
    resp = {'ok': True, 'rows': rows}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


# ──────────────────────────────────────────────────────────────────────
# Página Gerencial — Cobertura de Carteira (placar Empresa/Time/RCA)
# Motor puro cobertura.py sobre _carteira_no_escopo() (RBAC por cadastro já aplicado).
# Zero DAX novo — só agrega a carteira já cacheada. Alerta por email reusa cron+Resend.
# ──────────────────────────────────────────────────────────────────────


def _coberto_dias_arg():
    """Lê ?coberto_dias= (toggle 30/45/60), com fallback pro default configurável."""
    try:
        v = int(request.args.get('coberto_dias', _cobertura_coberto_dias()))
        return v if v in (30, 45, 60) else _cobertura_coberto_dias()
    except (TypeError, ValueError):
        return _cobertura_coberto_dias()


@app.route('/gerencial')
@login_required
def gerencial_page():
    return send_from_directory('.', 'gerencial.html')


@app.route('/api/gerencial/cobertura')
@login_required
def api_gerencial_cobertura():
    """Placar de cobertura em 3 níveis (empresa/times/vendedores) sobre a carteira no escopo
    do usuário. O frontend faz o drill in-memory a partir deste payload único."""
    coberto_dias = _coberto_dias_arg()
    limiar_pct = _cobertura_limiar_pct()
    key = cache_key_for_user('gerencial:cobertura', {'coberto_dias': coberto_dias, 'limiar': limiar_pct})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    clientes = _carteira_no_escopo()
    niveis = cob.agregar_niveis(clientes, coberto_dias=coberto_dias)
    baixos = cob.times_rcas_abaixo(niveis, limiar_pct, ignorar=_gerencial_nao_pessoas(niveis))
    resp = {
        'ok': True,
        'limiar_pct': limiar_pct,
        'abaixo_do_limiar': {
            'times': len(baixos['times']),
            'vendedores': len(baixos['vendedores']),
        },
        **niveis,
    }
    _cache_set(key, resp, 'dax_lista')  # TTL curto (5min): reflete ajuste de limiar rápido
    return jsonify(resp)


def _gerencial_nao_pessoas(niveis):
    """Ids de RCA/time que NÃO são pessoa: códigos fictícios (999 transferência, 34 prospecção…)
    e canais (nome com "COMMERCE"). Ficam na tela, mas fora do "abaixo do limiar" e do alerta —
    medido 25/09/2026: 30 dos 105 "abaixo" eram base < 5 (25), fictício (4) ou canal (1)."""
    ids = set(CODIGOS_FICTICIOS)
    for g in list(niveis.get('vendedores', [])) + list(niveis.get('times', [])):
        if 'COMMERCE' in (g.get('nome') or '').upper().replace('-', '').replace(' ', ''):
            ids.add(g.get('id'))
    return ids


def _cobertura_csv_linhas(niveis):
    """Gera as linhas do CSV de cobertura (empresa + cada time + cada vendedor, com faixas)."""
    faixas = [chave for chave, _, _ in cob.FAIXAS]
    cabecalho = (
        ['Nivel', 'Nome', 'TotalClientes', 'ValorTotal', 'Cobertura%Clientes', 'Cobertura%Valor',
         '0-30Clientes', 'DentroDoCiclo%', 'ReceitaEmRisco', 'BaseMorta']
        + [f'Faixa {f} (clientes)' for f in faixas]
        + [f'Faixa {f} (valor)' for f in faixas]
    )
    yield CSV_PREAMBULO + _csv_linha(cabecalho).rstrip('\n')

    def _linha(nivel, g):
        buckets = {b['faixa']: b for b in g['buckets']}
        vals = [
            nivel, g.get('nome', ''), g['total_clientes'], g['valor_total'],
            round(g['cobertura_clientes'] * 100, 1), round(g['cobertura_valor'] * 100, 1),
            g['rollup_0_30']['clientes'], round(g['cobertura_ciclo'] * 100, 1),
            g['receita_em_risco'], g['base_morta'],
        ]
        vals += [buckets[f]['clientes'] for f in faixas]
        vals += [buckets[f]['valor'] for f in faixas]
        return _csv_linha(vals).rstrip('\n')

    yield _linha('EMPRESA', {**niveis['empresa'], 'nome': 'Empresa (escopo)'})
    for t in niveis['times']:
        yield _linha('TIME', t)
    for v in niveis['vendedores']:
        yield _linha('RCA', v)


@app.route('/api/gerencial/limpeza/csv')
@login_required
def api_gerencial_limpeza_csv():
    """Lista do MÊS DE LIMPEZA (régua única, João 29/09/2026): clientes da carteira ativa que não
    compraram na janela, de um vendedor (?codusur=) ou de um time (?codsupervisor=), para o vendedor
    VENDER ou TRANSFERIR. Sem tela nova: é o botão do drill do Gerencial.
    Escopo pela MESMA porta das telas (`_carteira_no_escopo`): pedir um time de fora devolve vazio."""
    from datetime import date as _date
    coberto_dias = _coberto_dias_arg()
    clientes = _carteira_no_escopo()
    try:
        cu = int(request.args['codusur']) if request.args.get('codusur') else None
        cs = int(request.args['codsupervisor']) if request.args.get('codsupervisor') else None
    except ValueError:
        return jsonify({'ok': False, 'error': 'parâmetro inválido'}), 400
    if cu is not None:
        clientes = [c for c in clientes if c.get('codusur') == cu]
    if cs is not None:
        clientes = [c for c in clientes if c.get('codsupervisor') == cs]
    lista = cob.lista_limpeza(clientes, janela=coberto_dias)
    cab = ['Vendedor', 'Time', 'CodCli', 'Cliente', 'Cidade', 'UF', 'Telefone', 'Dias sem comprar',
           'Ciclo (dias)', 'Venda 12m', 'Ação (vender ou transferir para)']

    def gerar():
        yield CSV_PREAMBULO + _csv_linha(cab)
        for c in lista:
            yield _csv_linha([f"{c.get('codusur')} {c.get('vendedor') or ''}".strip(), c.get('time') or '',
                              c.get('codcli'), c.get('cliente') or '', c.get('cidade') or '', c.get('uf') or '',
                              c.get('telefone') or '', c.get('recencia_dias'), c.get('ciclo_pessoal') or '',
                              round(c.get('venda_12m') or 0, 2), ''])

    alvo = f"rca{cu}" if cu is not None else (f"time{cs}" if cs is not None else 'escopo')
    nome = f"limpeza_carteira_{alvo}_{coberto_dias}d_{_date.today().isoformat()}.csv"
    return Response(stream_with_context(gerar()), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': _content_disposition(nome)})


@app.route('/api/gerencial/cobertura/csv')
@login_required
def api_gerencial_cobertura_csv():
    """Export CSV do placar completo (empresa + times + RCAs + faixas)."""
    from datetime import date as _date
    coberto_dias = _coberto_dias_arg()
    clientes = _carteira_no_escopo()
    niveis = cob.agregar_niveis(clientes, coberto_dias=coberto_dias)

    def gerar():
        for linha in _cobertura_csv_linhas(niveis):
            yield linha + '\n'

    nome = f"cobertura_gerencial_{coberto_dias}d_{_date.today().isoformat()}.csv"
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _gerar_pdf_cobertura(niveis, coberto_dias, limiar_pct):
    """PDF do placar gerencial: resumo da empresa + ranking de times + ranking de RCAs."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2 * cm, rightMargin=1.2 * cm, topMargin=1.2 * cm, bottomMargin=1.5 * cm,
        title=f"Cobertura Gerencial JOGA {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))
    limiar_frac = (limiar_pct or 0) / 100.0

    def _brl(v):
        return f"R$ {(v or 0):,.0f}".replace(',', '.')

    def _pct(v):
        return f"{(v or 0) * 100:.1f}%".replace('.', ',')

    emp = niveis['empresa']
    story = []
    story.append(Paragraph('<b>JOGA Analytics</b> — Cobertura de Carteira (Gerencial)', titulo_style))
    story.append(Paragraph(
        f"Gerado em {_date.today().strftime('%d/%m/%Y')} · Coberto = ≤{coberto_dias} dias · "
        f"Limiar baixa performance = {limiar_pct:.0f}% · Empresa: {_pct(emp['cobertura_clientes'])} clientes / "
        f"{_pct(emp['cobertura_valor'])} valor · Receita perdida acumulada {_brl(emp['receita_em_risco'])}", sub_style))
    story.append(Spacer(1, 0.3 * cm))

    def _tabela_ranking(titulo, itens):
        story.append(Paragraph(f"<b>{titulo}</b>", sub_style))
        header = ['Nome', 'Clientes', 'Cob.% clientes', 'Cob.% valor', 'Dentro do ciclo', 'Rec. perdida acum.', 'Base morta', '⚑']
        data = [header]
        for g in itens:
            abaixo = g['cobertura_clientes'] < limiar_frac
            data.append([
                (g.get('nome') or '')[:32] + (' *' if g.get('amostra_pequena') else ''),
                g['total_clientes'], _pct(g['cobertura_clientes']), _pct(g['cobertura_valor']),
                _pct(g['cobertura_ciclo']), _brl(g['receita_em_risco']), g['base_morta'],
                'BAIXA' if abaixo else '',
            ])
        tbl = Table(data, repeatRows=1, colWidths=[7 * cm, 2 * cm, 3 * cm, 2.8 * cm, 3 * cm, 3.2 * cm, 2 * cm, 1.8 * cm])
        tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e293b')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('GRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#cbd5e1')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
            ('ALIGN', (1, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        story.append(tbl)
        story.append(Spacer(1, 0.4 * cm))

    _tabela_ranking('Times (pior → melhor)', niveis['times'])
    _tabela_ranking('RCAs / Vendedores (pior → melhor)', niveis['vendedores'])
    story.append(Paragraph('* amostra pequena (poucos clientes) — % pode não ser representativo.', sub_style))

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2 * cm, 0.8 * cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


@app.route('/api/gerencial/cobertura/pdf')
@login_required
def api_gerencial_cobertura_pdf():
    from datetime import date as _date
    coberto_dias = _coberto_dias_arg()
    limiar_pct = _cobertura_limiar_pct()
    clientes = _carteira_no_escopo()
    niveis = cob.agregar_niveis(clientes, coberto_dias=coberto_dias)
    pdf = _gerar_pdf_cobertura(niveis, coberto_dias, limiar_pct)
    nome = f"cobertura_gerencial_{coberto_dias}d_{_date.today().isoformat()}.pdf"
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': _content_disposition(nome)})


@app.route('/api/admin/config/cobertura', methods=['GET'])
@admin_required
def api_admin_config_cobertura_get():
    return jsonify({
        'ok': True,
        'limiar_pct': _cobertura_limiar_pct(),
        'coberto_dias': _cobertura_coberto_dias(),
    })


@app.route('/api/admin/config/cobertura', methods=['PUT'])
@admin_required
def api_admin_config_cobertura_set():
    data = request.get_json() or {}
    if 'limiar_pct' in data:
        try:
            lim = float(data['limiar_pct'])
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'error': 'limiar_pct inválido'}), 400
        if not (0 <= lim <= 100):
            return jsonify({'ok': False, 'error': 'limiar_pct deve estar entre 0 e 100'}), 400
        _config_set('cobertura_limiar_pct', lim)
    if 'coberto_dias' in data:
        try:
            dias = int(data['coberto_dias'])
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'error': 'coberto_dias inválido'}), 400
        if dias not in (30, 45, 60):
            return jsonify({'ok': False, 'error': 'coberto_dias deve ser 30, 45 ou 60'}), 400
        _config_set('cobertura_coberto_dias', dias)
    return jsonify({'ok': True, 'limiar_pct': _cobertura_limiar_pct(), 'coberto_dias': _cobertura_coberto_dias()})


# ── Carteira em risco × carteira recuperada (+ dinheiro na mesa) ──
# Plano: docs/comercial/PLANO_MELHORIAS_COMERCIAL.md §4. Réguas acordadas com o João Victor em
# 24/09/2026: inativo a partir do 61º dia (regra comercial) E além do ciclo do cliente; crédito da
# recuperação para QUEM VENDEU, com o dono do cadastro ao lado; venda perdida pelo VALOR MENSAL.
# Motores puros: recuperacao.py (camada a + ponte + placar) e potencial.py (camada b).

def _recup_params():
    """(inativo_dias, perdido_dias) — configuráveis no Admin (defaults 60 e 365)."""
    try:
        ina = int(float(_config_get('recuperacao_inativo_dias', str(recup.INATIVO_DIAS))))
    except (TypeError, ValueError):
        ina = recup.INATIVO_DIAS
    try:
        per = int(float(_config_get('recuperacao_perdido_dias', str(recup.PERDIDO_DIAS))))
    except (TypeError, ValueError):
        per = recup.PERDIDO_DIAS
    return ina, per


def _hoje_ref():
    from datetime import date as _date
    return provider_sql.hoje_analitico() if CONFIG['data_source'] == 'postgres' else _date.today()


def _carregar_compras_dia():
    """[[codcli, 'AAAA-MM-DD', codusur, venda_bruta]] — cliente × vendedor × dia, dos 25 meses
    anteriores até hoje. GLOBAL (o recorte por usuário é feito no endpoint).
    ⚠️ Em blocos de 4 meses: o executeQueries corta em 100 mil linhas EM SILÊNCIO e 24 meses dão
    ~170 mil. Bloco que volta no teto levanta erro em vez de devolver meia base."""
    atual = positivacao.anomes_de(_hoje_ref())
    ini = positivacao.mes_add(atual, -25)
    key = f'multpel:compras_dia:{ini}:{atual}:v1'
    cached = _cache_get(key)
    if cached is not None:
        return cached
    if CONFIG['data_source'] == 'postgres':
        linhas = provider_sql.compras_dia(ini, atual)
    else:
        blocos, a = [], ini
        while a <= atual:
            b = min(positivacao.mes_add(a, 3), atual)
            blocos.append((a, b))
            a = positivacao.mes_add(b, 1)
        queries = {}
        for i, (a, b) in enumerate(blocos):
            f = positivacao.mes_add(b, 1)
            queries[f'b{i}'] = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI], FATURAMENTO_VENDAS[CODUSUR], FATURAMENTO_VENDAS[DTSAIDA],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= DATE({a // 100}, {a % 100}, 1)
        && FATURAMENTO_VENDAS[DTSAIDA] < DATE({f // 100}, {f % 100}, 1)),
    "B", [VENDA BRUTA]
)"""
        res = _executar_dax_paralelo_n(queries, max_workers=3)
        linhas = []
        for k in queries:
            rows = clean_rows(_todas_linhas(res[k]))
            if len(rows) >= 99_999:
                raise RuntimeError(f'compras_dia: bloco {k} voltou no teto de linhas do Power BI')
            linhas += [(r['CODCLI'], str(r['DTSAIDA'])[:10], r['CODUSUR'], r.get('B'))
                       for r in rows if r.get('CODCLI') is not None and r.get('DTSAIDA')
                       and r.get('CODUSUR') is not None and (r.get('B') or 0) > 0]
    cached = [[int(c), str(d)[:10], int(u), round(float(v), 2)] for c, d, u, v in linhas]
    _cache_set(key, cached, 'dax_agregado')
    return cached


_RECUP_MEMO = {'chave': None, 'base': None, 'em': 0.0}


def _recup_base():
    """Histórico indexado + movimentos de cada mês (13 fechados + o corrente), calculados UMA vez
    por hora e por processo — é a parte cara (~9 mil clientes × 14 meses). Os endpoints só agregam
    por escopo em cima disto."""
    import threading
    ina, per = _recup_params()
    compras = _carregar_compras_dia()
    hoje = _hoje_ref()
    atual = positivacao.anomes_de(hoje)
    ref = positivacao.mes_fechado(hoje)
    excl = _clientes_excluidos()
    chave = (len(compras), tuple(compras[-1]) if compras else None, ina, per, atual, len(excl))
    memo = _RECUP_MEMO
    if memo['chave'] == chave and time.time() - memo['em'] < 3600:
        return memo['base']
    lock = memo.setdefault('lock', threading.Lock())
    with lock:
        if memo['chave'] == chave and time.time() - memo['em'] < 3600:
            return memo['base']
        gen = _clientes_genericos()
        hist = recup.indexar([x for x in compras if x[0] not in gen])
        # excluído no Winthor = PERDIDO a partir da data (ver recup.estado_em): sai da lista de
        # risco e, no mês da exclusão, pelo "viraram perdidos" — a ponte segue fechando no zero.
        recup.marcar_excluidos(hist, {c: dt for c, (dt, _u) in excl.items()})
        meses =[positivacao.mes_add(ref, -i) for i in range(12, -1, -1)] + [atual]
        # `hoje`: o mês em curso termina hoje, não no dia 1º do mês seguinte (ver movimento_cliente)
        movs = {am: recup.movimentos(hist, am, ina, per, hoje) for am in meses}
        base = {'hist': hist, 'movs': movs, 'ref': ref, 'atual': atual, 'meses': meses,
                'ina': ina, 'per': per, 'hoje': hoje, 'potencial': {}}
        memo.update(chave=chave, base=base, em=time.time())
        return base


def _recup_potencial(base, am, dono_de, vmap):
    """Camada b (potencial.py) do mês `am`, global — o endpoint soma só os donos do escopo.
    Classe ABC do cliente = Pareto da venda dos 12 meses ANTERIORES ao mês (sem olhar o futuro)."""
    if am in base['potencial']:
        return base['potencial'][am]
    # excluído não é dinheiro na mesa: quem comprou nos 12 meses e foi excluído não vai voltar
    # (e o que só pula de ATIVO para excluído nem passa pelos movimentos, então o `excluir` de
    # baixo não o pega).
    dono_de = _sem_excluidos_ate(dono_de, evol.fim_do_mes(am))
    vm = _carregar_venda_mensal_por_cliente()
    ant = {positivacao.mes_add(am, -i) for i in range(1, 13)}
    venda12, meses_compra = {}, {}
    for c, por_mes in vm.items():
        v = sum(x for m, x in por_mes.items() if m in ant and x > 0)
        n = sum(1 for m, x in por_mes.items() if m in ant and x > 0)
        if v > 0 or (por_mes.get(am) or 0) > 0:
            venda12[c], meses_compra[c] = v, n
    classes = {i['codcli']: i['classe'] for i in
               curva_abc.classificar([{'codcli': c, 'venda': v} for c, v in venda12.items()])}
    linhas = []
    for c, v in venda12.items():
        dono = dono_de.get(c)
        if dono is None:
            continue
        comprou_mes = (vm.get(c, {}).get(am) or 0) > 0
        ticket = (v / meses_compra[c]) if meses_compra[c] else (vm.get(c, {}).get(am) or 0)
        linhas.append({'codcli': c, 'dono': dono, 'classe': classes.get(c, 'C'),
                       'universo': (vmap.get(str(dono)) or {}).get('tipo'),
                       'comprou': comprou_mes, 'ticket': ticket})
    excluir = {c for c, m in base['movs'].get(am, {}).items() if m['fim'] in (recup.RISCO, recup.PERDIDO)}
    out = potencial.gap_positivacao(linhas, excluir)
    base['potencial'][am] = out
    return out


def _recup_escopo():
    """(clientes_da_base|None, vendedores|None, times|None) — RBAC de CADASTRO para a base e o
    conjunto de vendedores/times que o usuário pode ver no placar. None = sem restrição.
    Filtros ?supervisor=/?vendedor= só ESTREITAM (mesmos helpers da Curva ABC)."""
    role = session.get('role')
    vmap = _carregar_vendedores_map()
    sup_f = _abc_supervisores_filtro()
    vend_f = _abc_vendedor_filtro()
    carteira = _carteira_no_escopo()
    if role in ('admin', 'viewer') and not sup_f and not vend_f:
        return None, None, None
    if sup_f:
        carteira = [c for c in carteira if c.get('codsupervisor') in set(sup_f)]
    if vend_f:
        carteira = [c for c in carteira if c.get('codusur') == vend_f]
    base_cli = {c['codcli'] for c in carteira if c.get('codcli') is not None}
    if role == 'vendedor' and session.get('codusur') is not None:
        return base_cli, set(_meus_codusur()), set()
    if vend_f:
        return base_cli, {vend_f}, set()
    times = set(sup_f) if sup_f else set(_session_supervisores())
    vends = set()
    for k, v in vmap.items():
        try:
            if int(v.get('codsupervisor')) in times:
                vends.add(int(k))
        except (TypeError, ValueError):
            continue
    return base_cli, vends, times


def _recup_mes_arg(base):
    try:
        m = int(request.args.get('mes', base['ref']))
    except (TypeError, ValueError):
        m = base['ref']
    return m if m in base['movs'] else base['ref']


def _recup_periodo_arg(base):
    """(periodo|None, [meses]) da tela: `?periodo=` (mes_atual, 3m, 6m, ano) ou o mês único de sempre."""
    p = request.args.get('periodo')
    meses = recup.meses_do_periodo(p, base['ref'], base['atual'])
    if meses and all(m in base['movs'] for m in meses):
        return p, meses
    return None, [_recup_mes_arg(base)]


def _recup_mapas():
    """dono_de {codcli: codusur do cadastro}, time_de {codusur: codsupervisor}, nomes."""
    from datetime import date as _date
    carteira = _carregar_carteira_full()
    vmap = _carregar_vendedores_map()
    smap = _carregar_supervisores_map()
    # Com os excluídos, para atribuir ao dono os meses ANTERIORES à exclusão (a tela navega por
    # `?mes=`). Depois da data eles são PERDIDOS (recup.estado_em) e não contam no risco.
    dono_de = _dono_em(_date.min, {c['codcli']: c.get('codusur') for c in carteira
                                   if c.get('codcli') is not None})
    time_de = {}
    for k, v in vmap.items():
        try:
            time_de[int(k)] = int(v.get('codsupervisor')) if v.get('codsupervisor') is not None else None
        except (TypeError, ValueError):
            continue
    return carteira, vmap, smap, dono_de, time_de


@app.route('/recuperacao')
@login_required
def recuperacao_page():
    return send_from_directory('.', 'recuperacao.html')


@app.route('/api/recuperacao')
@login_required
def api_recuperacao():
    """Ponte do mês + cards + placar Time/RCA + série 12m, no escopo do usuário."""
    base = _recup_base()
    periodo, meses_per = _recup_periodo_arg(base)
    am = meses_per[-1]
    # v2 (29/09/2026): a resposta ganhou o SALDO (cards + placar). Sem subir a versão, a produção
    # serviu a resposta antiga do cache por até 1 h depois do deploy e a tela mostrou saldo 0.
    # v3 (05/10/2026): placar ganhou rec_perdido_da_base e rec_por_outros.
    # v4 (06/10/2026): o saldo INVERTEU o sinal (recuperados − entraram, positivo = bom).
    # v5 (21/10/2026): excluído no Winthor vira perdido na data da exclusão.
    # v6 (06/11/2026): saldo com os da base perdida, mês em curso até hoje, período.
    key = cache_key_for_user('recuperacao:resumo:v6', {
        'mes': am, 'per': periodo or '', 'sup': request.args.get('supervisor', ''), 'vend': request.args.get('vendedor', ''),
        'p': f"{base['ina']}:{base['per']}:{base['atual']}"})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    carteira, vmap, smap, dono_de, time_de = _recup_mapas()
    base_cli, vends, times = _recup_escopo()
    ponte = recup.somar_pontes([recup.ponte_de(base['movs'][m], m, base_cli) for m in meses_per])
    serie = [recup.ponte_de(base['movs'][m], m, base_cli)
             for m in base['meses'] if m != base['atual']][-12:]
    m2 = positivacao.mes_add(am, -2)
    ficou = recup.ficou_de(base['hist'], base['movs'][m2], m2, base_cli) if m2 in base['movs'] else None

    pl = recup.somar_placares([recup.placar_de(base['movs'][m], dono_de, time_de) for m in meses_per])
    # Posição: a do fim do período. No mês em curso vale o último mês FECHADO: com o mês mal começado
    # quase ninguém comprou e todo mundo parece abaixo da referência (06/11/2026: R$ 1,23 mi contra
    # R$ 388 mil de outubro), o mesmo vício de medir um mês que ainda não acabou.
    pot = _recup_potencial(base, base['ref'] if am == base['atual'] else am, dono_de, vmap)
    # eventos × clientes: num período o mesmo cliente pode voltar mais de uma vez
    distintos = {c for m in meses_per for c, x in base['movs'][m].items()
                 if x['recuperado'] and (base_cli is None or c in base_cli)}

    def _ok_rca(u):
        return vends is None or u in vends

    def _ok_time(t):
        return times is None or t in times

    rcas = []
    for u, s in pl['rcas'].items():
        if u is None or not _ok_rca(u):
            continue
        v = vmap.get(str(u)) or {}
        rcas.append({'codusur': u, 'nome': v.get('nome') or f'RCA {u}', 'codsupervisor': time_de.get(u),
                     'potencial_positivacao': (pot['por_rca'].get(u) or {}).get('gap', 0.0), **s})
    rcas.sort(key=lambda r: -r['valor_em_risco'])
    times_out = []
    for t, s in pl['times'].items():
        # "Sem time" (cliente em código fictício/sem supervisor) só para quem vê a empresa inteira:
        # sem essa linha a soma dos saldos dos times não fecha com a empresa (29/09: 169 × 219).
        if (t is None and times is not None) or (t is not None and not _ok_time(t)):
            continue
        gap_t = sum((pot['por_rca'].get(u) or {}).get('gap', 0.0) for u, tt in time_de.items() if tt == t)
        times_out.append({'codsupervisor': t, 'nome': ('Sem time (código fictício/sem supervisor)' if t is None
                          else (smap.get(str(t)) or {}).get('nome') or f'Time {t}'),
                          'potencial_positivacao': round(gap_t, 2), **s})
    # "Sem time" (código fictício/sem supervisor) vai para o FIM: não é um time a cobrar
    times_out.sort(key=lambda r: (r['codsupervisor'] is None, -r['valor_em_risco']))

    if base_cli is None and vends is None:
        camada_b = pot['total']
    else:
        donos = {dono_de.get(c) for c in (base_cli or ())}
        camada_b = round(sum(r['gap'] for u, r in pot['por_rca'].items() if u in donos), 2)

    resp = {
        'ok': True, 'mes': am, 'mes_fechado': base['ref'], 'mes_atual': base['atual'],
        'parcial': am == base['atual'], 'meses': base['meses'], 'hoje': base['hoje'].isoformat(),
        'periodo': periodo, 'periodo_meses': meses_per, 'periodos': list(recup.PERIODOS.items()),   # lista: o JSON ordena chaves
        'regua': {'inativo_dias': base['ina'], 'perdido_dias': base['per'],
                  'erp_inativo_dias': recup.ERP_INATIVO_DIAS,
                  'potencial_percentil': potencial.PERCENTIL_REF},
        'ponte': ponte,
        'cards': {
            'em_risco_clientes': ponte['clientes']['risco_fim'],
            'em_risco_valor_mensal': ponte['valor_mensal']['risco_fim'],
            'venda_recuperada': ponte['venda_recuperada'],
            'recuperados': ponte['clientes']['recuperados'] + ponte['clientes']['resgatados_perdidos'],
            'clientes_recuperados': len(distintos),
            'dinheiro_na_mesa': round(ponte['valor_mensal']['risco_fim'] + camada_b, 2),
            # saldo de recuperação: todos os recuperados (risco + perdida) − entraram (> 0 = melhorou)
            'saldo': (ponte['clientes']['recuperados'] + ponte['clientes']['resgatados_perdidos']
                      - ponte['clientes']['entraram']),
            'saldo_valor': round(ponte['valor_mensal']['recuperados'] + ponte['valor_mensal']['resgatados_perdidos']
                                 - ponte['valor_mensal']['entraram'], 2),
            'camada_a_risco': ponte['valor_mensal']['risco_fim'],
            'camada_b_positivacao': camada_b,
            'ficou': ficou,
        },
        'times': times_out, 'rcas': rcas, 'serie': serie,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _recup_linhas(tipo):
    """Linhas das listas (em risco HOJE / recuperados no mês), no escopo, com cadastro."""
    base = _recup_base()
    carteira, vmap, smap, dono_de, time_de = _recup_mapas()
    base_cli, vends, _times = _recup_escopo()
    cad = {c['codcli']: c for c in carteira if c.get('codcli') is not None}

    def _nome(u):
        if u in CODIGOS_FICTICIOS:
            return f'código fictício {u}'          # 999 transferência, 34 prospecção… (fora do vmap)
        return (vmap.get(str(u)) or {}).get('nome') or (f'RCA {u}' if u is not None else '—')

    def _cadastro(c):
        k = cad.get(c) or {}
        return {'cliente': k.get('cliente') or f'Cliente #{c}', 'cidade': k.get('cidade'),
                'uf': k.get('uf'), 'telefone': k.get('telefone'), 'dono': dono_de.get(c),
                'dono_nome': _nome(dono_de.get(c)), 'time': k.get('time')}

    if tipo == 'risco':
        hist = base['hist'] if base_cli is None else {c: h for c, h in base['hist'].items() if c in base_cli}
        from datetime import timedelta as _td
        rows = recup.em_risco_em(hist, base['hoje'] + _td(days=1), base['ina'], base['per'])
        return base, [{**r, **_cadastro(r['codcli'])} for r in rows]
    _p, meses_per = _recup_periodo_arg(base)
    rows = []
    for r in recup.juntar_recuperados([recup.recuperados_de(base['movs'][m], dono_de) for m in meses_per]):
        c = r['codcli']
        if base_cli is not None and c not in base_cli and not (set(r['vendedores']) & (vends or set())):
            continue
        rows.append({**r, **_cadastro(c), 'vendedores_nomes': [_nome(u) for u in r['vendedores']]})
    return base, rows


def _recup_com_plano(rows, filtro=None):
    """Anexa o plano de ação (selo) a TODAS as linhas e aplica o filtro de plano — no servidor, antes
    do corte de 300 linhas da lista (06/10/2026, Gabriel: "o supervisor precisa saber quais clientes
    precisam ser transferidos"). Filtrar só na tela esconderia, em silêncio, os clientes marcados
    depois da 300ª linha.
    `filtro`: 'sem' (sem plano atual) · 'com' (qualquer plano) · código do ÚLTIMO status
    (`transferir`, `retorno_agendado`…). Valor desconhecido = sem filtro (não esvazia a lista)."""
    resumos = _plano_resumos_codclis([r['codcli'] for r in rows])
    vazio = plano.resumo([], _hoje_ref())
    out = [{**r, 'plano': resumos.get(r['codcli']) or vazio} for r in rows]
    if filtro == 'sem':
        return [r for r in out if not r['plano']['n']]
    if filtro == 'com':
        return [r for r in out if r['plano']['n']]
    if filtro in plano.ROTULO:
        return [r for r in out if (r['plano']['ultimo'] or {}).get('status') == filtro]
    return out


@app.route('/api/recuperacao/listas')
@login_required
def api_recuperacao_listas():
    tipo = 'recuperados' if request.args.get('tipo') == 'recuperados' else 'risco'
    base, rows = _recup_linhas(tipo)
    try:
        limit = max(1, min(int(request.args.get('limit', 300)), 2000))
    except (TypeError, ValueError):
        limit = 300
    rows = _recup_com_plano(rows, request.args.get('plano'))
    periodo, meses_per = _recup_periodo_arg(base)
    return jsonify({'ok': True, 'tipo': tipo, 'total': len(rows), 'rows': rows[:limit],
                    'plano': request.args.get('plano') or '',
                    'mes': meses_per[-1], 'periodo': periodo, 'periodo_meses': meses_per,
                    'hoje': base['hoje'].isoformat()})


@app.route('/api/recuperacao/listas/csv')
@login_required
def api_recuperacao_listas_csv():
    tipo = 'recuperados' if request.args.get('tipo') == 'recuperados' else 'risco'
    base, rows = _recup_linhas(tipo)
    filtro = request.args.get('plano')
    rows = _recup_com_plano(rows, filtro)           # o CSV sai com o MESMO filtro da tela

    def _plano_cols(r):
        u = (r.get('plano') or {}).get('ultimo') or {}
        return [u.get('rotulo') or '', u.get('data_acao') or '']
    if tipo == 'risco':
        cab = ['CodCli', 'Cliente', 'Cidade', 'UF', 'Telefone', 'Dono (cadastro)', 'Time', 'Última compra',
               'Dias sem comprar', 'Ciclo (dias)', 'Valor mensal', 'Inativo no ERP (91+)',
               'Chance de voltar no mês', 'Prioridade (valor × chance)', 'Plano (último)', 'Data do plano']
        campos = lambda r: [r['codcli'], r['cliente'], r.get('cidade'), r.get('uf'), r.get('telefone'),
                            r['dono_nome'], r.get('time'), r['ultima_compra'], r['dias'], r.get('ciclo'),
                            r['valor_mensal'], 'sim' if r['inativo_erp'] else 'não',
                            f"{r['chance_volta'] * 100:.1f}%".replace('.', ','), r['prioridade'],
                            *_plano_cols(r)]
        nome = f"carteira_em_risco_{base['hoje'].isoformat()}{'_' + filtro if filtro else ''}.csv"
    else:
        cab = ['CodCli', 'Cliente', 'Cidade', 'UF', 'Dono (cadastro)', 'Quem vendeu', 'De outra base',
               'Voltou de', 'Dias parado', 'Valor mensal', 'Recuperações', 'Venda no período', 'Plano (último)', 'Data do plano']
        campos = lambda r: [r['codcli'], r['cliente'], r.get('cidade'), r.get('uf'), r['dono_nome'],
                            ', '.join(r['vendedores_nomes']), 'sim' if r['de_outra_base'] else 'não',
                            r['recuperado_de'], r['dias_parado'], r['valor_mensal'], r.get('vezes', 1), r['venda_mes'],
                            *_plano_cols(r)]
        _per, _ms = _recup_periodo_arg(base)
        nome = f"recuperados_{_per or _ms[-1]}{'_' + filtro if filtro else ''}.csv"

    def gerar():
        yield CSV_PREAMBULO + _csv_linha(cab)
        for r in rows:
            yield _csv_linha(campos(r))
    return Response(stream_with_context(gerar()), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': _content_disposition(nome)})


@app.route('/api/admin/config/recuperacao', methods=['GET'])
@admin_required
def api_admin_config_recuperacao_get():
    ina, per = _recup_params()
    return jsonify({'ok': True, 'inativo_dias': ina, 'perdido_dias': per})


@app.route('/api/admin/config/recuperacao', methods=['PUT'])
@admin_required
def api_admin_config_recuperacao_set():
    data = request.get_json() or {}
    ina, per = _recup_params()
    try:
        ina = int(data.get('inativo_dias', ina))
        per = int(data.get('perdido_dias', per))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'valores inválidos'}), 400
    if not (30 <= ina <= 180) or not (ina < per <= 730):
        return jsonify({'ok': False, 'error': 'inativo entre 30 e 180 dias; perdido acima do inativo e até 730'}), 400
    _config_set('recuperacao_inativo_dias', ina)
    _config_set('recuperacao_perdido_dias', per)
    _RECUP_MEMO.update(chave=None, base=None, em=0.0)
    return jsonify({'ok': True, 'inativo_dias': ina, 'perdido_dias': per})




# ──────────────────────────────────────────────────────────────────────
# Vendedores + Cockpit individual (Onda C)
# RBAC: aplicar_rbac_dax() nas queries + pode_acessar_vendedor() em endpoints com <codusur>.
# YoY: medida pronta [Crescimento Ano a Ano Receita Liquida] retorna NULL quando dentro
# de SUMMARIZECOLUMNS por CODUSUR (validado no REPL 2026-05-23). Usamos FALLBACK manual:
# 2 queries paralelas (12m atual + 12m anterior) → cálculo Python (atual-ant)/ant.
# ──────────────────────────────────────────────────────────────────────


@app.route('/vendedores')
@login_required
def vendedores_page():
    if session.get('role') == 'vendedor':
        return redirect(f"/vendedor/{session.get('codusur')}")
    return send_from_directory('.', 'vendedores.html')


@app.route('/vendedor/<int:codusur>')
@login_required
def vendedor_page(codusur):
    if not pode_acessar_vendedor(codusur):
        # UX amigável pra vendedor que errou URL: redirect pro próprio
        if session.get('role') == 'vendedor' and session.get('codusur'):
            return redirect(f"/vendedor/{session.get('codusur')}")
        return Response('Sem permissão pra ver este vendedor', status=403, mimetype='text/plain')
    return send_from_directory('.', 'vendedor.html')


# Códigos que não são pessoa: cliente cadastrado neles e atendido por um RCA é cadastro a
# transferir, não "cliente de colega". 34 = PROSPECÇÃO (fora de VENDEDORES_TECNICOS porque
# aparece nas listas de vendedor).
CODIGOS_FICTICIOS = set(VENDEDORES_TECNICOS) | {34}


def _carregar_atendimentos_rca(anomes_ini, anomes_fim):
    """{anomes: {codusur: {codcli: {'d1', 'skus', 'deptos', 'marcas', 'peds'}}}} — quem vendeu
    para quem (régua de VENDA). GLOBAL (sem RBAC): alimenta o placar de positivação e as taxas de
    mix/cross/marca/frequência de todos os RCAs. ~4 mil linhas/mês. `d1` (1ª venda do mês) serve
    à regra comercial dos 60 dias (cliente liberado)."""
    key = f'multpel:atendimentos_rca:{anomes_ini}:{anomes_fim}:v3'
    cached = _cache_get(key)
    if cached is None:
        if CONFIG['data_source'] == 'postgres':
            linhas = provider_sql.atendimentos_rca(anomes_ini, anomes_fim)
        else:
            a0, a1 = anomes_ini, positivacao.mes_add(anomes_fim, 1)
            q = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODUSUR], FATURAMENTO_VENDAS[CODCLI], CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= DATE({a0 // 100}, {a0 % 100}, 1)
        && FATURAMENTO_VENDAS[DTSAIDA] < DATE({a1 // 100}, {a1 % 100}, 1)),
    "Bruta", [VENDA BRUTA],
    "D1", MIN(FATURAMENTO_VENDAS[DTSAIDA]),
    "SKUs", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODPROD]),
    "Deptos", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODEPTO]),
    "Marcas", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODMARCA]),
    "Peds", DISTINCTCOUNT(FATURAMENTO_VENDAS[NUMPED])
)"""
            rows = clean_rows(_todas_linhas(retry_dax(execute_dax)(get_token_cached(), q)))
            linhas = [(r['CODUSUR'], r['CODCLI'], r['AnoMes'], r.get('D1'), r.get('SKUs'),
                       r.get('Deptos'), r.get('Marcas'), r.get('Peds')) for r in rows
                      if r.get('CODUSUR') is not None and r.get('CODCLI') is not None
                      and r.get('AnoMes') is not None and (r.get('Bruta') or 0) > 0]
        cached = [[int(u), int(c), int(am), str(d1)[:10] if d1 else None,
                   int(sk or 0), int(de or 0), int(ma or 0), int(pe or 0)]
                  for u, c, am, d1, sk, de, ma, pe in linhas]
        _cache_set(key, cached, 'dax_agregado')
    from datetime import date as _date
    out = {}
    for u, c, am, d1, sk, de, ma, pe in cached:
        out.setdefault(am, {}).setdefault(u, {})[c] = {
            'd1': _date.fromisoformat(d1) if d1 else None,
            'skus': sk, 'deptos': de, 'marcas': ma, 'peds': pe}
    return out


def _carregar_ultima_compra_antes(anomes):
    """{codcli: date} — última compra de cada cliente ANTES do mês `anomes` (janela de 24m).
    Serve à regra comercial dos 60 dias (positivacao.liberados_no_mes). ~8 mil linhas."""
    key = f'multpel:ultima_compra_antes:{anomes}:v1'
    cached = _cache_get(key)
    if cached is None:
        if CONFIG['data_source'] == 'postgres':
            pares = provider_sql.ultima_compra_antes(anomes)
        else:
            a0 = positivacao.mes_add(anomes, -24)
            q = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= DATE({a0 // 100}, {a0 % 100}, 1)
        && FATURAMENTO_VENDAS[DTSAIDA] < DATE({anomes // 100}, {anomes % 100}, 1)),
    "Ult", MAX(FATURAMENTO_VENDAS[DTSAIDA])
)"""
            rows = clean_rows(_todas_linhas(retry_dax(execute_dax)(get_token_cached(), q)))
            pares = [(r['CODCLI'], r.get('Ult')) for r in rows if r.get('CODCLI') is not None]
        cached = [[int(c), str(d)[:10]] for c, d in pares if d]
        _cache_set(key, cached, 'dax_agregado')
    from datetime import date as _date
    return {c: _date.fromisoformat(d) for c, d in cached}


def _positivacao_insumos():
    """Base ativa, atendidos e dono de cada cliente no último mês FECHADO — insumo comum da
    positivação (Vendedores) e da Performance Comercial."""
    from datetime import date as _date
    hoje = provider_sql.hoje_analitico() if CONFIG['data_source'] == 'postgres' else _date.today()
    ref = positivacao.mes_fechado(hoje)
    codusur_de = _dono_em(evol.fim_do_mes(ref), {c['codcli']: c.get('codusur') for c in _carregar_carteira_full()
                                                if c.get('codcli') is not None})
    bases = positivacao.base_ativa(_carregar_venda_mensal_por_cliente(), codusur_de, ref)
    atend = _carregar_atendimentos_rca(positivacao.mes_add(ref, -2), ref)
    mes = atend.get(ref, {})
    return {'ref': ref, 'codusur_de': codusur_de, 'bases': bases, 'atend': atend, 'mes': mes,
            'atendidos': {u: set(cs) for u, cs in mes.items()}}




def _cobertura_mes_fechado():
    """A RÉGUA ÚNICA de cobertura no último dia do MÊS FECHADO — a mesma conta do Gerencial
    (`cobertura.cobertura_por_dono`), só que na data do fim do mês. Insumo de Performance e
    Vendedores: as duas telas leem daqui, então não há como divergirem entre si.
    Última compra de QUALQUER vendedor até o fim do mês = `_carregar_ultima_compra_antes(mês+1)`
    (já existe no Power BI e no espelho postgres); dono = cadastro (CODUSUR1)."""
    import calendar
    from datetime import date as _date
    hoje = provider_sql.hoje_analitico() if CONFIG['data_source'] == 'postgres' else _date.today()
    ref = positivacao.mes_fechado(hoje)
    fim = _date(ref // 100, ref % 100, calendar.monthrange(ref // 100, ref % 100)[1])
    dono_de = _dono_em(fim, {c['codcli']: c.get('codusur') for c in _carregar_carteira_full()
                             if c.get('codcli') is not None})
    ultima = _carregar_ultima_compra_antes(positivacao.mes_add(ref, 1))
    return {'ref': ref, 'fim': fim, 'dono_de': dono_de, 'ultima': ultima,
            'por_dono': cob.cobertura_por_dono(ultima, dono_de, fim)}


def _positivacao_rcas():
    """Placar de positivação por RCA no último mês FECHADO (ver positivacao.py).
    Base = carteira de CADASTRO (a carteira global já traz o CODUSUR1) com compra em 12m, pelo
    cache de venda mensal por cliente; atendidos = 1 query leve (RCA × cliente × mês, 3 meses —
    os 2 anteriores só servem pra saber quais RCAs estão ATIVOS). Devolve (anomes_ref, placar)."""
    ins = _positivacao_insumos()
    ref, codusur_de, bases, atend, mes = ins['ref'], ins['codusur_de'], ins['bases'], ins['atend'], ins['mes']
    vmap = _carregar_vendedores_map()
    ativos = {u for por_rca in atend.values() for u in por_rca
              if str(u) in vmap and (vmap.get(str(u)) or {}).get('bloqueio') != 'S'}
    primeira = {u: {c: m['d1'] for c, m in cs.items() if m['d1']} for u, cs in mes.items()}
    liberados = positivacao.liberados_no_mes(primeira, _carregar_ultima_compra_antes(ref))
    atendidos = {u: set(cs) for u, cs in mes.items()}
    placar = positivacao.positivacao_por_rca(bases, atendidos, codusur_de,
                                             CODIGOS_FICTICIOS, ativos, liberados)
    # Régua ÚNICA (João, 29/09/2026): a "cobertura da base" desta tela passa a ser a mesma do
    # Gerencial e da Performance — % da carteira ativa positivada em 60 d por QUALQUER vendedor,
    # no fim do mês fechado. "Fora da base" e alcance seguem informativos (atendidos POR ELE).
    for u, c in _cobertura_mes_fechado()['por_dono'].items():
        pl = placar.setdefault(u, {'fora_base': 0, 'fora_por_tipo': {t: 0 for t in positivacao.TIPOS_DONO},
                                   'atendidos': 0})
        pl['base_ativa'], pl['cobertos'], pl['cobertura'] = c['base'], c['positivados'], c['pct']
        pl['amostra_pequena'] = c['pct'] is None
        pl['alcance'] = None if c['pct'] is None else (pl.get('atendidos') or 0) / c['base']
    for u, t in positivacao.taxas_atendimento(mes).items():   # item 4: mix/cross/marca/frequência
        placar.setdefault(u, {}).update(t)
    return ref, placar


def _montar_ranking_vendedores(atual, anterior_idx, metricas_idx, key):
    """Monta a lista de vendedores (KPIs+YoY+rank) a partir dos 3 conjuntos + a positivação
    de cadastro. Compartilhado pelos caminhos DAX e postgres."""
    vmap = _carregar_vendedores_map()
    ref_pos, pos_idx = _positivacao_rcas()

    out = []
    for r in atual:
        cu = r.get('CODUSUR')
        if cu is None or cu in VENDEDORES_TECNICOS:
            continue
        v_meta = vmap.get(str(cu))
        if not v_meta:
            continue  # vendedor sem cadastro em PCUSUARI ou bloqueado pelos técnicos
        if v_meta.get('bloqueio') == 'S':
            continue
        venda_atual = r.get('VendaLiq') or 0
        venda_ant = (anterior_idx.get(cu, {}).get('VendaLiqAnt')) or 0
        yoy = None
        if venda_ant > 0:
            yoy = (venda_atual - venda_ant) / venda_ant
        m = metricas_idx.get(cu, {})
        clientes_12m = m.get('ClientesUnicos') or 0
        # Positivação = COBERTURA DA BASE: base ativa de cadastro atendida por ele no mês
        # fechado (positivacao.py). ⚠️ A medida [TAXA POSITIVACAO CLIENTE] do BI NÃO serve
        # (denominador ~43 mil num mês) e a conta do Patch L (clientes de VENDA 12m ÷ cadastro
        # INTEIRO) misturava universos: 37 de 97 RCAs passavam de 100%. None = base < 5.
        pos = pos_idx.get(cu) or {}
        out.append({
            'codusur':          cu,
            'nome':             v_meta.get('nome'),
            'tipo':             v_meta.get('tipo'),
            'codsupervisor':    v_meta.get('codsupervisor'),
            'cidade':           v_meta.get('cidade'),
            'estado':           v_meta.get('estado'),
            'venda_liq':        venda_atual,
            'lucro':            r.get('LucroTotal') or 0,
            'venda_anterior':   venda_ant,
            'ticket_medio':     m.get('TicketMedio') or 0,
            'taxa_positivacao': pos.get('cobertura'),
            'base_ativa':       pos.get('base_ativa', 0),
            'base_coberta':     pos.get('cobertos', 0),
            'fora_base':        pos.get('fora_base', 0),
            'fora_base_tipo':   pos.get('fora_por_tipo') or {t: 0 for t in positivacao.TIPOS_DONO},
            'alcance':          pos.get('alcance'),
            'mix_medio':        pos.get('mix'),
            'cross_medio':      pos.get('cross'),
            'marca_medio':      pos.get('marca'),
            'freq_media':       pos.get('frequencia'),
            'positivacao_amostra_pequena': pos.get('amostra_pequena', True),
            'positivacao_mes':  ref_pos,
            'clientes_unicos':  clientes_12m,
            'yoy_receita':      yoy,
        })

    out.sort(key=lambda v: v['lucro'] or 0, reverse=True)
    for idx, v in enumerate(out, start=1):
        v['rank'] = idx

    _cache_set(key, out, 'dax_agregado')
    return out


def _carregar_ranking_vendedores(role=None, codusur=None, codsupervisor=None, periodo='12m'):
    """Roda 3 queries DAX em paralelo (vendas 12m atual + vendas 12m anterior + metricas),
    monta lista de vendedores com KPIs+YoY+rank. Cache 1h (chave inclui RBAC do user).
    Filtra técnicos e BLOQUEIO='S'. Não aplica filtros do request — quem faz é o endpoint.

    Args opcionais permitem chamar fora de request context (ex: prewarm). Se omitidos,
    lê de session (compatibilidade com chamadas dos endpoints existentes)."""
    if role is None and codusur is None and codsupervisor is None:
        role = session.get('role')
        codusur = session.get('codusur')
        rbac_sups = _session_supervisores()
    else:
        rbac_sups = _como_lista_supervisores(codsupervisor)

    key = ':'.join([
        'multpel', 'vendedores:ranking:v4',  # v4: base sem os excluídos (21/10/2026); v3: cobertura = régua única (29/09/2026); v2: régua de cadastro
        f"role={role or 'anon'}",
        f"usur={codusur if codusur is not None else '-'}",
        f"supv={','.join(str(s) for s in rbac_sups) if rbac_sups else '-'}",
    ] + ([f"periodo={periodo}"] if periodo != '12m' else []))
    cached = _cache_get(key)
    if cached:
        return cached

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        dados = provider_sql.ranking_vendedores_dados(
            {'role': role, 'codusur': codusur, 'supervisores': rbac_sups}, periodo)
        return _montar_ranking_vendedores(*dados, key)

    if role == 'admin':
        rbac = ''
    elif codusur is not None:
        rbac = f"FATURAMENTO_VENDAS[CODUSUR] = {int(codusur)}"
    elif rbac_sups:
        rbac = _frag_supervisores('FATURAMENTO_VENDAS', rbac_sups)
    else:
        rbac = ''
    rbac_frag = f" && {rbac}" if rbac else ""

    # Patch L.2: usar janela de 365 dias EXATA (não EDATE) pra YoY bater com o BI do cliente.
    # Cliente reportou YoY 8,85% pro JOSE JUNIOR; com EDATE(-12) dava 7,67%; com 365 dias dá ~8,72%.
    queries = {
        'vendas_atual': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODUSUR],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - 365{rbac_frag}),
    "VendaLiq",  [VENDA LIQUIDA],
    "LucroTotal",[LUCRO TOTAL]
)""",
        'vendas_anterior': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODUSUR],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - 730
        && FATURAMENTO_VENDAS[DTSAIDA] < TODAY() - 365{rbac_frag}),
    "VendaLiqAnt", [VENDA LIQUIDA]
)""",
        'metricas': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODUSUR],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - 365{rbac_frag}),
    "TicketMedio",     [TICKET MEDIO],
    "ClientesUnicos",  DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI])
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=3)

    atual = clean_rows(_todas_linhas(resultados['vendas_atual']))
    anterior_idx = {r['CODUSUR']: r for r in clean_rows(_todas_linhas(resultados['vendas_anterior'])) if r.get('CODUSUR') is not None}
    metricas_idx = {r['CODUSUR']: r for r in clean_rows(_todas_linhas(resultados['metricas'])) if r.get('CODUSUR') is not None}
    return _montar_ranking_vendedores(atual, anterior_idx, metricas_idx, key)


@app.route('/api/vendedores')
@login_required
def api_vendedores():
    if session.get('role') == 'vendedor':
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403

    filtrados, periodo = _vendedores_filtrados()
    return jsonify({'ok': True, 'total': len(filtrados), 'vendedores': filtrados, 'periodo': periodo})


def _vendedores_filtrados():
    """(ranking filtrado, período) pelos filtros da tela Vendedores — a tela e o PDF usam a mesma lista.
    ?codusur= = um vendedor exato (a lista de vendedores da tela; a busca por texto "1" pegava 1, 14, 15…)."""
    tipovend = request.args.get('tipovend', 'R')
    incluir_internos = request.args.get('incluir_internos', 'false').lower() == 'true'
    supervisor = request.args.get('supervisor')
    uf = request.args.get('uf')
    busca = (request.args.get('busca') or '').strip().lower()
    periodo = _periodo_req('12m')
    try:
        so_um = int(request.args.get('codusur')) if request.args.get('codusur') else None
    except ValueError:
        so_um = None

    vendedores = _carregar_ranking_vendedores(periodo=periodo)

    filtrados = vendedores
    if so_um is not None:
        filtrados = [v for v in filtrados if v.get('codusur') == so_um]
    if not incluir_internos and tipovend:
        filtrados = [v for v in filtrados if v.get('tipo') == tipovend]
    elif incluir_internos and tipovend:
        # Mostrar tipovend principal + 'I' (internos)
        filtrados = [v for v in filtrados if v.get('tipo') in (tipovend, 'I')]
    if supervisor:
        # Aceita 1 ou múltiplos supervisores (CSV: "18" ou "18,19")
        sup_ids = set()
        for parte in str(supervisor).split(','):
            parte = parte.strip()
            if parte:
                try:
                    sup_ids.add(int(parte))
                except ValueError:
                    pass
        if sup_ids:
            filtrados = [v for v in filtrados if v.get('codsupervisor') in sup_ids]
    if uf:
        filtrados = [v for v in filtrados if (v.get('estado') or '') == uf]
    if busca:
        filtrados = [v for v in filtrados
                     if busca in (v.get('nome') or '').lower()
                     or busca in str(v.get('codusur') or '')]
    return filtrados, periodo


@app.route('/api/vendedores/pdf')
@login_required
def api_vendedores_pdf():
    """PDF da tela Vendedores com os mesmos filtros. Um vendedor só: inclui a venda e os clientes mês a mês."""
    import unicodedata
    from datetime import date
    if session.get('role') == 'vendedor':
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    filtrados, periodo = _vendedores_filtrados()
    serie = None
    if len(filtrados) == 1 and CONFIG['data_source'] == 'postgres':
        d0, d1 = provider_sql.periodo_sql(_periodo_serie(periodo))
        serie = provider_sql.serie_positivacao(_rbac_sql(), d0, d1, codusur=filtrados[0]['codusur'])
    d0, d1 = provider_sql.periodo_sql(periodo)
    pdf = _gerar_pdf_vendedores(filtrados, f"{d0.strftime('%d/%m/%Y')} a {d1.strftime('%d/%m/%Y')}", serie)
    nome = (filtrados[0].get('nome') if len(filtrados) == 1 else 'equipe') or 'equipe'
    arq = re.sub(r'[^A-Za-z0-9]+', '-', unicodedata.normalize('NFKD', nome).encode('ascii', 'ignore').decode()).strip('-')
    return Response(pdf, mimetype='application/pdf', headers={
        'Content-Disposition': f'attachment; filename="vendedores-{arq or "equipe"}-{date.today().isoformat()}.pdf"'})


def _tabela_por_divisao():
    """Vendedor × divisão (Ácidos, Águas…) com os MESMOS filtros e a mesma lista do ranking (Sollis 15/12/2026).
    Colunas = divisões com venda no período, da maior para a menor."""
    filtrados, periodo = _vendedores_filtrados()
    linhas, tot = {}, {}
    if filtrados and CONFIG['data_source'] == 'postgres':
        for cu, cd, v in provider_sql.vendedores_por_divisao(_rbac_sql(), periodo, [x['codusur'] for x in filtrados]):
            cod = 'null' if cd is None else str(cd)
            linhas.setdefault(cu, {})[cod] = round(v, 2)
            tot[cod] = tot.get(cod, 0) + v
    nomes = _carregar_deptos_map()['deptos'] if tot else {}
    total = sum(tot.values())
    divisoes = [{'codepto': c, 'nome': nomes.get(c) or ('Sem divisão' if c == 'null' else f'Divisão {c}'),
                 'venda': round(v, 2), 'share': v / total if total else 0}
                for c, v in sorted(tot.items(), key=lambda x: -x[1])]
    vend = [{'codusur': x['codusur'], 'nome': x.get('nome') or f"Vendedor {x['codusur']}", 'por': linhas.get(x['codusur'], {}),
             'venda': round(sum(linhas.get(x['codusur'], {}).values()), 2)} for x in filtrados]
    vend.sort(key=lambda x: (-x['venda'], x['nome']))
    d0, d1 = provider_sql.periodo_sql(periodo)
    return {'divisoes': divisoes, 'vendedores': vend, 'total': round(total, 2), 'de': d0.isoformat(), 'ate': d1.isoformat()}


@app.route('/api/vendedores/divisoes')
@login_required
def api_vendedores_divisoes():
    if session.get('role') == 'vendedor':
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    return jsonify({'ok': True, **_tabela_por_divisao()})


@app.route('/api/vendedores/divisoes/clientes')
@login_required
def api_vendedores_divisoes_clientes():
    """Clientes de um valor da tabela. ?vendedor= (vazio = todos os da tela) &divisao= (vazio = todas)."""
    if session.get('role') == 'vendedor':
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    filtrados, periodo = _vendedores_filtrados()
    vend, div = request.args.get('vendedor') or None, request.args.get('divisao') or None
    cods = [x['codusur'] for x in filtrados if vend is None or str(x['codusur']) == vend]
    if div is not None and div != 'null' and not div.isdigit():
        return jsonify({'ok': False, 'error': 'Divisão inválida'}), 400
    cli = provider_sql.clientes_da_divisao(_rbac_sql(), periodo, cods, div) if cods else []
    return jsonify({'ok': True, 'clientes': cli, 'total': round(sum(c['venda'] for c in cli), 2)})


@app.route('/api/vendedores/divisoes/pdf')
@login_required
def api_vendedores_divisoes_pdf():
    from datetime import date
    if session.get('role') == 'vendedor':
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    return Response(_gerar_pdf_divisoes(_tabela_por_divisao()), mimetype='application/pdf', headers={
        'Content-Disposition': f'attachment; filename="vendas-por-divisao-{date.today().isoformat()}.pdf"'})


def _gerar_pdf_divisoes(t):
    from datetime import date
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    brl = lambda v: '—' if not v else 'R$ ' + f'{v:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')   # noqa: E731
    br = lambda s: date.fromisoformat(s).strftime('%d/%m/%Y')                                                       # noqa: E731
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=1.2*cm, rightMargin=1.2*cm, topMargin=1.2*cm,
                            bottomMargin=1.2*cm, title='Venda por vendedor e divisão')
    st = getSampleStyleSheet()
    emp = _empresas_validas().get(_empresa_req()) if _empresa_req() else None
    story = [Paragraph('<b>JOGA Analytics</b> — Venda por vendedor e divisão', ParagraphStyle('t', parent=st['Heading1'], fontSize=14)),
             Paragraph(f"{emp or 'Todas as empresas'} · {br(t['de'])} a {br(t['ate'])} · gerado em {date.today():%d/%m/%Y}",
                       ParagraphStyle('s', parent=st['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))), Spacer(1, 0.3*cm)]
    if not t['divisoes']:
        story.append(Paragraph('Sem venda no período.', st['Normal']))
    else:
        cods = [d['codepto'] for d in t['divisoes']]
        dados = [['Vendedor', 'Total'] + [d['nome'].title() for d in t['divisoes']]]
        dados += [[v['nome'][:24], brl(v['venda'])] + [brl(v['por'].get(c)) for c in cods] for v in t['vendedores']]
        dados.append(['TOTAL', brl(t['total'])] + [brl(d['venda']) for d in t['divisoes']])
        dados.append(['% do total', '100%'] + [f"{d['share'] * 100:.1f}%".replace('.', ',') for d in t['divisoes']])
        tab = Table(dados, repeatRows=1, hAlign='LEFT')
        tab.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e293b')), ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'), ('FONTNAME', (0, -2), (-1, -1), 'Helvetica-Bold'),
            ('BACKGROUND', (0, -2), (-1, -1), colors.HexColor('#e2e8f0')), ('FONTNAME', (1, 1), (1, -1), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 7 if len(cods) > 7 else 8), ('GRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#cbd5e1')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -3), [colors.white, colors.HexColor('#f8fafc')]), ('ALIGN', (1, 0), (-1, -1), 'RIGHT')]))
        story.append(tab)
    doc.build(story)
    return buf.getvalue()


def _periodo_serie(periodo):
    """Gráfico mês a mês: período de um mês só não faz série — vira os últimos 12 meses (igual à tela)."""
    from datetime import date
    if periodo in ('mes_atual', 'mes_anterior'):
        return '12m'
    m = re.fullmatch(r'range:(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})', periodo or '')
    if m and (date.fromisoformat(m.group(2)) - date.fromisoformat(m.group(1))).days < 80:
        return '12m'
    return periodo


def _linhas_pdf_vendedores(filtrados):
    """(cabeçalho, linhas) da tabela do PDF de Vendedores — sem lucro/margem (a base não tem custo)."""
    brl = lambda v: f"R$ {v or 0:,.0f}".replace(',', '.')                       # noqa: E731
    pct = lambda v: '—' if v is None else f"{v * 100:.1f}%".replace('.', ',')   # noqa: E731
    dec = lambda v: '—' if v is None else f"{v:.1f}".replace('.', ',')          # noqa: E731
    header = ['#', 'Vendedor', 'UF', 'Venda', 'Ticket', 'Cobertura base', 'Fora da base', 'Mix', 'Clientes', 'YoY']
    linhas = [[v.get('rank') or '', (v.get('nome') or '')[:30], v.get('estado') or '—', brl(v.get('venda_liq')),
               f"R$ {v.get('ticket_medio') or 0:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.'),
               pct(v.get('taxa_positivacao')), v.get('fora_base') or 0, dec(v.get('mix_medio')),
               v.get('clientes_unicos') or 0, pct(v.get('yoy_receita'))]
              for v in sorted(filtrados, key=lambda v: -(v.get('venda_liq') or 0))]
    return header, linhas


def _gerar_pdf_vendedores(filtrados, periodo_txt, serie=None):
    from datetime import date
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=1.2*cm, rightMargin=1.2*cm,
                            topMargin=1.2*cm, bottomMargin=1.5*cm, title=f"Vendedores JOGA {date.today().isoformat()}")
    st = getSampleStyleSheet()
    titulo = ParagraphStyle('t', parent=st['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub = ParagraphStyle('s', parent=st['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))
    h2 = ParagraphStyle('h2', parent=st['Heading2'], fontSize=11, textColor=colors.HexColor('#0a0e17'))
    um = len(filtrados) == 1
    story = [Paragraph('<b>JOGA Analytics</b> — ' + (f"Vendedor {filtrados[0].get('nome')}" if um else 'Vendedores'), titulo),
             Paragraph(f"Período {periodo_txt} · gerado em {date.today().strftime('%d/%m/%Y')} · "
                       f"{len(filtrados)} vendedor(es)", sub), Spacer(1, 0.3*cm)]
    estilo = [('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e293b')), ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
              ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 8),
              ('GRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#cbd5e1')),
              ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
              ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('ALIGN', (3, 0), (-1, -1), 'RIGHT')]
    header, linhas = _linhas_pdf_vendedores(filtrados)
    t = Table([header] + linhas, repeatRows=1, hAlign='LEFT')
    t.setStyle(TableStyle(estilo))
    story.append(t)
    if serie:
        brl = lambda v: '—' if v is None else f"R$ {v:,.0f}".replace(',', '.')   # noqa: E731
        mes = ['jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez']
        story += [Spacer(1, 0.5*cm), Paragraph('Venda e clientes mês a mês', h2)]
        dados = [['Mês', 'Venda', 'Mesmo mês do ano anterior', 'Variação', 'Clientes positivados', 'Clientes ano anterior', 'Notas']]
        for r in serie:
            v, va = r.get('Venda') or 0, r.get('VendaAnoAnterior')
            var = '—' if not va else f"{(v - va) / va * 100:+.1f}%".replace('.', ',')
            dados.append([f"{mes[r['AnoMes'] % 100 - 1]}/{str(r['AnoMes'] // 100)[2:]}" + ('*' if r.get('Parcial') else ''),
                          brl(v), brl(va), var, r.get('Clientes') or 0,
                          '—' if r.get('ClientesAnoAnterior') is None else r['ClientesAnoAnterior'], r.get('Notas') or 0])
        t2 = Table(dados, repeatRows=1, hAlign='LEFT')
        t2.setStyle(TableStyle(estilo[:-1] + [('ALIGN', (1, 0), (-1, -1), 'RIGHT')]))
        story.append(t2)
        if any(r.get('Parcial') for r in serie):
            story.append(Paragraph('* mês em andamento', sub))

    def _rodape(canvas, d):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(d.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


def _carregar_perfil_vendedor(codusur):
    """1 query DAX. Retorna 1 dict com os 10 campos principais de PCUSUARI.
    Cache 24h (PCUSUARI muda raramente)."""
    key = f'multpel:vendedor:perfil:{codusur}'
    cached = _cache_get(key)
    if cached:
        return cached
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        _r0 = provider_sql.perfil_vendedor_row(codusur)
        rows = [_r0] if _r0 else []
    else:
        query = f"""EVALUATE
FILTER(PCUSUARI, PCUSUARI[CODUSUR] = {int(codusur)})"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
    if not rows:
        return None
    r = rows[0]
    perfil = {
        'codusur':       r.get('CODUSUR'),
        'nome':          r.get('NOME'),
        'cpf':           r.get('CPF'),
        'email':         r.get('EMAIL'),
        'telefone':      r.get('TELEFONE1') or r.get('CELULAR'),
        'celular':       r.get('CELULAR'),
        'cidade':        r.get('CIDADE'),
        'estado':        r.get('ESTADO'),
        'bairro':        r.get('BAIRRO'),
        'tipo':          r.get('TIPOVEND'),
        'codsupervisor': r.get('CODSUPERVISOR'),
        'codequipe':     r.get('CODEQUIPE'),
        'bloqueio':      r.get('BLOQUEIO'),
        'dt_admissao':   str(r.get('DTADMISSAO') or '')[:10] or None,
        'dt_demissao':   str(r.get('DTDEMISSAO') or '')[:10] or None,
        'percomissao':   r.get('PERCOMISSAO'),
        'permeta':       r.get('PERMETA'),
    }
    _cache_set(key, perfil, 'metadata')
    return perfil


def _taxa_comparavel(r):
    """Entra na média da equipe só quem tem carteira própria de tamanho mínimo — senão um RCA
    de balcão com 1 cliente (0% ou 100%) puxa a média do time."""
    return r.get('taxa_positivacao') is not None and not r.get('positivacao_amostra_pequena')


def _comparativo_equipe(codusur, sua_taxa):
    """Calcula média de TAXA POSITIVACAO da equipe (mesmo CODSUPERVISOR).
    Retorna dict com sua_taxa, media_equipe, time_size, label.

    Casos:
    - time_size >= 2: vs time normal
    - time_size == 1: vs média geral TIPOVEND='R'
    - time_size == 0: omite (None retornado pra frontend não mostrar card)
    """
    vmap = _carregar_vendedores_map()
    v = vmap.get(str(codusur))
    if not v:
        return None
    meu_sup = v.get('codsupervisor')
    if not meu_sup:
        return None

    ranking = _carregar_ranking_vendedores()
    colegas = [r for r in ranking if r.get('codsupervisor') == meu_sup and r.get('codusur') != codusur]

    if len(colegas) >= 1:  # time_size >= 2 considerando o vendedor + pelo menos 1 colega
        taxas = [r.get('taxa_positivacao') for r in colegas if _taxa_comparavel(r)]
        if not taxas:
            return None
        media = sum(taxas) / len(taxas)
        return {
            'sua_taxa':       sua_taxa,
            'media_equipe':   media,
            'time_size':      len(colegas) + 1,
            'fallback_geral': False,
            'label':          f"vs seu time ({len(colegas)+1} vendedores)",
        }
    else:
        # time_size == 1: só ele no supervisor — fallback geral TIPOVEND='R'
        gerais = [r for r in ranking if r.get('tipo') == 'R' and r.get('codusur') != codusur and _taxa_comparavel(r)]
        if not gerais:
            return None
        media = sum(r['taxa_positivacao'] for r in gerais) / len(gerais)
        return {
            'sua_taxa':       sua_taxa,
            'media_equipe':   media,
            'time_size':      1,
            'fallback_geral': True,
            'label':          "Sua equipe tem só você. Vs média da empresa",
        }


@app.route('/api/vendedor/<int:codusur>')
@login_required
def api_vendedor(codusur):
    if not pode_acessar_vendedor(codusur):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403

    key = cache_key_for_user(f'vendedor:full:v4:{codusur}')  # v4: base sem os excluídos (21/10/2026); v3: régua única de cobertura (29/09/2026)
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    # Perfil + ranking dele (pra KPIs + nome supervisor)
    perfil = _carregar_perfil_vendedor(codusur)
    if not perfil:
        return jsonify({'ok': False, 'error': 'Vendedor não encontrado'}), 404

    ranking = _carregar_ranking_vendedores()
    eu = next((v for v in ranking if v.get('codusur') == codusur), None)
    if not eu:
        eu = {'venda_liq': 0, 'lucro': 0, 'ticket_medio': 0, 'taxa_positivacao': None,
              'clientes_unicos': 0, 'yoy_receita': None}

    # Nome do supervisor (via vendedores_map)
    vmap = _carregar_vendedores_map()
    sup_nome = None
    if perfil.get('codsupervisor'):
        # o nome vem do cadastro de SUPERVISORES (pcsuperv). Buscava no de vendedores: o RCA que tem o
        # mesmo número do time aparecia como supervisor do time (o RCA 1 virava "supervisor" do time 1)
        sup_v = (_carregar_supervisores_map() or {}).get(str(perfil['codsupervisor']))
        sup_nome = sup_v.get('nome') if sup_v else None

    # Carteira: contagem cadastrados + positivados + champions + at_risk via carteira_full
    # Carteira_full já filtra por RBAC. Pra cockpit de admin/supervisor, queremos a
    # carteira do <codusur> independente do RBAC do user logado — então fazemos a chamada
    # diretamente e filtramos in-memory por codusur (cache continua válido).
    carteira = _carregar_carteira_full()
    minha_carteira = [c for c in carteira if c['codusur'] == codusur]
    champions = sum(1 for c in minha_carteira if c['segmento'] == 'champions')
    at_risk = sum(1 for c in minha_carteira if c['segmento'] == 'at_risk')

    comparativo = (_comparativo_equipe(codusur, eu.get('taxa_positivacao'))
                   if eu.get('taxa_positivacao') is not None else None)

    resp = {
        'ok': True,
        'perfil': {**perfil, 'supervisor_nome': sup_nome},
        'kpis': {
            'venda_liq':        eu.get('venda_liq', 0),
            'lucro':            eu.get('lucro', 0),
            'ticket_medio':     eu.get('ticket_medio', 0),
            'taxa_positivacao': eu.get('taxa_positivacao'),
            'base_ativa':       eu.get('base_ativa', 0),
            'base_coberta':     eu.get('base_coberta', 0),
            'fora_base':        eu.get('fora_base', 0),
            'fora_base_tipo':   eu.get('fora_base_tipo'),
            'alcance':          eu.get('alcance'),
            'positivacao_mes':  eu.get('positivacao_mes'),
            'yoy_receita':      eu.get('yoy_receita'),
            'rank':             eu.get('rank'),
        },
        'carteira': {
            'cadastrados': len(minha_carteira),
            'positivados': sum(1 for c in minha_carteira if (c.get('frequencia_12m') or 0) > 0),
            'champions':   champions,
            'at_risk':     at_risk,
        },
        'comparativo_equipe': comparativo,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/serie/positivacao')
@login_required
def api_serie_positivacao():
    """Mês a mês: venda, clientes positivados e notas, com o mesmo mês do ano anterior (linha de comparação).
    ?periodo= · ?codusur= (cockpit de um vendedor) · ?supervisor= (times, só admin/viewer)."""
    if CONFIG['data_source'] != 'postgres':
        return jsonify({'ok': False, 'error': 'Disponível só com a base em banco'}), 400
    periodo = _periodo_req('12m')
    cu = request.args.get('codusur')
    try:
        cu = int(cu) if cu not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Vendedor inválido'}), 400
    if cu is not None and not pode_acessar_vendedor(cu):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    # ?codusurs= : os vendedores que a tela Vendedores está mostrando (o gráfico seguia só o período —
    # filtrado num vendedor, mostrava a empresa inteira, 06/12/2026)
    try:
        cus = sorted({int(x) for x in (request.args.get('codusurs') or '').split(',') if x.strip()}) or None
    except ValueError:
        return jsonify({'ok': False, 'error': 'Vendedor inválido'}), 400
    if cus is not None and not all(pode_acessar_vendedor(x) for x in cus):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    sup = _supervisores_filtro() if session.get('role') in ('admin', 'viewer') else None
    key = cache_key_for_user('serie:positivacao:v2', {'periodo': periodo, 'cu': cu if cu is not None else '-',
                                                       'cus': ','.join(map(str, cus)) if cus else '-',
                                                       'supervisor': _sup_cache_key(sup)})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)
    d0, d1 = provider_sql.periodo_sql(periodo)
    rbac = _rbac_sql()
    if (cu is not None or cus) and session.get('role') in ('admin', 'viewer', 'supervisor'):
        rbac = {'role': 'admin'}   # vendedor(es) escolhido(s) na tela (o acesso já foi conferido acima)
    rows = provider_sql.serie_positivacao(rbac, d0, d1, codusur=cu, codsupervisores=sup, codusurs=cus)
    resp = {'ok': True, 'periodo': periodo, 'de': d0.isoformat(), 'ate': d1.isoformat(), 'rows': rows}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/vendedor/<int:codusur>/serie')
@login_required
def api_vendedor_serie(codusur):
    if not pode_acessar_vendedor(codusur):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403

    periodo = request.args.get('periodo', '12m')
    key = cache_key_for_user(f'vendedor:serie:{codusur}', {'periodo': periodo})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        d0, d1 = provider_sql.periodo_sql(periodo)
        rows = provider_sql.vendedor_serie(codusur, d0, d1, _rbac_sql())
    else:
        f_temp = filtro_periodo(periodo)
        rbac = aplicar_rbac_dax()
        filtro = f"FATURAMENTO_VENDAS[CODUSUR] = {int(codusur)} && {f_temp}"
        if rbac:
            filtro += f" && {rbac}"
        query = f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS, {filtro}),
    "VendaLiquida", [VENDA LIQUIDA],
    "LucroTotal",   [LUCRO TOTAL]
)
ORDER BY CALENDARIO[AnoMes]"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
    resp = {'ok': True, 'rows': rows}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/vendedor/<int:codusur>/carteira')
@login_required
def api_vendedor_carteira(codusur):
    """Wrapper sobre _filtrar_carteira injetando vendedor=<codusur>. Cache via carteira_full."""
    if not pode_acessar_vendedor(codusur):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403

    clientes = _carregar_carteira_full()
    return jsonify(_filtrar_carteira(clientes, request.args, vendedor_forcado=codusur))


@app.route('/api/vendedor/<int:codusur>/alertas')
@login_required
def api_vendedor_alertas(codusur):
    """2 alertas: Em Risco (valor) + 3 maiores Campeões. Nomes iguais aos da Carteira.
    Base sem custo (SEM_CUSTO=1): o valor é a VENDA (lucro = venda seria um número falso)."""
    if not pode_acessar_vendedor(codusur):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403

    sem_custo = os.getenv('SEM_CUSTO', '1') == '1'
    base = 'venda_12m' if sem_custo else 'lucro_12m'
    perdido = 'receita_perdida_proj' if sem_custo else 'lucro_perdido_proj'
    carteira = _carregar_carteira_full()
    minha = [c for c in carteira if c['codusur'] == codusur]
    at_risk = [c for c in minha if c['segmento'] == 'at_risk']
    champions = sorted(
        [c for c in minha if c['segmento'] == 'champions'],
        key=lambda c: c.get(base) or 0,
        reverse=True
    )[:3]

    # ⚠️ o "perdido" é ACUMULADO (valor mensal × meses de atraso além do ciclo), não anual.
    # O número que orienta a ação é o valor MENSAL médio desses clientes (12m ÷ 12).
    perdido_total = round(sum((c.get(perdido) or 0) for c in at_risk), 2)
    mensal_total = round(sum((c.get(base) or 0) for c in at_risk) / 12, 2)
    rotulo = 'em compras' if sem_custo else 'de lucro médio'

    def _br(v):
        return f"{v:,.0f}".replace(',', '.')

    alertas = []
    if at_risk:
        acum = (f" (R$ {_br(perdido_total)} já deixaram de entrar desde o atraso)" if perdido_total > 0 else "")
        n = len(at_risk)
        alertas.append({
            'tipo': 'at_risk',
            'count': n,
            'lucro_perdido_total': perdido_total,
            'lucro_mensal_total': mensal_total,
            'msg': f"{n} {'cliente' if n == 1 else 'clientes'} Em Risco {'vale' if n == 1 else 'valem'} "
                   f"R$ {_br(mensal_total)}/mês {rotulo}{acum} — ligue.",
        })
    if champions:
        alertas.append({
            'tipo': 'champions_top3',
            'champions': [
                {'codcli': c['codcli'], 'cliente': c.get('cliente'),
                 'lucro_12m': c.get(base), 'recencia_dias': c.get('recencia_dias')}
                for c in champions
            ],
            'msg': f"{'Seu maior Campeão' if len(champions) == 1 else f'Seus {len(champions)} maiores Campeões'} "
                   f"da carteira — não deixe escapar.",
        })

    return jsonify({'ok': True, 'alertas': alertas})


# ──────────────────────────────────────────────────────────────────────
# Categorias + Mix abandonado + Tendências/Cohort (Onda D)
#
# PIVOT crítico documentado em _PROGRESSO.md "Onda D":
#   CODCATEGORIA tem 92% NULL em FATURAMENTO_VENDAS (R$ 78M de R$ 85M).
#   Usamos CODEPTO como dimensão primária — 33 deptos com 0% NULL.
#   Nomes textuais vêm via FATURAMENTO_DEVOLUCAO[DEPARTAMENTO]/[SECAO] (DIM auxiliar).
#   Marca: CODMARCA 54% NULL — usar apenas como filtro/secundário.
#   Fornecedor: CODFORNECPRINC + FORNECPRINC (textual!) 0% NULL — filtro adicional.
#
# Cohort: módulo puro em cohort.py (9 testes unitários).
# ──────────────────────────────────────────────────────────────────────

import cohort  # módulo puro


@app.route('/categorias')
@login_required
def categorias_page():
    return send_from_directory('.', 'categorias.html')


@app.route('/mix')
@login_required
def mix_page():
    return send_from_directory('.', 'mix.html')


@app.route('/tendencias')
@login_required
def tendencias_page():
    return send_from_directory('.', 'tendencias.html')


def _carregar_deptos_map():
    """Cache 24h. Carrega {CODEPTO: nome} via FATURAMENTO_DEVOLUCAO (única tabela
    que tem o nome textual). CODSEC: {CODSEC: nome} também."""
    key = 'multpel:deptos_map:v2'   # v2: nomes da demo passaram a espelhar o seed (provider_sql)
    cached = _cache_get(key)
    if cached:
        return cached

    if CONFIG['data_source'] == 'postgres':
        mapa = provider_sql.deptos_map_sintetico()   # nomes temáticos p/ a demo (não vêm da fonte)
        _cache_set(key, mapa, 'metadata')
        return mapa

    queries = {
        'deptos': """EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[CODEPTO],
    FATURAMENTO_DEVOLUCAO[DEPARTAMENTO]
)""",
        'secoes': """EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_DEVOLUCAO[CODSEC],
    FATURAMENTO_DEVOLUCAO[SECAO]
)""",
    }
    resultados = _executar_dax_paralelo_n(queries, max_workers=2)

    deptos = {}
    for r in clean_rows(_todas_linhas(resultados['deptos'])):
        cd = r.get('CODEPTO')
        nm = r.get('DEPARTAMENTO')
        if cd is not None and nm:
            deptos[str(cd)] = nm

    secoes = {}
    for r in clean_rows(_todas_linhas(resultados['secoes'])):
        cs = r.get('CODSEC')
        nm = r.get('SECAO')
        if cs is not None and nm:
            secoes[str(cs)] = nm

    mapa = {'deptos': deptos, 'secoes': secoes}
    _cache_set(key, mapa, 'metadata')
    return mapa


@app.route('/api/categorias')
@login_required
def api_categorias():
    """Ranking de DEPARTAMENTOS (CODEPTO) com nome textual.
    PIVOT: usa CODEPTO em vez de CODCATEGORIA (92% NULL).
    """
    sup = _supervisores_filtro()
    periodo = _periodo_req('12m')
    key = cache_key_for_user('categorias:ranking:v1', {'supervisor': _sup_cache_key(sup), 'periodo': periodo})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        cod = None
        if session.get('role') not in ('admin', 'viewer'):
            cod = {c['codcli'] for c in _carteira_no_escopo() if c.get('codcli') is not None}
        rows = provider_sql.categorias_dados({'role': 'admin'}, codclis=cod, periodo=periodo)
    else:
        # Carteira por CADASTRO: admin agrega tudo (+ override ?supervisor= do dashboard);
        # supervisor/vendedor restringem aos codclis do cadastro (sem RBAC de venda).
        if session.get('role') in ('admin', 'viewer'):
            rbac_frag = ''
            sup_frag = _frag_supervisores('FATURAMENTO_VENDAS', sup)
            if sup_frag:
                rbac_frag = f" && {sup_frag}"
        else:
            frag, ok = _frag_codcli_cadastro()
            if ok:
                rbac_frag = frag
            else:  # escopo enorme: fallback seguro mantendo RBAC de venda
                r = aplicar_rbac_dax()
                rbac_frag = f" && {r}" if r else ''

        query = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODEPTO],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
    "VendaLiquida",  [VENDA LIQUIDA],
    "LucroTotal",    [LUCRO TOTAL],
    "ClientesUnicos", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI]),
    "ProdutosUnicos", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODPROD])
)
ORDER BY [VendaLiquida] DESC"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))

    mapa = _carregar_deptos_map()
    deptos_nomes = mapa['deptos']

    total_venda = sum((r.get('VendaLiquida') or 0) for r in rows)
    out = []
    for r in rows:
        cd = r.get('CODEPTO')
        venda = r.get('VendaLiquida') or 0
        lucro = r.get('LucroTotal') or 0
        nome = deptos_nomes.get(str(cd)) if cd is not None else None
        margem = (lucro / venda) if venda else 0
        out.append({
            'codepto':         cd,
            'nome':            nome or (f'Depto {cd}' if cd is not None else '(sem departamento)'),
            'tem_nome':        bool(nome),
            'venda':           venda,
            'lucro':           lucro,
            'margem':          margem,
            'clientes_unicos': r.get('ClientesUnicos') or 0,
            'produtos_unicos': r.get('ProdutosUnicos') or 0,
            'share':           (venda / total_venda) if total_venda else 0,
        })
    out.sort(key=lambda x: x['venda'], reverse=True)
    resp = {'ok': True, 'total_venda': total_venda, 'categorias': out}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/categorias/<codepto>/clientes')
@login_required
def api_categoria_clientes(codepto):
    """Drill: top clientes desse departamento.
    Aceita string 'null' pra clientes que compraram produtos SEM departamento."""
    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 500))
    except ValueError:
        limit = 50

    sup = _supervisores_filtro()
    key = cache_key_for_user(f'categoria:clientes:{codepto}', {'limit': limit, 'supervisor': _sup_cache_key(sup)})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.categoria_clientes(codepto, limit, _rbac_sql())
        vmap = _carregar_vendedores_map() or {}
        for r in rows:   # nome do vendedor no lugar de "RCA <código>"
            r['VENDEDOR'] = (vmap.get(str(r.get('CODUSUR'))) or {}).get('nome')
        resp = {'ok': True, 'codepto': codepto, 'rows': rows}
        _cache_set(key, resp, 'dax_agregado')
        return jsonify(resp)

    # Cadastro: admin sem restrição (+ override dashboard); supervisor/vendedor por codcli.
    if session.get('role') in ('admin', 'viewer'):
        rbac_frag = ''
        sup_frag = _frag_supervisores('FATURAMENTO_VENDAS', sup)
        if sup_frag:
            rbac_frag = f" && {sup_frag}"
    else:
        frag, ok = _frag_codcli_cadastro()
        if ok:
            rbac_frag = frag
        else:
            r = aplicar_rbac_dax()
            rbac_frag = f" && {r}" if r else ''

    if codepto == 'null':
        filtro_dim = "ISBLANK(FATURAMENTO_VENDAS[CODEPTO])"
    else:
        try:
            cd = int(codepto)
        except ValueError:
            return jsonify({'ok': False, 'error': 'codepto inválido'}), 400
        filtro_dim = f"FATURAMENTO_VENDAS[CODEPTO] = {cd}"

    query = f"""EVALUATE
TOPN({limit},
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODCLI],
        FATURAMENTO_VENDAS[CLIENTE],
        FATURAMENTO_VENDAS[UF],
        FATURAMENTO_VENDAS[CODUSUR],
        FILTER(FATURAMENTO_VENDAS,
            {filtro_dim}
            && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
        "VendaCat", [VENDA LIQUIDA],
        "LucroCat", [LUCRO TOTAL]
    ),
    [VendaCat], DESC
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))
    resp = {'ok': True, 'codepto': codepto, 'rows': rows}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/marcas')
@login_required
def api_marcas():
    """Top 10 marcas. CODMARCA tem 54% NULL — incluir aviso na resposta."""
    try:
        top = max(3, min(int(request.args.get('top', 10)), 50))
    except ValueError:
        top = 10
    key = cache_key_for_user('marcas:top', {'top': top})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.marcas_top(top, _rbac_sql())
    else:
        rbac = aplicar_rbac_dax()
        rbac_frag = f" && {rbac}" if rbac else ""
        query = f"""EVALUATE
TOPN({top},
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODMARCA],
        FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
        "VendaLiquida", [VENDA LIQUIDA],
        "LucroTotal",   [LUCRO TOTAL]
    ),
    [VendaLiquida], DESC
)"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))

    out = []
    for r in rows:
        cm = r.get('CODMARCA')
        out.append({
            'codmarca':    cm,
            'nome':        f'Marca {cm}' if cm is not None else '(sem marca)',
            'venda':       r.get('VendaLiquida') or 0,
            'lucro':       r.get('LucroTotal') or 0,
        })
    resp = {'ok': True, 'marcas': out, 'aviso': '54% das vendas não têm CODMARCA cadastrada'}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/fornecedores')
@login_required
def api_fornecedores():
    """Top fornecedores. CODFORNECPRINC + FORNECPRINC textual — 0% NULL!"""
    try:
        top = max(5, min(int(request.args.get('top', 30)), 100))
    except ValueError:
        top = 30
    key = cache_key_for_user('fornecedores:top', {'top': top})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.fornecedores_top(top, _rbac_sql())
    else:
        rbac = aplicar_rbac_dax()
        rbac_frag = f" && {rbac}" if rbac else ""
        query = f"""EVALUATE
TOPN({top},
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODFORNECPRINC],
        FATURAMENTO_VENDAS[FORNECPRINC],
        FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){rbac_frag}),
        "VendaLiquida", [VENDA LIQUIDA],
        "LucroTotal",   [LUCRO TOTAL]
    ),
    [VendaLiquida], DESC
)"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
    out = [{
        'codfornec': r.get('CODFORNECPRINC'),
        'nome':      r.get('FORNECPRINC') or f'Fornec {r.get("CODFORNECPRINC")}',
        'venda':     r.get('VendaLiquida') or 0,
        'lucro':     r.get('LucroTotal') or 0,
    } for r in rows]
    resp = {'ok': True, 'fornecedores': out}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _mix_abandonado_rows(dias, codepto=None, fornecedor=None):
    """Lista COMPLETA de pares (cliente × departamento) abandonados há >= dias, no escopo de
    CADASTRO do usuário, ordenada por lucro do depto desc. Números totais do cliente."""
    filtros_extra = []
    if codepto:
        try:
            filtros_extra.append(f"FATURAMENTO_VENDAS[CODEPTO] = {int(codepto)}")
        except ValueError:
            pass
    if fornecedor:
        try:
            filtros_extra.append(f"FATURAMENTO_VENDAS[CODFORNECPRINC] = {int(fornecedor)}")
        except ValueError:
            pass
    filtros_str = (" && " + " && ".join(filtros_extra)) if filtros_extra else ""

    query = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FATURAMENTO_VENDAS[CODEPTO],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12){filtros_str}),
    "UltimaCompra", MAX(FATURAMENTO_VENDAS[DTSAIDA]),
    "VendaCat12m",  [VENDA LIQUIDA],
    "LucroCat12m",  [LUCRO TOTAL]
)"""
    from datetime import date as _date
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.mix_abandonado_raw(codepto, fornecedor)
        hoje = provider_sql.hoje_analitico()
    else:
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
        hoje = _date.today()
    deptos_nomes = _carregar_deptos_map()['deptos']
    carteira_idx = {c['codcli']: c for c in _carteira_no_escopo()}

    out = []
    for r in rows:
        cc = r.get('CODCLI')
        cd = r.get('CODEPTO')
        ultima = r.get('UltimaCompra')
        if not ultima or cc is None or cc not in carteira_idx:
            continue
        try:
            d_ultima = _date.fromisoformat(str(ultima)[:10])
        except ValueError:
            continue
        dias_sem = (hoje - d_ultima).days
        if dias_sem < dias:
            continue
        cli_meta = carteira_idx.get(cc, {})
        out.append({
            'codcli':                       cc,
            'cliente':                      cli_meta.get('cliente') or f'Cliente #{cc}',
            'cidade':                       cli_meta.get('cidade'),
            'uf':                           cli_meta.get('uf'),
            'codepto':                      cd,
            'depto_nome':                   deptos_nomes.get(str(cd)) if cd is not None else '(sem depto)',
            'ultima_compra':                str(ultima)[:10],
            'dias_sem_comprar_categoria':   dias_sem,
            'venda_cat_12m':                r.get('VendaCat12m') or 0,
            'lucro_cat_12m':                r.get('LucroCat12m') or 0,
            'lucro_total_12m':              cli_meta.get('lucro_12m') or 0,
            'venda_total_12m':              cli_meta.get('venda_12m') or 0,
            'vendedor':                     cli_meta.get('vendedor'),
            'codusur':                      cli_meta.get('codusur'),
            'time':                         cli_meta.get('time'),
            'codsupervisor':                cli_meta.get('codsupervisor'),
            'telefone':                     cli_meta.get('telefone'),
        })
    out.sort(key=lambda x: x['lucro_cat_12m'], reverse=True)
    return out


@app.route('/api/mix/abandonado')
@login_required
def api_mix_abandonado():
    """Clientes que compraram um DEPARTAMENTO nos últimos 12m mas não nos últimos N dias.
    Filtros: codepto (opcional), fornecedor (opcional), dias (default 60), limit."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
        limit = max(10, min(int(request.args.get('limit', 100)), 1000))
    except ValueError:
        dias, limit = 60, 100
    codepto = request.args.get('codepto')
    fornecedor = request.args.get('fornecedor')
    busca = (request.args.get('busca') or '').strip()
    codcli = request.args.get('codcli')

    key = cache_key_for_user('mix:abandonado', {'dias': dias, 'codepto': codepto or '', 'fornecedor': fornecedor or ''})
    cached = _cache_get(key)
    if cached:
        full = cached['rows']
    else:
        full = _mix_abandonado_rows(dias, codepto, fornecedor)
        _cache_set(key, {'ok': True, 'dias': dias, 'total': len(full), 'rows': full}, 'dax_agregado')

    total = len(full)
    if codcli or busca:
        # Filtra a lista COMPLETA (cacheada) por cliente exato (seleção no autocomplete) OU
        # busca (nome/prefixo de código) → mesmos pares, mesmo formato dos 200, cobrindo TODOS
        # os clientes (não só o top-200). Filtro em memória.
        filtrados = _mix_aplicar_filtros_locais(full, None, None, busca, codcli)
        return jsonify({'ok': True, 'dias': dias, 'total': total, 'filtrado': len(filtrados),
                        'busca': busca, 'codcli': codcli, 'rows': filtrados})
    return jsonify({'ok': True, 'dias': dias, 'total': total, 'rows': full[:limit]})


@app.route('/api/mix/abandonado/<int:codcli>/deptos')
@login_required
def api_mix_cliente_deptos(codcli):
    """Drill: top 5 departamentos que ESTE cliente abandonou (parou há >= dias). Números totais."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except ValueError:
        dias = 60

    # Guarda de escopo: cliente precisa estar no cadastro do usuário
    carteira_idx = {c['codcli']: c for c in _carteira_no_escopo()}
    cli_meta = carteira_idx.get(codcli)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    query = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODEPTO],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[CODCLI] = {codcli}
        && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "UltimaCompra", MAX(FATURAMENTO_VENDAS[DTSAIDA]),
    "VendaCat12m",  [VENDA LIQUIDA],
    "LucroCat12m",  [LUCRO TOTAL]
)"""
    from datetime import date as _date
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.mix_cliente_deptos_raw(codcli)
        hoje = provider_sql.hoje_analitico()
    else:
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
        hoje = _date.today()
    deptos_nomes = _carregar_deptos_map()['deptos']
    out = []
    for r in rows:
        cd = r.get('CODEPTO')
        ultima = r.get('UltimaCompra')
        if not ultima:
            continue
        try:
            d_ultima = _date.fromisoformat(str(ultima)[:10])
        except ValueError:
            continue
        dias_sem = (hoje - d_ultima).days
        if dias_sem < dias:
            continue  # esse depto ainda está ativo
        out.append({
            'codepto':       cd,
            'depto_nome':    deptos_nomes.get(str(cd)) if cd is not None else '(sem depto)',
            'ultima_compra': str(ultima)[:10],
            'dias_parado':   dias_sem,
            'venda_cat_12m': r.get('VendaCat12m') or 0,
            'lucro_cat_12m': r.get('LucroCat12m') or 0,
        })
    out.sort(key=lambda x: x['lucro_cat_12m'], reverse=True)
    return jsonify({
        'ok': True,
        'codcli': codcli,
        'cliente': cli_meta.get('cliente') or f'Cliente #{codcli}',
        'cidade': cli_meta.get('cidade'),
        'uf': cli_meta.get('uf'),
        'vendedor': cli_meta.get('vendedor'),
        'dias': dias,
        'total': len(out),
        'rows': out[:5],   # top 5
    })


def _mix_cliente_fornecedores_rows(codcli, dias):
    """Fornecedores que ESTE cliente parou de comprar (última compra há >= dias), no escopo de
    CADASTRO. Espelha _mix_cliente_deptos, mas agrupa por CODFORNECPRINC. Números totais do
    cliente. Retorna (cli_meta | None, linhas). cli_meta None = fora do escopo (o caller faz 404)."""
    from datetime import date as _date

    carteira_idx = {c['codcli']: c for c in _carteira_no_escopo()}
    cli_meta = carteira_idx.get(codcli)
    if cli_meta is None:
        return None, []

    query = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODFORNECPRINC],
    FATURAMENTO_VENDAS[FORNECPRINC],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[CODCLI] = {int(codcli)}
        && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "UltimaCompra", MAX(FATURAMENTO_VENDAS[DTSAIDA]),
    "VendaCat12m",  [VENDA LIQUIDA],
    "LucroCat12m",  [LUCRO TOTAL]
)"""
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.mix_cliente_fornecedores_raw(codcli)
        hoje = provider_sql.hoje_analitico()
    else:
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))
        hoje = _date.today()
    out = []
    for r in rows:
        cf = r.get('CODFORNECPRINC')
        ultima = r.get('UltimaCompra')
        if not ultima:
            continue
        try:
            d_ultima = _date.fromisoformat(str(ultima)[:10])
        except ValueError:
            continue
        dias_sem = (hoje - d_ultima).days
        if dias_sem < dias:
            continue  # esse fornecedor ainda está ativo
        out.append({
            'codfornec':     cf,
            'fornec_nome':   r.get('FORNECPRINC') or (f'Fornec {cf}' if cf is not None else '(sem fornecedor)'),
            'ultima_compra': str(ultima)[:10],
            'dias_parado':   dias_sem,
            'venda_cat_12m': r.get('VendaCat12m') or 0,
            'lucro_cat_12m': r.get('LucroCat12m') or 0,
        })
    out.sort(key=lambda x: x['lucro_cat_12m'], reverse=True)
    return cli_meta, out


@app.route('/api/mix/cliente/<int:codcli>/fornecedores')
@login_required
def api_mix_cliente_fornecedores(codcli):
    """Drill por CLIENTE: fornecedores que ELE parou de comprar (>= dias). Números totais.
    Consulta enxuta (CODCLI fixo) → rápida e independente do board de 200."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    key = cache_key_for_user(f'mix:cliente:fornec:{codcli}', {'dias': dias})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    cli_meta, out = _mix_cliente_fornecedores_rows(codcli, dias)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    resp = {
        'ok': True,
        'codcli': codcli,
        'cliente': cli_meta.get('cliente') or f'Cliente #{codcli}',
        'cidade': cli_meta.get('cidade'),
        'uf': cli_meta.get('uf'),
        'vendedor': cli_meta.get('vendedor'),
        'telefone': cli_meta.get('telefone'),
        'dias': dias,
        'total': len(out),
        'rows': out,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/mix/cliente/<int:codcli>/fornecedores/csv')
@login_required
def api_mix_cliente_fornecedores_csv(codcli):
    """CSV dos fornecedores que o cliente parou de comprar."""
    from datetime import date as _date
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    cli_meta, out = _mix_cliente_fornecedores_rows(codcli, dias)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    cabecalho = ['Fornecedor', 'CodFornec', 'UltimaCompra', 'DiasParado', 'VendaCat12m', 'LucroCat12m']

    def gerar():
        yield CSV_PREAMBULO  # BOM UTF-8
        yield _csv_linha_br(cabecalho)
        for c in out:
            yield _csv_linha_br([
                c.get('fornec_nome'), c.get('codfornec'), c.get('ultima_compra'),
                c.get('dias_parado'), c.get('venda_cat_12m'), c.get('lucro_cat_12m'),
            ])

    nome_cli = _slug_export(cli_meta.get('cliente') or f'cliente-{codcli}')
    nome = f"mix_fornec_{codcli}_{nome_cli}_{dias}d_{_date.today().isoformat()}.csv"
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


@app.route('/api/mix/cliente/<int:codcli>/fornecedores/pdf')
@login_required
def api_mix_cliente_fornecedores_pdf(codcli):
    """PDF dos fornecedores que o cliente parou de comprar."""
    from datetime import date as _date
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    cli_meta, out = _mix_cliente_fornecedores_rows(codcli, dias)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=1.5*cm, rightMargin=1.5*cm, topMargin=1.5*cm, bottomMargin=1.5*cm,
        title=f"Mix Fornecedores Cliente {codcli} {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    cliente = cli_meta.get('cliente') or f'Cliente #{codcli}'
    story.append(Paragraph(f"<b>JOGA Analytics</b> — Fornecedores parados · {cliente}", titulo_style))
    sub = (f"Gerado em {_date.today().strftime('%d/%m/%Y')} · #{codcli} · "
           f"{(cli_meta.get('cidade') or '')}/{cli_meta.get('uf') or ''} · "
           f"{cli_meta.get('vendedor') or '—'} · {len(out)} fornecedor(es) parado(s) há ≥ {dias} dias")
    story.append(Paragraph(sub, sub_style))
    story.append(Spacer(1, 0.3*cm))

    header = ['Fornecedor', 'Última compra', 'Dias parado', 'Venda 12m', 'Lucro 12m']
    data = [header]
    for c in out:
        data.append([
            (c.get('fornec_nome') or '')[:44],
            str(c.get('ultima_compra') or '')[:10],
            c.get('dias_parado') or '',
            f"R$ {(c.get('venda_cat_12m') or 0):,.0f}".replace(',', '.'),
            f"R$ {(c.get('lucro_cat_12m') or 0):,.0f}".replace(',', '.'),
        ])
    tbl = Table(data, repeatRows=1, colWidths=[8*cm, 2.6*cm, 2.2*cm, 2.7*cm, 2.7*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 8),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (2,0), (2,-1), 'CENTER'),
        ('ALIGN',      (3,0), (4,-1), 'RIGHT'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 4),
        ('RIGHTPADDING',(0,0), (-1,-1), 4),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.5*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    nome_cli = _slug_export(cliente)
    nome = f"mix_fornec_{codcli}_{nome_cli}_{dias}d_{_date.today().isoformat()}.pdf"
    return Response(
        buf.getvalue(),
        mimetype='application/pdf',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _carregar_fornecedores_map():
    """Retorna {codfornec_str: nome}. Cache 24h. Usa FORNECPRINC textual da FAT_VENDAS."""
    key = 'multpel:fornecedores_map:v1'
    cached = _cache_get(key)
    if cached:
        return cached
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        mapa = provider_sql.fornecedores_map()
        _cache_set(key, mapa, 'metadata')
        return mapa
    query = """EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODFORNECPRINC],
    FATURAMENTO_VENDAS[FORNECPRINC]
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))
    mapa = {}
    for r in rows:
        cf = r.get('CODFORNECPRINC')
        nome = r.get('FORNECPRINC')
        if cf is None:
            continue
        mapa[str(cf)] = nome or f'Fornec {cf}'
    _cache_set(key, mapa, 'metadata')
    return mapa


def _nome_arquivo_mix(ext, dias):
    """Nome do arquivo Mix Abandonado baseado nos filtros aplicados (resolvidos pra nomes).
    Ex: mix_60d_EMBALAGENS_GALVANOTEK_ARNALDO_AFONSO_ES_SUL_2026-06-24.pdf"""
    from datetime import date as _date
    partes = [f"{dias}d"]
    codepto = request.args.get('codepto')
    fornecedor = request.args.get('fornecedor')
    vendedor = request.args.get('vendedor')
    time_filt = request.args.get('time')
    busca = request.args.get('busca')

    if codepto:
        nome = _carregar_deptos_map().get('deptos', {}).get(str(codepto), f'Depto{codepto}')
        partes.append(_slug_export(nome))
    if fornecedor:
        nome = _carregar_fornecedores_map().get(str(fornecedor), f'Fornec{fornecedor}')
        partes.append(_slug_export(nome))
    if vendedor:
        v = _carregar_vendedores_map().get(str(vendedor))
        nome = v.get('nome') if v else f'RCA{vendedor}'
        partes.append(_slug_export(nome))
    if time_filt:
        s = _carregar_supervisores_map().get(str(time_filt))
        nome = s.get('nome') if s else f'Sup{time_filt}'
        partes.append(_slug_export(nome))
    if busca:
        partes.append(_slug_export(f'busca-{busca}'))

    partes_limpas = [p.replace(' ', '_') for p in partes if p]
    base = '_'.join(['mix'] + partes_limpas) if partes_limpas else 'mix_todos'
    return f"{base}_{_date.today().isoformat()}.{ext}"


def _mix_aplicar_filtros_locais(linhas, vendedor, time_filt, busca, codcli=None):
    """Aplica os filtros locais (vendedor/time/busca/codcli) que o frontend usa.
    Todos opcionais — se vazios, retorna a lista intacta.
    - codcli: casa o cliente EXATO (usado quando o usuário escolhe no autocomplete).
    - busca : número → PREFIXO de código; texto → trecho do nome/cidade. (Evita "222" casar
      no meio de qualquer código.)"""
    if codcli is not None:
        try:
            cc = int(codcli)
            linhas = [r for r in linhas if r.get('codcli') == cc]
        except (TypeError, ValueError):
            pass
    if vendedor:
        try:
            v = int(vendedor)
            linhas = [r for r in linhas if r.get('codusur') == v]
        except (TypeError, ValueError):
            pass
    if time_filt:
        try:
            t = int(time_filt)
            linhas = [r for r in linhas if r.get('codsupervisor') == t]
        except (TypeError, ValueError):
            pass
    if busca:
        b = busca.lower().strip()
        if b.isdigit():
            linhas = [r for r in linhas if str(r.get('codcli') or '').startswith(b)]
        else:
            linhas = [r for r in linhas
                      if b in (r.get('cliente') or '').lower()
                      or b in (r.get('cidade') or '').lower()]
    return linhas


@app.route('/api/mix/abandonado/csv')
@login_required
def api_mix_abandonado_csv():
    """Export CSV da lista COMPLETA de pares cliente×departamento abandonados (escopo de cadastro).
    Respeita filtros locais (vendedor/time/busca) — passados via query string."""
    from datetime import date as _date
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except ValueError:
        dias = 60
    codepto = request.args.get('codepto')
    fornecedor = request.args.get('fornecedor')

    linhas = _mix_abandonado_rows(dias, codepto, fornecedor)
    linhas = _mix_aplicar_filtros_locais(
        linhas, request.args.get('vendedor'),
        request.args.get('time'), request.args.get('busca'),
        request.args.get('codcli'),
    )
    cabecalho = ['CodCli', 'Cliente', 'Cidade', 'UF', 'Departamento', 'UltimaCompra',
                 'DiasParado', 'VendaCat12m', 'LucroCat12m', 'Vendedor', 'Time', 'Telefone']

    def gerar():
        yield CSV_PREAMBULO  # BOM UTF-8
        yield _csv_linha_br(cabecalho)
        for c in linhas:
            yield _csv_linha_br([
                c.get('codcli'), c.get('cliente'), c.get('cidade'), c.get('uf'),
                c.get('depto_nome'), c.get('ultima_compra'),
                c.get('dias_sem_comprar_categoria'),
                c.get('venda_cat_12m'), c.get('lucro_cat_12m'),
                c.get('vendedor'), c.get('time'), c.get('telefone'),
            ])

    nome = _nome_arquivo_mix('csv', dias)
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _gerar_pdf_mix_abandonado(linhas, filtros_resumo='', dias=60):
    """Gera PDF da lista COMPLETA de mix abandonado (par cliente×departamento). Retorna bytes.
    Mesma estética do PDF da carteira (landscape A4, zebra)."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2*cm, rightMargin=1.2*cm,
        topMargin=1.2*cm, bottomMargin=1.5*cm,
        title=f"Mix Abandonado JOGA {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    story.append(Paragraph('<b>JOGA Analytics</b> — Mix Abandonado', titulo_style))
    sub = (f"Gerado em {_date.today().strftime('%d/%m/%Y')} · {len(linhas)} oportunidades · "
           f"parados há ≥ {dias} dias" + (f" · {filtros_resumo}" if filtros_resumo else ''))
    story.append(Paragraph(sub, sub_style))
    story.append(Spacer(1, 0.3*cm))

    header = ['CodCli', 'Cliente', 'Cidade/UF', 'Departamento', 'Última Compra',
              'Dias Parado', 'Venda 12m', 'Lucro 12m', 'Telefone']
    data = [header]
    for c in linhas:
        venda = c.get('venda_cat_12m') or 0
        lucro = c.get('lucro_cat_12m') or 0
        cidade_uf = f"{(c.get('cidade') or '')[:18]}/{c.get('uf') or ''}"
        data.append([
            c.get('codcli') or '',
            (c.get('cliente') or '')[:40],
            cidade_uf,
            (c.get('depto_nome') or '')[:22],
            str(c.get('ultima_compra') or '')[:10],
            c.get('dias_sem_comprar_categoria') or '',
            f"R$ {venda:,.0f}".replace(',', '.'),
            f"R$ {lucro:,.0f}".replace(',', '.'),
            c.get('telefone') or '—',
        ])
    tbl = Table(data, repeatRows=1,
                colWidths=[1.5*cm, 6*cm, 3.4*cm, 3.4*cm, 2.3*cm, 1.8*cm, 2.3*cm, 2.3*cm, 3.4*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 7),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (5,0), (5,-1), 'CENTER'),
        ('ALIGN',      (6,0), (7,-1), 'RIGHT'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 4),
        ('RIGHTPADDING',(0,0), (-1,-1), 4),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


@app.route('/api/mix/abandonado/pdf')
@login_required
def api_mix_abandonado_pdf():
    """Export PDF da lista COMPLETA de mix abandonado (mesmos filtros do CSV, escopo de cadastro).
    Respeita filtros locais (vendedor/time/busca) — passados via query string."""
    from datetime import date as _date
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except ValueError:
        dias = 60
    codepto = request.args.get('codepto')
    fornecedor = request.args.get('fornecedor')
    vendedor = request.args.get('vendedor')
    time_filt = request.args.get('time')
    busca = request.args.get('busca')
    codcli = request.args.get('codcli')

    linhas = _mix_abandonado_rows(dias, codepto, fornecedor)
    linhas = _mix_aplicar_filtros_locais(linhas, vendedor, time_filt, busca, codcli)

    # Resolve códigos → nomes pra mostrar no rodapé do PDF
    deptos_nomes = _carregar_deptos_map().get('deptos', {})
    fornecedores_map = _carregar_fornecedores_map()
    vendedores_map = _carregar_vendedores_map()
    supervisores_map = _carregar_supervisores_map()

    parts = []
    if codepto:
        parts.append(f"Depto: {deptos_nomes.get(str(codepto), codepto)}")
    if fornecedor:
        parts.append(f"Fornecedor: {fornecedores_map.get(str(fornecedor), fornecedor)}")
    if vendedor:
        v = vendedores_map.get(str(vendedor))
        nome_v = v.get('nome') if v else f'RCA {vendedor}'
        parts.append(f"Vendedor: {nome_v}")
    if time_filt:
        s = supervisores_map.get(str(time_filt))
        nome_s = s.get('nome') if s else f'Sup {time_filt}'
        parts.append(f"Time: {nome_s}")
    if busca:
        parts.append(f"Busca: \"{busca}\"")
    filtros_resumo = ' · '.join(parts)

    pdf_bytes = _gerar_pdf_mix_abandonado(linhas, filtros_resumo=filtros_resumo, dias=dias)
    nome = _nome_arquivo_mix('pdf', dias)
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


# ──────────────────────────────────────────────────────────────────────
# Radar de Produtos — recompra por produto (cliente que parou de comprar X)
# Funil de 2 níveis: board de produtos sangrando → detalhe (clientes que pararam).
# Dados 100% na FATURAMENTO_VENDAS (CODPROD/DESCRICAO/QT/CODEPTO/CODFORNECPRINC).
# RBAC por CADASTRO (igual Mix): admin/viewer veem tudo (+override ?supervisor=),
# vendedor/supervisor restringem aos codclis do cadastro via _frag_codcli_cadastro().
# ──────────────────────────────────────────────────────────────────────

@app.route('/radar')
@login_required
def radar_page():
    return send_from_directory('.', 'radar.html')


def _carregar_produtos_map():
    """Índice GLOBAL {codprod_str: {descricao, codepto, codfornec, venda_12m}} dos produtos
    vendidos nos últimos 12m (~3.7 mil). Cache 24h. Usado pela busca type-ahead e pra
    resolver nome/depto do produto. É catálogo (não tem dado sensível) → global, sem RBAC."""
    key = 'multpel:produtos_map:v2'  # v2: incluiu fornec_nome (FORNECPRINC)
    cached = _cache_get(key)
    if cached:
        return cached

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        idx = provider_sql.produtos_map()
        _cache_set(key, idx, 'metadata')
        return idx

    query = """EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FATURAMENTO_VENDAS[DESCRICAO],
    FATURAMENTO_VENDAS[CODEPTO],
    FATURAMENTO_VENDAS[CODFORNECPRINC],
    FATURAMENTO_VENDAS[FORNECPRINC],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "Venda", [VENDA LIQUIDA]
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))

    idx = {}
    best = {}  # codprod -> maior venda vista (pra escolher a DESCRICAO representativa)
    for r in rows:
        cp = r.get('CODPROD')
        if cp is None:
            continue
        cps = str(cp)
        venda = r.get('Venda') or 0
        if cps not in idx:
            idx[cps] = {'descricao': r.get('DESCRICAO'), 'codepto': r.get('CODEPTO'),
                        'codfornec': r.get('CODFORNECPRINC'), 'fornec_nome': r.get('FORNECPRINC'),
                        'venda_12m': 0.0}
            best[cps] = -1
        idx[cps]['venda_12m'] += venda
        if venda > best[cps]:  # linha mais relevante define descrição/depto/fornec do produto
            best[cps] = venda
            idx[cps]['descricao'] = r.get('DESCRICAO') or idx[cps]['descricao']
            if r.get('CODEPTO') is not None:        idx[cps]['codepto'] = r.get('CODEPTO')
            if r.get('CODFORNECPRINC') is not None: idx[cps]['codfornec'] = r.get('CODFORNECPRINC')
            if r.get('FORNECPRINC'):                idx[cps]['fornec_nome'] = r.get('FORNECPRINC')

    _cache_set(key, idx, 'metadata')
    return idx


@app.route('/api/radar/produtos/busca')
@login_required
def api_radar_produtos_busca():
    """Busca type-ahead de produto (em memória no índice cacheado). Casa por trecho da
    descrição OU código. Filtros opcionais por depto/fornecedor. Ordena por venda 12m desc."""
    q = (request.args.get('q') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit', 30)), 100))
    except (TypeError, ValueError):
        limit = 30

    def _int_or_none(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    f_depto = _int_or_none(request.args.get('codepto'))
    f_fornec = _int_or_none(request.args.get('fornecedor'))

    idx = _carregar_produtos_map()
    deptos_nomes = _carregar_deptos_map()['deptos']

    out = []
    for cps, v in idx.items():
        if f_depto is not None and v.get('codepto') != f_depto:
            continue
        if f_fornec is not None and v.get('codfornec') != f_fornec:
            continue
        if q and q not in (v.get('descricao') or '').lower() and q not in cps:
            continue
        out.append({
            'codprod':     int(cps),
            'descricao':   v.get('descricao') or f'Produto {cps}',
            'codepto':     v.get('codepto'),
            'depto_nome':  deptos_nomes.get(str(v.get('codepto'))) if v.get('codepto') is not None else None,
            'codfornec':   v.get('codfornec'),
            'fornec_nome': v.get('fornec_nome'),
            'venda_12m':   round(v.get('venda_12m') or 0, 2),
        })
    out.sort(key=lambda x: x['venda_12m'], reverse=True)
    return jsonify({'ok': True, 'total': len(out), 'produtos': out[:limit]})


def _radar_vendedor_filtro():
    """Lê ?vendedor=CODUSUR — SÓ admin/viewer (outros roles já travados pela sessão).
    Retorna int ou None."""
    if session.get('role') not in ('admin', 'viewer'):
        return None
    raw = (request.args.get('vendedor') or '').strip()
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _radar_filtrar_carteira_idx(carteira_idx):
    """Aplica o filtro de supervisor/vendedor escolhido (admin/viewer) sobre o índice de
    clientes do cadastro. Vendedor tem precedência. Retorna o idx filtrado (ou o mesmo)."""
    if session.get('role') not in ('admin', 'viewer'):
        return carteira_idx
    vend = _radar_vendedor_filtro()
    if vend is not None:
        return {k: v for k, v in carteira_idx.items() if v.get('codusur') == vend}
    sup = _supervisores_filtro()
    if sup:
        sset = set(sup)
        return {k: v for k, v in carteira_idx.items() if v.get('codsupervisor') in sset}
    return carteira_idx


def _radar_status(dias_parado, venda_rec, venda_ant, dias, datas=None, hoje=None):
    """Situação do cliente em relação ao produto — a MESMA régua do app e da Carteira (pedido.situacao_radar):
    ativo (comprando, dentro do ciclo dele) · atrasado (passou do ciclo) · parou (3× o ciclo sem comprar).
    Sem as datas (caminho DAX) cai na janela: até 1 janela ativo, até 2 atrasado, depois parou.
    (Antes: parou/perdido por janela fixa e "esfriando" por queda de volume — sem olhar o ciclo.)"""
    if datas and hoje:
        return ped_mod.situacao_radar(datas, hoje, dias)[0]
    if dias_parado is None or dias_parado > 2 * dias:
        return 'parou'
    return 'atrasado' if dias_parado > dias else 'ativo'


def _radar_detalhe_rows(codprod, dias):
    """Núcleo do detalhe: por cliente (no escopo de CADASTRO), métricas do produto +
    janela recente vs anterior (queda de volume) + flag troca-vs-abandono. Retorna
    (produto_info, linhas). Sem cache (o endpoint cacheia o payload final)."""
    from datetime import date as _date

    info = _carregar_produtos_map().get(str(codprod)) or {}
    codepto = info.get('codepto')
    d2 = 2 * dias
    f_prod = f"FATURAMENTO_VENDAS[CODPROD] = {int(codprod)}"

    queries = {
        'cli': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS, {f_prod} && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "Ultima",   MAX(FATURAMENTO_VENDAS[DTSAIDA]),
    "Venda12m", [VENDA LIQUIDA],
    "Qt12m",    SUM(FATURAMENTO_VENDAS[QT])
)""",
        'rec': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS, {f_prod} && FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {dias}),
    "VendaRec", [VENDA LIQUIDA],
    "QtRec",    SUM(FATURAMENTO_VENDAS[QT])
)""",
        'ant': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS, {f_prod}
        && FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {d2}
        && FATURAMENTO_VENDAS[DTSAIDA] < TODAY() - {dias}),
    "VendaAnt", [VENDA LIQUIDA],
    "QtAnt",    SUM(FATURAMENTO_VENDAS[QT])
)""",
    }
    # Canibalização: clientes que compraram OUTRO produto do MESMO depto nos últimos `dias`.
    if codepto is not None:
        queries['canib'] = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[CODEPTO] = {int(codepto)}
        && FATURAMENTO_VENDAS[CODPROD] <> {int(codprod)}
        && FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {dias})
)"""
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        _det = provider_sql.radar_produto_detalhe(codprod, dias, codepto)
        cli_rows, rec_idx, ant_idx, canib = _det['cli'], _det['rec'], _det['ant'], _det['canib']
        datas_idx = _det.get('datas') or {}
        hoje = provider_sql.hoje_analitico()
    else:
        resultados = _executar_dax_paralelo_n(queries, max_workers=4)
        rec_idx = {r['CODCLI']: r for r in clean_rows(_todas_linhas(resultados['rec'])) if r.get('CODCLI') is not None}
        ant_idx = {r['CODCLI']: r for r in clean_rows(_todas_linhas(resultados['ant'])) if r.get('CODCLI') is not None}
        canib = set()
        if 'canib' in resultados:
            canib = {r['CODCLI'] for r in clean_rows(_todas_linhas(resultados['canib'])) if r.get('CODCLI') is not None}
        cli_rows = clean_rows(_todas_linhas(resultados['cli']))
        hoje = _date.today()
    carteira_idx = {c['codcli']: c for c in _carteira_no_escopo()}   # recorte por cadastro
    carteira_idx = _radar_filtrar_carteira_idx(carteira_idx)         # +filtro supervisor/vendedor (admin)

    linhas = []
    for r in cli_rows:
        cc = r.get('CODCLI')
        if cc is None or cc not in carteira_idx:   # fora do escopo do usuário
            continue
        ultima = r.get('Ultima')
        dias_parado = None
        if ultima:
            try:
                dias_parado = (hoje - _date.fromisoformat(str(ultima)[:10])).days
            except ValueError:
                dias_parado = None
        venda_rec = (rec_idx.get(cc, {}).get('VendaRec')) or 0
        qt_rec    = (rec_idx.get(cc, {}).get('QtRec')) or 0
        venda_ant = (ant_idx.get(cc, {}).get('VendaAnt')) or 0
        qt_ant    = (ant_idx.get(cc, {}).get('QtAnt')) or 0
        ds = (datas_idx.get(cc) if CONFIG['data_source'] == 'postgres' else None) or None
        status = _radar_status(dias_parado, venda_rec, venda_ant, dias, ds, hoje)
        parou = status in ('atrasado', 'parou')
        meta = carteira_idx.get(cc, {})
        linhas.append({
            'codcli':        cc,
            'cliente':       meta.get('cliente') or f'Cliente #{cc}',
            'cidade':        meta.get('cidade'),
            'uf':            meta.get('uf'),
            'vendedor':      meta.get('vendedor'),
            'codusur':       meta.get('codusur'),
            'telefone':      meta.get('telefone'),
            'ultima_compra': str(ultima)[:10] if ultima else None,
            'dias_parado':   dias_parado,
            'venda_12m':     round(r.get('Venda12m') or 0, 2),
            'qt_12m':        round(r.get('Qt12m') or 0, 2),
            'venda_rec':     round(venda_rec, 2),
            'qt_rec':        round(qt_rec, 2),
            'venda_ant':     round(venda_ant, 2),
            'qt_ant':        round(qt_ant, 2),
            'status':        status,
            'ritmo_dias':    ped_mod.ritmo_produto(ds, hoje) if ds else None,
            # parou DESTE produto mas comprou OUTRO do mesmo depto → trocou (não é churn puro)
            'trocou':        bool(parou and cc in canib),
        })
    gen = _clientes_genericos()
    linhas = [l for l in linhas if l.get('codcli') not in gen]   # CONSUMIDOR FINAL não "para"
    linhas.sort(key=lambda x: x['venda_12m'], reverse=True)   # potencial de recuperação
    return info, linhas


@app.route('/api/radar/produto/<int:codprod>')
@login_required
def api_radar_produto(codprod):
    """Detalhe: clientes que compram/compravam o produto, com status de recência,
    queda de volume (recente vs anterior) e flag troca-vs-abandono. Escopo por cadastro."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    sup = _supervisores_filtro()
    vend = _radar_vendedor_filtro()
    key = cache_key_for_user(f'radar:produto:{codprod}:v2',
                             {'dias': dias, 'supervisor': _sup_cache_key(sup), 'vendedor': vend if vend is not None else '-'})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    info, linhas = _radar_detalhe_rows(codprod, dias)

    deptos_nomes = _carregar_deptos_map()['deptos']
    codepto = info.get('codepto')
    parados = [c for c in linhas if c['status'] in ('atrasado', 'parou')]
    resp = {
        'ok': True,
        'codprod': codprod,
        'dias': dias,
        'produto': {
            'codprod':     codprod,
            'descricao':   info.get('descricao') or f'Produto {codprod}',
            'codepto':     codepto,
            'depto_nome':  deptos_nomes.get(str(codepto)) if codepto is not None else None,
            'fornec_nome': info.get('fornec_nome'),
        },
        'kpis': {
            'clientes':         len(linhas),
            'parados':          len(parados),
            'esfriou_ou_parou': len(parados),   # compat: hoje = atrasados + pararam
            'atrasados':        sum(1 for c in linhas if c['status'] == 'atrasado'),
            'pararam':          sum(1 for c in linhas if c['status'] == 'parou'),
            'trocaram':         sum(1 for c in parados if c['trocou']),
            'receita_em_risco': round(sum(c['venda_12m'] for c in parados), 2),
        },
        'rows': linhas,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


def _radar_filtrar_fornec(rows, fornecedor):
    """Filtra as linhas do board pelo fornecedor (codfornec do produto). Sem fornecedor → intacto.
    Em memória sobre a lista já cacheada — combina em E com o escopo supervisor/vendedor."""
    if not fornecedor:
        return rows
    try:
        cf = int(fornecedor)
    except (TypeError, ValueError):
        return rows
    return [r for r in rows if r.get('codfornec') == cf]


def _radar_frag_codcli():
    """Fragmento DAX que restringe o board do Radar AOS MESMOS clientes que o drill lista.

    ⚠️ Existe porque o board e o drill usavam réguas DIFERENTES de escopo (achado do diretor,
    08/2026: o board dizia "1 cliente perdido" e o drill abria vazio):

        board (admin c/ filtro) → por VENDA:    FATURAMENTO_VENDAS[CODSUPERVISOR]  (quem VENDEU)
        drill                   → por CADASTRO: PCCLIENT[CODUSUR1]                 (de quem o cliente É)

    Medido no BI: **21,7% dos clientes** (1.502 de 6.922, R$ 6,0 mi em 12m) são atendidos por
    vendedor de outro time. Caso real do produto 58832: o cliente 1578 teve a venda feita por um
    vendedor do supervisor 4 mas está cadastrado no CODUSUR 29 — o board o contava, o drill o
    descartava, e a tela abria "Nenhum cliente".

    Agora as duas pontas partem do MESMO conjunto: `_radar_filtrar_carteira_idx` sobre
    `_carteira_no_escopo`, que é literalmente o que o drill usa para montar a lista.

    ⚠️ Sem filtro de supervisor/vendedor o admin continua SEM restrição (`''`) — é a visão padrão
    da tela e ela não pode mudar. Só o caminho COM filtro é que estava errado.

    Retorna (frag, ok). `ok=False` = escopo grande demais para caber no DAX; o chamador decide.
    Hoje o maior supervisor tem 1.373 clientes, então o caso não acontece — o guard existe para
    não virar bug silencioso se a base crescer.
    """
    role = session.get('role')
    if role not in ('admin', 'viewer'):
        return _frag_codcli_cadastro()          # não-admin: trava de RBAC, inalterada

    vend = _radar_vendedor_filtro()
    sup = _supervisores_filtro()
    if vend is None and not sup:
        return ('', True)                        # sem filtro escolhido: empresa toda, como sempre

    idx = _radar_filtrar_carteira_idx({c['codcli']: c for c in _carteira_no_escopo()
                                       if c.get('codcli') is not None})
    escopo = set(idx)
    if not escopo:
        # filtro que não casa nenhum cliente de CADASTRO: o board tem de vir vazio, não inteiro.
        return (' && FALSE()', True)
    if len(escopo) <= 2500:
        lista = ', '.join(str(c) for c in sorted(escopo))
        return (f' && FATURAMENTO_VENDAS[CODCLI] IN {{{lista}}}', True)
    todos = {c['codcli'] for c in _carregar_carteira_full() if c.get('codcli') is not None}
    complemento = todos - escopo
    if len(complemento) <= 2500:
        lista = ', '.join(str(c) for c in sorted(complemento))
        return (f' && NOT(FATURAMENTO_VENDAS[CODCLI] IN {{{lista}}})', True)
    return ('', False)


def _radar_lista(valor):
    """'alta' (produtos que cresceram) ou 'queda' (default, o board original)."""
    return 'alta' if valor == 'alta' else 'queda'


def _radar_board_full(dias, lista='queda'):
    """Lista COMPLETA de produtos sangrando (janela recente vs anterior), ordenada por queda de
    receita desc, no escopo da SESSÃO (supervisor/vendedor/cadastro). Cacheada por (dias, escopo).
    SEM filtro de fornecedor (esse é aplicado depois, em memória). Reusada pelo board e exports.
    `lista='alta'` devolve os que CRESCERAM, ordenados por receita ganha."""
    payload = _radar_board_payload(dias)
    if lista == 'alta':
        return payload.get('alta') or []
    return payload['rows']


def _radar_totais(rows, por_fornec, fornecedor=None):
    """Cards do topo do board (10/2026, pedido do João Victor: "um card com o total de receita
    perdida"). `rows` já vem filtrado por fornecedor; `por_fornec` é o agregado de TODOS os
    produtos do escopo (inclusive os que cresceram), por codfornec.

    ⚠️ A queda sozinha é BRUTA: o board descarta quem cresceu, então "R$ 150 mil em queda" num
    vendedor que cresceu no total assustaria sem motivo. Por isso o saldo do período viaja junto.
    ⚠️ Soma a lista INTEIRA, nunca o top 200 que a tela mostra.
    ⚠️ Não há total de "clientes perdidos": o mesmo cliente que parou 5 produtos contaria 5 vezes."""
    if fornecedor:
        try:
            chaves = {str(int(fornecedor))}
        except (TypeError, ValueError):
            chaves = None
    else:
        chaves = None
    agg = [v for k, v in (por_fornec or {}).items() if chaves is None or k in chaves]
    venda_ant = round(sum(v.get('ant') or 0 for v in agg), 2)
    venda_rec = round(sum(v.get('rec') or 0 for v in agg), 2)
    queda = round(sum(r.get('queda_receita') or 0 for r in rows), 2)
    top10 = round(sum(r.get('queda_receita') or 0 for r in rows[:10]), 2)
    saldo = round(venda_rec - venda_ant, 2)
    return {
        'queda_total':  queda,
        'n_queda':      len(rows),
        'ganho_total':  round(sum(v.get('ganho') or 0 for v in agg), 2),
        'n_alta':       sum(int(v.get('n_alta') or 0) for v in agg),
        'venda_ant':    venda_ant,
        'venda_rec':    venda_rec,
        'saldo':        saldo,
        'saldo_pct':    round(saldo / venda_ant, 4) if venda_ant else None,
        'top10_pct':    round(top10 / queda, 4) if queda else None,
    }


def _radar_board_payload(dias):
    """Payload cacheado do board: `rows` (só quem caiu) + `por_fornec` (agregado de todos)."""
    d2 = 2 * dias
    sup = _supervisores_filtro()
    vend = _radar_vendedor_filtro()
    # ⚠️ `v` na chave = VERSAO DO PAYLOAD. Sem ela, um deploy que muda a forma ou o significado
    # do board continua servindo o payload velho do cache ate o TTL expirar — e ninguem percebe,
    # porque nao da erro. Subiu para 2 em 08/2026 com duas mudancas: escopo por CADASTRO e
    # `clientes_perdidos` por CONJUNTO. **Suba sempre que mudar o resultado desta funcao.**
    # v3 (10/2026): o payload ganhou `por_fornec` (cards de total do board); v4: lista `alta`.
    key = cache_key_for_user('radar:board',
                             {'v': 5, 'dias': dias, 'supervisor': _sup_cache_key(sup),
                              'vendedor': vend if vend is not None else '-'})
    cached = _cache_get(key)
    if cached:
        return cached

    # Escopo por CADASTRO nas DUAS pontas — board e drill partem do mesmo conjunto de clientes.
    # ⚠️ Até 08/2026 o caminho admin filtrava por VENDA (`FATURAMENTO_VENDAS[CODSUPERVISOR]`)
    # enquanto o drill filtrava por CADASTRO, e as duas telas discordavam: o board dizia
    # "1 cliente perdido" e o drill abria "Nenhum cliente". Ver `_radar_frag_codcli`.
    # O caminho postgres logo abaixo JÁ usava cadastro — era o Power BI que destoava.
    frag, ok = _radar_frag_codcli()
    rbac_frag = frag if ok else ((f" && {aplicar_rbac_dax()}") if aplicar_rbac_dax() else '')

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        # Escopo por CODCLI (espelha o rbac_frag: admin/viewer sem filtro → empresa toda = None;
        # com filtro de vendedor/supervisor OU não-admin → clientes do escopo/cadastro).
        if session.get('role') in ('admin', 'viewer') and vend is None and not sup:
            codclis = None
        else:
            _idx = _radar_filtrar_carteira_idx({c['codcli']: c for c in _carteira_no_escopo()})
            codclis = list(_idx.keys())
        rec, ant, perdidos = provider_sql.radar_board(dias, None, codclis)
    else:
        queries = {
            'rec': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {dias}{rbac_frag}),
    "VendaRec", [VENDA LIQUIDA],
    "CliRec",   DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI])
)""",
            'ant': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {d2}
        && FATURAMENTO_VENDAS[DTSAIDA] < TODAY() - {dias}{rbac_frag}),
    "VendaAnt", [VENDA LIQUIDA],
    "CliAnt",   DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI])
)""",
            # ⚠️ PERDIDOS de verdade = quem comprou o produto na janela ANTERIOR e cuja ÚLTIMA
            # compra DELE ficou antes da janela recente. NÃO é `CliAnt - CliRec` (saldo de
            # contagens): se 20 clientes param e 20 novos entram, o saldo dá zero e esconde os 20
            # que saíram. Medido no BI real (08/2026, janela 60d): dos 1.557 produtos do board,
            # **1.091 (70,1%) subestimavam**, escondendo 14.193 clientes no total — e vários
            # mostravam ZERO com mais de 100 clientes parados (o 57889 dizia 28 contra 266).
            # A coluna também é opção de ORDENAÇÃO do board, então o ranking saía errado.
            #
            # ⚠️ Não dá para trazer os pares produto×cliente e fazer a diferença em Python: são
            # ~119 mil pares em 60 dias e ~158 mil em 90, e o `executeQueries` corta em 100.000
            # em silêncio. Por isso o conjunto se resolve no DAX. Custo medido: 1,5s, 2.497 linhas.
            'perdidos': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FILTER(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {d2}{rbac_frag}),
    "CliPerdidos",
        COUNTROWS(
            FILTER(
                ADDCOLUMNS(
                    SUMMARIZE(FATURAMENTO_VENDAS, FATURAMENTO_VENDAS[CODCLI]),
                    "@ult", CALCULATE(MAX(FATURAMENTO_VENDAS[DTSAIDA]))
                ),
                [@ult] < TODAY() - {dias}
            )
        )
)""",
        }
        resultados = _executar_dax_paralelo_n(queries, max_workers=3)

        rec = {r['CODPROD']: r for r in clean_rows(_todas_linhas(resultados['rec'])) if r.get('CODPROD') is not None}
        ant = {r['CODPROD']: r for r in clean_rows(_todas_linhas(resultados['ant'])) if r.get('CODPROD') is not None}
        perdidos = {r['CODPROD']: int(r.get('CliPerdidos') or 0)
                    for r in clean_rows(_todas_linhas(resultados['perdidos'])) if r.get('CODPROD') is not None}

    prod_idx = _carregar_produtos_map()
    deptos_nomes = _carregar_deptos_map()['deptos']

    out = []
    alta = []           # produtos que CRESCERAM (lista "Em alta")
    por_fornec = {}     # {str(codfornec): {ant, rec, ganho, n_alta}} — TODOS os produtos
    for cp in set(rec) | set(ant):
        v_rec = (rec.get(cp, {}).get('VendaRec')) or 0
        v_ant = (ant.get(cp, {}).get('VendaAnt')) or 0
        # `CliRec`/`CliAnt` seguem sendo lidos das queries mas NAO formam mais o
        # `clientes_perdidos` — a diferenca deles era o saldo que escondia churn (ver a query
        # 'perdidos'). Ficam expostos porque respondem "quantos clientes compraram em cada
        # janela", que e outra pergunta e continua valida.
        c_rec = (rec.get(cp, {}).get('CliRec')) or 0
        c_ant = (ant.get(cp, {}).get('CliAnt')) or 0
        queda = round(v_ant - v_rec, 2)
        info = prod_idx.get(str(cp)) or {}
        pf = por_fornec.setdefault(str(info.get('codfornec')), {'ant': 0.0, 'rec': 0.0, 'ganho': 0.0, 'n_alta': 0})
        pf['ant'] += v_ant
        pf['rec'] += v_rec
        codepto = info.get('codepto')
        if queda < 0:
            pf['ganho'] += -queda
            pf['n_alta'] += 1
            # Lista "Em alta" (card Produtos em alta clicável): responde "o cliente parou ou
            # TROCOU?" — o item que sobe no mesmo depto de um que caiu. Venda anterior zero =
            # produto novo na janela: `pct_alta` None (a tela mostra "novo"), não infinito.
            alta.append({
                'codprod':       cp,
                'descricao':     info.get('descricao') or f'Produto {cp}',
                'codepto':       codepto,
                'depto_nome':    deptos_nomes.get(str(codepto)) if codepto is not None else None,
                'codfornec':     info.get('codfornec'),
                'fornec_nome':   info.get('fornec_nome'),
                'venda_rec':     round(v_rec, 2),
                'venda_ant':     round(v_ant, 2),
                'ganho_receita': -queda,
                'pct_alta':      round((-queda / v_ant), 4) if v_ant else None,
                'clientes_rec':  int(c_rec),
                'clientes_ant':  int(c_ant),
            })
        if queda <= 0:
            continue   # board só mostra quem está sangrando (perdeu receita)
        out.append({
            'codprod':           cp,
            'descricao':         info.get('descricao') or f'Produto {cp}',
            'codepto':           codepto,
            'depto_nome':        deptos_nomes.get(str(codepto)) if codepto is not None else None,
            'codfornec':         info.get('codfornec'),
            'fornec_nome':       info.get('fornec_nome'),
            'venda_rec':         round(v_rec, 2),
            'venda_ant':         round(v_ant, 2),
            'queda_receita':     queda,
            'clientes_rec':      int(c_rec),
            'clientes_ant':      int(c_ant),
            'pct_queda':         round((queda / v_ant), 4) if v_ant else None,
            # conjunto (quem parou), nao saldo de contagens — ver a query 'perdidos'
            'clientes_perdidos': int(perdidos.get(cp, 0)),
        })
    out.sort(key=lambda x: x['queda_receita'], reverse=True)
    alta.sort(key=lambda x: x['ganho_receita'], reverse=True)
    payload = {'ok': True, 'dias': dias, 'total': len(out), 'rows': out, 'alta': alta,
               'por_fornec': por_fornec}
    _cache_set(key, payload, 'dax_agregado')
    return payload


# Métricas de ordenação do board (mesmas do select "Ordenar board por" do front).
_RADAR_BOARD_METRICAS = {
    'queda_receita':     'Receita em risco',
    'clientes_perdidos': 'Clientes que pararam (pelo ciclo)',
    'pct_queda':         '% de queda',
}


# Lista "Em alta" (mesmas do select quando o card Produtos em alta está ativo).
_RADAR_ALTA_METRICAS = {
    'ganho_receita': 'Receita ganha',
    'pct_alta':      '% de alta',
    'clientes_rec':  'Clientes na janela recente',
}


def _radar_board_ordenar(rows, metrica, lista='queda'):
    """Ordena as linhas do board pela métrica escolhida (desc). Default = a 1ª da lista."""
    metricas = _RADAR_ALTA_METRICAS if lista == 'alta' else _RADAR_BOARD_METRICAS
    if metrica not in metricas:
        metrica = next(iter(metricas))
    return sorted(rows, key=lambda r: (r.get(metrica) or 0), reverse=True), metrica


def _radar_fornec_nome(codfornec):
    """Nome do fornecedor a partir do catálogo de produtos (codfornec int). None se não achar.
    Usa produtos_map (codfornec já normalizado) — evita o mismatch de chave float do
    fornecedores_map ('113.0' vs '113')."""
    try:
        cf = int(codfornec)
    except (TypeError, ValueError):
        return None
    for v in _carregar_produtos_map().values():
        c = v.get('codfornec')
        if c is not None:
            try:
                if int(c) == cf:
                    return v.get('fornec_nome')
            except (TypeError, ValueError):
                pass
    return None


def _nome_arquivo_radar_board(ext, dias, metrica):
    """Nome do arquivo do board do Radar, baseado nos filtros ativos (resolvidos pra nomes).
    Ex: radar_board_60d_receita-risco_AFONSO_ES-SUL_BOMBRIL_2026-07-06.csv"""
    from datetime import date as _date
    slug_metrica = {'queda_receita': 'receita-risco', 'clientes_perdidos': 'clientes-perdidos',
                    'pct_queda': 'pct-queda', 'ganho_receita': 'receita-ganha',
                    'pct_alta': 'pct-alta', 'clientes_rec': 'clientes'}.get(metrica, 'receita-risco')
    partes = [f"{dias}d"] + (['em-alta'] if metrica in _RADAR_ALTA_METRICAS else []) + [slug_metrica]

    vend = _radar_vendedor_filtro()
    if vend is not None:
        v = _carregar_vendedores_map().get(str(vend))
        partes.append(_slug_export(v.get('nome') if v else f'RCA{vend}'))
    else:
        for cs in (_supervisores_filtro() or []):
            s = _carregar_supervisores_map().get(str(cs))
            partes.append(_slug_export(s.get('nome') if s else f'Sup{cs}'))
    fornecedor = request.args.get('fornecedor')
    if fornecedor:
        nome = _radar_fornec_nome(fornecedor) or f'Fornec{fornecedor}'
        partes.append(_slug_export(nome))

    partes_limpas = [p.replace(' ', '_') for p in partes if p]
    base = '_'.join(['radar_board'] + partes_limpas)
    return f"{base}_{_date.today().isoformat()}.{ext}"


@app.route('/api/radar/board/csv')
@login_required
def api_radar_board_csv():
    """CSV do board (produtos perdendo receita) — respeita janela/escopo/fornecedor + ordenação."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60
    fornecedor = request.args.get('fornecedor')
    lista = _radar_lista(request.args.get('lista'))
    rows = _radar_filtrar_fornec(_radar_board_full(dias, lista), fornecedor)
    rows, metrica = _radar_board_ordenar(rows, request.args.get('sort'), lista)

    if lista == 'alta':
        cabecalho = ['#', 'CodProd', 'Produto', 'Departamento', 'Fornecedor', 'ReceitaGanha',
                     'PctAlta', 'ClientesAntes', 'ClientesAgora', 'VendaAnterior', 'VendaRecente']
    else:
        cabecalho = ['#', 'CodProd', 'Produto', 'Departamento', 'Fornecedor', 'ReceitaEmRisco',
                     'PctQueda', 'ClientesPerdidos', 'VendaAnterior', 'VendaRecente']

    def gerar():
        yield CSV_PREAMBULO  # BOM UTF-8
        yield _csv_linha(cabecalho)
        for i, r in enumerate(rows, 1):
            base = [i, r.get('codprod'), r.get('descricao'), r.get('depto_nome'), r.get('fornec_nome')]
            if lista == 'alta':
                pct = r.get('pct_alta')
                yield _csv_linha(base + [
                    r.get('ganho_receita'), (round(pct * 100, 1) if pct is not None else 'novo'),
                    r.get('clientes_ant'), r.get('clientes_rec'), r.get('venda_ant'), r.get('venda_rec'),
                ])
                continue
            pct = r.get('pct_queda')
            yield _csv_linha(base + [
                r.get('queda_receita'), (round(pct * 100, 1) if pct is not None else ''),
                r.get('clientes_perdidos'), r.get('venda_ant'), r.get('venda_rec'),
            ])

    nome = _nome_arquivo_radar_board('csv', dias, metrica)
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _gerar_pdf_radar_board(rows, dias, metrica, resumo='', lista='queda'):
    """PDF do board do Radar (produtos perdendo receita). Landscape A4, zebra — igual aos outros."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2*cm, rightMargin=1.2*cm, topMargin=1.2*cm, bottomMargin=1.5*cm,
        title=f"Radar Board JOGA {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    alta = (lista == 'alta')
    titulo = 'Produtos em alta' if alta else 'Produtos perdendo receita'
    story.append(Paragraph(f'<b>JOGA Analytics</b> — Radar · {titulo}', titulo_style))
    rotulo = (_RADAR_ALTA_METRICAS if alta else _RADAR_BOARD_METRICAS).get(metrica, '')
    sub = (f"Gerado em {_date.today().strftime('%d/%m/%Y')} · janela {dias}d · "
           f"ordenado por {rotulo} · {len(rows)} produtos"
           + (f" · {resumo}" if resumo else ''))
    story.append(Paragraph(sub, sub_style))
    story.append(Spacer(1, 0.3*cm))

    if alta:
        header = ['#', 'Produto', 'Departamento', 'Fornecedor', 'Receita ganha', '% alta', 'Clientes antes -> agora']
    else:
        header = ['#', 'Produto', 'Departamento', 'Fornecedor', 'Receita em risco', '% queda', 'Clientes perdidos']
    data = [header]
    for i, r in enumerate(rows, 1):
        base = [i, (r.get('descricao') or '')[:40], (r.get('depto_nome') or '')[:20],
                (r.get('fornec_nome') or '')[:26]]
        if alta:
            pct = r.get('pct_alta')
            data.append(base + [
                f"R$ {(r.get('ganho_receita') or 0):,.0f}".replace(',', '.'),
                (f"+{pct*100:.0f}%" if pct is not None else 'novo'),
                f"{r.get('clientes_ant') or 0} -> {r.get('clientes_rec') or 0}",
            ])
            continue
        pct = r.get('pct_queda')
        data.append(base + [
            f"R$ {(r.get('queda_receita') or 0):,.0f}".replace(',', '.'),
            (f"{pct*100:.0f}%" if pct is not None else '—'),
            r.get('clientes_perdidos') or 0,
        ])
    tbl = Table(data, repeatRows=1,
                colWidths=[1*cm, 7.5*cm, 3.6*cm, 5.2*cm, 3*cm, 1.8*cm, 2.4*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 7),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (4,0), (4,-1), 'RIGHT'),
        ('ALIGN',      (5,0), (6,-1), 'CENTER'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 3),
        ('RIGHTPADDING',(0,0), (-1,-1), 3),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


@app.route('/api/radar/board/pdf')
@login_required
def api_radar_board_pdf():
    """PDF do board (produtos perdendo receita) — respeita janela/escopo/fornecedor + ordenação."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60
    fornecedor = request.args.get('fornecedor')
    lista = _radar_lista(request.args.get('lista'))
    rows = _radar_filtrar_fornec(_radar_board_full(dias, lista), fornecedor)
    rows, metrica = _radar_board_ordenar(rows, request.args.get('sort'), lista)

    # Resumo (fornecedor/escopo) pro subtítulo do PDF
    parts = []
    vend = _radar_vendedor_filtro()
    if vend is not None:
        v = _carregar_vendedores_map().get(str(vend))
        parts.append(f"Vendedor: {v.get('nome') if v else vend}")
    else:
        for cs in (_supervisores_filtro() or []):
            s = _carregar_supervisores_map().get(str(cs))
            parts.append(f"Time: {s.get('nome') if s else cs}")
    if fornecedor:
        parts.append(f"Fornecedor: {_radar_fornec_nome(fornecedor) or fornecedor}")

    pdf_bytes = _gerar_pdf_radar_board(rows, dias, metrica, resumo=' · '.join(parts), lista=lista)
    nome = _nome_arquivo_radar_board('pdf', dias, metrica)
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


@app.route('/api/radar/fornecedores')
@login_required
def api_radar_fornecedores():
    """Fornecedores presentes no catálogo do Radar (produtos vendidos nos últimos 12m), pro
    autocomplete do filtro. Derivado do produtos_map cacheado → sem query nova. Lista completa
    (não é top-N), ordenada por nome."""
    idx = _carregar_produtos_map()
    vistos = {}
    for v in idx.values():
        cf = v.get('codfornec')
        if cf is None:
            continue
        try:
            cf = int(cf)   # DAX manda float (113.0) → int limpo pro autocomplete/URL
        except (TypeError, ValueError):
            continue
        vistos.setdefault(cf, v.get('fornec_nome') or f'Fornec {cf}')
    fornecedores = [{'codfornec': cf, 'nome': nome} for cf, nome in vistos.items()]
    fornecedores.sort(key=lambda x: (x['nome'] or '').lower())
    return jsonify({'ok': True, 'total': len(fornecedores), 'fornecedores': fornecedores})


@app.route('/api/radar/board')
@login_required
def api_radar_board():
    """Board (Nível 1): produtos que mais perderam receita — janela recente vs anterior.
    Métrica principal = queda de receita (venda anterior − venda recente). Escopo por cadastro.

    Nota: 'receita em risco' aqui é o proxy barato 'queda de receita no período' (agrupa só por
    produto). A receita em risco PRECISA por cliente sai no detalhe (/api/radar/produto/<x>)."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
        limit = max(10, min(int(request.args.get('limit', 200)), 1000))
    except (TypeError, ValueError):
        dias, limit = 60, 200
    fornecedor = request.args.get('fornecedor')
    lista = _radar_lista(request.args.get('lista'))
    payload = _radar_board_payload(dias)
    queda = _radar_filtrar_fornec(payload['rows'], fornecedor)
    # os cards são sempre os mesmos — a lista só troca a TABELA
    totais = _radar_totais(queda, payload.get('por_fornec'), fornecedor)
    full = _radar_filtrar_fornec(_radar_board_full(dias, lista), fornecedor) if lista == 'alta' else queda
    return jsonify({'ok': True, 'dias': dias, 'lista': lista, 'total': len(full),
                    'rows': full[:limit], 'totais': totais})


_RADAR_STATUS_PT = {'ativo': 'Comprando', 'atrasado': 'Atrasado', 'parou': 'Parou'}


def _radar_situacao(c):
    """Rótulo troca-vs-abandono pra quem parou; vazio pra quem ainda compra."""
    if c['status'] not in ('atrasado', 'parou'):
        return ''
    return 'Trocou (outro do depto)' if c.get('trocou') else 'Abandonou'


@app.route('/api/radar/produto/<int:codprod>/csv')
@login_required
def api_radar_produto_csv(codprod):
    """CSV da lista COMPLETA de clientes do produto (escopo de cadastro)."""
    from datetime import date as _date
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60
    info, linhas = _radar_detalhe_rows(codprod, dias)

    cabecalho = ['CodCli', 'Cliente', 'Cidade', 'UF', 'UltimaCompra', 'DiasParado', 'Situacao',
                 'Situacao_Troca', 'Venda12m', 'Qtd12m', 'VendaAnterior', 'VendaRecente', 'Vendedor', 'Telefone']

    def gerar():
        yield CSV_PREAMBULO  # BOM UTF-8
        yield _csv_linha(cabecalho)
        for c in linhas:
            yield _csv_linha([
                c.get('codcli'), c.get('cliente'), c.get('cidade'), c.get('uf'),
                c.get('ultima_compra'), c.get('dias_parado'),
                _RADAR_STATUS_PT.get(c.get('status'), c.get('status')), _radar_situacao(c),
                c.get('venda_12m'), c.get('qt_12m'), c.get('venda_ant'), c.get('venda_rec'),
                c.get('vendedor'), c.get('telefone'),
            ])

    nome = f"radar_produto_{codprod}_{dias}dias_{_date.today().isoformat()}.csv"
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _gerar_pdf_radar_produto(produto, linhas, dias=60):
    """PDF da lista de clientes do produto. Mesma estética dos outros exports (landscape A4)."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2*cm, rightMargin=1.2*cm, topMargin=1.2*cm, bottomMargin=1.5*cm,
        title=f"Radar Produto {produto.get('codprod')} {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    story.append(Paragraph(f"<b>JOGA Analytics</b> — Radar · {produto.get('descricao') or ''}", titulo_style))
    parados = [c for c in linhas if c['status'] in ('atrasado', 'parou')]
    sub = (f"Gerado em {_date.today().strftime('%d/%m/%Y')} · {produto.get('depto_nome') or ''}"
           f" · {produto.get('fornec_nome') or ''} · {len(linhas)} clientes · {len(parados)} pararam (≥ {dias} dias)")
    story.append(Paragraph(sub, sub_style))
    story.append(Spacer(1, 0.3*cm))

    header = ['Cliente', 'Cidade/UF', 'Última compra', 'Dias', 'Situação', 'Troca/Abandono',
              'Comprava (R$)', 'Agora (R$)', 'Venda 12m', 'Vendedor', 'Telefone']
    data = [header]
    for c in linhas:
        cidade_uf = f"{(c.get('cidade') or '')[:16]}/{c.get('uf') or ''}"
        data.append([
            (c.get('cliente') or '')[:34],
            cidade_uf,
            str(c.get('ultima_compra') or '')[:10],
            c.get('dias_parado') if c.get('dias_parado') is not None else '',
            _RADAR_STATUS_PT.get(c.get('status'), ''),
            _radar_situacao(c),
            f"R$ {(c.get('venda_ant') or 0):,.0f}".replace(',', '.'),
            f"R$ {(c.get('venda_rec') or 0):,.0f}".replace(',', '.'),
            f"R$ {(c.get('venda_12m') or 0):,.0f}".replace(',', '.'),
            (c.get('vendedor') or '')[:18],
            c.get('telefone') or '',
        ])
    tbl = Table(data, repeatRows=1,
                colWidths=[5.2*cm, 3*cm, 2*cm, 1.1*cm, 1.8*cm, 3*cm, 2.1*cm, 2.1*cm, 2.1*cm, 3*cm, 2.3*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 6.5),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (3,0), (3,-1), 'CENTER'),
        ('ALIGN',      (6,0), (8,-1), 'RIGHT'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 3),
        ('RIGHTPADDING',(0,0), (-1,-1), 3),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


@app.route('/api/radar/produto/<int:codprod>/pdf')
@login_required
def api_radar_produto_pdf(codprod):
    """PDF da lista COMPLETA de clientes do produto (escopo de cadastro)."""
    from datetime import date as _date
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60
    info, linhas = _radar_detalhe_rows(codprod, dias)
    deptos_nomes = _carregar_deptos_map()['deptos']
    codepto = info.get('codepto')
    produto = {
        'codprod': codprod,
        'descricao': info.get('descricao') or f'Produto {codprod}',
        'depto_nome': deptos_nomes.get(str(codepto)) if codepto is not None else None,
        'fornec_nome': info.get('fornec_nome'),
    }
    pdf_bytes = _gerar_pdf_radar_produto(produto, linhas, dias=dias)
    nome = f"radar_produto_{codprod}_{dias}dias_{_date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


@app.route('/api/radar/produto/<int:codprod>/cliente/<int:codcli>/serie')
@login_required
def api_radar_produto_cliente_serie(codprod, codcli):
    """Drill: série mensal (12m) das compras DESTE produto por ESTE cliente (sparkline).
    Guarda de escopo: cliente precisa estar no cadastro do usuário (404 fora)."""
    carteira_idx = {c['codcli']: c for c in _carteira_no_escopo()}
    cli_meta = carteira_idx.get(codcli)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    query = f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[CODPROD] = {int(codprod)}
        && FATURAMENTO_VENDAS[CODCLI] = {int(codcli)}
        && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "Venda", [VENDA LIQUIDA],
    "Qt",    SUM(FATURAMENTO_VENDAS[QT])
)"""
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        raw = provider_sql.radar_produto_cliente_serie(codprod, codcli)
    else:
        token = get_token_cached()
        raw = clean_rows(_todas_linhas(retry_dax(execute_dax)(token, query)))
    rows = []
    for r in raw:
        am = r.get('AnoMes')
        if am is None:
            continue
        rows.append({'anomes': int(am), 'venda': round(r.get('Venda') or 0, 2), 'qt': round(r.get('Qt') or 0, 2)})
    rows.sort(key=lambda x: x['anomes'])
    return jsonify({
        'ok': True,
        'codprod': codprod,
        'codcli': codcli,
        'cliente': cli_meta.get('cliente') or f'Cliente #{codcli}',
        'rows': rows,
    })


def _radar_cliente_rows(codcli, dias):
    """Transposto de _radar_detalhe_rows: fixa CODCLI e agrupa por CODPROD → produtos que ESTE
    cliente parou de comprar. Janela recente vs anterior (queda de volume), status via
    _radar_status. Retorna (cli_meta | None, linhas). cli_meta None = fora do escopo (404).
    Só produtos com status parou/perdido (o que ele 'não está comprando'), ordenados por
    venda 12m desc (potencial de recuperação)."""
    from datetime import date as _date

    carteira_idx = {c['codcli']: c for c in _carteira_no_escopo()}
    cli_meta = carteira_idx.get(codcli)
    if cli_meta is None:
        return None, []

    d2 = 2 * dias
    f_cli = f"FATURAMENTO_VENDAS[CODCLI] = {int(codcli)}"
    queries = {
        'prod': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FILTER(FATURAMENTO_VENDAS, {f_cli} && FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -12)),
    "Ultima",   MAX(FATURAMENTO_VENDAS[DTSAIDA]),
    "Venda12m", [VENDA LIQUIDA],
    "Qt12m",    SUM(FATURAMENTO_VENDAS[QT])
)""",
        'rec': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FILTER(FATURAMENTO_VENDAS, {f_cli} && FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {dias}),
    "VendaRec", [VENDA LIQUIDA],
    "QtRec",    SUM(FATURAMENTO_VENDAS[QT])
)""",
        'ant': f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODPROD],
    FILTER(FATURAMENTO_VENDAS, {f_cli}
        && FATURAMENTO_VENDAS[DTSAIDA] >= TODAY() - {d2}
        && FATURAMENTO_VENDAS[DTSAIDA] < TODAY() - {dias}),
    "VendaAnt", [VENDA LIQUIDA],
    "QtAnt",    SUM(FATURAMENTO_VENDAS[QT])
)""",
    }
    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        _rc = provider_sql.radar_cliente_raw(codcli, dias)
        prod_rows, rec_idx, ant_idx = _rc['prod'], _rc['rec'], _rc['ant']
        datas_prod = _rc.get('datas') or {}
        hoje = provider_sql.hoje_analitico()
    else:
        resultados = _executar_dax_paralelo_n(queries, max_workers=3)
        rec_idx = {r['CODPROD']: r for r in clean_rows(_todas_linhas(resultados['rec'])) if r.get('CODPROD') is not None}
        ant_idx = {r['CODPROD']: r for r in clean_rows(_todas_linhas(resultados['ant'])) if r.get('CODPROD') is not None}
        prod_rows = clean_rows(_todas_linhas(resultados['prod']))
        hoje = _date.today()

    prod_map = _carregar_produtos_map()
    deptos_nomes = _carregar_deptos_map()['deptos']

    linhas = []
    for r in prod_rows:
        cp = r.get('CODPROD')
        if cp is None:
            continue
        ultima = r.get('Ultima')
        dias_parado = None
        if ultima:
            try:
                dias_parado = (hoje - _date.fromisoformat(str(ultima)[:10])).days
            except ValueError:
                dias_parado = None
        venda_rec = (rec_idx.get(cp, {}).get('VendaRec')) or 0
        qt_rec    = (rec_idx.get(cp, {}).get('QtRec')) or 0
        venda_ant = (ant_idx.get(cp, {}).get('VendaAnt')) or 0
        qt_ant    = (ant_idx.get(cp, {}).get('QtAnt')) or 0
        ds = (datas_prod.get(cp) if CONFIG['data_source'] == 'postgres' else None) or None
        status = _radar_status(dias_parado, venda_rec, venda_ant, dias, ds, hoje)
        if status not in ('atrasado', 'parou'):
            continue  # só o que o cliente DEIXOU de comprar (passou do ciclo dele)
        info = prod_map.get(str(cp)) or {}
        codepto = info.get('codepto')
        linhas.append({
            'codprod':       cp,
            'descricao':     info.get('descricao') or f'Produto {cp}',
            'codepto':       codepto,
            'depto_nome':    deptos_nomes.get(str(codepto)) if codepto is not None else None,
            'fornec_nome':   info.get('fornec_nome'),
            'ultima_compra': str(ultima)[:10] if ultima else None,
            'dias_parado':   dias_parado,
            'venda_12m':     round(r.get('Venda12m') or 0, 2),
            'qt_12m':        round(r.get('Qt12m') or 0, 2),
            'venda_rec':     round(venda_rec, 2),
            'qt_rec':        round(qt_rec, 2),
            'venda_ant':     round(venda_ant, 2),
            'qt_ant':        round(qt_ant, 2),
            'status':        status,
        })
    linhas.sort(key=lambda x: x['venda_12m'], reverse=True)
    return cli_meta, linhas


@app.route('/api/radar/cliente/<int:codcli>')
@login_required
def api_radar_cliente(codcli):
    """Radar invertido: produtos que ESTE cliente parou de comprar (status parou/perdido).
    Consulta enxuta (CODCLI fixo), escopo por cadastro (404 fora)."""
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    key = cache_key_for_user(f'radar:cliente:{codcli}', {'dias': dias})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    cli_meta, linhas = _radar_cliente_rows(codcli, dias)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    resp = {
        'ok': True,
        'codcli': codcli,
        'dias': dias,
        'cliente': {
            'codcli':   codcli,
            'nome':     cli_meta.get('cliente') or f'Cliente #{codcli}',
            'cidade':   cli_meta.get('cidade'),
            'uf':       cli_meta.get('uf'),
            'vendedor': cli_meta.get('vendedor'),
            'telefone': cli_meta.get('telefone'),
        },
        'kpis': {
            'produtos_parados': len(linhas),
            'receita_em_risco': round(sum(c['venda_12m'] for c in linhas), 2),
        },
        'rows': linhas,
    }
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


@app.route('/api/radar/cliente/<int:codcli>/csv')
@login_required
def api_radar_cliente_csv(codcli):
    """CSV dos produtos que o cliente parou de comprar."""
    from datetime import date as _date
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    cli_meta, linhas = _radar_cliente_rows(codcli, dias)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    cabecalho = ['CodProd', 'Produto', 'Departamento', 'Fornecedor', 'UltimaCompra', 'DiasParado',
                 'Situacao', 'Venda12m', 'Qtd12m', 'VendaAnterior', 'VendaRecente']

    def gerar():
        yield CSV_PREAMBULO  # BOM UTF-8
        yield _csv_linha(cabecalho)
        for c in linhas:
            yield _csv_linha([
                c.get('codprod'), c.get('descricao'), c.get('depto_nome'), c.get('fornec_nome'),
                c.get('ultima_compra'), c.get('dias_parado'),
                _RADAR_STATUS_PT.get(c.get('status'), c.get('status')),
                c.get('venda_12m'), c.get('qt_12m'), c.get('venda_ant'), c.get('venda_rec'),
            ])

    nome_cli = _slug_export(cli_meta.get('cliente') or f'cliente-{codcli}')
    nome = f"radar_cliente_{codcli}_{nome_cli}_{dias}d_{_date.today().isoformat()}.csv"
    return Response(
        stream_with_context(gerar()),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


@app.route('/api/radar/cliente/<int:codcli>/pdf')
@login_required
def api_radar_cliente_pdf(codcli):
    """PDF dos produtos que o cliente parou de comprar."""
    from datetime import date as _date
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    try:
        dias = max(7, min(int(request.args.get('dias', 60)), 365))
    except (TypeError, ValueError):
        dias = 60

    cli_meta, linhas = _radar_cliente_rows(codcli, dias)
    if cli_meta is None:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 404

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=1.2*cm, rightMargin=1.2*cm, topMargin=1.2*cm, bottomMargin=1.5*cm,
        title=f"Radar Cliente {codcli} {_date.today().isoformat()}",
    )
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT, textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    story = []
    cliente = cli_meta.get('cliente') or f'Cliente #{codcli}'
    story.append(Paragraph(f"<b>JOGA Analytics</b> — Produtos parados · {cliente}", titulo_style))
    sub = (f"Gerado em {_date.today().strftime('%d/%m/%Y')} · #{codcli} · "
           f"{(cli_meta.get('cidade') or '')}/{cli_meta.get('uf') or ''} · "
           f"{cli_meta.get('vendedor') or '—'} · {len(linhas)} produto(s) parado(s) há ≥ {dias} dias")
    story.append(Paragraph(sub, sub_style))
    story.append(Spacer(1, 0.3*cm))

    header = ['Produto', 'Departamento', 'Fornecedor', 'Última compra', 'Dias', 'Situação',
              'Comprava (R$)', 'Agora (R$)', 'Venda 12m']
    data = [header]
    for c in linhas:
        data.append([
            (c.get('descricao') or '')[:34],
            (c.get('depto_nome') or '')[:16],
            (c.get('fornec_nome') or '')[:20],
            str(c.get('ultima_compra') or '')[:10],
            c.get('dias_parado') if c.get('dias_parado') is not None else '',
            _RADAR_STATUS_PT.get(c.get('status'), ''),
            f"R$ {(c.get('venda_ant') or 0):,.0f}".replace(',', '.'),
            f"R$ {(c.get('venda_rec') or 0):,.0f}".replace(',', '.'),
            f"R$ {(c.get('venda_12m') or 0):,.0f}".replace(',', '.'),
        ])
    tbl = Table(data, repeatRows=1,
                colWidths=[6*cm, 3*cm, 3.4*cm, 2.1*cm, 1.1*cm, 1.8*cm, 2.2*cm, 2.2*cm, 2.2*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 6.5),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (4,0), (4,-1), 'CENTER'),
        ('ALIGN',      (6,0), (8,-1), 'RIGHT'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 3),
        ('RIGHTPADDING',(0,0), (-1,-1), 3),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    nome_cli = _slug_export(cliente)
    nome = f"radar_cliente_{codcli}_{nome_cli}_{dias}d_{_date.today().isoformat()}.pdf"
    return Response(
        buf.getvalue(),
        mimetype='application/pdf',
        headers={'Content-Disposition': _content_disposition(nome)},
    )


def _carregar_cohort_compras_global(periodo_meses=12):
    """Cache 24h GLOBAL: {codcli: [meses 'YYYY-MM']} das compras no período (todos os clientes,
    sem filtro de venda). +12m de histórico pra identificar quem é 'novo'."""
    key = f'multpel:cohort:compras_global:v2:{periodo_meses}'
    cached = _cache_get(key)
    if cached:
        return {int(cc): meses for cc, meses in cached.items()}

    if CONFIG['data_source'] == 'postgres':
        compras = provider_sql.cohort_compras(periodo_meses)
        _cache_set(key, compras, 'metadata')
        return compras

    query = f"""EVALUATE
SUMMARIZECOLUMNS(
    FATURAMENTO_VENDAS[CODCLI],
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS,
        FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -{periodo_meses + 12}))
)"""
    token = get_token_cached()
    payload = retry_dax(execute_dax)(token, query)
    rows = clean_rows(_todas_linhas(payload))
    compras = {}
    for r in rows:
        cc = r.get('CODCLI')
        am = r.get('AnoMes')
        if cc is None or am is None:
            continue
        am_str = str(am)
        compras.setdefault(int(cc), []).append(f'{am_str[:4]}-{am_str[4:6]}')
    _cache_set(key, compras, 'metadata')  # 24h
    return compras


def _carregar_cohort_full(periodo_meses=12, scope_codclis=None):
    """Cohort {mes_aquisicao: {mes_relativo: set(codcli)}}, recortado por CADASTRO.
    scope_codclis None = todos (admin sem filtro). Usa as compras globais (cache compartilhado)
    e a retenção é sobre as compras (totais) dos clientes em escopo."""
    compras = _carregar_cohort_compras_global(periodo_meses)
    if scope_codclis is not None:
        compras = {cc: m for cc, m in compras.items() if cc in scope_codclis}

    from datetime import date as _date
    hoje = _date.today()
    corte_y = hoje.year - (periodo_meses // 12)
    corte_m = hoje.month - (periodo_meses % 12)
    if corte_m <= 0:
        corte_y -= 1
        corte_m += 12
    corte_str = f'{corte_y:04d}-{corte_m:02d}'

    compras_no_periodo = {cc: meses for cc, meses in compras.items() if min(meses) >= corte_str}
    return cohort.cohort_de_compras(compras_no_periodo)


def _cohort_scope_codclis():
    """Codclis do escopo de CADASTRO do usuário + filtros vendedor/supervisor da UI.
    Retorna None quando admin/viewer sem nenhum filtro (= todos os clientes)."""
    role = session.get('role')
    vend = request.args.get('vendedor')
    sup = request.args.get('supervisor')
    if role in ('admin', 'viewer') and not vend and not sup:
        return None
    args = {'_interno': True, 'limit': 100000, 'offset': 0}
    if vend:
        args['vendedor'] = vend
    if sup:
        args['time'] = sup   # _filtrar_carteira: 'time' = codsupervisor (cadastro)
    filtrados = _filtrar_carteira(_carteira_no_escopo(), args)['rows']
    return {c['codcli'] for c in filtrados if c.get('codcli') is not None}


@app.route('/api/tendencias/cohort')
@login_required
def api_tendencias_cohort():
    """Cohort retention matriz (por CADASTRO). Filtros: periodo, vendedor, supervisor."""
    try:
        periodo = int(request.args.get('periodo', '12m').rstrip('m'))
        periodo = max(3, min(periodo, 24))
    except (ValueError, TypeError):
        periodo = 12

    cohorts_data = _carregar_cohort_full(periodo_meses=periodo, scope_codclis=_cohort_scope_codclis())
    matriz = cohort.matriz_cohort(cohorts_data, meses_max=periodo)
    return jsonify({
        'ok': True,
        'periodo': f'{periodo}m',
        'cohorts': matriz,
    })


@app.route('/api/tendencias/cohort/<aquisicao>/<int:mes_relativo>/clientes')
@login_required
def api_cohort_drill(aquisicao, mes_relativo):
    """Drill: lista clientes do bucket (aquisicao, M+mes_relativo) — por cadastro."""
    try:
        periodo = int(request.args.get('periodo', '12m').rstrip('m'))
        periodo = max(3, min(periodo, 24))
    except (ValueError, TypeError):
        periodo = 12

    cohorts_data = _carregar_cohort_full(periodo_meses=periodo, scope_codclis=_cohort_scope_codclis())
    codclis = cohort.clientes_no_bucket(cohorts_data, aquisicao, mes_relativo)
    # Enriquece via carteira no escopo de cadastro
    carteira = _carteira_no_escopo()
    idx = {c['codcli']: c for c in carteira}
    rows = []
    for cc in codclis[:200]:  # limita a 200 pra resposta
        cli = idx.get(cc, {})
        rows.append({
            'codcli':       cc,
            'cliente':      cli.get('cliente') or f'Cliente #{cc}',
            'cidade':       cli.get('cidade'),
            'uf':           cli.get('uf'),
            'vendedor':     cli.get('vendedor'),
            'lucro_12m':    cli.get('lucro_12m'),
            'segmento':     cli.get('segmento'),
        })
    return jsonify({
        'ok': True,
        'aquisicao':     aquisicao,
        'mes_relativo':  mes_relativo,
        'total':         len(codclis),
        'rows':          rows,
    })


# ──────────────────────────────────────────────────────────────────────
# Curva ABC por time — o que o time VENDE, ranqueado (Pareto 80/95, 12m)
# Pedido do João Victor 15/09/2026 ("uma gerente me pediu a curva ABC de
# produtos do time dela"). Vive no COMERCIAL, não no Compras: lá o estoque,
# o giro e a cobertura não têm dono (o snapshot é por filial) — um filtro
# de time mostraria venda recortada ao lado de saldo da empresa inteira, o
# defeito de dois universos que o README do Compras mais repete.
# Motor puro em curva_abc.py. Escopo = RBAC de VENDA (quem vendeu).
# Fase 2 (comparativo com a empresa, só admin) fica reservada: mesma tela,
# colunas a mais. Ver README.
# ──────────────────────────────────────────────────────────────────────
import curva_abc  # módulo puro

# Quantidade vendida na régua da medida (só CODOPER "S"): SUM cru somaria transferência ("ST") e
# bonificação ("SB") — a armadilha do preço médio da Pesquisa de preço (README, Compras).
_ABC_QT = 'CALCULATE(SUM(FATURAMENTO_VENDAS[QT]), FATURAMENTO_VENDAS[CODOPER] = "S")'


def _abc_periodo():
    """Token da janela (?periodo=12m|6m|3m|mes_atual), normalizado pelo motor."""
    return curva_abc.normalizar_periodo(request.args.get('periodo'))


def _abc_periodo_dax(tok):
    """Filtro DAX de DTSAIDA da janela. 12m/6m/3m = EDATE(TODAY(), -n) (o mesmo do Radar);
    mês atual = do dia 1º até hoje (parcial — a tela declara)."""
    if tok == 'mes_atual':
        return "FATURAMENTO_VENDAS[DTSAIDA] >= DATE(YEAR(TODAY()), MONTH(TODAY()), 1)"
    return f"FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -{curva_abc.PERIODOS[tok]['meses']})"


def _abc_periodo_info(tok):
    """Descrição da janela p/ tela, PDF e nome de arquivo. O mês atual sai com o intervalo real
    ("mês atual · 01–17/09") porque é parcial e a curva do dia 2 é ruído. Em modo BD o "hoje" é
    o do dado (hoje_analitico), não o do relógio."""
    from datetime import date as _date
    hoje = provider_sql.hoje_analitico() if CONFIG['data_source'] == 'postgres' else _date.today()
    p = curva_abc.PERIODOS[tok]
    if tok == 'mes_atual':
        rotulo = f"mês atual · {hoje.strftime('01–%d/%m')}"
        inicio = hoje.year * 100 + hoje.month
    else:
        m = hoje.month - p['meses']; y = hoje.year
        while m <= 0:
            m += 12; y -= 1
        rotulo = p['rotulo']
        inicio = y * 100 + m
    return {'tok': tok, 'meses': p['meses'], 'rotulo': rotulo, 'curto': p['curto'],
            'anomes_inicio': inicio, 'anomes_fim': hoje.year * 100 + hoje.month}


def _abc_supervisores_filtro():
    """?supervisor= na ABC. Admin/viewer: o helper do Radar. SUPERVISOR: pode ESTREITAR o próprio
    escopo (multi-área escolhe um dos times dele) — subconjunto das áreas da sessão; qualquer
    código de fora é ignorado (a trava de "querystring não amplia" continua). Demais: None."""
    role = session.get('role')
    if role in ('admin', 'viewer'):
        return _supervisores_filtro()
    if role != 'supervisor':
        return None
    proprios = set(_session_supervisores())
    raw = request.args.get('supervisor', '').strip()
    pedidos = set()
    for parte in raw.split(','):
        try:
            pedidos.add(int(parte.strip()))
        except (TypeError, ValueError):
            continue
    sub = sorted(pedidos & proprios)
    return sub or None


def _abc_vendedor_filtro():
    """?vendedor= na ABC. Admin/viewer: o helper do Radar. SUPERVISOR: só RCA cujo time (cadastro,
    vendedores_map) é uma das áreas dele — o supervisor da loja pediu ver a curva de um RCA seu
    (17/09/2026). Fora disso → None (curva do time, não erro)."""
    role = session.get('role')
    if role in ('admin', 'viewer'):
        return _radar_vendedor_filtro()
    if role != 'supervisor':
        return None
    raw = (request.args.get('vendedor') or '').strip()
    if not raw:
        return None
    try:
        vend = int(raw)
    except (TypeError, ValueError):
        return None
    v = _carregar_vendedores_map().get(str(vend)) or {}
    try:
        cs = int(v.get('codsupervisor'))
    except (TypeError, ValueError):
        return None
    return vend if cs in set(_session_supervisores()) else None


def _abc_cliente_filtro():
    """?codcli= na ABC (09/2026, pedido do João Victor: "o filtro de cliente"). É ESCOPO, não
    filtro de tela: a curva do cliente é o Pareto das compras DELE, recalculado no servidor — as
    linhas são por produto e não têm dimensão de cliente. Vale para todo papel: o RBAC continua
    no filtro (régua de VENDA), então um vendedor vê só o que ELE vendeu ao cliente — nunca amplia.
    Inválido → None (curva do escopo, não erro)."""
    raw = (request.args.get('codcli') or '').strip()
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _abc_escopo_frag():
    """Fragmento DAX ' && …' do escopo por VENDA. Admin/viewer: honra ?vendedor= (precedência)
    ou ?supervisor=. Supervisor: RBAC da sessão E o estreitamento (time dele / RCA do time dele) —
    o RBAC fica sempre no filtro, então um RCA que mudou de time no fato não traz venda de outro
    time. Vendedor: só o RBAC. '' = empresa inteira (admin sem filtro).
    ?codcli= entra por ÚLTIMO, somado (AND) a tudo isso — cliente restringe, nunca substitui."""
    role = session.get('role')
    vend = _abc_vendedor_filtro()
    sup = _abc_supervisores_filtro()
    if role in ('admin', 'viewer'):
        if vend is not None:
            frag = f" && FATURAMENTO_VENDAS[CODUSUR] = {int(vend)}"
        else:
            sup_frag = _frag_supervisores('FATURAMENTO_VENDAS', sup)
            frag = f" && {sup_frag}" if sup_frag else ''
    else:
        r = aplicar_rbac_dax()
        frag = f" && {r}" if r else ''
        if vend is not None:
            frag += f" && FATURAMENTO_VENDAS[CODUSUR] = {int(vend)}"
        elif sup:
            frag += f" && {_frag_supervisores('FATURAMENTO_VENDAS', sup)}"
    cli = _abc_cliente_filtro()
    if cli is not None:
        frag += f" && FATURAMENTO_VENDAS[CODCLI] = {cli}"
    return frag


def _abc_escopo_nome():
    """Rótulo humano do escopo (p/ tela, PDF e nome de arquivo). Com ?codcli=, "Cliente: NOME"
    na frente e o escopo de pessoas depois (quando não é a empresa inteira)."""
    base = _abc_escopo_nome_pessoas()
    cli = _abc_cliente_filtro()
    if cli is None:
        return base
    nome = next((c.get('cliente') for c in _carregar_carteira_full() if c.get('codcli') == cli), None)
    rot = f"Cliente: {nome or f'#{cli}'}"
    return rot if base == 'Empresa inteira' else f"{rot} · {base}"


def _abc_escopo_nome_pessoas():
    vend = _abc_vendedor_filtro()
    if vend is not None:
        v = _carregar_vendedores_map().get(str(vend))
        return f"Vendedor: {v.get('nome') if v else vend}"
    sups = _abc_supervisores_filtro()
    if session.get('role') not in ('admin', 'viewer'):
        if session.get('codusur'):
            v = _carregar_vendedores_map().get(str(session['codusur']))
            return f"Vendedor: {v.get('nome') if v else session['codusur']}"
        sups = sups or _session_supervisores()
    if sups:
        nomes = []
        for cs in sups:
            s = _carregar_supervisores_map().get(str(cs))
            nomes.append(s.get('nome') if s else str(cs))
        return 'Time: ' + ' + '.join(nomes)
    return 'Empresa inteira'


def _abc_full():
    """Curva completa do escopo (lista classificada, ordenada por venda desc). Cache 1h por
    (escopo, período, v). ⚠️ `v` na chave = versão do payload — suba ao mudar forma/significado
    (lição do board do Radar: sem isso um deploy serve o payload velho até o TTL, sem erro).
    v2 (09/2026): + lucro/margem e janela selecionável. v3: + cliente no escopo."""
    vend = _abc_vendedor_filtro()
    sup = _abc_supervisores_filtro()
    cli = _abc_cliente_filtro()
    periodo = _abc_periodo()
    key = cache_key_for_user('abc:full', {'v': 3, 'supervisor': _sup_cache_key(sup),
                                          'vendedor': vend if vend is not None else '-',
                                          'codcli': cli if cli is not None else '-',
                                          'periodo': periodo})
    cached = _cache_get(key)
    if cached:
        return cached['rows']

    if CONFIG['data_source'] == 'postgres':          # modo BD: lê do banco analítico
        rows = provider_sql.abc_produtos(_rbac_sql(), supervisores=sup, vendedor=vend, periodo=periodo,
                                         codcli=cli)
    else:
        query = f"""EVALUATE
FILTER(
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODPROD],
        FILTER(FATURAMENTO_VENDAS,
            {_abc_periodo_dax(periodo)}{_abc_escopo_frag()}),
        "Venda",    [VENDA LIQUIDA],
        "Lucro",    [LUCRO TOTAL],
        "Clientes", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI])
    ),
    [Venda] > 0
)"""
        token = get_token_cached()
        payload = retry_dax(execute_dax)(token, query)
        rows = clean_rows(_todas_linhas(payload))

    idx = _carregar_produtos_map()
    deptos = _carregar_deptos_map()['deptos']
    itens = []
    for r in rows:
        cp = r.get('CODPROD')
        if cp is None:
            continue
        cps = str(int(cp)) if isinstance(cp, float) else str(cp)
        meta = idx.get(cps) or idx.get(str(cp)) or {}   # o índice guarda str(CODPROD) cru
        cd = meta.get('codepto')
        itens.append({
            'codprod':     int(float(cp)),
            'descricao':   meta.get('descricao') or f'Produto {cps}',
            'codepto':     cd,
            'depto_nome':  deptos.get(curva_abc._cod_str(cd)) if cd is not None else None,
            'codfornec':   meta.get('codfornec'),
            'fornec_nome': meta.get('fornec_nome'),
            'venda':       round(r.get('Venda') or 0, 2),
            'lucro':       round(r.get('Lucro') or 0, 2),
            'clientes':    int(r.get('Clientes') or 0),
        })
    classificados = curva_abc.classificar(itens)
    _cache_set(key, {'rows': classificados}, 'dax_agregado')
    return classificados


def _abc_filtros_args():
    a = request.args
    return {'classe': a.get('classe'), 'codepto': a.get('codepto'),
            'codfornec': a.get('codfornec'), 'busca': a.get('busca')}


@app.route('/abc')
@login_required
def abc_page():
    return send_from_directory('.', 'abc.html')


@app.route('/api/abc')
@login_required
def api_abc():
    """Curva ABC do escopo + KPIs + régua declarada. A tabela vem INTEIRA (≤ ~3,7 mil linhas):
    filtros de classe/depto/fornecedor/busca são de tela e rodam no front; o export reaplica os
    mesmos no servidor (curva_abc.filtrar) para sair com o que a pessoa vê."""
    rows = _abc_full()
    periodo = _abc_periodo()
    cli = _abc_cliente_filtro()
    # Com cliente no escopo a amostra é pequena POR NATUREZA (um cliente compra 30-80 itens): o
    # aviso amarelo acenderia em toda consulta e viraria ruído. Em vez de esconder, a régua declara
    # o que a curva É — concentração do que ele compra, não Pareto estatístico (decisão 21/09/2026).
    if cli is not None:
        ok, motivo = True, ''
    else:
        ok, motivo = curva_abc.amostra_confiavel(rows, periodo=periodo)
    info = _abc_periodo_info(periodo)
    regua = {'meses': info['meses'], 'corte_a': curva_abc.CORTE_A, 'corte_b': curva_abc.CORTE_B,
             'base': 'venda líquida · quem vendeu (CODSUPERVISOR/CODUSUR do faturamento)',
             'margem': 'lucro total ÷ venda líquida (ponderada no período)'}
    if cli is not None:
        regua['cliente'] = ('curva DO CLIENTE: concentração do que ele compra de você no período — a classe '
                            'é dentro das compras dele (o mesmo produto pode ser A na empresa e C aqui)')
    return jsonify({
        'ok': True,
        'escopo': _abc_escopo_nome(),
        'codcli': cli,
        'periodo': info,
        'regua': regua,
        'amostra_ok': ok, 'amostra_motivo': motivo,
        'resumo': curva_abc.resumo(rows),
        'total': len(rows),
        'rows': rows,
    })


def _abc_nome_arquivo(ext):
    from datetime import date as _date
    partes = ['curva_abc', curva_abc.PERIODOS[_abc_periodo()]['curto'], _slug_export(_abc_escopo_nome().split(': ', 1)[-1])]
    f = _abc_filtros_args()
    if f['classe']:
        partes.append('classe-' + f['classe'].replace(',', ''))
    return '_'.join(p.replace(' ', '_') for p in partes if p) + f"_{_date.today().isoformat()}.{ext}"


@app.route('/api/abc/csv')
@login_required
def api_abc_csv():
    rows = curva_abc.filtrar(_abc_full(), **_abc_filtros_args())
    rot = curva_abc.PERIODOS[_abc_periodo()]['curto']
    cabecalho = ['Rank', 'Classe', 'CodProd', 'Produto', 'Departamento', 'Fornecedor',
                 f'Venda{rot}', 'PctVenda', 'PctAcumulado', f'Lucro{rot}', 'MargemPct', 'Clientes']

    def gerar():
        yield CSV_PREAMBULO
        yield _csv_linha(cabecalho)
        for r in rows:
            yield _csv_linha([r['rank'], r['classe'], r['codprod'], r['descricao'], r.get('depto_nome'),
                              r.get('fornec_nome'), r['venda'], round(r['pct'], 2),
                              round(r['pct_acum'], 2), r.get('lucro'), r.get('margem'), r['clientes']])

    return Response(stream_with_context(gerar()), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': _content_disposition(_abc_nome_arquivo('csv'))})


def _gerar_pdf_abc(rows, resumo, escopo, filtros='', periodo=None):
    """PDF da curva. Landscape A4, zebra — mesmo molde do board do Radar."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from io import BytesIO
    from datetime import date as _date

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=1.2*cm, rightMargin=1.2*cm,
                            topMargin=1.2*cm, bottomMargin=1.5*cm,
                            title=f"Curva ABC JOGA {_date.today().isoformat()}")
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Heading1'], fontSize=14, alignment=TA_LEFT,
                                  textColor=colors.HexColor('#0a0e17'))
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], fontSize=8, textColor=colors.HexColor('#475569'))

    def brl(v):
        return f"R$ {(v or 0):,.0f}".replace(',', '.')

    def pct(v):
        return '—' if v is None else f"{v:.1f}%".replace('.', ',')

    periodo = periodo or _abc_periodo_info(curva_abc.PERIODO_PADRAO)
    c = resumo['classes']
    story = [Paragraph('<b>JOGA Analytics</b> — Curva ABC · produtos do time', titulo_style),
             Paragraph(f"Gerado em {_date.today().strftime('%d/%m/%Y')} · {escopo} · {periodo['rotulo']} "
                       f"· venda líquida de quem vendeu · A ≤ {curva_abc.CORTE_A:.0f}% "
                       f"· B ≤ {curva_abc.CORTE_B:.0f}% · {len(rows)} produtos"
                       + (f" · {filtros}" if filtros else ''), sub_style),
             Paragraph(f"A: {c['A']['qt']} itens · {brl(c['A']['venda'])} ({c['A']['pct_venda']}%) · margem {pct(c['A']['margem'])} &nbsp;&nbsp; "
                       f"B: {c['B']['qt']} itens · {brl(c['B']['venda'])} ({c['B']['pct_venda']}%) · margem {pct(c['B']['margem'])} &nbsp;&nbsp; "
                       f"C: {c['C']['qt']} itens · {brl(c['C']['venda'])} ({c['C']['pct_venda']}%) · margem {pct(c['C']['margem'])} &nbsp;&nbsp; "
                       f"{resumo['concentracao_pct_itens']}% dos itens fazem {curva_abc.CORTE_A:.0f}% da venda "
                       f"· margem do escopo {pct(resumo.get('margem'))} (lucro ÷ venda líquida)",
                       sub_style),
             Spacer(1, 0.3*cm)]

    data = [['#', 'Cl.', 'Cód', 'Produto', 'Departamento', 'Fornecedor', f"Venda {periodo['curto']}",
             '% venda', '% acum', 'Margem', 'Clientes']]
    for r in rows:
        data.append([r['rank'], r['classe'], r['codprod'], (r['descricao'] or '')[:36],
                     (r.get('depto_nome') or '')[:18], (r.get('fornec_nome') or '')[:22],
                     brl(r['venda']), f"{r['pct']:.2f}%", f"{r['pct_acum']:.1f}%", pct(r.get('margem')), r['clientes']])
    tbl = Table(data, repeatRows=1,
                colWidths=[1*cm, 0.9*cm, 1.4*cm, 6.6*cm, 3.2*cm, 4*cm, 2.5*cm, 1.5*cm, 1.5*cm, 1.6*cm, 1.6*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',  (0,0), (-1,0), colors.white),
        ('FONTNAME',   (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0,0), (-1,-1), 7),
        ('GRID',       (0,0), (-1,-1), 0.3, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
        ('ALIGN',      (6,0), (10,-1), 'RIGHT'),
        ('ALIGN',      (1,0), (1,-1), 'CENTER'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',(0,0), (-1,-1), 3),
        ('RIGHTPADDING',(0,0), (-1,-1), 3),
    ]))
    story.append(tbl)

    def _rodape(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#94a3b8'))
        canvas.drawRightString(doc.pagesize[0] - 1.2*cm, 0.8*cm, f"Página {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()


@app.route('/api/abc/pdf')
@login_required
def api_abc_pdf():
    full = _abc_full()
    f = _abc_filtros_args()
    rows = curva_abc.filtrar(full, **f)
    partes = []
    if f['classe']:
        partes.append('classe ' + '/'.join(f['classe'].split(',')))
    if f['codepto'] not in (None, ''):
        partes.append('depto ' + (_carregar_deptos_map()['deptos'].get(curva_abc._cod_str(f['codepto'])) or f['codepto']))
    if f['codfornec'] not in (None, ''):
        partes.append('fornecedor ' + (_radar_fornec_nome(f['codfornec']) or str(f['codfornec'])))
    if f['busca']:
        partes.append(f'busca "{f["busca"]}"')
    # O resumo é do ESCOPO INTEIRO (a curva), não do recorte da tabela — a classe é relativa ao todo.
    pdf = _gerar_pdf_abc(rows, curva_abc.resumo(full), _abc_escopo_nome(), ' · '.join(partes),
                         periodo=_abc_periodo_info(_abc_periodo()))
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': _content_disposition(_abc_nome_arquivo('pdf'))})


@app.route('/api/abc/produto/<int:codprod>')
@login_required
def api_abc_produto(codprod):
    """Drawer: o item NO ESCOPO — série mensal 12m + quem do time o vende. O Radar já mostra os
    clientes que pararam; aqui é o que ele não tem (a leitura por time)."""
    vend = _abc_vendedor_filtro()
    sup = _abc_supervisores_filtro()
    cli = _abc_cliente_filtro()      # o drawer segue o cliente da tabela — senão são dois universos
    periodo = _abc_periodo()
    key = cache_key_for_user('abc:produto', {'v': 4, 'cod': codprod, 'supervisor': _sup_cache_key(sup),
                                             'vendedor': vend if vend is not None else '-',
                                             'codcli': cli if cli is not None else '-',
                                             'periodo': periodo})
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)

    # A SÉRIE é sempre 12 meses (contexto — em "3 meses" viraria 3 barras; o front sombreia a
    # janela ativa); QUEM VENDE segue a janela escolhida, como a tabela.
    if CONFIG['data_source'] == 'postgres':
        d = provider_sql.abc_produto_detalhe(codprod, _rbac_sql(), supervisores=sup, vendedor=vend,
                                             periodo=periodo, codcli=cli)
        serie_raw, vend_raw = d['serie'], d['vendedores']
        cli_raw, n_cli = d.get('clientes') or [], d.get('n_clientes') or 0
    else:
        cli_raw, n_cli = [], 0   # top clientes só no modo banco (a Sollis)
        frag = _abc_escopo_frag()
        base_serie = (f"FATURAMENTO_VENDAS[CODPROD] = {int(codprod)} && "
                      f"FATURAMENTO_VENDAS[DTSAIDA] >= EDATE(TODAY(), -{curva_abc.MESES}){frag}")
        base_vend = f"FATURAMENTO_VENDAS[CODPROD] = {int(codprod)} && {_abc_periodo_dax(periodo)}{frag}"
        queries = {
            'serie': f"""EVALUATE
SUMMARIZECOLUMNS(
    CALENDARIO[AnoMes],
    FILTER(FATURAMENTO_VENDAS, {base_serie}),
    "Venda",    [VENDA LIQUIDA],
    "Lucro",    [LUCRO TOTAL],
    "Qt",       {_ABC_QT},
    "Clientes", DISTINCTCOUNT(FATURAMENTO_VENDAS[CODCLI])
)""",
            'vendedores': f"""EVALUATE
FILTER(
    SUMMARIZECOLUMNS(
        FATURAMENTO_VENDAS[CODUSUR],
        FILTER(FATURAMENTO_VENDAS, {base_vend}),
        "Venda", [VENDA LIQUIDA],
        "Qt",    {_ABC_QT}
    ),
    [Venda] > 0
)""",
        }
        res = _executar_dax_paralelo_n(queries, max_workers=2)
        serie_raw = clean_rows(_todas_linhas(res['serie']))
        vend_raw = clean_rows(_todas_linhas(res['vendedores']))

    serie = sorted(({'anomes': int(r['AnoMes']), 'venda': round(r.get('Venda') or 0, 2),
                     'lucro': round(r.get('Lucro') or 0, 2),
                     'margem': curva_abc.margem_pct(r.get('Lucro') or 0, r.get('Venda') or 0),
                     'qt': round(r.get('Qt') or 0, 1), 'clientes': int(r.get('Clientes') or 0)}
                    for r in serie_raw if r.get('AnoMes') is not None), key=lambda x: x['anomes'])
    vmap = _carregar_vendedores_map()
    vendedores = []
    for r in vend_raw:
        cu = r.get('CODUSUR')
        if cu is None or int(cu) in VENDEDORES_TECNICOS:   # 999 = transferência, não é vendedor
            continue
        v = vmap.get(str(int(cu)))
        vendedores.append({'codusur': int(cu), 'nome': (v or {}).get('nome') or f'RCA {int(cu)}',
                           'venda': round(r.get('Venda') or 0, 2), 'qt': round(r.get('Qt') or 0, 1)})
    vendedores.sort(key=lambda x: x['venda'], reverse=True)
    total_v = sum(v['venda'] for v in vendedores)
    for v in vendedores:
        v['pct'] = round(v['venda'] / total_v * 100, 1) if total_v else 0.0

    item = next((r for r in _abc_full() if r['codprod'] == codprod), None)
    tot_item = (item or {}).get('venda') or sum(c['Venda'] for c in cli_raw) or 0
    clientes = [{'codcli': c['CODCLI'], 'cliente': c['Cliente'], 'venda': round(c['Venda'], 2), 'qt': round(c['Qt'], 1),
                 'ultima': c['Ultima'], 'pct': round(c['Venda'] / tot_item * 100, 1) if tot_item else 0.0}
                for c in cli_raw]
    resp = {'ok': True, 'codprod': codprod, 'item': item, 'escopo': _abc_escopo_nome(),
            'periodo': _abc_periodo_info(periodo), 'serie': serie, 'vendedores': vendedores,
            'clientes': clientes, 'n_clientes': n_cli}
    _cache_set(key, resp, 'dax_agregado')
    return jsonify(resp)


# ──────────────────────────────────────────────────────────────────────
# Admin — CRUD multpel_users + envio manual de relatório por email
# Tela /admin (admin only) + 4 endpoints REST. Ativa o link Admin que
# já existia no topbar mas estava quebrado (sem rota).
# ──────────────────────────────────────────────────────────────────────

@app.route('/admin')
@admin_required
def admin_page():
    return send_from_directory('.', 'admin.html')


# ──────────────────────────────────────────────────────────────────────
# /uso — adoção da ferramenta (quem entra, com que frequência, o que baixa)
#
# Pedido do diretor 07/2026: "conseguimos saber quem está usando a nossa ferramenta? última vez
# que acessou, ranking de uso". Ele também pediu TEMPO DE USO — deliberadamente fora: não existe
# evento de saída (ninguém clica em sair, fecha a aba), então o número seria a distância entre o
# primeiro e o último clique, tratando "deixou aberto no almoço" igual a "trabalhou quatro horas".
# Medir de verdade exigiria heartbeat contínuo, que é outra coisa.
#
# A tela mede ADOÇÃO, não presença. Ranking por acesso e download: responde "a ferramenta pegou?"
# sem virar placar de produtividade — que se corrompe sozinho (as pessoas passam a usar para
# aparecer no placar) e trabalha contra a adoção que se quer aumentar.
#
# FORA DO MENU de propósito: não está em joga-header.js (MENU) nem em portal.html (AREAS/ADMIN).
# Mas ocultar é higiene de interface, não segurança — quem protege é o @admin_required.
# ──────────────────────────────────────────────────────────────────────

# Contas de teste da suíte automatizada. Sem este filtro elas dominam o ranking: o log de
# desenvolvimento tem milhares de logins de `*-test@`, todos do pytest.
_USO_EMAILS_IGNORADOS = ("%-test@%", "%@teste.local", "%-teste@%")

_USO_PERIODOS = {'30d': 30, '90d': 90, '12m': 365}

# Fuso do NEGÓCIO, usado para decidir a que DIA um acesso pertence. O banco é outra stack e roda
# em UTC; sem isto, login das 21h30 viraria o dia seguinte e inflaria "dias ativos".
TZ_APP = os.getenv('TZ', 'America/Sao_Paulo')


@app.route('/uso')
@admin_required
def uso_page():
    return send_from_directory('.', 'uso.html')


# Supervisor com tantas áreas assim é GESTÃO, não time. Na Evolução da carteira um único supervisor
# com quase todas as áreas marcava todos os times como "usa" e a comparação deixou de medir (06/10).
USO_GESTAO_MIN_AREAS = 4


def _uso_grupos(role, areas, codusur, codsupervisores, codsupervisor, vmap, smap):
    """Grupo(s) da pessoa no filtro de Time da /uso (10/2026) — [(chave, nome)]. Time de HOJE.

    · sem a área Comercial → Compras (não tem time comercial);
    · admin/viewer, ou supervisor com ≥ USO_GESTAO_MIN_AREAS áreas → Gestão;
    · supervisor → cada time que ele cobre (1 a 3); vendedor → o time do cadastro do RCA;
    · o resto (vendedor sem código, RCA fora do cadastro) → Sem time. Nunca some do filtro."""
    if 'comercial' not in (areas or []):
        return [('compras', 'Compras')]
    if role in ('admin', 'viewer'):
        return [('gestao', 'Gestão')]
    sups = []
    if role == 'supervisor':
        for s in (codsupervisores or []) or ([codsupervisor] if codsupervisor is not None else []):
            try:
                sups.append(int(s))
            except (TypeError, ValueError):
                pass
        sups = sorted(set(sups))
        if len(sups) >= USO_GESTAO_MIN_AREAS:
            return [('gestao', 'Gestão')]
    elif role == 'vendedor' and codusur is not None:
        cs = (vmap.get(str(codusur)) or {}).get('codsupervisor')
        try:
            sups = [int(cs)] if cs is not None else []
        except (TypeError, ValueError):
            sups = []
    if not sups:
        return [('sem', 'Sem time')]
    return [(f't{s}', (smap.get(str(s)) or {}).get('nome') or f'Time {s}') for s in sups]


@app.route('/api/admin/uso')
@admin_required
def api_admin_uso():
    """Adoção por usuário no período. Envelope no padrão dos demais endpoints de Admin."""
    periodo = request.args.get('periodo', '90d')
    dias = _USO_PERIODOS.get(periodo, 90)
    ignora = " AND ".join(["u.email NOT ILIKE %s"] * len(_USO_EMAILS_IGNORADOS))
    conn = get_db()
    cur = conn.cursor()
    # ⚠️ TODA conta de data acontece no SQL, nunca comparando com um datetime do Python.
    # O app roda em America/Sao_Paulo e o banco é outra stack (UTC): misturar os dois relógios foi
    # o que fez o último acesso aparecer "no futuro" e o selo mostrar "há -1 dias" (08/2026).
    # No SQL os dois lados são o mesmo relógio, então a diferença é sempre verdadeira.
    # LEFT JOIN: quem NUNCA acessou tem de aparecer — é a linha mais acionável da tela
    # (licença paga e não usada). Um INNER JOIN esconderia exatamente esse caso.
    #
    # Só `login:sucesso` conta como acesso: tentativa falha também está logada
    # (login:senha_incorreta, login:ip_bloqueado) e contá-la premiaria quem esquece a senha.
    #
    # `dias_ativos` (dias DISTINTOS com acesso) vem junto de propósito: mede hábito melhor que o
    # total de logins, que sobe com quem cai a sessão e entra de novo cinco vezes na mesma manhã.
    cur.execute(f"""
        WITH base AS (
            SELECT u.id, u.nome, u.email, u.role, u.ativo, u.areas,
                   u.codusur, u.codsupervisores, u.codsupervisor,
                   MAX(l.acessado_em) FILTER (WHERE l.rota = 'login:sucesso') AS ultimo_acesso,
                   COUNT(*) FILTER (WHERE l.rota = 'login:sucesso'
                                      AND l.acessado_em >= NOW() - make_interval(days => %s)) AS acessos,
                   -- o DIA é o do fuso do app, não o do banco: em UTC um login das 21h30 cairia no
                   -- dia seguinte e inflaria "dias ativos" de quem trabalha à noite
                   COUNT(DISTINCT (l.acessado_em AT TIME ZONE %s)::date)
                        FILTER (WHERE l.rota = 'login:sucesso'
                                  AND l.acessado_em >= NOW() - make_interval(days => %s)) AS dias_ativos,
                   COUNT(*) FILTER (WHERE l.rota LIKE 'export:%%'
                                      AND l.acessado_em >= NOW() - make_interval(days => %s)) AS downloads,
                   MAX(l.acessado_em) FILTER (WHERE l.rota LIKE 'export:%%') AS ultimo_download
              FROM multpel_users u
              LEFT JOIN multpel_log l ON l.usuario_id = u.id
             WHERE {ignora}
             GROUP BY u.id, u.nome, u.email, u.role, u.ativo, u.areas,
                      u.codusur, u.codsupervisores, u.codsupervisor
        )
        SELECT *,
               -- ⚠️ DIA DE CALENDÁRIO, não bloco de 24h. A 1ª versão dividia os segundos decorridos
               -- por 86400: um login das 15h30 de ontem, visto às 9h30, dava 18h/24h = 0 e o selo
               -- dizia "hoje" no dia seguinte (visto em produção 07/08/2026). Errava TODA linha
               -- antiga em -1 dia, mas só o "hoje" denuncia, porque é o único selo que afirma
               -- uma data. Mesmo tratamento de `dias_ativos` acima: o dia é o do fuso do NEGÓCIO.
               -- GREATEST(0, ...) fica: acesso gravado no futuro (desvio de relógio) não pode
               -- virar "há -1 dias"; o piso é hoje.
               GREATEST(0, (NOW() AT TIME ZONE %s)::date - (ultimo_acesso AT TIME ZONE %s)::date)::int
                   AS dias_sem_acessar
          FROM base
         ORDER BY ultimo_acesso ASC NULLS FIRST, nome
    """, (dias, TZ_APP, dias, dias) + _USO_EMAILS_IGNORADOS + (TZ_APP, TZ_APP))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    # Nome dos times e time do RCA vêm do BI (cache 24h). Falhar aqui NÃO derruba a tela de
    # adoção: os times saem como "Time N" e o vendedor como "Sem time", e a tela avisa.
    times_ok = True
    try:
        vmap, smap = _carregar_vendedores_map(), _carregar_supervisores_map()
    except Exception as e:
        print(f'[USO] times indisponiveis ({e})')
        vmap, smap, times_ok = {}, {}, False
    linhas = []
    for (uid, nome, email, role, ativo, areas, codusur, csups, csup,
         ult, ac, da, dl, ultdl, dsa) in rows:
        linhas.append({
            'id': uid, 'nome': nome, 'email': email, 'role': role, 'ativo': ativo,
            'areas': areas or [],
            'times': [{'chave': k, 'nome': n} for k, n in
                      _uso_grupos(role, areas or [], codusur, csups or [], csup, vmap, smap)],
            # com a coluna em TIMESTAMPTZ o isoformat() sai COM offset (…-03:00), então o navegador
            # converte certo em vez de adivinhar que a string é hora local
            'ultimo_acesso': ult.isoformat() if ult else None,
            'dias_sem_acessar': dsa,
            'acessos': ac or 0, 'dias_ativos': da or 0,
            'downloads': dl or 0,
            'ultimo_download': ultdl.isoformat() if ultdl else None,
        })
    ativos = sum(1 for r in linhas if r['acessos'] > 0)
    nunca = sum(1 for r in linhas if not r['ultimo_acesso'])
    # Os três se SOMAM ao total, sem sobreposição. A 1ª versão calculava "sem acesso no período"
    # como total − ativos, o que incluía quem nunca entrou: o card dizia 7 com o subtítulo
    # "entraram antes, mas não agora" enquanto o card ao lado dizia que os mesmos 7 nunca tinham
    # entrado (visto em produção). Separar importa porque são problemas diferentes: quem nunca
    # começou pede treinamento; quem usou e parou pede resgate.
    return jsonify({
        'ok': True, 'periodo': periodo, 'dias': dias, 'usuarios': linhas, 'times_ok': times_ok,
        'resumo': {
            'total': len(linhas),
            'ativos_periodo': ativos,
            'nunca_acessaram': nunca,
            'pararam_de_usar': len(linhas) - ativos - nunca,
        },
    })


def _expurgar_log(meses=12):
    """Apaga registro de auditoria mais velho que `meses`. Roda no init_db (deploy) e diariamente
    pelo scheduler — sem o job, um ambiente sem deploy acumularia log para sempre."""
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("DELETE FROM multpel_log WHERE acessado_em < NOW() - INTERVAL %s;",
                    (f'{int(meses)} months',))
        n = cur.rowcount or 0
        conn.commit()
        cur.close()
        conn.close()
        if n:
            print(f'[expurgo] multpel_log: {n} registros com mais de {meses} meses removidos.')
        return n
    except Exception as e:
        print(f'[expurgo] falhou ({e}).')
        return 0


@app.route('/api/admin/users', methods=['GET'])
@admin_required
def api_admin_users_list():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, nome, email, role, codusur, codsupervisor, telefone, ativo, "
        "cron_enabled, cron_horario::text, cron_frequencia, criado_em, email_cc, segmentos_rfm, codsupervisores, "
        "email_proximo_pedido, email_alerta_cobertura, areas, area_padrao, codcomprador, relatorios_estoque, "
        "bloqueado_ate, pode_parametrizar "
        "FROM multpel_users ORDER BY ativo DESC, nome"
    )
    users = []
    for r in cur.fetchall():
        # Multi-área: lista normalizada (legado single → [single])
        sups = _como_lista_supervisores(r[14]) or _como_lista_supervisores(r[5])
        users.append({
            'id': r[0], 'nome': r[1], 'email': r[2], 'role': r[3],
            'codusur': r[4], 'codsupervisor': r[5], 'telefone': r[6], 'ativo': r[7],
            'cron_enabled': r[8], 'cron_horario': r[9], 'cron_frequencia': r[10],
            'criado_em': str(r[11])[:10] if r[11] else None,
            'email_cc': r[12] if r[12] is not None else [],
            'segmentos_rfm': r[13] or '',
            'codsupervisores': sups,
            'email_proximo_pedido': bool(r[15]),
            'email_alerta_cobertura': bool(r[16]),
            'areas': normalizar_areas(r[17]),
            'area_padrao': r[18] or 'portal',
            'codcomprador': r[19],
            'relatorios_estoque': r[20] if r[20] is not None else [],
            'bloqueado': _login_bloqueio_restante(r[21]) > 0,
            # quem pode gravar a régua OFICIAL do ⚙ Parâmetros (módulo Compras)
            'pode_parametrizar': bool(r[22]),
        })
    cur.close()
    conn.close()
    return jsonify({'ok': True, 'users': users})


_USU_CAMPOS = {'nome': 'Nome', 'email': 'E-mail', 'role': 'Perfil', 'codusur': 'Código de vendedor',
               'codsupervisores': 'Times (supervisor)', 'telefone': 'Telefone', 'ativo': 'Ativo', 'areas': 'Áreas',
               'pode_parametrizar': 'Pode parametrizar', 'codcomprador': 'Código de comprador',
               'cron_enabled': 'Relatório automático', 'cron_horario': 'Horário do relatório',
               'cron_frequencia': 'Frequência do relatório', 'email_cc': 'E-mails em cópia',
               'segmentos_rfm': 'Segmentos do relatório', 'email_proximo_pedido': 'E-mail próximo pedido',
               'email_alerta_cobertura': 'E-mail alerta de cobertura', 'area_padrao': 'Área inicial'}


def _foto_usuario(user_id):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_USU_CAMPOS)} FROM multpel_users WHERE id = %s", (user_id,))
            r = cur.fetchone()
            return dict(zip(_USU_CAMPOS, r)) if r else None
    finally:
        conn.close()


def _registrar_usuario(user_id, antes, depois, extra=None):
    """Grava no registro de alterações (alteracao_log, entidade 'usuario') o que mudou no usuário."""
    if depois is not None:
        _marcar_acesso(user_id, depois.get('ativo'))
    try:
        conn = get_db()
        try:
            com_mod.garantir_tabelas(conn)
            quem = {'id': session.get('user_id'), 'nome': session.get('nome')}
            alvo = (depois or antes or {}).get('email') or f'usuário {user_id}'
            with conn.cursor() as cur:
                for campo, rot in _USU_CAMPOS.items():
                    a, d = (antes or {}).get(campo), (depois or {}).get(campo)
                    if antes is None and d in (None, '', [], False):
                        continue
                    if a != d:
                        com_mod.registrar(cur, quem, 'usuario', user_id, alvo, rot,
                                          json.dumps(a, ensure_ascii=False, default=str) if isinstance(a, (list, dict)) else a,
                                          json.dumps(d, ensure_ascii=False, default=str) if isinstance(d, (list, dict)) else d)
                for rot, a, d in (extra or []):
                    com_mod.registrar(cur, quem, 'usuario', user_id, alvo, rot, a, d)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[registro] usuário {user_id}: {e}")


@app.route('/api/admin/users', methods=['POST'])
@admin_required
def api_admin_users_create():
    data = request.get_json() or {}
    nome = (data.get('nome') or '').strip()
    email = (data.get('email') or '').strip().lower()
    role = data.get('role') or 'viewer'
    if not nome or not email:
        return jsonify({'ok': False, 'error': 'Nome e email obrigatórios'}), 400
    if role not in ('admin', 'supervisor', 'vendedor', 'viewer'):
        return jsonify({'ok': False, 'error': 'Role inválida'}), 400

    codusur = data.get('codusur') or None
    # Supervisor multi-área: aceita codsupervisores (lista) ou codsupervisor (single legado)
    codsupervisores = _normalizar_codsupervisores(
        data.get('codsupervisores') if data.get('codsupervisores') is not None else data.get('codsupervisor')
    )
    codsupervisor = codsupervisores[0] if codsupervisores else None
    telefone = (data.get('telefone') or '').strip() or None
    cron_enabled = bool(data.get('cron_enabled', False))
    cron_horario = data.get('cron_horario') or '08:00'
    cron_frequencia = data.get('cron_frequencia') or 'diaria'
    email_proximo_pedido = bool(data.get('email_proximo_pedido', False))
    email_alerta_cobertura = bool(data.get('email_alerta_cobertura', False))

    # Patch J — destinatários CC (lista de emails extras)
    try:
        emails_cc = _normalizar_emails_cc(data.get('email_cc') or [], email_principal=email)
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

    # Patch K — filtro de segmento RFM (vazio = carteira completa)
    segmentos_rfm = _normalizar_segmentos_rfm(data.get('segmentos_rfm'))

    # ── Fusão: acesso por área + vínculo/relatórios do módulo Compras ──
    areas = normalizar_areas(data.get('areas'))

    # ⚠️ `codusur`/`codsupervisor` são RBAC do COMERCIAL — exigi-los de quem não acessa o
    # Comercial bloqueava criar usuário só de Compras. Achado em produção (08/2026), na
    # tentativa de dar o PRIMEIRO acesso só-Compras: o formulário esconde o select de papel
    # quando o Comercial é desmarcado, mas o valor continua "vendedor" (a 1ª opção do select),
    # e o campo de código, invisível, vai vazio. O usuário via "Vendedor exige codusur"
    # falando de um papel que ele nunca escolheu, num campo que não estava na tela.
    # Segunda linha de defesa: o front foi corrigido, mas a API também é chamada por script.
    if 'comercial' in areas:
        if role == 'vendedor' and not codusur:
            return jsonify({'ok': False, 'error': 'Vendedor exige codusur'}), 400
        if role == 'supervisor' and not codsupervisores:
            return jsonify({'ok': False,
                            'error': 'Supervisor exige ao menos uma área (codsupervisor)'}), 400
    codcomprador = data.get('codcomprador') or None
    relatorios_estoque = _normalizar_relatorios_estoque(data.get('relatorios_estoque'))
    erro_area = _validar_area_compras(areas, relatorios_estoque)
    if erro_area:
        return jsonify({'ok': False, 'error': erro_area}), 400

    senha = (data.get('senha') or '').strip() or secrets.token_urlsafe(10)

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT INTO multpel_users
               (nome, email, password_hash, role, codusur, codsupervisor, codsupervisores, telefone,
                cron_enabled, cron_horario, cron_frequencia, email_cc, segmentos_rfm,
                email_proximo_pedido, email_alerta_cobertura, must_change_password,
                areas, codcomprador, relatorios_estoque)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true,
                       %s, %s, %s)
               RETURNING id""",
            (nome, email, generate_password_hash(senha), role,
             int(codusur) if codusur else None,
             codsupervisor, Json(codsupervisores),
             telefone, cron_enabled, cron_horario, cron_frequencia,
             Json(emails_cc), segmentos_rfm, email_proximo_pedido, email_alerta_cobertura,
             Json(areas), int(codcomprador) if codcomprador else None, Json(relatorios_estoque))
        )
        novo_id = cur.fetchone()[0]
        conn.commit()
    except psycopg2.IntegrityError as e:
        conn.rollback()
        return jsonify({'ok': False, 'error': 'Email já cadastrado'}), 400
    finally:
        cur.close()
        conn.close()
    _registrar_usuario(novo_id, None, _foto_usuario(novo_id), [('Usuário criado', None, 'criado')])

    return jsonify({'ok': True, 'id': novo_id, 'senha_gerada': senha})


@app.route('/api/admin/users/<int:user_id>', methods=['PUT'])
@admin_required
def api_admin_users_update(user_id):
    data = request.get_json() or {}
    campos_permitidos = ['nome', 'email', 'role', 'codusur', 'codsupervisor', 'telefone',
                         'ativo', 'cron_enabled', 'cron_horario', 'cron_frequencia',
                         'email_cc', 'segmentos_rfm', 'email_proximo_pedido', 'email_alerta_cobertura',
                         # ⚠️ Só no UPDATE: usuário NOVO nasce sem poder mexer na régua da empresa,
                         # e a permissão é concedida depois, num ato explícito. Mesma política do
                         # `areas`, que nasce só com "comercial" — ninguém ganha por acidente.
                         'pode_parametrizar',
                         'area_padrao', 'codcomprador']
    # Pra normalizar email_cc precisa do email principal do user
    email_principal_atual = (data.get('email') or '').strip().lower() or None
    if 'email_cc' in data and not email_principal_atual:
        conn0 = get_db(); c0 = conn0.cursor()
        c0.execute("SELECT email FROM multpel_users WHERE id = %s", (user_id,))
        r0 = c0.fetchone()
        c0.close(); conn0.close()
        if r0:
            email_principal_atual = r0[0]
    sets, valores = [], []
    for k in campos_permitidos:
        if k in data:
            # codsupervisor é tratado em bloco separado (vira lista codsupervisores) quando
            # o payload traz codsupervisores — evita atribuir a mesma coluna duas vezes.
            if k == 'codsupervisor' and 'codsupervisores' in data:
                continue
            v = data[k]
            if k == 'email' and v:
                v = str(v).strip().lower()
            elif k in ('codusur', 'codsupervisor') and v:
                v = int(v)
            elif k == 'codusur' or k == 'codsupervisor':
                v = None
            elif k == 'email_cc':
                try:
                    v = Json(_normalizar_emails_cc(v or [], email_principal=email_principal_atual))
                except ValueError as e:
                    return jsonify({'ok': False, 'error': str(e)}), 400
            elif k == 'segmentos_rfm':
                v = _normalizar_segmentos_rfm(v)
            elif k == 'codcomprador':
                v = int(v) if v else None
            elif k == 'area_padrao':
                v = v if v in ('portal',) + AREAS_VALIDAS else 'portal'
            sets.append(f"{k} = %s")
            valores.append(v)
    # Supervisor multi-área: codsupervisores (lista) grava nas 2 colunas (lista + 1º elemento)
    if 'codsupervisores' in data:
        sups = _normalizar_codsupervisores(data.get('codsupervisores'))
        if data.get('role') == 'supervisor' and not sups:
            return jsonify({'ok': False, 'error': 'Supervisor exige ao menos uma área (codsupervisor)'}), 400
        sets.append("codsupervisores = %s"); valores.append(Json(sups))
        sets.append("codsupervisor = %s");   valores.append(sups[0] if sups else None)
    # ── Fusão: áreas e relatórios de Compras (JSONB, como codsupervisores) ──
    # Validação cruzada contra o estado FINAL: quem manda só um dos dois campos poderia deixar
    # o usuário com relatórios de Compras sem ter a área. Lê o que falta do banco antes de decidir.
    if 'areas' in data or 'relatorios_estoque' in data:
        atuais = {}
        if 'areas' not in data or 'relatorios_estoque' not in data:
            conn1 = get_db(); c1 = conn1.cursor()
            c1.execute("SELECT areas, relatorios_estoque FROM multpel_users WHERE id = %s", (user_id,))
            r1 = c1.fetchone()
            c1.close(); conn1.close()
            if r1:
                atuais = {'areas': r1[0], 'relatorios_estoque': r1[1]}
        areas_final = (normalizar_areas(data['areas']) if 'areas' in data
                       else normalizar_areas(atuais.get('areas')))
        rels_final = (_normalizar_relatorios_estoque(data['relatorios_estoque'])
                      if 'relatorios_estoque' in data
                      else _normalizar_relatorios_estoque(atuais.get('relatorios_estoque')))
        erro_area = _validar_area_compras(areas_final, rels_final)
        if erro_area:
            return jsonify({'ok': False, 'error': erro_area}), 400
        if 'areas' in data:
            sets.append("areas = %s"); valores.append(Json(areas_final))
        if 'relatorios_estoque' in data:
            sets.append("relatorios_estoque = %s"); valores.append(Json(rels_final))
    if 'senha' in data and data['senha']:
        sets.append("password_hash = %s")
        valores.append(generate_password_hash(data['senha']))
        sets.append("must_change_password = true")
    if not sets:
        return jsonify({'ok': False, 'error': 'Nada pra atualizar'}), 400

    valores.append(user_id)
    antes = _foto_usuario(user_id)
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(f"UPDATE multpel_users SET {', '.join(sets)} WHERE id = %s", valores)
        conn.commit()
    except psycopg2.IntegrityError:
        conn.rollback()
        return jsonify({'ok': False, 'error': 'Conflito (email duplicado?)'}), 400
    finally:
        cur.close()
        conn.close()
    _registrar_usuario(user_id, antes, _foto_usuario(user_id),
                       [('Senha', None, 'redefinida pelo administrador')] if data.get('senha') else None)
    return jsonify({'ok': True})


@app.route('/api/admin/users/<int:user_id>', methods=['DELETE'])
@admin_required
def api_admin_users_delete(user_id):
    if user_id == session.get('user_id'):
        return jsonify({'ok': False, 'error': 'Não pode desativar a si próprio'}), 400
    antes = _foto_usuario(user_id)
    conn = get_db()
    cur = conn.cursor()
    cur.execute("UPDATE multpel_users SET ativo = false WHERE id = %s", (user_id,))
    conn.commit()
    cur.close()
    conn.close()
    _registrar_usuario(user_id, antes, _foto_usuario(user_id))
    return jsonify({'ok': True})


@app.route('/api/admin/users/<int:user_id>/desbloquear', methods=['POST'])
@admin_required
def api_admin_desbloquear(user_id):
    """Libera na hora uma conta bloqueada por tentativas. O bloqueio expira sozinho, mas quem
    errou a senha e precisa entrar agora não deve ficar esperando."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "UPDATE multpel_users SET bloqueado_ate = NULL, tentativas_falhas = 0, "
        "bloqueios_seguidos = 0 WHERE id = %s RETURNING email", (user_id,)
    )
    linha = cur.fetchone()
    conn.commit()
    cur.close()
    conn.close()
    if not linha:
        return jsonify({'ok': False, 'error': 'Usuário não encontrado'}), 404
    _registrar_usuario(user_id, {'email': linha[0]}, {'email': linha[0]}, [('Conta', 'bloqueada', 'desbloqueada')])
    # Zera também o contador por IP de quem está pedindo, senão o admin destrava a conta e o
    # usuário continua barrado pela outra camada.
    try:
        _R_LOGIN.delete(f'multpel:login:ip:{_ip_do_request()}')
    except Exception:      # noqa: BLE001
        pass
    _log_login(user_id, linha[0], _ip_do_request(), 'desbloqueado_pelo_admin')
    return jsonify({'ok': True})


@app.route('/api/admin/enviar-relatorio/<int:user_id>', methods=['POST'])
@admin_required
def api_admin_enviar_relatorio(user_id):
    """Disparo manual do relatório de carteira."""
    resultado = enviar_relatorio_email(user_id)
    status = 200 if resultado.get('ok') else 500
    return jsonify(resultado), status


# ── Error handler ──
@app.errorhandler(500)
def erro_500(e):
    tb = traceback.format_exc()
    log_request(request.path, parametros=dict(request.args), erro=tb[:2000])
    if '/api/' in request.path:
        return jsonify({'ok': False, 'error': 'Erro interno'}), 500
    return Response('Erro interno do servidor', status=500)




def _prewarm_cache_admin():
    """Roda em thread separada após startup. Esquenta cache de admin pras 2 queries pesadas
    (sazonalidade 24m + ranking vendedores). Aguarda Redis estar UP antes (sem ele cache_set
    é no-op e prewarm seria desperdício). Falhas são silenciosas — app continua subindo."""
    import threading

    def _worker():
        for _ in range(15):
            try:
                _R.ping()
                break
            except redis.RedisError:
                time.sleep(2)
        else:
            print("[PREWARM] Redis indisponivel apos 30s, pulando.")
            return

        print("[PREWARM] Esquentando cache admin (sazonalidade + vendedores ranking)...")
        tarefas = [
            ('_prewarm:sazonalidade',         lambda: _carregar_sazonalidade(role='admin')),
            ('_prewarm:vendedores',           lambda: _carregar_ranking_vendedores(role='admin')),
            ('_prewarm:venda_mensal_cli',     lambda: _carregar_venda_mensal_por_cliente(role='admin')),
            ('_prewarm:devolucao_mensal_cli', lambda: _carregar_devolucao_mensal_por_cliente(role='admin')),
        ]
        for rota, fn in tarefas:
            t0 = time.time()
            try:
                fn()
                dur = int((time.time() - t0) * 1000)
                print(f"[PREWARM] {rota} OK ({dur}ms)")
                _log_background(rota, duracao_ms=dur)
            except Exception as e:
                dur = int((time.time() - t0) * 1000)
                print(f"[PREWARM] {rota} falhou (sem impacto): {e}")
                _log_background(rota, duracao_ms=dur, erro=str(e)[:500])

    threading.Thread(target=_worker, daemon=True).start()


# ──────────────────────────────────────────────────────────────────────
# Cron de envio de relatórios por email (APScheduler in-process)
# Roda a cada 5min, verifica quais users têm cron_enabled=true + horário
# na janela últimos 5min + frequência bate com dia da semana atual.
# Só dispara emails se CRON_HABILITADO=true (env var, default false em dev).
# ──────────────────────────────────────────────────────────────────────

_scheduler = None  # singleton, criado em _start_scheduler

_DIAS_SEMANA_MAP = {
    'semanal_seg': 0,  # Monday
    'semanal_sex': 4,  # Friday
}


def _disparar_relatorios_agendados():
    """Job executado pelo APScheduler a cada 5min. Pega users elegíveis e dispara emails."""
    from datetime import datetime, time as dtime, timedelta
    from zoneinfo import ZoneInfo
    if not CRON_HABILITADO:
        return  # safety net: desliga tudo se env var false

    # Container pode rodar em UTC — usa TZ Brasil explícita pra bater com cron_horario cadastrado
    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))
    inicio_janela = (agora - timedelta(minutes=5)).time()
    fim_janela = agora.time()
    dia_semana = agora.weekday()

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """SELECT id, nome, email, cron_horario, cron_frequencia, cron_enabled, email_alerta_cobertura
           FROM multpel_users
           WHERE ativo = true
             AND (cron_enabled = true OR email_alerta_cobertura = true)
             AND cron_horario >= %s AND cron_horario < %s""",
        (inicio_janela, fim_janela)
    )
    candidatos = cur.fetchall()
    cur.close()
    conn.close()

    if not candidatos:
        return

    print(f"[CRON] {len(candidatos)} candidato(s) na janela {inicio_janela}–{fim_janela}")
    for row in candidatos:
        uid, nome, email, horario, frequencia, cron_enabled, alerta_cobertura = row
        # Filtro por frequência (diária roda todo dia; semanal só no dia certo)
        if frequencia in _DIAS_SEMANA_MAP and dia_semana != _DIAS_SEMANA_MAP[frequencia]:
            continue
        # 1) Relatório de carteira (se cron_enabled)
        if cron_enabled:
            try:
                resultado = enviar_relatorio_email(uid)
                print(f"[CRON] user {uid} ({email}): relatório {'OK' if resultado.get('ok') else 'FAIL'} — {resultado.get('error') or resultado.get('message_id')}")
            except Exception as e:
                print(f"[CRON] user {uid} ({email}): erro relatório {e}")
                _log_background(f'cron:erro:user{uid}', erro=str(e)[:500])
        # 2) Alerta de cobertura (se opt-in) — só envia se houver alguém abaixo do limiar
        if alerta_cobertura:
            try:
                res = enviar_alerta_cobertura_email(uid)
                print(f"[CRON] user {uid} ({email}): alerta cobertura {'OK' if res.get('ok') else 'FAIL'} — {res.get('skipped') or res.get('error') or res.get('message_id')}")
            except Exception as e:
                print(f"[CRON] user {uid} ({email}): erro alerta {e}")
                _log_background(f'cron:erro_alerta:user{uid}', erro=str(e)[:500])


_CARTEIRA_FOTO_DDL = """
CREATE TABLE IF NOT EXISTS carteira_foto (
    anomes INTEGER NOT NULL, codcli INTEGER NOT NULL, codusur INTEGER, codsupervisor INTEGER,
    gravado_em TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (anomes, codcli));
CREATE TABLE IF NOT EXISTS vendedor_foto (
    anomes INTEGER NOT NULL, codusur INTEGER NOT NULL, codsupervisor INTEGER, tipovend VARCHAR(5),
    bloqueio VARCHAR(5), nome VARCHAR(120), gravado_em TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (anomes, codusur));
CREATE TABLE IF NOT EXISTS uso_mensal (
    anomes INTEGER NOT NULL, usuario_id INTEGER NOT NULL, role VARCHAR(20), codusur INTEGER,
    codsupervisores JSONB DEFAULT '[]'::jsonb, dias_ativos INTEGER NOT NULL DEFAULT 0,
    logins INTEGER NOT NULL DEFAULT 0, downloads INTEGER NOT NULL DEFAULT 0,
    plano_registros INTEGER NOT NULL DEFAULT 0, atualizado_em TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (anomes, usuario_id));
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_name = 'carteira_foto' AND column_name = 'gravado_em'
                  AND data_type = 'timestamp without time zone') THEN
        ALTER TABLE carteira_foto ALTER COLUMN gravado_em TYPE TIMESTAMPTZ
            USING gravado_em AT TIME ZONE current_setting('TimeZone');
    END IF;
END $$;"""


def _fotografar_carteira(anomes=None):
    """Foto do CADASTRO de clientes do mês (codcli → dono, time) em `carteira_foto`. Devolve quantos.

    Roda todo dia (23h50): cada passagem SOBRESCREVE a do mês (upsert), então a última gravação do
    mês é a foto dele — e um restart no último dia não custa o mês. O BI só tem o dono ATUAL; perder
    a foto de um mês é irrecuperável (mesma lição da foto do estoque).
    ⚠️ Cria a tabela aqui também (idempotente): tabela nova que falta falha CALADA (README, foto do
    estoque) — o init_db do deploy cria, mas o job não pode depender de alguém ter rodado.
    NÃO depende de CRON_HABILITADO: não manda nada para ninguém."""
    if anomes is None:
        from datetime import date as _date
        hoje = provider_sql.hoje_analitico() if CONFIG['data_source'] == 'postgres' else _date.today()
        anomes = hoje.year * 100 + hoje.month
    linhas = cob.linhas_foto(_carregar_carteira_full(), anomes)
    # Vendedor → time (10/2026, Evolução da carteira): PCUSUARI também é POSIÇÃO. Sem esta foto,
    # o vendedor que troca de time leva o passado inteiro junto para o time novo.
    vend = [(anomes, int(k), v.get('codsupervisor'), v.get('tipo'), v.get('bloqueio'),
             (v.get('nome') or '')[:120]) for k, v in _carregar_vendedores_map().items()]
    conn = get_db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(_CARTEIRA_FOTO_DDL)
            cur.executemany(
                "INSERT INTO carteira_foto (anomes, codcli, codusur, codsupervisor, gravado_em) "
                "VALUES (%s,%s,%s,%s, NOW()) ON CONFLICT (anomes, codcli) DO UPDATE SET "
                "codusur = EXCLUDED.codusur, codsupervisor = EXCLUDED.codsupervisor, gravado_em = NOW()",
                linhas)
            cur.executemany(
                "INSERT INTO vendedor_foto (anomes, codusur, codsupervisor, tipovend, bloqueio, nome, gravado_em) "
                "VALUES (%s,%s,%s,%s,%s,%s, NOW()) ON CONFLICT (anomes, codusur) DO UPDATE SET "
                "codsupervisor = EXCLUDED.codsupervisor, tipovend = EXCLUDED.tipovend, "
                "bloqueio = EXCLUDED.bloqueio, nome = EXCLUDED.nome, gravado_em = NOW()",
                vend)
    finally:
        conn.close()
    return len(linhas)


def _fotografar_carteira_job():
    if 'comercial' not in MODULOS:
        return
    try:
        n = _fotografar_carteira()
        print(f"[FOTO] carteira fotografada: {n} clientes")
    except Exception as e:
        print(f"[FOTO] carteira falhou: {e}")
        _log_background('foto:carteira', erro=str(e)[:500])
    # try PRÓPRIO: uso vem de outra fonte (o log) e uma falha dele não pode custar a foto
    try:
        n = _consolidar_uso_mensal()
        print(f"[FOTO] uso mensal consolidado: {n} linhas")
    except Exception as e:
        print(f"[FOTO] uso mensal falhou: {e}")
        _log_background('foto:uso_mensal', erro=str(e)[:500])


def _consolidar_uso_mensal(meses=None):
    """Resumo de USO por pessoa e mês em `uso_mensal` (Evolução da carteira, 10/2026).

    Por que existe: o `multpel_log` é EXPURGADO aos 12 meses (`_expurgar_log`) e "quem usa a
    plataforma" é o eixo da comparação — sem o resumo, o começo da série some em jul/2027.
    Mesmas réguas da /uso: dia ativo = dia DISTINTO de `login:sucesso` no fuso do negócio;
    download = `export:%`. + registros no plano de ação (autor).

    ⚠️ Só recalcula os 12 meses que o expurgo ainda não tocou (mês corrente e os 11 anteriores):
    o mais antigo do log pode estar pela metade, e regravá-lo DIMINUIRIA um mês já fechado.
    ⚠️ Papel/time do usuário é ESTADO: gravado na 1ª vez e só atualizado no mês corrente — mês
    fechado guarda quem a pessoa era naquele mês."""
    from datetime import date as _date
    hoje = _date.today()
    atual = hoje.year * 100 + hoje.month
    if meses is None:
        meses = [positivacao.mes_add(atual, -i) for i in range(12)]
    conn = get_db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(_CARTEIRA_FOTO_DDL)
            cur.execute(_PLANO_DDL)
            cur.execute("""
WITH l AS (
    SELECT usuario_id, rota, (acessado_em AT TIME ZONE %(tz)s) AS t
      FROM multpel_log WHERE usuario_id IS NOT NULL
), a AS (
    SELECT (EXTRACT(YEAR FROM t) * 100 + EXTRACT(MONTH FROM t))::int AS anomes, usuario_id,
           COUNT(DISTINCT t::date) FILTER (WHERE rota = 'login:sucesso') AS dias,
           COUNT(*) FILTER (WHERE rota = 'login:sucesso') AS logins,
           COUNT(*) FILTER (WHERE rota LIKE 'export:%%') AS downloads
      FROM l GROUP BY 1, 2
), p AS (
    SELECT (EXTRACT(YEAR FROM t) * 100 + EXTRACT(MONTH FROM t))::int AS anomes, autor_id AS usuario_id,
           COUNT(*) AS registros
      FROM (SELECT autor_id, (criado_em AT TIME ZONE %(tz)s) AS t FROM cliente_plano
             WHERE excluido_em IS NULL AND autor_id IS NOT NULL) x
     GROUP BY 1, 2
), k AS (
    SELECT anomes, usuario_id FROM a UNION SELECT anomes, usuario_id FROM p
)
INSERT INTO uso_mensal (anomes, usuario_id, role, codusur, codsupervisores, dias_ativos, logins,
                        downloads, plano_registros, atualizado_em)
SELECT k.anomes, k.usuario_id, u.role, u.codusur, COALESCE(u.codsupervisores, '[]'::jsonb),
       COALESCE(a.dias, 0), COALESCE(a.logins, 0), COALESCE(a.downloads, 0), COALESCE(p.registros, 0), NOW()
  FROM k JOIN multpel_users u ON u.id = k.usuario_id
  LEFT JOIN a ON a.anomes = k.anomes AND a.usuario_id = k.usuario_id
  LEFT JOIN p ON p.anomes = k.anomes AND p.usuario_id = k.usuario_id
 WHERE k.anomes = ANY(%(meses)s)
ON CONFLICT (anomes, usuario_id) DO UPDATE SET
    dias_ativos = EXCLUDED.dias_ativos, logins = EXCLUDED.logins, downloads = EXCLUDED.downloads,
    plano_registros = EXCLUDED.plano_registros, atualizado_em = NOW(),
    role = CASE WHEN EXCLUDED.anomes >= %(atual)s THEN EXCLUDED.role ELSE uso_mensal.role END,
    codusur = CASE WHEN EXCLUDED.anomes >= %(atual)s THEN EXCLUDED.codusur ELSE uso_mensal.codusur END,
    codsupervisores = CASE WHEN EXCLUDED.anomes >= %(atual)s THEN EXCLUDED.codsupervisores
                           ELSE uso_mensal.codsupervisores END""",
                        {'tz': TZ_APP, 'meses': list(meses), 'atual': atual})
            return cur.rowcount
    finally:
        conn.close()


# ═════════════ Evolução da carteira (10/2026) — ver evolucao_carteira.py ═════════════
EVOL_MARCO_USO = 202608        # 1º mês com uso registrado de verdade (o log começa em 22/07/2026)
EVOL_LIMIAR_PADRAO = 4         # dias ativos no mês para o time contar como "usa" (~1x por semana)
EVOL_MESES = 12


def _evol_foto(sql, anomes):
    try:
        conn = get_db()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(_CARTEIRA_FOTO_DDL)
                cur.execute(sql, (anomes,))
                return cur.fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f'[EVOLUCAO] foto indisponivel ({e}) — usando o cadastro atual')
        return []


def _evolucao_dados(limiar):
    """Série mensal (12 meses fechados) por time e por vendedor + uso — GLOBAL; o recorte por
    RBAC e filtros é do endpoint. Cache por mês de referência e limiar."""
    base = _recup_base()
    ref = base['ref']
    key = f'multpel:evolucao:{ref}:{limiar}:v5'   # v2: saldo com sinal invertido · v3: saldo_medio_valor · v4: excluídos pela data · v5: saldo com os da perdida
    cached = _cache_get(key)
    if cached is not None:
        return cached
    meses = evol.meses_fechados(ref, EVOL_MESES)
    carteira = _carregar_carteira_full()
    vmap = _carregar_vendedores_map()
    smap = _carregar_supervisores_map()
    dono_atual = {c['codcli']: c.get('codusur') for c in carteira if c.get('codcli') is not None}
    time_atual = {}
    for k, v in vmap.items():
        try:
            time_atual[int(k)] = int(v['codsupervisor']) if v.get('codsupervisor') is not None else None
        except (TypeError, ValueError):
            continue
    dono_fonte, time_fonte, time_por_mes = {}, {}, {}
    cob_m, rec_m = {}, {}
    for am in meses:
        rows = _evol_foto("SELECT codcli, codusur FROM carteira_foto WHERE anomes=%s", am)
        # Excluído no Winthor conta até a data da exclusão (ver _dono_em) — a foto de set–out/26
        # gravou os excluídos junto, e o mês sem foto usa a carteira de hoje, que já não os tem.
        fim = evol.fim_do_mes(am)
        dono = _sem_excluidos_ate({c: u for c, u in rows}, fim) if rows else _dono_em(fim, dono_atual)
        if _empresa_req():   # foto do mês não tem empresa: fica só quem é cliente da empresa filtrada
            dono = {c: u for c, u in dono.items() if c in dono_atual}
        dono_fonte[str(am)] = 'foto' if rows else 'atual'
        rows = _evol_foto("SELECT codusur, codsupervisor FROM vendedor_foto WHERE anomes=%s", am)
        tm = {u: t for u, t in rows} if rows else time_atual
        time_fonte[str(am)] = 'foto' if rows else 'atual'
        time_por_mes[am] = tm
        ultima = _carregar_ultima_compra_antes(positivacao.mes_add(am, 1))
        cob_m[am] = evol.cobertura_mes(ultima, dono, tm, evol.fim_do_mes(am))
        rec_m[am] = evol.recuperacao_mes(base['movs'].get(am, {}), dono, tm)

    def _serie(nivel, k):
        return [evol.linha_de(am, cob_m[am][nivel].get(k), rec_m[am][nivel].get(k)) for am in meses]

    # uso: resumo mensal por pessoa (contas de teste fora, mesmo filtro da /uso)
    uso_rows = []
    try:
        conn = get_db()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(_CARTEIRA_FOTO_DDL)
                ignora = " AND ".join(["u.email NOT ILIKE %s"] * len(_USO_EMAILS_IGNORADOS))
                cur.execute(f"""SELECT m.anomes, m.usuario_id, m.role, m.codusur, m.codsupervisores, m.dias_ativos
                                  FROM uso_mensal m JOIN multpel_users u ON u.id = m.usuario_id
                                 WHERE {ignora}""", _USO_EMAILS_IGNORADOS)
                uso_rows = [{'anomes': a, 'usuario_id': i, 'role': r, 'codusur': cu,
                             'codsupervisores': cs or [], 'dias_ativos': d}
                            for a, i, r, cu, cs, d in cur.fetchall()]
        finally:
            conn.close()
    except Exception as e:
        print(f'[EVOLUCAO] uso indisponivel ({e})')
    uso_time = evol.uso_por_time(uso_rows, time_por_mes)
    uso_rca = {}
    for r in uso_rows:
        if r['role'] == 'vendedor' and r['codusur'] is not None:
            g = uso_rca.setdefault(r['anomes'], {})
            g[int(r['codusur'])] = max(g.get(int(r['codusur']), 0), r['dias_ativos'] or 0)

    times_ids = sorted({t for am in meses for t in cob_m[am]['times']} |
                       {t for am in meses for t in rec_m[am]['times']}, key=lambda t: (t is None, t or 0))
    cl_t = evol.classificar_uso(uso_time, times_ids, EVOL_MARCO_USO, limiar)
    univ_rca = {int(k): performance_comercial.universo_de(v.get('tipo')) for k, v in vmap.items()}

    def _univ_time(t):
        if t is None:
            return None
        votos = {}
        for u, tt in time_atual.items():
            if tt == t:
                votos[univ_rca.get(u)] = votos.get(univ_rca.get(u), 0) + 1
        return max(votos, key=votos.get) if votos else performance_comercial.CAMPO

    times = []
    for t in times_ids:
        serie = _serie('times', t)
        times.append({'codsupervisor': t,
                      'nome': ('Sem time (código fictício/sem supervisor)' if t is None
                               else (smap.get(str(t)) or {}).get('nome') or f'Time {t}'),
                      'universo': _univ_time(t), 'uso': cl_t[t],
                      'dias_ativos': [((uso_time.get(am) or {}).get(t) or {}).get('dias_ativos', 0) for am in meses],
                      'serie': serie, 'antes_depois': evol.antes_depois(serie, EVOL_MARCO_USO)})
    rca_ids = sorted({u for am in meses for u in cob_m[am]['rcas']} |
                     {u for am in meses for u in rec_m[am]['rcas'] if u is not None})
    cl_r = evol.classificar_uso({am: {u: {'dias_ativos': d} for u, d in g.items()} for am, g in uso_rca.items()},
                                rca_ids, EVOL_MARCO_USO, limiar)
    rcas = []
    for u in rca_ids:
        serie = _serie('rcas', u)
        if not any(ln['base'] or ln['em_risco'] or ln['entraram'] for ln in serie):
            continue
        v = vmap.get(str(u)) or {}
        rcas.append({'codusur': u, 'nome': v.get('nome') or f'RCA {u}', 'codsupervisor': time_atual.get(u),
                     'universo': univ_rca.get(u, performance_comercial.CAMPO), 'uso': cl_r[u],
                     'dias_ativos': [(uso_rca.get(am) or {}).get(u, 0) for am in meses],
                     'serie': serie, 'antes_depois': evol.antes_depois(serie, EVOL_MARCO_USO)})
    dados = {'ref': ref, 'meses': meses, 'dono_fonte': dono_fonte, 'time_fonte': time_fonte,
             'times': times, 'rcas': rcas}
    _cache_set(key, dados, 'dax_agregado')
    return dados


@app.route('/evolucao')
@login_required
def evolucao_page():
    return send_from_directory('.', 'evolucao.html')


@app.route('/api/evolucao-carteira')
@login_required
def api_evolucao_carteira():
    """Série mensal da carteira (cobertura régua única + recuperação) por time/vendedor, com o uso
    da plataforma. Filtros: ?uso=todos|usa|nao · ?universo=campo|lojas|telemarketing ·
    ?supervisor= (drill) · ?limiar= (dias ativos para "usa", 1–20)."""
    try:
        limiar = max(1, min(20, int(request.args.get('limiar', EVOL_LIMIAR_PADRAO))))
    except (TypeError, ValueError):
        limiar = EVOL_LIMIAR_PADRAO
    d = _evolucao_dados(limiar)
    role = session.get('role')
    times, rcas = d['times'], d['rcas']
    if role == 'vendedor':
        meus = set(_meus_codusur())
        times, rcas = [], [r for r in rcas if r['codusur'] in meus]
    elif role not in ('admin', 'viewer'):
        meus = set(_session_supervisores())
        times = [t for t in times if t['codsupervisor'] in meus]
        rcas = [r for r in rcas if r['codsupervisor'] in meus]
    uso_f = request.args.get('uso', 'todos')
    univ_f = request.args.get('universo') or ''
    if uso_f in ('usa', 'nao'):
        times = [t for t in times if t['uso']['usa'] == (uso_f == 'usa')]
    if univ_f in performance_comercial.UNIVERSOS:
        times = [t for t in times if t['universo'] == univ_f]
        rcas = [r for r in rcas if r['universo'] == univ_f]
    sup = request.args.get('supervisor')
    if sup not in (None, ''):
        try:
            s = int(sup)
            ok = {t['codsupervisor'] for t in times}
            rcas = [r for r in rcas if r['codsupervisor'] == s] if s in ok else []
        except (TypeError, ValueError):
            rcas = []
    elif role != 'vendedor' and len(times) != 1:
        rcas = []                              # a lista de vendedores sai só no drill do time (time único: já sai)
    meses = d['meses']
    fonte = times if times or role != 'vendedor' else rcas
    empresa = [evol.somar([x['serie'][i] for x in fonte], am) for i, am in enumerate(meses)]
    grupos = {g: [evol.somar([t['serie'][i] for t in times if t['uso']['usa'] == (g == 'usa')], am)
                  for i, am in enumerate(meses)] for g in ('usa', 'nao_usa')}
    return jsonify({'ok': True, 'ref': d['ref'], 'meses': meses, 'marco': EVOL_MARCO_USO, 'limiar': limiar,
                    'dono_fonte': d['dono_fonte'], 'time_fonte': d['time_fonte'],
                    'empresa': empresa, 'empresa_antes_depois': evol.antes_depois(empresa, EVOL_MARCO_USO),
                    'grupos': grupos,
                    'grupos_antes_depois': {g: evol.antes_depois(v, EVOL_MARCO_USO) for g, v in grupos.items()},
                    'times': times, 'rcas': rcas})


def _start_scheduler():
    """Inicia APScheduler in-process. Roda a cada 5min. Idempotente."""
    global _scheduler
    if _scheduler is not None:
        return  # já rodando
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        _scheduler = BackgroundScheduler(daemon=True, timezone='America/Sao_Paulo')
        _scheduler.add_job(_disparar_relatorios_agendados, 'interval', minutes=5, id='envio_relatorios')
        # Expurgo do log de auditoria (12 meses). Também roda no init_db a cada deploy — o job
        # existe para o caso de um ambiente ficar meses sem deploy, que era a situação em que a
        # tabela crescia indefinidamente. 3h da manhã: fora de qualquer janela de uso.
        # NÃO depende de CRON_HABILITADO: aquele interruptor é para não disparar e-mail, e
        # limpeza de banco não manda nada para ninguém.
        _scheduler.add_job(_expurgar_log, 'cron', hour=3, minute=20, id='expurgo_log')
        # Foto do cadastro de clientes (régua única de cobertura): todo dia, a última do mês vale.
        _scheduler.add_job(_fotografar_carteira_job, 'cron', hour=23, minute=50, id='foto_carteira')
        _scheduler.start()
        status = 'ATIVO' if CRON_HABILITADO else 'aguardando CRON_HABILITADO=true'
        print(f"[CRON] Scheduler iniciado ({status})")
    except Exception as e:
        print(f"[CRON] Falhou ao iniciar scheduler: {e}")


# ══════════════════════════ App do vendedor (/vendas, /api/vendas/*) ══════════════════════════
# PWA instalável que o vendedor usa no celular para tirar o pedido. As telas "Hoje", "Clientes" e a
# ficha reaproveitam as rotas do Comercial (proximo-pedido, carteira, plano); aqui ficam o catálogo,
# as sugestões por cliente e o pedido. O preço é SEMPRE recalculado no servidor (pedido.calcular).
import pedido as ped_mod
import comercial_admin as com_mod

APP_VENDAS_NOME = os.getenv('APP_VENDAS_NOME', 'JOGA Vendas')
APP_VENDAS_COR = os.getenv('APP_VENDAS_COR', '#3F5A99')
PRAZOS_PADRAO = ['30', '30/60', '30/60/90', 'À vista']


def _db_app():
    c = get_db()
    ped_mod.garantir_tabelas(c)
    if not com_mod._PRONTO:   # 1ª vez: semeia as condições com os prazos que já estavam configurados
        try:
            antigos = json.loads(_config_get('vendas_prazos', None) or 'null') or PRAZOS_PADRAO
        except (TypeError, ValueError):
            antigos = PRAZOS_PADRAO
        try:
            dav = float(_config_get('vendas_desconto_avista_pct', '5') or 5)
        except (TypeError, ValueError):
            dav = 5.0
        com_mod.garantir_tabelas(c, antigos, dav)
    return c


def _vendas_config():
    # Condições comerciais e parâmetros do cadastro do admin (comercial_admin.py)
    c = _db_app()
    try:
        condicoes = com_mod.listar_condicoes(c, so_ativas=True)
        params = {k: v['valor'] for k, v in com_mod.parametros(c).items()}
    finally:
        c.close()
    prazos = [x['nome'] for x in condicoes] or PRAZOS_PADRAO
    desc = next((x['desconto_pct'] for x in condicoes if 'vista' in x['nome'].lower()), 0.0)
    empresas = [{'codigo': 1, 'nome': 'Empresa'}]
    try:
        with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
            cur.execute("SELECT to_regclass('empresa')")
            if cur.fetchone()[0]:
                cur.execute("SELECT codfilial, nome FROM empresa ORDER BY codfilial")
                empresas = [{'codigo': int(c), 'nome': n} for c, n in cur.fetchall()] or empresas
    except Exception as e:  # noqa: BLE001
        print(f"[vendas] empresas indisponíveis ({e})")
    def num(k):
        try:
            return float(params.get(k) or 0)
        except (TypeError, ValueError):
            return 0.0
    return {'nome': APP_VENDAS_NOME, 'cor': APP_VENDAS_COR, 'prazos': prazos,
            'condicoes': [{'nome': x['nome'], 'desconto_pct': x['desconto_pct'], 'descricao': x['descricao']} for x in condicoes],
            'desconto_avista_pct': desc, 'empresas': empresas,
            'atacado': {'qtd_min': num('atacado_qtd_min'), 'unidade': params.get('atacado_unidade') or '',
                        'desconto_pct': num('atacado_desconto_pct')},
            'desconto_max_pct': num('desconto_max_pct'), 'pedido_minimo': num('pedido_minimo')}


def _eh_vendedor():
    return session.get('role') == 'vendedor' and session.get('codusur') is not None


@app.route('/vendas')
@app.route('/vendas/')
def vendas_app():
    resp = send_from_directory('vendas', 'app.html')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/vendas/sw.js')
def vendas_sw():
    resp = send_from_directory('vendas', 'sw.js', mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/vendas/'
    return resp


@app.route('/vendas/manifest.webmanifest')
def vendas_manifest():
    return jsonify({
        'name': APP_VENDAS_NOME, 'short_name': APP_VENDAS_NOME, 'start_url': '/vendas/',
        'scope': '/vendas/', 'display': 'standalone', 'background_color': '#0a0e17',
        'theme_color': '#0a0e17', 'lang': 'pt-BR',
        'icons': [{'src': '/vendas/icone-192.png', 'sizes': '192x192', 'type': 'image/png'},
                  {'src': '/vendas/icone-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any maskable'}],
    })


@app.route('/vendas/<arquivo>.png')
def vendas_icone(arquivo):
    if arquivo not in ('icone-192', 'icone-512'):
        return Response('Não encontrado', status=404)
    return send_from_directory('vendas', f'{arquivo}.png')


@app.route('/api/vendas/config')
@login_required
def api_vendas_config():
    cu = session.get('codusur')
    vend = ((_carregar_vendedores_map() or {}).get(str(cu)) or {}).get('nome') if cu is not None else None
    return jsonify({'ok': True, **_vendas_config(), 'usuario': {
        'nome': session.get('nome'), 'role': session.get('role'), 'codusur': cu, 'vendedor': vend}})


@app.route('/api/vendas/resumo')
@login_required
def api_vendas_resumo():
    """Venda do mês (base de vendas) e pedidos do vendedor no mês."""
    codusur = int(session['codusur']) if _eh_vendedor() else None
    hoje = provider_sql.hoje_analitico()
    ini = hoje.replace(day=1)
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT coalesce(sum(vlvenda), 0), count(DISTINCT codcli) FROM faturamento_vendas "
                    "WHERE codoper = 'S' AND dtsaida BETWEEN %s AND %s" + (" AND codusur = %s" if codusur else ""),
                    (ini, hoje, codusur) if codusur else (ini, hoje))
        venda, clientes = cur.fetchone()
    c = _db_app()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT count(*), coalesce(sum(total), 0) FROM pedido WHERE criado_em >= date_trunc('month', now())"
                        + (" AND codusur = %s" if codusur else ""), (codusur,) if codusur else ())
            n, tot = cur.fetchone()
            # em aberto = TODOS os A faturar (pedido do mês passado que não faturou continua pendente)
            cur.execute("SELECT count(*) FROM pedido WHERE status IN ('a_faturar', 'em_faturamento')"
                        + (" AND codusur = %s" if codusur else ""), (codusur,) if codusur else ())
            abertos = cur.fetchone()[0]
    finally:
        c.close()
    return jsonify({'ok': True, 'mes': ini.strftime('%m/%Y'), 'venda_mes': float(venda), 'clientes_mes': clientes,
                    'pedidos_mes': n, 'pedidos_total_mes': float(tot), 'pedidos_abertos': abertos})


@app.route('/api/vendas/catalogo')
@login_required
def api_vendas_catalogo():
    key = 'vendas:catalogo:v1'
    cached = _cache_get(key)
    if cached:
        return jsonify({'ok': True, 'produtos': cached})
    c = _db_app()
    try:
        tabela = ped_mod.tabela_precos(c)
    finally:
        c.close()
    with provider_sql.analytics_conn() as ac:
        prods = ped_mod.catalogo(ac, tabela)
    _cache_set(key, prods, 'dax_lista')
    return jsonify({'ok': True, 'produtos': prods})


@app.route('/api/vendas/cliente/<int:codcli>')
@login_required
def api_vendas_cliente(codcli):
    cart = {c.get('codcli'): c for c in _carteira_no_escopo()}
    if codcli not in cart:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 403
    c = _db_app()
    try:
        peds = ped_mod.listar(c, codcli=codcli, limite=10)
        no_app = _pedidos_app_por_produto(c, codcli)
    finally:
        c.close()
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            sug = ped_mod.sugestoes(ac, codcli, pedidos_app=no_app)
            cad = cad_mod.obter(ac, c, codcli)    # ERP + correções feitas na plataforma
    finally:
        c.close()
    cli = dict(cart[codcli])
    cont = cad_mod.contato(cad)               # números limpos; fixo não vira WhatsApp
    cli['telefone'], cli['whatsapp'], cli['whatsapp_de'] = cont['ligar'], cont['whatsapp'], cont['whatsapp_de']
    if not any(cad.get(k) for k in cad_mod.CAMPOS):
        cad = None
    return jsonify({'ok': True, 'cliente': cli, 'cadastro': cad, 'produtos': sug, 'pedidos': peds})


def _cnpj_valido(d):
    if len(d) != 14 or len(set(d)) == 1:
        return False
    def dv(base, pesos):
        s = sum(int(x) * p for x, p in zip(base, pesos)) % 11
        return '0' if s < 2 else str(11 - s)
    p1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    return dv(d[:12], p1) == d[12] and dv(d[:13], [6] + p1) == d[13]


def _consulta_cnpj_publica(cnpj):
    """Dados públicos da Receita (BrasilAPI; ReceitaWS de reserva). Só CNPJ — CPF nunca sai daqui."""
    def fone(v):
        v = ''.join(ch for ch in str(v or '') if ch.isdigit())
        return v or None
    try:
        r = requests.get(f'https://brasilapi.com.br/api/cnpj/v1/{cnpj}', timeout=8)
        if r.status_code == 200:
            d = r.json()
            return {'razao_social': d.get('razao_social'), 'fantasia': d.get('nome_fantasia') or None,
                    'situacao': d.get('descricao_situacao_cadastral'),
                    'endereco': ', '.join(x for x in (d.get('logradouro'), d.get('numero'), d.get('complemento')) if x),
                    'bairro': d.get('bairro'), 'cidade': d.get('municipio'), 'uf': d.get('uf'), 'cep': d.get('cep'),
                    'telefone': fone(d.get('ddd_telefone_1')), 'email': (d.get('email') or '').lower() or None,
                    'atividade': d.get('cnae_fiscal_descricao'), 'fonte': 'Receita Federal (BrasilAPI)'}
        if r.status_code == 404:
            return {'nao_encontrado': True}
    except (requests.RequestException, ValueError) as e:
        print(f"[cnpj] brasilapi: {e}")
    try:
        r = requests.get(f'https://receitaws.com.br/v1/cnpj/{cnpj}', timeout=8)
        d = r.json() if r.status_code == 200 else {}
        if d.get('status') == 'OK':
            return {'razao_social': d.get('nome'), 'fantasia': d.get('fantasia') or None, 'situacao': d.get('situacao'),
                    'endereco': ', '.join(x for x in (d.get('logradouro'), d.get('numero'), d.get('complemento')) if x),
                    'bairro': d.get('bairro'), 'cidade': d.get('municipio'), 'uf': d.get('uf'),
                    'cep': ''.join(ch for ch in (d.get('cep') or '') if ch.isdigit()),
                    'telefone': fone((d.get('telefone') or '').split('/')[0]), 'email': (d.get('email') or '').lower() or None,
                    'atividade': ((d.get('atividade_principal') or [{}])[0]).get('text'), 'fonte': 'Receita Federal (ReceitaWS)'}
        if d.get('status') == 'ERROR':
            return {'nao_encontrado': True}
    except (requests.RequestException, ValueError) as e:
        print(f"[cnpj] receitaws: {e}")
    return None


@app.route('/api/vendas/cnpj/<cnpj>')
@login_required
def api_vendas_cnpj(cnpj):
    """Preenche o cadastro do cliente novo pelo CNPJ e avisa se ele JÁ é cliente (evita duplicar)."""
    d = ''.join(ch for ch in cnpj if ch.isdigit())
    if not _cnpj_valido(d):
        return jsonify({'ok': False, 'error': 'CNPJ inválido (confira os números)'}), 400
    ja = None
    try:
        with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
            cur.execute("SELECT to_regclass('athenas_cliente')")
            if cur.fetchone()[0]:
                cur.execute("SELECT a.codcli, coalesce(p.cliente, a.nome) FROM athenas_cliente a "
                            "LEFT JOIN pcclient p ON p.codcli = a.codcli WHERE a.cnpj = %s ORDER BY a.codcli NULLS LAST LIMIT 1", (d,))
                r = cur.fetchone()
                if r:
                    ja = {'codcli': r[0], 'cliente': r[1],
                          'na_carteira': r[0] in {c.get('codcli') for c in _carteira_no_escopo()} if r[0] else False}
    except Exception as e:  # noqa: BLE001
        print(f"[cnpj] já cliente: {e}")
    c = _db_app()
    try:
        pre = sinc_mod.pre_cadastro_aberto(c, d)
    finally:
        c.close()
    key = f'vendas:cnpj:{d}'
    dados = _cache_get(key)
    if not dados:
        dados = _consulta_cnpj_publica(d)
        if dados and not dados.get('nao_encontrado'):
            _cache_set(key, dados, 'metadata')
    if dados and dados.get('nao_encontrado'):
        return jsonify({'ok': False, 'error': 'CNPJ não encontrado na Receita', 'ja_cliente': ja, 'pre_cadastro': pre}), 404
    return jsonify({'ok': True, 'cnpj': d, 'dados': dados, 'ja_cliente': ja, 'pre_cadastro': pre,
                    'aviso': None if dados else 'Consulta à Receita indisponível agora: preencha à mão.'})


# ══════════════════════════ Preços e condições comerciais (/admin/comercial) ══════════════════════════
# Só administrador. Toda alteração vai para alteracao_log (comercial_admin.py). O pedido e o app leem
# daqui: preço de referência (preco_tabela), condições (prazo + desconto) e parâmetros (atacado, limite
# de desconto, pedido mínimo).

def _invalidar_catalogo():
    try:
        _R.delete(_cache_ns('vendas:catalogo:v1'))
    except redis.RedisError as e:
        print(f"[comercial] cache do catálogo: {e}")


@app.route('/admin/comercial')
@admin_required
def admin_comercial_page():
    return send_from_directory('.', 'comercial.html')


@app.route('/api/admin/precos', methods=['GET'])
@admin_required
def api_admin_precos():
    with provider_sql.analytics_conn() as ac:
        cat = {p['codprod']: p for p in ped_mod.catalogo(ac, {})}
    c = _db_app()
    try:
        rows = com_mod.listar_precos(c, cat)
    finally:
        c.close()
    return jsonify({'ok': True, 'produtos': rows, 'campos': com_mod.CAMPOS_PRECO})


@app.route('/api/admin/precos/<int:codprod>', methods=['POST'])
@admin_required
def api_admin_preco_salvar(codprod):
    body = request.get_json() or {}
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT descricao FROM pcprodut WHERE codprod = %s", (codprod,))
        r = cur.fetchone()
    c = _db_app()
    try:
        mudou = com_mod.salvar_preco(c, codprod, body.get('campos') or {}, _usuario_evento(), body.get('motivo'),
                                     descricao_padrao=r[0] if r else None)
        hist = com_mod.historico(c, 'preco', codprod, 50)
    except ValueError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        c.close()
    if mudou:
        _invalidar_catalogo()
    return jsonify({'ok': True, 'mudou': mudou, 'historico': hist})


@app.route('/api/admin/condicoes', methods=['GET', 'POST'])
@admin_required
def api_admin_condicoes():
    c = _db_app()
    try:
        if request.method == 'POST':
            body = request.get_json() or {}
            try:
                cid, mudou = com_mod.salvar_condicao(c, body.get('id'), body.get('campos') or {}, _usuario_evento(),
                                                     body.get('motivo'))
            except (ValueError, LookupError) as e:
                c.rollback()
                return jsonify({'ok': False, 'error': str(e)}), 400
        rows = com_mod.listar_condicoes(c)
        params = com_mod.parametros(c)
    finally:
        c.close()
    return jsonify({'ok': True, 'condicoes': rows, 'parametros': params})


@app.route('/api/admin/parametros-comerciais', methods=['POST'])
@admin_required
def api_admin_parametros():
    body = request.get_json() or {}
    c = _db_app()
    try:
        mudou = com_mod.salvar_parametros(c, body.get('parametros') or {}, _usuario_evento(), body.get('motivo'))
        params = com_mod.parametros(c)
    except ValueError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        c.close()
    return jsonify({'ok': True, 'mudou': mudou, 'parametros': params})


@app.route('/registro')
@admin_required
def registro_page():
    return send_from_directory('.', 'registro.html')


_EVENTOS_PEDIDO = {'enviado': 'Enviado para o faturamento', 'faturado': 'Faturado', 'faturado_parcial': 'Faturado parcial',
                   'parcial': 'Faturado parcial', 'complemento': 'Restante faturado', 'cancelado': 'Cancelado pelo faturamento',
                   'cancelado_vendedor': 'Cancelado pelo vendedor', 'nf': 'Nota registrada',
                   'em_faturamento': 'Faturamento começou a emitir a nota', 'devolvido_fila': 'Voltou para a fila',
                   'faturamento_cancelado': 'Nota cancelada (voltou para a fila)', 'reativado': 'Pedido reativado',
                   'editado': 'Pedido alterado', 'alteracao_solicitada': 'Vendedor pediu alteração',
                   'alteracao_resolvida': 'Alteração resolvida pelo faturamento', 'cliente_vinculado': 'Cliente ligado ao ERP',
                   'reaberto': 'Pedido reaberto'}
_DET_ROT = {'total': 'total', 'nf': 'NF', 'motivo': 'motivo', 'itens': 'itens', 'codcli': 'cliente', 'texto': 'pedido'}


def _detalhe_legivel(det):
    """Detalhe do evento de pedido (JSON) em texto: total em reais, NF, motivo separado."""
    try:
        d = json.loads(det) if isinstance(det, str) else det
    except (TypeError, ValueError):
        return det, None
    if not isinstance(d, dict):
        return (str(d) if d is not None else None), None
    motivo = d.pop('motivo', None)
    partes = []
    for k, v in d.items():
        if v in (None, '', [], {}):
            continue
        if k == 'total':
            try:
                v = ('R$ ' + f"{float(v):,.2f}").replace(',', 'X').replace('.', ',').replace('X', '.')
            except (TypeError, ValueError):
                pass
        partes.append(f"{_DET_ROT.get(k, k)} {v}" if not isinstance(v, (dict, list)) else f"{_DET_ROT.get(k, k)}: {json.dumps(v, ensure_ascii=False)}")
    return (' · '.join(partes) or None), motivo


_IND_META = {'#venda': 'meta de venda (R$)', '#clientes': 'meta de clientes', '#mix': 'meta de mix'}
_AREAS_REG = {'precos': 'Preços', 'condicoes': 'Condições', 'regras': 'Regras comerciais', 'usuarios': 'Usuários',
              'cadastro': 'Cadastro de cliente', 'vendedor': 'Vendedor do cliente', 'pedidos': 'Pedidos',
              'contatos': 'Contatos e retornos', 'equipe': 'Equipe de vendas', 'metas': 'Metas do mês',
              'acessos': 'Acessos', 'acoes': 'Ações no sistema'}


@app.route('/api/admin/registro')
@admin_required
def api_admin_registro():
    """Tudo o que foi mexido, de todas as áreas, numa lista só: quem, quando, onde, o quê, antes → depois.
    ?area= (chave de _AREAS_REG; vazio = todas as alterações, sem "acessos" e "ações") · ?q= · ?de= · ?ate="""
    from datetime import date as _date
    area = request.args.get('area') or ''
    q = (request.args.get('q') or '').strip()
    try:
        ate = _date.fromisoformat(request.args.get('ate')) if request.args.get('ate') else datetime.now().date()
        de = _date.fromisoformat(request.args.get('de')) if request.args.get('de') else ate - timedelta(days=30)
    except ValueError:
        return jsonify({'ok': False, 'error': 'Data inválida'}), 400
    lim = min(int(request.args.get('limit', 500) or 500), 3000)
    like = f'%{q}%'
    fontes = {
        'alteracao': ("""SELECT quando, usuario_nome, CASE entidade WHEN 'preco' THEN 'precos' WHEN 'condicao' THEN 'condicoes'
                           WHEN 'parametro' THEN 'regras' WHEN 'usuario' THEN 'usuarios' ELSE entidade END,
                         coalesce(descricao, chave), campo, antes, depois, motivo, NULL::int
                         FROM alteracao_log WHERE quando::date BETWEEN %s AND %s""",
                      "coalesce(usuario_nome,'')||' '||coalesce(descricao,'')||' '||coalesce(chave,'')||' '||coalesce(campo,'')"),
        'cadastro': ("""SELECT quando, usuario_nome, 'cadastro', NULL, campo, antes, depois, NULL, codcli
                        FROM cliente_cadastro_hist WHERE quando::date BETWEEN %s AND %s""",
                     "coalesce(usuario_nome,'')||' '||coalesce(campo,'')||' '||codcli::text"),
        'vendedor': ("""SELECT em, usuario_nome, 'vendedor', NULL, oque, antes, depois, motivo, codcli FROM (
                        SELECT em, usuario_nome, 'Vendedor' oque, antes_nome antes, depois_nome depois, motivo, codcli
                          FROM cliente_vendedor_hist
                        UNION ALL
                        SELECT em, usuario_nome, regra, antes, depois, NULL, codcli FROM cliente_regra_hist) v
                        WHERE em::date BETWEEN %s AND %s""",
                     "coalesce(usuario_nome,'')||' '||coalesce(oque,'')||' '||coalesce(antes,'')||' '||coalesce(depois,'')||' '||codcli::text"),
        'pedidos': ("""SELECT e.quando, e.usuario_nome, 'pedidos', 'Pedido nº ' || p.id || ' · ' || coalesce(p.cliente_nome, ''),
                       e.evento, NULL, e.detalhe::text, NULL, NULL
                       FROM pedido_evento e JOIN pedido p ON p.id = e.pedido_id WHERE e.quando::date BETWEEN %s AND %s""",
                    "coalesce(e.usuario_nome,'')||' '||coalesce(p.cliente_nome,'')||' '||p.id::text||' '||e.evento"),
        'contatos': ("""SELECT criado_em, autor_nome, 'contatos', NULL, 'Registro de contato (' || coalesce(status, '') || ')',
                        NULL, descricao, NULL, codcli FROM cliente_plano WHERE criado_em::date BETWEEN %s AND %s
                        UNION ALL
                        SELECT p.excluido_em, u.nome, 'contatos', NULL, 'Registro de contato excluído', p.descricao, NULL, NULL, p.codcli
                        FROM cliente_plano p LEFT JOIN multpel_users u ON u.id = p.excluido_por
                        WHERE p.excluido_em IS NOT NULL AND p.excluido_em::date BETWEEN %s AND %s""", None),
        # equipe e metas guardam o código do vendedor (o nome entra depois); codcli = NULL
        'equipe': ("""SELECT em, usuario_nome, 'equipe', codusur::text, acao, NULL, detalhe, NULL, NULL
                      FROM vendedor_cadastro_hist WHERE em::date BETWEEN %s AND %s""",
                   "coalesce(usuario_nome,'')||' '||acao||' '||coalesce(detalhe,'')||' '||codusur::text"),
        # metas por produto (meta_mensal_hist) e por indicador (meta_indicador_hist: alvo "vendedor|#indicador")
        'metas': ("""SELECT em, usuario_nome, 'metas', alvo, oque, antes, depois, NULL, NULL FROM (
                     SELECT em, usuario_nome, codusur::text || '|' || codprod::text alvo,
                       'Meta de ' || substr(anomes::text, 5, 2) || '/' || substr(anomes::text, 1, 4) oque,
                       coalesce(CASE WHEN antes = 0 THEN '0' ELSE rtrim(rtrim(antes::text, '0'), '.') END, 'padrão da tabela') antes,
                       coalesce(CASE WHEN depois = 0 THEN '0' ELSE rtrim(rtrim(depois::text, '0'), '.') END, 'padrão da tabela') depois
                     FROM meta_mensal_hist
                     UNION ALL
                     SELECT em, usuario_nome, codusur::text || '|#' || indicador || '@' || codfilial::text,
                       'Meta de ' || substr(anomes::text, 5, 2) || '/' || substr(anomes::text, 1, 4),
                       coalesce(rtrim(rtrim(antes::text, '0'), '.'), 'sem meta'), coalesce(rtrim(rtrim(depois::text, '0'), '.'), 'sem meta')
                     FROM meta_indicador_hist) m WHERE em::date BETWEEN %s AND %s""",
                  "coalesce(usuario_nome,'')||' '||alvo"),
        'acessos': ("""SELECT l.acessado_em, coalesce(u.nome, l.parametros::text), 'acessos', NULL,
                       CASE l.rota WHEN 'login:sucesso' THEN 'Entrou' WHEN 'login:senha_incorreta' THEN 'Senha errada'
                         WHEN 'login:email_inexistente' THEN 'E-mail não cadastrado' ELSE replace(l.rota, 'login:', 'Login: ') END,
                       NULL, l.ip, NULL, NULL
                       FROM multpel_log l LEFT JOIN multpel_users u ON u.id = l.usuario_id
                       WHERE l.rota LIKE 'login:%%' AND l.acessado_em::date BETWEEN %s AND %s""",
                    "coalesce(u.nome,'')||' '||coalesce(l.parametros::text,'')||' '||coalesce(l.ip,'')"),
        'acoes': ("""SELECT quando, usuario_nome, 'acoes', rota, metodo, NULL,
                     CASE WHEN status >= 400 THEN 'recusado (' || status || ')' ELSE 'ok' END
                       || coalesce(' · ' || left(corpo::text, 400), ''), NULL, NULL
                     FROM registro_acao WHERE quando::date BETWEEN %s AND %s""",
                  "coalesce(usuario_nome,'')||' '||rota||' '||coalesce(corpo::text,'')"),
    }
    quais = {'acessos': ['acessos'], 'acoes': ['acoes'], 'cadastro': ['cadastro'], 'vendedor': ['vendedor'],
             'pedidos': ['pedidos'], 'contatos': ['contatos'], 'equipe': ['equipe'], 'metas': ['metas']}.get(area) or \
        (['alteracao'] if area in ('precos', 'condicoes', 'regras', 'usuarios') else
         ['alteracao', 'cadastro', 'vendedor', 'pedidos', 'contatos', 'equipe', 'metas'])
    linhas = []
    c = _db_app()
    try:
        com_mod.garantir_tabelas(c)
        dono_mod.garantir_tabelas(c)
        equipe_mod.garantir_tabelas(c)
        regras_mod.garantir_tabelas(c)
        with c.cursor() as cur:
            for f in quais:
                sql, texto = fontes[f]
                cur.execute("SELECT to_regclass(%s)", ({'alteracao': 'alteracao_log', 'cadastro': 'cliente_cadastro_hist',
                            'vendedor': 'cliente_vendedor_hist', 'pedidos': 'pedido_evento', 'contatos': 'cliente_plano',
                            'equipe': 'vendedor_cadastro_hist', 'metas': 'meta_mensal_hist',
                            'acessos': 'multpel_log', 'acoes': 'registro_acao'}[f],))
                if not cur.fetchone()[0]:
                    continue
                args = [de, ate] * (2 if f == 'contatos' else 1)
                if q and texto:
                    sql = f"SELECT * FROM ({sql.replace(' WHERE ', f' WHERE ({texto}) ILIKE %s AND ', 1)}) x"
                    args = [like] + args
                cur.execute(f"SELECT * FROM ({sql}) t ORDER BY 1 DESC NULLS LAST LIMIT %s", args + [lim])
                linhas += cur.fetchall()
            pnomes = {}
            if any(r[2] == 'metas' for r in linhas):
                cur.execute("SELECT codprod::text, descricao FROM preco_tabela")
                pnomes = dict(cur.fetchall())
    finally:
        c.close()
    vnomes = {}
    if any(r[2] in ('equipe', 'metas') for r in linhas):
        try:   # nome do vendedor é só para leitura: sem o mapa, fica o código
            vnomes = {k: (v or {}).get('nome') for k, v in (_carregar_vendedores_map() or {}).items()}
        except Exception as e:  # noqa: BLE001
            print(f"[registro] nomes de vendedor: {e}")
    if area in ('precos', 'condicoes', 'regras', 'usuarios'):
        linhas = [r for r in linhas if r[2] == area]
    # nome do cliente (cadastro, vendedor e contatos guardam só o código)
    cods = {r[8] for r in linhas if r[8] is not None}
    nomes = {}
    if cods:
        try:
            with provider_sql._conectar() as ac, ac.cursor() as cur:
                cur.execute("SELECT codcli, coalesce(fantasia, cliente) FROM public.pcclient WHERE codcli = ANY(%s)", (list(cods),))
                nomes = dict(cur.fetchall())
        except Exception as e:  # noqa: BLE001
            print(f"[registro] nomes de cliente: {e}")
    out = []
    for quando, quem, ar, alvo, oque, antes, depois, motivo, codcli in linhas:
        if codcli is not None:
            alvo = f"{nomes.get(codcli) or 'cliente'} (cód. {codcli})"
        if ar == 'equipe':
            alvo = f"{vnomes.get(alvo) or 'vendedor'} (cód. {alvo})"
        if ar == 'metas':
            cu, cp = (alvo or '|').split('|', 1)
            emp_m = ''
            if cp.startswith('#') and '@' in cp:          # meta por indicador: '#venda@1' (0 = sem empresa)
                cp, f = cp.split('@', 1)
                emp_m = ' · ' + ((_empresas_validas() or {}).get(int(f)) or f'empresa {f}') if f.isdigit() and int(f) else ' · sem empresa'
            item = _IND_META.get(cp) if cp.startswith('#') else (pnomes.get(cp) or 'produto ' + cp)
            item = (item or cp) + emp_m
            alvo = f"{vnomes.get(cu) or 'vendedor ' + cu} · {item or cp}"
        if ar == 'cadastro':
            oque = cad_mod.ROTULOS.get(oque, oque)
        if ar == 'pedidos':
            oque = _EVENTOS_PEDIDO.get(oque, oque)
            depois, mot = _detalhe_legivel(depois)
            motivo = motivo or mot
        if q and not any(q.lower() in str(x or '').lower() for x in (quem, alvo, oque, antes, depois, motivo)) \
                and ar in ('contatos',):
            continue
        out.append({'quando': quando.isoformat() if quando else None, 'quem': quem, 'area': _AREAS_REG.get(ar, ar),
                    'alvo': alvo, 'oque': oque, 'antes': antes, 'depois': depois, 'motivo': motivo})
    out.sort(key=lambda r: r['quando'] or '', reverse=True)
    return jsonify({'ok': True, 'de': de.isoformat(), 'ate': ate.isoformat(), 'areas': _AREAS_REG,
                    'registros': out[:lim], 'total': len(out)})


@app.route('/api/admin/alteracoes')
@admin_required
def api_admin_alteracoes():
    c = _db_app()
    try:
        rows = com_mod.historico(c, request.args.get('entidade') or None, request.args.get('chave'),
                                 min(int(request.args.get('limit', 300)), 2000))
    finally:
        c.close()
    return jsonify({'ok': True, 'alteracoes': rows})


# ══════════════════════════ Metas por produto (/metas) ══════════════════════════
# A Sollis manda "Tabela de preços e metas": meta em QUANTIDADE por produto (preco_tabela.meta).
# Leitura adotada (02/12/2026, a confirmar com a Sollis): meta MENSAL POR VENDEDOR — a meta da
# empresa no produto é meta × vendedores com carteira (como empresa, 300 L de Dexsol ficaria
# muito abaixo dos ~1.370 L/mês vendidos). Escopo pela env METAS_ESCOPO=vendedor|empresa.
# Projeção por dias úteis (calendario.ehdiameta), como o painel de Metas da Multpel (metas.py).
import metas as metas_mod
import equipe as equipe_mod


def _metas_escopo():
    return 'empresa' if os.getenv('METAS_ESCOPO', 'vendedor') == 'empresa' else 'vendedor'


@app.route('/metas')
@login_required
def metas_page():
    return send_from_directory('.', 'metas.html')


def _tomador_por_nota():
    """{(empresa, número da NF): codusur de quem tirou o pedido no app} — pedidos faturados/parciais."""
    out = {}
    try:
        c = _db_app()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT empresa, nf, codusur FROM pedido WHERE status IN ('faturado', 'parcial') "
                            "AND nf IS NOT NULL AND codusur IS NOT NULL")
                for emp, nfs, cu in cur.fetchall():
                    for n in str(nfs).split(','):
                        n = ''.join(ch for ch in n if ch.isdigit())
                        if n:
                            out[(str(emp), str(int(n)))] = int(cu)
        finally:
            c.close()
    except Exception as e:  # noqa: BLE001
        print(f"[metas] pedidos do app indisponíveis ({e})")
    return out


def _dias_meta(cur, ini, fim, ref):
    """(dias úteis do mês, decorridos até o dado, restantes) pelo calendário da base (ehdiameta). Mês sem
    calendário na base (o mês que vem, para lançar a meta antes) → dias de semana."""
    cur.execute("SELECT count(*) FILTER (WHERE ehdiameta = 'S'), "
                "count(*) FILTER (WHERE ehdiameta = 'S' AND data <= %s), count(*) FROM calendario WHERE data BETWEEN %s AND %s",
                (ref, ini, fim))
    dias_mes, dias_dec, linhas = cur.fetchone()
    if not linhas:
        dias = [ini + timedelta(days=i) for i in range((fim - ini).days + 1)]
        dias_mes = sum(1 for d in dias if d.weekday() < 5)
        dias_dec = sum(1 for d in dias if d.weekday() < 5 and d <= ref)
    dias_dec = dias_mes if fim < ref else (0 if ini > ref else dias_dec)
    return dias_mes, dias_dec, max(0, dias_mes - dias_dec)


def _universo_meta(cur, fora_meta):
    """(vendedores que recebem meta, duplas) — régua única das metas por produto e por indicador."""
    duplas = _duplas()
    cur.execute("SELECT DISTINCT codusur1 FROM pcclient WHERE codusur1 IS NOT NULL")
    vendedores = {v for (v,) in cur.fetchall() if v not in VENDEDORES_TECNICOS and v not in duplas}
    # dupla não tem meta própria; os membros têm (mesmo que não tenham carteira só deles)
    vendedores = vendedores | ({m for ms in duplas.values() for m in ms} - set(VENDEDORES_TECNICOS))
    # vendedor cadastrado na plataforma (ainda sem carteira) também recebe meta; desativado e "fora da meta" não
    cur.execute("SELECT codusur FROM pcusuari WHERE coalesce(bloqueio, 'N') <> 'S'")
    ativos_base = {v for (v,) in cur.fetchall()}
    cad_equipe = {cu for cu in ativos_base if cu in _vendedores_cadastrados_aqui()}
    vendedores = sorted(((vendedores | cad_equipe) & ativos_base) - fora_meta - set(VENDEDORES_TECNICOS) - set(duplas))
    return vendedores, duplas


@app.route('/api/metas/produtos')
@login_required
def api_metas_produtos():
    from collections import defaultdict
    from datetime import date as _date
    ref = provider_sql.hoje_analitico()
    try:
        anomes = int(request.args.get('anomes') or ref.year * 100 + ref.month)
        ano, mes = divmod(anomes, 100)
        ini = _date(ano, mes, 1)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    fim = _date(ano + (mes == 12), mes % 12 + 1, 1) - timedelta(days=1)
    vend_f = request.args.get('codusur')
    if _eh_vendedor():
        vend_f = session['codusur']             # vendedor só vê a própria meta
    vend_f = int(vend_f) if vend_f not in (None, '', 'todos') else None

    escopo = _metas_escopo()
    c = _db_app()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT codprod, descricao, grupo, meta FROM preco_tabela WHERE ativo "
                        "ORDER BY grupo NULLS LAST, descricao")
            produtos_tab = [{'codprod': a, 'descricao': b, 'grupo': g, 'meta': float(m) if m else 0.0}
                            for a, b, g, m in cur.fetchall()]
        # Meta padrão = a da tabela; o admin ajusta por vendedor e mês em "Equipe e metas" (equipe.py).
        ajustes = equipe_mod.metas_do_mes(c, anomes) if escopo == 'vendedor' else {}
        fora_meta = equipe_mod.fora_da_meta(c)
    finally:
        c.close()
    padrao = {p['codprod']: p['meta'] for p in produtos_tab if p['meta'] > 0}
    com_ajuste = {cp for (cu, cp), m in ajustes.items() if m > 0}
    metas = [p for p in produtos_tab if p['meta'] > 0 or p['codprod'] in com_ajuste]
    vmap = _carregar_vendedores_map() or {}
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        dias_mes, dias_dec, _ = _dias_meta(cur, ini, fim, ref)
        vendedores, duplas = _universo_meta(cur, fora_meta)
        cur.execute("SELECT codprod, codusur, codfilial, numnota, sum(qt) FROM faturamento_vendas "
                    "WHERE codoper = 'S' AND dtsaida BETWEEN %s AND %s AND codprod = ANY(%s) "
                    "GROUP BY codprod, codusur, codfilial, numnota", (ini, fim, [m['codprod'] for m in metas]))
        linhas_meta = cur.fetchall()
        tomador = _tomador_por_nota() if duplas else {}
        real = defaultdict(dict)
        for cp, cu, fil, nn, q in linhas_meta:
            alvo = cu
            if cu in duplas:   # carteira compartilhada: conta para quem tirou o pedido (nota do pedido faturado)
                t = tomador.get((str(fil or '').strip(), str(nn)))
                alvo = t if t in duplas[cu] else cu
            real[cp][alvo] = real[cp].get(alvo, 0.0) + float(q or 0)
        cur.execute("SELECT codprod, embalagem FROM pcprodut WHERE codprod = ANY(%s)", ([m['codprod'] for m in metas],))
        unidade = dict(cur.fetchall())
    dias_rest = max(0, dias_mes - dias_dec)
    rows = []
    for m in metas:
        cp = m['codprod']
        r_prod = real.get(cp, {})
        meta_de = {v: equipe_mod.meta_efetiva(ajustes, padrao, v, cp) or 0.0 for v in vendedores}
        if vend_f is not None:
            meta_v = (equipe_mod.meta_efetiva(ajustes, padrao, vend_f, cp) or None) \
                if escopo == 'vendedor' and vend_f not in fora_meta else None
            if escopo == 'vendedor' and not meta_v:
                continue                       # produto sem meta para este vendedor no mês (ou ele está fora da meta)
            linha = metas_mod.linha_metrica(meta_v, r_prod.get(vend_f, 0.0), dias_mes, dias_dec, dias_rest)
        else:
            meta_tot = sum(meta_de.values()) if escopo == 'vendedor' else m['meta']
            linha = metas_mod.linha_metrica(meta_tot, sum(r_prod.values()), dias_mes, dias_dec, dias_rest)
        por_vend = []
        if vend_f is None and escopo == 'vendedor':
            for v in vendedores:
                if not meta_de[v]:
                    continue                   # sem meta neste produto (ajustada para 0)
                lv = metas_mod.linha_metrica(meta_de[v], r_prod.get(v, 0.0), dias_mes, dias_dec, dias_rest)
                por_vend.append({'codusur': v, 'nome': (vmap.get(str(v)) or {}).get('nome') or f'Vendedor {v}', **lv})
            por_vend.sort(key=lambda x: -(x['pct_realizado'] or 0))
        valores = {round(x, 3) for x in meta_de.values() if x}
        rows.append({**m, 'unidade': unidade.get(cp), **linha,
                     # meta igual para todos → o número; ajustada por vendedor → None (a tela diz "varia")
                     'meta_por_vendedor': (valores.pop() if len(valores) == 1 else None) if escopo == 'vendedor' else m['meta'],
                     'bateram': sum(1 for x in por_vend if (x['pct_realizado'] or 0) >= 1),
                     'vendedores': por_vend})
    pcts = [r['pct_realizado'] for r in rows if r['pct_realizado'] is not None]
    pprj = [r['pct_projecao'] for r in rows if r['pct_projecao'] is not None]
    return jsonify({
        'ok': True, 'anomes': anomes, 'meses': _meses_meta(ref), 'escopo': escopo, 'codusur': vend_f, 'ajustada': bool(ajustes),
        'vendedor_nome': (vmap.get(str(vend_f)) or {}).get('nome') if vend_f else None,
        'vendedores_com_meta': [{'codusur': v, 'nome': (vmap.get(str(v)) or {}).get('nome') or f'Vendedor {v}'} for v in vendedores],
        'dias': {'mes': dias_mes, 'decorridos': dias_dec, 'restantes': dias_rest},
        'resumo': {'produtos': len(rows), 'pct_medio': sum(pcts) / len(pcts) if pcts else None,
                   'pct_proj_medio': sum(pprj) / len(pprj) if pprj else None,
                   'batidas': sum(1 for p in pcts if p >= 1), 'no_caminho': sum(1 for p in pprj if p >= 1)},
        'produtos': rows, 'vendas_ate': ref.isoformat(),
    })


# ══════════════════════ Metas por indicador (/metas: Venda · Clientes · Mix) ══════════════════════
# O painel de Metas da Multpel: meta do mês POR VENDEDOR em venda (R$), clientes positivados e mix (produtos
# diferentes), com realizado, falta, falta por dia útil e projeção pelo ritmo dos dias úteis (metas.py).
# Rentabilidade fica de fora: a base da Sollis não tem custo (lucro = venda). Mesma régua das metas por
# produto: quem recebe meta (_universo_meta) e a venda da dupla indo para quem tirou o pedido no app.
# Clientes e mix são contagem DISTINTA: o total não é a soma dos vendedores (cliente de dois conta uma vez).

def _mes_req_meta():
    from datetime import date as _date
    ref = provider_sql.hoje_analitico()
    try:
        anomes = int(request.args.get('anomes') or ref.year * 100 + ref.month)
        ano, mes = divmod(anomes, 100)
        ini = _date(ano, mes, 1)
    except (TypeError, ValueError):
        return None
    fim = _date(ano + (mes == 12), mes % 12 + 1, 1) - timedelta(days=1)
    return anomes, ini, fim, ref


def _meses_meta(ref):
    """Meses do seletor: o próximo (para lançar a meta antes) + os que têm venda (18)."""
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT DISTINCT to_char(dtsaida, 'YYYYMM')::int FROM faturamento_vendas ORDER BY 1 DESC LIMIT 18")
        meses = [m for (m,) in cur.fetchall()]
    prox = ref.year * 100 + ref.month + 1 if ref.month < 12 else (ref.year + 1) * 100 + 1
    atual = ref.year * 100 + ref.month
    return sorted(set(meses) | {prox, atual}, reverse=True)[:19]


def _agregar_indicadores(cur, ini, fim, duplas, por_mes=False, por_empresa=False):
    """{(anomes|None, codusur[, codfilial]): {'venda', 'cli': set, 'mix': set, 'dia': {data: venda}}} no intervalo.
    Clientes e mix guardam (empresa, código): nas DUAS empresas, cliente que compra das duas conta nas duas
    (positivação por empresa) — a mesma régua da meta, que nas duas é a soma das metas de cada empresa."""
    from collections import defaultdict
    cur.execute(f"""SELECT dtsaida, codusur, codfilial, numnota, codcli, codprod, {provider_sql.VB}
                    FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s AND codoper = 'S'
                    GROUP BY 1, 2, 3, 4, 5, 6""", (ini, fim))
    linhas = cur.fetchall()
    tomador = _tomador_por_nota() if duplas else {}
    out = defaultdict(lambda: {'venda': 0.0, 'cli': set(), 'mix': set(), 'dia': defaultdict(float)})
    for dt, cu, fil, nn, cc, cp, v in linhas:
        alvo = cu
        f = str(fil or '').strip()
        if cu in duplas:   # carteira compartilhada: conta para quem tirou o pedido (nota do pedido faturado)
            t = tomador.get((f, str(nn)))
            alvo = t if t in duplas[cu] else cu
        chave = (dt.year * 100 + dt.month if por_mes else None, alvo)
        if por_empresa:
            chave += (int(f) if f.isdigit() else 0,)
        a = out[chave]
        a['venda'] += float(v or 0)
        a['cli'].add((f, cc))
        a['mix'].add((f, cp))
        a['dia'][dt.isoformat()] += float(v or 0)
    return out


def _empresas_meta():
    """[{codfilial, nome}] das empresas da base (Sollis, Active) — as colunas do editor de metas."""
    emp = _empresas_validas() or {1: 'Empresa 1'}
    return [{'codfilial': k, 'nome': v} for k, v in sorted(emp.items())]


@app.route('/api/metas/indicadores')
@login_required
def api_metas_indicadores():
    m = _mes_req_meta()
    if not m:
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    anomes, ini, fim, ref = m
    vend_f = request.args.get('codusur')
    if _eh_vendedor():
        vend_f = session['codusur']             # vendedor só vê a própria meta
    try:
        vend_f = int(vend_f) if vend_f not in (None, '', 'todos') else None
    except ValueError:
        return jsonify({'ok': False, 'error': 'Vendedor inválido'}), 400
    if vend_f is not None and not pode_acessar_vendedor(vend_f):
        return jsonify({'ok': False, 'error': 'Sem permissão'}), 403
    emp = _empresa_req()                        # filtro de empresa do painel: a meta é a DAQUELA empresa
    c = _db_app()
    try:
        fora_meta = equipe_mod.fora_da_meta(c)
        metas_raw = equipe_mod.metas_indicadores(c, anomes)
    finally:
        c.close()
    metas_m = {cu: equipe_mod.meta_no_escopo(mt, emp) for cu, mt in metas_raw.items()}
    sem_empresa = sum(1 for mt in metas_raw.values() if 0 in mt)
    vmap = _carregar_vendedores_map() or {}
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        dm, dd, dr = _dias_meta(cur, ini, fim, ref)
        universo, duplas = _universo_meta(cur, fora_meta)
        agg = _agregar_indicadores(cur, ini, fim, duplas)
        cur.execute("SELECT codusur FROM pcusuari WHERE coalesce(bloqueio, 'N') <> 'S'")
        ativos = {v for (v,) in cur.fetchall()} - set(VENDEDORES_TECNICOS) - set(duplas)
    # vendedor com meta nesta empresa entra mesmo sem cliente dela na carteira (senão a meta some da soma)
    com_meta = {cu for cu, mt in metas_m.items() if any(mt.get(i) for i in equipe_mod.INDICADORES)}
    universo = sorted(set(universo) | ((com_meta & ativos) - fora_meta))
    sups = _session_supervisores() if session.get('role') == 'supervisor' else None
    if vend_f is not None:
        escopo = [vend_f]
    elif sups:
        escopo = [cu for cu in universo if (vmap.get(str(cu)) or {}).get('codsupervisor') in set(sups)]
    else:
        escopo = universo
    vazio = {'venda': 0.0, 'cli': set(), 'mix': set(), 'dia': {}}
    linhas = []
    for cu in escopo:
        r = agg.get((None, cu), vazio)
        mt = metas_m.get(cu, {})
        linhas.append({'codusur': cu, 'nome': (vmap.get(str(cu)) or {}).get('nome') or f'Vendedor {cu}',
                       'tem_meta': any(mt.get(i) for i in equipe_mod.INDICADORES),
                       'venda': metas_mod.linha_metrica(mt.get('venda'), r['venda'], dm, dd, dr),
                       'clientes': metas_mod.linha_metrica(mt.get('clientes'), len(r['cli']), dm, dd, dr),
                       'mix': metas_mod.linha_metrica(mt.get('mix'), len(r['mix']), dm, dd, dr)})
    linhas.sort(key=lambda x: -x['venda']['realizado'])
    sel = [agg.get((None, cu), vazio) for cu in escopo]
    cli_t = set().union(*[x['cli'] for x in sel]) if sel else set()
    mix_t = set().union(*[x['mix'] for x in sel]) if sel else set()
    venda_t = sum(x['venda'] for x in sel)
    soma_meta = lambda i: sum((metas_m.get(cu) or {}).get(i) or 0 for cu in escopo)   # noqa: E731
    total = {'venda': metas_mod.linha_metrica(soma_meta('venda'), venda_t, dm, dd, dr),
             'clientes': metas_mod.linha_metrica(soma_meta('clientes'), len(cli_t), dm, dd, dr),
             'mix': metas_mod.linha_metrica(soma_meta('mix'), len(mix_t), dm, dd, dr)}
    dia = {}
    for x in sel:
        for d, v in x['dia'].items():
            dia[d] = dia.get(d, 0.0) + v
    # venda do mês que ficou fora dos vendedores da meta (dupla sem pedido no app, quem está fora da meta)
    fora = None
    if vend_f is None and not sups and not _eh_vendedor():
        fora = round(sum(a['venda'] for (_, cu), a in agg.items()) - venda_t, 2)
    empresas = _empresas_meta()
    return jsonify({
        'ok': True, 'anomes': anomes, 'meses': _meses_meta(ref), 'codusur': vend_f,
        'vendedor_nome': (vmap.get(str(vend_f)) or {}).get('nome') if vend_f else None,
        'vendedores_opcoes': [{'codusur': cu, 'nome': (vmap.get(str(cu)) or {}).get('nome') or f'Vendedor {cu}'} for cu in universo]
        if not _eh_vendedor() else [],
        'empresa': ({'codfilial': emp, 'nome': _empresas_validas().get(emp)} if emp else None),
        'empresas': empresas, 'metas_sem_empresa': sem_empresa if not emp else 0,
        'dias': {'mes': dm, 'decorridos': dd, 'restantes': dr}, 'vendas_ate': ref.isoformat(),
        'tem_meta': any(l['tem_meta'] for l in linhas), 'total': total, 'vendedores': linhas,
        'venda_fora_da_meta': fora, 'serie': [{'data': d, 'venda': round(v, 2)} for d, v in sorted(dia.items())],
    })


@app.route('/api/admin/metas/indicadores')
@admin_required
def api_admin_metas_indicadores():
    """Editor: vendedores que recebem meta e, POR EMPRESA, a meta de cada indicador no mês e a venda realizada.
    `sem_empresa`: meta lançada antes da divisão por empresa (o editor mostra e troca ao salvar)."""
    m = _mes_req_meta()
    if not m:
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    anomes, ini, fim, ref = m
    c = _db_app()
    try:
        fora_meta = equipe_mod.fora_da_meta(c)
        metas_m = equipe_mod.metas_indicadores(c, anomes)
    finally:
        c.close()
    empresas = _empresas_meta()
    vmap = _carregar_vendedores_map() or {}
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        universo, duplas = _universo_meta(cur, fora_meta)
        agg = _agregar_indicadores(cur, ini, fim, duplas, por_empresa=True)
    vazio = {i: None for i in equipe_mod.INDICADORES}
    vend = []
    for cu in universo:
        mt = metas_m.get(cu) or {}
        vend.append({'codusur': cu, 'nome': (vmap.get(str(cu)) or {}).get('nome') or f'Vendedor {cu}',
                     'metas': {str(e['codfilial']): dict(mt.get(e['codfilial']) or vazio) for e in empresas},
                     'venda_real': {str(e['codfilial']): round(agg[(None, cu, e['codfilial'])]['venda'], 2)
                                    if (None, cu, e['codfilial']) in agg else 0.0 for e in empresas},
                     'sem_empresa': mt.get(0)})
    vend.sort(key=lambda x: (-sum(x['venda_real'].values()), x['nome']))
    return jsonify({'ok': True, 'anomes': anomes, 'empresas': empresas, 'vendedores': vend,
                    'metas_sem_empresa': sum(1 for v in vend if v['sem_empresa'])})


@app.route('/api/admin/metas/indicadores', methods=['PUT'])
@admin_required
def api_admin_metas_indicadores_salvar():
    """{anomes, metas: [{codusur, codfilial, venda, clientes, mix}]} — o editor manda as duas empresas.
    As metas antigas, sem empresa, do mês são trocadas pelas por empresa (o editor avisa antes)."""
    body = request.get_json() or {}
    anomes = _anomes_req()
    itens = body.get('metas')
    if not anomes or not isinstance(itens, list) or len(itens) > 3000:
        return jsonify({'ok': False, 'error': 'Metas inválidas'}), 400
    validas = set(_empresas_validas() or {1: ''})
    for it in itens:
        try:
            if int((it or {}).get('codfilial') or 0) not in validas:
                return jsonify({'ok': False, 'error': 'Empresa da meta inválida'}), 400
        except (TypeError, ValueError, AttributeError):
            return jsonify({'ok': False, 'error': 'Metas inválidas'}), 400
    c = _db_app()
    try:
        n = equipe_mod.salvar_metas_indicadores(c, anomes, itens, _usuario_evento(), limpar_sem_empresa=True)
    except (KeyError, TypeError, ValueError) as e:
        return jsonify({'ok': False, 'error': str(e) if isinstance(e, ValueError) else 'Metas inválidas'}), 400
    finally:
        c.close()
    return jsonify({'ok': True, 'alteradas': n})


@app.route('/api/admin/metas/indicadores/sugestao')
@admin_required
def api_admin_metas_indicadores_sugestao():
    """Sugestão para todos os vendedores, POR EMPRESA: média dos 3 meses anteriores ou o mesmo mês do ano
    anterior na empresa, × (1 + crescimento). Ponto de partida — o admin ajusta e salva.
    {'sugestao': {codfilial: {codusur: {venda, clientes, mix}}}}"""
    from datetime import date as _date
    m = _mes_req_meta()
    if not m:
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    anomes, ini, fim, ref = m
    metodo = request.args.get('metodo') if request.args.get('metodo') in ('media_3m', 'ano_anterior') else 'media_3m'
    try:
        cresc = float(request.args.get('crescimento') or 0)
    except ValueError:
        cresc = 0.0
    c = _db_app()
    try:
        fora_meta = equipe_mod.fora_da_meta(c)
    finally:
        c.close()
    empresas = _empresas_meta()
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        universo, duplas = _universo_meta(cur, fora_meta)
        agg = _agregar_indicadores(cur, _date(ini.year - 1, ini.month, 1), ini - timedelta(days=1), duplas,
                                   por_mes=True, por_empresa=True)
    ano, mes = divmod(anomes, 100)
    # mês sem venda do vendedor conta como ZERO (senão a média de 3 meses usava só os meses com venda)
    meses = [(ano - 1 + (mes - 1 + k) // 12) * 100 + (mes - 1 + k) % 12 + 1 for k in range(12)]
    zero = {'venda': 0.0, 'cli': (), 'mix': ()}
    sug = {}
    for e in empresas:
        fil = e['codfilial']
        por = sug.setdefault(str(fil), {})
        for cu in universo:
            h = {am: agg.get((am, cu, fil), zero) for am in meses}
            s = {'venda': metas_mod.sugerir({am: a['venda'] for am, a in h.items()}, ano, mes, metodo, cresc),
                 'clientes': metas_mod.sugerir({am: len(a['cli']) for am, a in h.items()}, ano, mes, metodo, cresc),
                 'mix': metas_mod.sugerir({am: len(a['mix']) for am, a in h.items()}, ano, mes, metodo, cresc)}
            for i in ('clientes', 'mix'):
                if s[i] is not None:
                    s[i] = int(round(s[i]))
            por[str(cu)] = s
    return jsonify({'ok': True, 'anomes': anomes, 'metodo': metodo, 'crescimento': cresc,
                    'empresas': empresas, 'sugestao': sug})


# ══════════════════════════ Equipe e metas (/admin/equipe, só admin) ══════════════════════════
# Cadastrar vendedor novo, desativar quem saiu (com a carteira indo para quem entrou), tirar da meta e
# lançar a meta do mês por vendedor. Tudo no banco do app, reaplicado pelas cargas (equipe.py).

def _vendedores_cadastrados_aqui():
    if 'equipe_cad' not in g:
        try:
            c = _db_app()
            try:
                g.equipe_cad = {cu for cu, v in equipe_mod.cadastro(c).items() if v['manual']}
            finally:
                c.close()
        except Exception as e:  # noqa: BLE001
            print(f"[equipe] cadastro: {e}")
            g.equipe_cad = set()
    return g.equipe_cad


def _anomes_req():
    ref = provider_sql.hoje_analitico()
    try:
        anomes = int(request.args.get('anomes') or (request.get_json(silent=True) or {}).get('anomes')
                     or ref.year * 100 + ref.month)
    except (TypeError, ValueError):
        return None
    return anomes if 200001 <= anomes <= 209912 and 1 <= anomes % 100 <= 12 else None


@app.route('/admin/equipe')
@admin_required
def admin_equipe_page():
    return send_from_directory('.', 'equipe.html')


@app.route('/api/admin/equipe')
@admin_required
def api_admin_equipe():
    """O time: quem está na base (planilha + cadastrados aqui), situação, carteira, venda e acesso ao sistema."""
    from collections import defaultdict
    c = _db_app()
    try:
        cad = equipe_mod.cadastro(c)
        hist = equipe_mod.historico(c, 100)
        with c.cursor() as cur:
            cur.execute("SELECT id, nome, email, ativo, codusur FROM multpel_users WHERE codusur IS NOT NULL ORDER BY nome")
            usuarios = defaultdict(list)
            for uid, n, e, a, cu in cur.fetchall():
                usuarios[cu].append({'id': uid, 'nome': n, 'email': e, 'ativo': bool(a)})
    finally:
        c.close()
    duplas = _duplas()
    ref = provider_sql.hoje_analitico()
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT codusur, nome, coalesce(bloqueio, 'N') FROM pcusuari")
        base = cur.fetchall()
        cur.execute("SELECT codusur1, count(*) FROM pcclient WHERE codusur1 IS NOT NULL GROUP BY 1")
        carteira = dict(cur.fetchall())
        cur.execute("""SELECT codusur, max(dtsaida),
                              coalesce(sum(vlvenda) FILTER (WHERE codoper = 'S' AND dtsaida > %s), 0)
                       FROM faturamento_vendas GROUP BY codusur""", (ref - timedelta(days=365),))
        venda = {cu: (d, float(v or 0)) for cu, d, v in cur.fetchall()}
    nomes = {cu: n for cu, n, _ in base}
    rows = []
    for cu, nome, bloq in base:
        if cu in VENDEDORES_TECNICOS:
            continue
        info = cad.get(cu) or {}
        ult, v12 = venda.get(cu, (None, 0.0))
        rows.append({
            'codusur': cu, 'nome': nome or f'Vendedor {cu}', 'ativo': bloq != 'S',
            'tem_meta': info.get('tem_meta', True) and cu not in duplas, 'manual': bool(info.get('manual')),
            'dupla': [nomes.get(m) or m for m in sorted(duplas[cu])] if cu in duplas else None,
            'em_dupla': [nomes.get(d) or d for d, ms in duplas.items() if cu in ms],
            'clientes': carteira.get(cu, 0), 'ultima_venda': ult.isoformat() if ult else None, 'venda_12m': v12,
            'usuarios': usuarios.get(cu, []),
        })
    rows.sort(key=lambda r: (not r['ativo'], r['nome'].lower()))
    for h in hist:
        h['vendedor'] = nomes.get(h['codusur']) or f"Vendedor {h['codusur']}"
    return jsonify({'ok': True, 'vendedores': rows, 'historico': hist, 'vendas_ate': ref.isoformat()})


@app.route('/api/admin/equipe/vendedores', methods=['POST'])
@admin_required
def api_admin_equipe_criar():
    body = request.get_json() or {}
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            cod = equipe_mod.criar(c, ac, body.get('nome'), _usuario_evento())
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        c.close()
    _limpar_cache_analitico()
    return jsonify({'ok': True, 'codusur': cod})


@app.route('/api/admin/equipe/vendedores/<int:codusur>', methods=['PATCH'])
@admin_required
def api_admin_equipe_alterar(codusur):
    """Ativar/desativar, pôr/tirar da meta. Ao desativar: `sucessor` recebe a carteira (troca de vendedor de
    cada cliente, com histórico) e `bloquear_acesso` desativa o login dele no painel e no app."""
    body = request.get_json() or {}
    quem = _usuario_evento()
    motivo = (body.get('motivo') or '').strip()[:300] or None
    ativo = body.get('ativo')
    sucessor = body.get('sucessor')
    c = _db_app()
    resumo = {'transferidos': 0, 'acessos_bloqueados': 0}
    try:
        with provider_sql.analytics_conn() as ac:
            if ativo is False and sucessor not in (None, ''):
                sucessor = int(sucessor)
                if sucessor == codusur:
                    return jsonify({'ok': False, 'error': 'Escolha outro vendedor para receber a carteira'}), 400
                with ac.cursor() as cur:
                    cur.execute("SELECT nome, coalesce(bloqueio, 'N') FROM pcusuari WHERE codusur = %s", (sucessor,))
                    s = cur.fetchone()
                    if not s or s[1] == 'S':
                        return jsonify({'ok': False, 'error': 'Quem recebe a carteira precisa ser um vendedor ativo'}), 400
                    cur.execute("SELECT nome FROM pcusuari WHERE codusur = %s", (codusur,))
                    r = cur.fetchone()
                    nome_de = r[0] if r else f'Vendedor {codusur}'
                    cur.execute("SELECT codcli FROM pcclient WHERE codusur1 = %s ORDER BY codcli", (codusur,))
                    clientes = [cc for (cc,) in cur.fetchall()]
                why = f'Carteira de {nome_de} transferida para {s[0]} (vendedor desativado)' + (f' — {motivo}' if motivo else '')
                for cc in clientes:
                    if dono_mod.trocar(c, ac, cc, sucessor, quem, why):
                        resumo['transferidos'] += 1
                        regras_mod.reaplicar(c, ac, cc)   # vendedor por divisão do cliente continua valendo
                if resumo['transferidos']:
                    equipe_mod.registrar(c, codusur, 'carteira transferida',
                                         f"{resumo['transferidos']} cliente(s) para {s[0]}", quem)
            mudou = equipe_mod.alterar(c, ac, codusur, quem, ativo=ativo, tem_meta=body.get('tem_meta'), motivo=motivo)
    except LookupError as e:
        return jsonify({'ok': False, 'error': str(e)}), 404
    except (TypeError, ValueError) as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e) or 'Dados inválidos'}), 400
    finally:
        c.close()
    if ativo is False and body.get('bloquear_acesso'):
        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM multpel_users WHERE codusur = %s AND ativo AND role = 'vendedor'", (codusur,))
                ids = [u for (u,) in cur.fetchall() if u != session.get('user_id')]
        finally:
            conn.close()
        for uid in ids:
            antes = _foto_usuario(uid)
            conn = get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE multpel_users SET ativo = false WHERE id = %s", (uid,))
                conn.commit()
            finally:
                conn.close()
            _registrar_usuario(uid, antes, _foto_usuario(uid))
        resumo['acessos_bloqueados'] = len(ids)
        if ids:
            c = _db_app()
            try:
                equipe_mod.registrar(c, codusur, 'acesso bloqueado', f'{len(ids)} login(s) desativado(s)', quem)
            finally:
                c.close()
    if mudou or resumo['transferidos']:
        _limpar_cache_analitico()
    return jsonify({'ok': True, 'mudou': mudou, **resumo})


@app.route('/api/admin/equipe/metas')
@admin_required
def api_admin_equipe_metas():
    """Grade de metas do mês: produtos × vendedores que recebem meta. Valor = ajuste do mês (ou vazio = padrão)."""
    anomes = _anomes_req()
    if not anomes:
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    c = _db_app()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT codprod, descricao, grupo, meta FROM preco_tabela WHERE ativo ORDER BY grupo NULLS LAST, descricao")
            produtos = [{'codprod': a, 'descricao': b, 'grupo': g, 'padrao': float(m) if m else None}
                        for a, b, g, m in cur.fetchall()]
        ajustes = equipe_mod.metas_do_mes(c, anomes)
        ano, mes = divmod(anomes, 100)
        ant = (ano - 1) * 100 + 12 if mes == 1 else anomes - 1
        n_ant = len(equipe_mod.metas_do_mes(c, ant))
        hist = equipe_mod.historico_metas(c, anomes, 50)
        fora_meta = equipe_mod.fora_da_meta(c)
    finally:
        c.close()
    duplas = _duplas()
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT codusur, nome FROM pcusuari WHERE coalesce(bloqueio, 'N') <> 'S' ORDER BY nome")
        base = cur.fetchall()
        cur.execute("SELECT DISTINCT codusur1 FROM pcclient WHERE codusur1 IS NOT NULL")
        com_carteira = {v for (v,) in cur.fetchall()}
        cur.execute("SELECT codprod, embalagem FROM pcprodut")
        unidade = dict(cur.fetchall())
    membros = {m for ms in duplas.values() for m in ms}
    vend = [{'codusur': cu, 'nome': n or f'Vendedor {cu}'} for cu, n in base
            if cu not in VENDEDORES_TECNICOS and cu not in duplas and cu not in fora_meta
            and (cu in com_carteira or cu in membros or cu in _vendedores_cadastrados_aqui())]
    for p in produtos:
        p['unidade'] = unidade.get(p['codprod'])
    nomes_v = {v['codusur']: v['nome'] for v in vend}
    nomes_p = {p['codprod']: p['descricao'] for p in produtos}
    for h in hist:
        h['vendedor'] = nomes_v.get(h['codusur']) or f"Vendedor {h['codusur']}"
        h['produto'] = nomes_p.get(h['codprod']) or str(h['codprod'])
    return jsonify({'ok': True, 'anomes': anomes, 'produtos': produtos, 'vendedores': vend,
                    'ajustes': [{'codusur': cu, 'codprod': cp, 'meta': m} for (cu, cp), m in ajustes.items()],
                    'anterior': {'anomes': ant, 'ajustes': n_ant}, 'historico': hist})


@app.route('/api/admin/equipe/metas', methods=['PUT'])
@admin_required
def api_admin_equipe_metas_salvar():
    body = request.get_json() or {}
    anomes = _anomes_req()
    if not anomes:
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    alt = body.get('alteracoes') or []
    if not isinstance(alt, list) or len(alt) > 5000:
        return jsonify({'ok': False, 'error': 'Alterações inválidas'}), 400
    c = _db_app()
    try:
        n = equipe_mod.salvar_metas(c, anomes, alt, _usuario_evento())
    except (KeyError, TypeError, ValueError) as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e) if isinstance(e, ValueError) else 'Alterações inválidas'}), 400
    finally:
        c.close()
    return jsonify({'ok': True, 'alteradas': n})


@app.route('/api/admin/equipe/metas/copiar', methods=['POST'])
@admin_required
def api_admin_equipe_metas_copiar():
    """Os ajustes do mês `de` passam a valer no mês `anomes` (os que ele tinha são substituídos)."""
    body = request.get_json() or {}
    anomes = _anomes_req()
    try:
        de = int(body.get('de'))
    except (TypeError, ValueError):
        de = None
    if not anomes or not de or de == anomes:
        return jsonify({'ok': False, 'error': 'Mês inválido'}), 400
    c = _db_app()
    try:
        n = equipe_mod.copiar_mes(c, de, anomes, _usuario_evento())
    finally:
        c.close()
    return jsonify({'ok': True, 'alteradas': n})


# ══════════════════════════ Cadastro de clientes (/cadastros e app) ══════════════════════════
# Dado do ERP + correções feitas aqui (cadastro.py). Escopo = a carteira de quem pede (RBAC).
# Editam: admin e supervisor (qualquer cliente do escopo) e o vendedor (os da carteira dele).
import cadastro as cad_mod
import carteira_dono as dono_mod
import regras_cliente as regras_mod  # empresa do grupo / vendedor por divisão (ficha do cliente, 11/12/2026)
import sincronia_clientes as sinc_mod


def _pode_editar_cadastro():
    return session.get('role') in ('admin', 'supervisor', 'vendedor')


def _invalidar_carteira():
    """Some o cache da carteira (telefone/cidade/UF corrigidos aparecem na hora)."""
    try:
        for padrao in _cache_ns_todas('multpel:carteira:*'):
            for k in _R.scan_iter(padrao):
                _R.delete(k)
    except redis.RedisError as e:
        print(f"[cadastro] invalidar cache: {e}")


def _aplicar_correcoes_meta(meta_por_cliente):
    """Correções de cadastro por cima do meta da carteira (telefone, cidade, UF, fantasia)."""
    try:
        c = _db_app()
        try:
            cad_mod.garantir_tabelas(c)
            corr = cad_mod._correcoes(c)
        finally:
            c.close()
    except Exception as e:  # noqa: BLE001
        print(f"[cadastro] correções no meta: {e}")
        return
    for cc, x in corr.items():
        m, d = meta_por_cliente.get(cc), x['dados']
        if not m:
            continue
        if 'celular' in d or 'telefone' in d:
            m['telefone'] = d.get('celular') or d.get('telefone') or m.get('telefone')
        for campo, chave in (('cidade', 'cidade'), ('uf', 'uf'), ('fantasia', 'fantasia')):
            if campo in d:
                m[chave] = d[campo]


@app.route('/cadastros')
@login_required
def cadastros_page():
    if session.get('role') == 'vendedor':
        return redirect('/vendas/')
    return send_from_directory('.', 'cadastros.html')


@app.route('/api/cadastro/clientes')
@login_required
def api_cadastro_clientes():
    """Lista do escopo com o cadastro final. ?q= busca em nome, razão, fantasia, CNPJ, cidade e telefone;
    ?filtro=sem_telefone|sem_email|corrigidos."""
    cart = {c.get('codcli'): c for c in _carteira_no_escopo() if c.get('codcli') is not None}
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            cads = cad_mod.obter_varios(ac, c, list(cart))
    finally:
        c.close()
    q = (request.args.get('q') or '').strip().lower()
    qd = ''.join(ch for ch in q if ch.isdigit())
    filtro = request.args.get('filtro') or ''
    vend = {str(k): (v or {}).get('nome') for k, v in (_carregar_vendedores_map() or {}).items()}
    rows, resumo = [], {'total': 0, 'sem_telefone': 0, 'sem_email': 0, 'sem_cnpj': 0, 'corrigidos': 0}
    for cc, k in cads.items():
        cl = cart[cc]
        sem_fone, sem_email = not (k['telefone'] or k['celular']), not k['email']
        resumo['total'] += 1
        resumo['sem_telefone'] += sem_fone
        resumo['sem_email'] += sem_email
        resumo['sem_cnpj'] += not k['cnpj']
        resumo['corrigidos'] += bool(k['corrigidos'])
        if filtro == 'sem_telefone' and not sem_fone or filtro == 'sem_email' and not sem_email \
                or filtro == 'corrigidos' and not k['corrigidos'] or filtro == 'sem_cnpj' and k['cnpj']:
            continue
        if q:
            texto = ' '.join(str(x or '') for x in (cl.get('cliente'), k['razao_social'], k['fantasia'], k['cidade'],
                                                     k['contato'], k['email'])).lower()
            digitos = ''.join(str(x or '') for x in (k['cnpj'], k['telefone'], k['celular']))
            if q not in texto and not (len(qd) >= 3 and qd in digitos):
                continue
        rows.append({'codcli': cc, 'cliente': cl.get('cliente'), 'vendedor': vend.get(str(cl.get('codusur'))),
                     'codusur': cl.get('codusur'), 'razao_social': k['razao_social'], 'cnpj': k['cnpj'],
                     'telefone': k['celular'] or k['telefone'], 'email': k['email'], 'cidade': k['cidade'], 'uf': k['uf'],
                     'contato': k['contato'], 'corrigidos': k['corrigidos'], 'ultima_compra': cl.get('ultima_compra')})
    rows.sort(key=lambda r: (r['cliente'] or '').lower())
    limite = min(int(request.args.get('limit', 500)), 2000)
    return jsonify({'ok': True, 'clientes': rows[:limite], 'total_filtrado': len(rows), 'resumo': resumo,
                    'pode_editar': _pode_editar_cadastro(), 'rotulos': cad_mod.ROTULOS})


@app.route('/api/cadastro/pre-cadastros')
@login_required
def api_cadastro_pre():
    """Clientes novos do app: aguardando cadastro no ERP / já vinculados (com divergências)."""
    if session.get('role') not in ('admin', 'supervisor', 'viewer'):
        return jsonify({'ok': False, 'error': 'Sem acesso'}), 403
    c = _db_app()
    try:
        rows = sinc_mod.listar(c, request.args.get('status') or None)
    finally:
        c.close()
    return jsonify({'ok': True, 'pre_cadastros': rows, 'erp': _athenas_info(),
                    'pode_sincronizar': session.get('role') in ('admin', 'supervisor')})


@app.route('/api/cadastro/sincronizar', methods=['POST'])
@login_required
def api_cadastro_sincronizar():
    """Roda agora a sincronia com o ERP (a carga noturna já roda sozinha). Usa a última carga do Athenas."""
    if session.get('role') not in ('admin', 'supervisor'):
        return jsonify({'ok': False, 'error': 'Só admin ou supervisor'}), 403
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            resumo = sinc_mod.sincronizar(c, ac, _usuario_evento())
    finally:
        c.close()
    _invalidar_carteira()
    return jsonify({'ok': True, 'resumo': resumo})


@app.route('/api/cadastro/clientes/<int:codcli>/divergencia', methods=['POST'])
@login_required
def api_cadastro_divergencia(codcli):
    if session.get('role') not in ('admin', 'supervisor'):
        return jsonify({'ok': False, 'error': 'Só admin ou supervisor'}), 403
    body = request.get_json() or {}
    if body.get('acao') not in ('manter_erp', 'usar_vendedor'):
        return jsonify({'ok': False, 'error': 'Ação inválida'}), 400
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            div = sinc_mod.resolver_divergencia(c, ac, codcli, body.get('campo'), body['acao'], _usuario_evento())
    except LookupError as e:
        return jsonify({'ok': False, 'error': str(e)}), 404
    except ValueError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': f'O valor do vendedor não serve: {e}. Corrija no cadastro.'}), 400
    finally:
        c.close()
    _invalidar_carteira()
    return jsonify({'ok': True, 'divergencias': div})


@app.route('/api/cadastro/clientes/<int:codcli>', methods=['GET', 'POST'])
@login_required
def api_cadastro_cliente(codcli):
    cart = {c.get('codcli'): c for c in _carteira_no_escopo()}
    if codcli not in cart and _pode_trocar_vendedor():
        fora = _cliente_fora_da_carteira(codcli)       # empresa do grupo: sem venda, sai da carteira
        if fora:
            cart[codcli] = fora
    if codcli not in cart:
        return jsonify({'ok': False, 'error': 'Cliente fora da sua carteira'}), 403
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            if request.method == 'POST':
                if not _pode_editar_cadastro():
                    return jsonify({'ok': False, 'error': 'Sem permissão para editar cadastro'}), 403
                try:
                    mudou = cad_mod.salvar(ac, c, codcli, (request.get_json() or {}).get('campos') or {},
                                           {'id': session.get('user_id'), 'nome': session.get('nome')})
                except ValueError as e:
                    c.rollback()
                    return jsonify({'ok': False, 'error': str(e)}), 400
                if mudou:
                    _invalidar_carteira()
            else:
                mudou = None
            k = cad_mod.obter(ac, c, codcli)
            hist = cad_mod.historico(c, codcli)
            pre = next((p for p in sinc_mod.listar(c, 'vinculado') if p['codcli'] == codcli), None)
            troca = dono_mod.em_vigor(c, codcli)
            vhist = dono_mod.historico(c, codcli)
            with ac.cursor() as cur:
                regua = dono_mod.regua(cur)
    finally:
        c.close()
    vmap = _carregar_vendedores_map() or {}
    nome_v = lambda cu: (vmap.get(str(cu)) or {}).get('nome') if cu is not None else None  # noqa: E731
    if troca:
        troca['antes_nome'] = nome_v(troca['antes'])
    pode_trocar = _pode_trocar_vendedor()
    return jsonify({'ok': True, 'codcli': codcli, 'cliente': cart[codcli].get('cliente'), 'cadastro': k,
                    'historico': hist, 'mudou': mudou, 'pode_editar': _pode_editar_cadastro(), 'pre_cadastro': pre,
                    'rotulos': cad_mod.ROTULOS,
                    'vendedor': {'codusur': cart[codcli].get('codusur'), 'nome': nome_v(cart[codcli].get('codusur'))
                                 or cart[codcli].get('vendedor'), 'troca': troca},
                    'vendedor_hist': vhist, 'regua': regua, 'pode_trocar_vendedor': pode_trocar,
                    'regras': _regras_da_ficha(codcli, nome_v) if pode_trocar else None,
                    'vendedores': sorted(({'codusur': int(cu), 'nome': v.get('nome') or f'Vendedor {cu}'}
                                          for cu, v in vmap.items() if v.get('bloqueio') != 'S'),   # desativado não recebe
                                         key=lambda x: x['nome'].lower()) if pode_trocar else []})


def _pode_trocar_vendedor():
    """Trocar o dono da carteira: só admin (decisão do Gabriel, 02/12)."""
    return session.get('role') == 'admin'


# ── Regras do cliente (ficha em Cadastros, só admin): empresa do grupo e vendedor por linha de produto ──
def _cliente_fora_da_carteira(codcli):
    """Cliente que existe no cadastro mas não está na carteira (ex.: marcado como empresa do grupo)."""
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT codcli, cliente, codusur1 FROM pcclient WHERE codcli = %s", (codcli,))
        r = cur.fetchone()
    return {'codcli': r[0], 'cliente': r[1], 'codusur': r[2]} if r else None


def _regras_da_ficha(codcli, nome_v):
    c = _db_app()
    try:
        rg = regras_mod.regras(c, codcli)
        hist = regras_mod.historico(c, codcli)
    finally:
        c.close()
    div_regra = rg['divisoes'].get(codcli, {})
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT to_regclass('pcdepto')")
        if cur.fetchone()[0]:
            cur.execute("SELECT codepto, descricao FROM pcdepto ORDER BY descricao")
            deptos = cur.fetchall()
        else:
            cur.execute("SELECT DISTINCT codepto, 'Divisão ' || codepto FROM faturamento_vendas WHERE codcli = %s", (codcli,))
            deptos = cur.fetchall()
        cur.execute(f"""SELECT codepto, {provider_sql.VB}, max(dtsaida) FROM faturamento_vendas
                        WHERE codcli = %s AND dtsaida >= current_date - 730 GROUP BY codepto""", (codcli,))
        compra = {d: (float(v or 0), u) for d, v, u in cur.fetchall()}
        cur.execute(f"SELECT to_regclass('public.{regras_mod.LADO}')")
        interna = (0, 0.0)
        if cur.fetchone()[0]:
            cur.execute(f"SELECT count(DISTINCT numtransvenda), coalesce(sum(vlvenda), 0) FROM public.{regras_mod.LADO} "
                        "WHERE codcli = %s", (codcli,))
            n, v = cur.fetchone()
            interna = (n, float(v))
    return {'interno': codcli in rg['internos'], 'notas_fora': interna[0], 'valor_fora': interna[1],
            'divisoes': [{'codepto': d, 'nome': nm, 'venda_24m': compra.get(d, (0, None))[0],
                          'ultima': compra[d][1].isoformat() if d in compra and compra[d][1] else None,
                          'codusur': div_regra.get(d), 'vendedor': nome_v(div_regra.get(d)) if d in div_regra else None}
                         for d, nm in deptos if d in compra or d in div_regra],
            'historico': hist}


@app.route('/api/cadastro/clientes/<int:codcli>/regras', methods=['POST'])
@login_required
def api_cadastro_regras(codcli):
    """{interno: bool} ou {codepto, codusur|null}. Vale na hora (e em toda carga). Só admin."""
    if not _pode_trocar_vendedor():
        return jsonify({'ok': False, 'error': 'Só o administrador mexe nas regras do cliente'}), 403
    body = request.get_json() or {}
    cart = {c.get('codcli') for c in _carteira_no_escopo()}
    if codcli not in cart and not _cliente_fora_da_carteira(codcli):
        return jsonify({'ok': False, 'error': 'Cliente não encontrado'}), 404
    usuario = {'id': session.get('user_id'), 'nome': session.get('nome')}
    vmap = _carregar_vendedores_map() or {}
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            if 'interno' in body:
                n = regras_mod.marcar_interno(c, ac, codcli, bool(body.get('interno')), usuario)
            elif 'codepto' in body:
                cu = body.get('codusur')
                try:
                    codepto = int(body['codepto'])
                    cu = int(cu) if cu not in (None, '') else None
                except (TypeError, ValueError):
                    return jsonify({'ok': False, 'error': 'Divisão ou vendedor inválido'}), 400
                if cu is not None and (str(cu) not in vmap or vmap[str(cu)].get('bloqueio') == 'S'):
                    return jsonify({'ok': False, 'error': 'Vendedor inválido ou desativado'}), 400
                with ac.cursor() as cur:
                    cur.execute("SELECT to_regclass('pcdepto')")
                    if cur.fetchone()[0]:
                        cur.execute("SELECT descricao FROM pcdepto WHERE codepto = %s", (codepto,))
                    else:
                        cur.execute("SELECT 'Divisão ' || codepto FROM faturamento_vendas WHERE codepto = %s LIMIT 1", (codepto,))
                    d = cur.fetchone()
                    if not d:
                        return jsonify({'ok': False, 'error': 'Divisão não encontrada'}), 400
                    regua = dono_mod.regua(cur)
                nomes = {int(k): v.get('nome') for k, v in vmap.items()}
                nomes[('d', codepto)] = d[0]
                n = regras_mod.definir_divisao(c, ac, codcli, codepto, cu, usuario, nomes, regua)
            else:
                return jsonify({'ok': False, 'error': 'Nada para mudar'}), 400
    finally:
        c.close()
    if n is not None:
        _limpar_cache_analitico()
    return jsonify({'ok': True, 'mudou': n is not None, 'linhas': n or 0})


# ── Produtos que só o ERP tem (venda pelo ERP, 11/12/2026): o admin escolhe a divisão em Cadastros ──
def _produtos_a_classificar(cur):
    cur.execute("SELECT to_regclass('public.produto_extra')")
    if not cur.fetchone()[0]:
        return []
    cur.execute(f"""SELECT e.codprod, e.descricao, e.codepto, d.descricao, coalesce(sum(f.vlvenda), 0), min(f.dtsaida),
                           string_agg(DISTINCT f.cliente, ', ')
                    FROM public.produto_extra e LEFT JOIN pcdepto d ON d.codepto = e.codepto
                    LEFT JOIN faturamento_vendas f ON f.codprod = e.codprod
                    GROUP BY 1, 2, 3, 4 ORDER BY (e.codepto IS NOT NULL), 2""")
    return [{'codprod': a, 'descricao': b, 'codepto': c, 'divisao': d, 'venda': float(v or 0),
             'desde': dt.isoformat() if dt else None, 'clientes': cl} for a, b, c, d, v, dt, cl in cur.fetchall()]


@app.route('/api/cadastro/produtos/novos')
@login_required
def api_cadastro_produtos_novos():
    if not _pode_trocar_vendedor():
        return jsonify({'ok': True, 'produtos': [], 'divisoes': []})
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        prods = _produtos_a_classificar(cur)
        cur.execute("SELECT to_regclass('pcdepto')")
        divs = []
        if cur.fetchone()[0]:
            cur.execute("SELECT codepto, descricao FROM pcdepto WHERE upper(descricao) <> 'A CLASSIFICAR' ORDER BY descricao")
            divs = [{'codepto': a, 'nome': b} for a, b in cur.fetchall()]
    return jsonify({'ok': True, 'produtos': prods, 'divisoes': divs})


@app.route('/api/cadastro/produtos/<int:codprod>/divisao', methods=['POST'])
@login_required
def api_cadastro_produto_divisao(codprod):
    """Divisão de um produto que só o ERP tem. Vale na hora (produto e vendas) e nas próximas cargas."""
    if not _pode_trocar_vendedor():
        return jsonify({'ok': False, 'error': 'Só o administrador classifica produto'}), 403
    try:
        codepto = int((request.get_json() or {}).get('codepto'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Escolha a divisão'}), 400
    with provider_sql.analytics_conn() as ac:
        with ac.cursor() as cur:
            cur.execute("SELECT to_regclass('public.produto_extra')")
            if not cur.fetchone()[0]:
                return jsonify({'ok': False, 'error': 'Produto não encontrado'}), 404
            cur.execute("SELECT descricao FROM pcdepto WHERE codepto = %s", (codepto,))
            d = cur.fetchone()
            if not d:
                return jsonify({'ok': False, 'error': 'Divisão não encontrada'}), 400
            cur.execute("UPDATE public.produto_extra SET codepto = %s WHERE codprod = %s", (codepto, codprod))
            if not cur.rowcount:
                return jsonify({'ok': False, 'error': 'Só produto novo do ERP é classificado aqui'}), 404
            cur.execute("UPDATE pcprodut SET codepto = %s, codsec = %s, codfornec = %s WHERE codprod = %s",
                        (codepto, codepto, codepto, codprod))
            for tab in ('faturamento_vendas', regras_mod.LADO):
                cur.execute("SELECT to_regclass(%s)", ('public.' + tab,))
                if cur.fetchone()[0]:
                    cur.execute(f"""UPDATE public.{tab} SET codepto = %s, codsec = %s, codfornec = %s, codfornecprinc = %s,
                                    fornecprinc = %s WHERE codprod = %s""", (codepto, codepto, codepto, codepto, d[0], codprod))
        ac.commit()
    # vendedor por divisão: a venda do produto mudou de divisão — as regras dos clientes valem de novo
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            regras_mod.reaplicar(c, ac)
    finally:
        c.close()
    _limpar_cache_analitico()
    return jsonify({'ok': True, 'divisao': d[0]})


@app.route('/api/cadastro/regras/internos')
@login_required
def api_cadastro_internos():
    """Clientes marcados como empresa do grupo (somem da carteira: a tela de Cadastros lista para o admin achar)."""
    if not _pode_trocar_vendedor():
        return jsonify({'ok': True, 'clientes': []})
    c = _db_app()
    try:
        ids = sorted(regras_mod.regras(c)['internos'])
    finally:
        c.close()
    if not ids:
        return jsonify({'ok': True, 'clientes': []})
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT codcli, cliente FROM pcclient WHERE codcli = ANY(%s) ORDER BY cliente", (ids,))
        return jsonify({'ok': True, 'clientes': [{'codcli': a, 'cliente': b} for a, b in cur.fetchall()]})


def _limpar_cache_analitico():
    """Troca de vendedor mexe em carteira, ranking, metas, evolução…: nova geração de cache (o que estava
    sendo calculado com o dado velho grava na geração antiga) e as chaves antigas somem."""
    try:
        _R.incr('multpel:cache:geracao')
        if has_request_context():
            g.pop('geracao_cache', None)
        for padrao in _cache_ns_todas('*'):
            for k in _R.scan_iter(padrao):
                if k != 'multpel:cache:geracao':
                    _R.delete(k)
    except redis.RedisError as e:
        print(f"[vendedor] limpar cache: {e}")


@app.route('/api/cadastro/clientes/<int:codcli>/vendedor', methods=['POST'])
@login_required
def api_cadastro_trocar_vendedor(codcli):
    if not _pode_trocar_vendedor():
        return jsonify({'ok': False, 'error': 'Só o administrador troca o vendedor'}), 403
    body = request.get_json() or {}
    try:
        codusur = int(body.get('codusur'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Escolha o vendedor'}), 400
    if ((_carregar_vendedores_map() or {}).get(str(codusur)) or {}).get('bloqueio') == 'S':
        return jsonify({'ok': False, 'error': 'Esse vendedor está desativado (Equipe e metas)'}), 400
    c = _db_app()
    try:
        with provider_sql.analytics_conn() as ac:
            r = dono_mod.trocar(c, ac, codcli, codusur, {'id': session.get('user_id'), 'nome': session.get('nome')},
                                body.get('motivo'))
            if r:
                regras_mod.reaplicar(c, ac, codcli)   # vendedor por divisão continua valendo por cima do dono novo
    except LookupError as e:
        return jsonify({'ok': False, 'error': str(e)}), 404
    except ValueError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        c.close()
    if r:
        _limpar_cache_analitico()
    return jsonify({'ok': True, 'mudou': bool(r)})


def _pedidos_app_por_produto(c, codcli):
    """{codprod: data do pedido mais recente} dos pedidos do app que ainda não chegaram à base de
    vendas (em aberto, ou faturados depois da última data carregada). Contam como reposição."""
    ate = provider_sql.hoje_analitico()
    with c.cursor() as cur:
        cur.execute("""SELECT i.codprod, max(p.criado_em)::date FROM pedido p JOIN pedido_item i ON i.pedido_id = p.id
                       WHERE p.codcli = %s AND i.codprod IS NOT NULL
                         AND (p.status IN ('a_faturar', 'em_faturamento')
                              OR (p.status IN ('faturado','parcial') AND p.criado_em::date > %s))
                       GROUP BY i.codprod""", (codcli, ate))
        return {cod: d for cod, d in cur.fetchall()}


def _clientes_com_pedido_aberto():
    """codcli com pedido do app A faturar (saem do "atender hoje": o pedido já existe)."""
    try:
        c = _db_app()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT DISTINCT codcli FROM pedido WHERE status IN ('a_faturar', 'em_faturamento') "
                            "AND codcli IS NOT NULL")
                return {r[0] for r in cur.fetchall()}
        finally:
            c.close()
    except Exception as e:  # noqa: BLE001
        print(f"[vendas] pedidos abertos: {e}")
        return set()


def _montar_pedido(body, cliente_do_pedido=None):
    """Valida o corpo vindo do app e devolve (cabeçalho, itens calculados, totais).
    `cliente_do_pedido` = (codcli, nome, codusur) do pedido que está sendo EDITADO: esse cliente vale mesmo
    fora da carteira calculada (cliente novo recém-cadastrado no ERP ainda não tem venda)."""
    cfg = _vendas_config()
    empresas = {e['codigo'] for e in cfg['empresas']}
    empresa = int(body.get('empresa') or 1)
    if empresa not in empresas:
        raise ValueError('Empresa inválida')
    codcli = body.get('codcli')
    cliente_novo = None
    cart = {c.get('codcli'): c for c in _carteira_no_escopo()}
    if codcli not in (None, ''):
        codcli = int(codcli)
        if codcli in cart:
            cli_nome = cart[codcli].get('cliente')
            dono = cart[codcli].get('codusur')
        elif cliente_do_pedido and cliente_do_pedido[0] == codcli:
            _, cli_nome, dono = cliente_do_pedido
        else:
            raise PermissionError('Cliente fora da sua carteira')
    else:
        cn = body.get('cliente_novo') or {}
        nome = (cn.get('nome') or '').strip()
        if not nome:
            raise ValueError('Informe o cliente')
        campos = ('nome', 'cnpj', 'telefone', 'cidade', 'fantasia', 'uf', 'endereco', 'bairro', 'cep', 'email',
                  'contato', 'situacao', 'atividade', 'fonte')
        cliente_novo = {k: str(cn.get(k) or '').strip()[:300] for k in campos if str(cn.get(k) or '').strip()}
        cliente_novo['nome'] = nome
        codcli, cli_nome, dono = None, nome, None
    itens_in = body.get('itens') or []
    if not itens_in:
        raise ValueError('O pedido não tem itens')
    c = _db_app()
    try:
        tabela = ped_mod.tabela_precos(c)
    finally:
        c.close()
    with provider_sql.analytics_conn() as ac:
        cat = {p['codprod']: p for p in ped_mod.catalogo(ac, tabela)}
        ult_cli = {s['codprod']: s.get('ultimo_preco') for s in (ped_mod.sugestoes(ac, codcli) if codcli else [])}
    itens = []
    for it in itens_in:
        cod = it.get('codprod')
        prod = cat.get(int(cod)) if cod not in (None, '') else None
        if prod is None:
            raise ValueError(f"Produto {cod} não encontrado")
        ref, tipo = ped_mod.preco_referencia(tabela.get(prod['codprod']), it.get('tipo_preco'),
                                             ult_cli.get(prod['codprod']), prod.get('ultimo_preco'))
        itens.append({'codprod': prod['codprod'], 'descricao': prod['descricao'], 'unidade': prod.get('unidade'),
                      'qtd': it.get('qtd'), 'tipo_preco': tipo, 'preco_ref': ref,
                      'preco_unit': it.get('preco_unit'), 'ipi_pct': prod.get('ipi_pct') or 0})
    prazo = (body.get('prazo') or '').strip() or None
    # desconto da CONDIÇÃO escolhida (cadastro comercial). Nome que não existe mais (pedido antigo na fila
    # do celular) passa sem desconto — não trava o envio.
    cond = next((x for x in cfg['condicoes'] if prazo and x['nome'].lower() == prazo.lower()), None)
    desc_cond = float(cond['desconto_pct']) if cond else 0.0
    a_vista = desc_cond > 0
    calc, totais = ped_mod.calcular(itens, a_vista=a_vista, desconto_avista_pct=desc_cond)
    abaixo = ped_mod.abaixo_do_limite(calc, tabela)   # limite de comissão: vai para autorização da diretoria
    if cfg['pedido_minimo'] and float(totais['total']) < cfg['pedido_minimo']:
        raise ValueError(f"Pedido mínimo: R$ {cfg['pedido_minimo']:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.'))
    codusur = int(session['codusur']) if _eh_vendedor() else dono
    vend_nome = (_carregar_vendedores_map().get(str(codusur)) or {}).get('nome') if codusur else None
    cab = {'uuid': (body.get('uuid') or '').strip() or None, 'empresa': empresa, 'codcli': codcli,
           'cliente_nome': cli_nome, 'cliente_novo': cliente_novo, 'codusur': codusur,
           'vendedor_nome': vend_nome or session.get('nome'), 'prazo': prazo, 'a_vista': a_vista,
           'observacao': (body.get('observacao') or '').strip() or None, 'abaixo_limite': abaixo}
    return cab, calc, totais


def _json_decimais(o):
    if isinstance(o, dict):
        return {k: _json_decimais(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_json_decimais(v) for v in o]
    if hasattr(o, 'quantize'):
        return float(o)
    return o


@app.route('/api/vendas/pedidos/simular', methods=['POST'])
@login_required
def api_vendas_simular():
    """Cálculo do servidor para a tela conferir antes de enviar (não grava)."""
    if session.get('role') == 'viewer':
        return jsonify({'ok': False, 'error': 'Perfil só de leitura'}), 403
    try:
        cab, itens, totais = _montar_pedido(request.get_json() or {})
    except PermissionError as e:
        return jsonify({'ok': False, 'error': str(e)}), 403
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    return jsonify(_json_decimais({'ok': True, 'itens': itens, 'totais': totais,
                                   'avisos': _avisos_pedido(totais, cab.get('abaixo_limite'))}))


def _pct_desconto(desconto_tabela, total_itens):
    """% do desconto sobre o valor de TABELA dos itens (itens já com desconto + o desconto dado)."""
    d, s = float(desconto_tabela or 0), float(total_itens or 0)
    return d / (s + d) * 100 if d > 0 and s + d > 0 else 0.0


def _avisos_pedido(totais, abaixo_limite=None):
    cfg = _vendas_config()
    avisos = []
    pct = _pct_desconto(totais.get('desconto_tabela'), totais.get('subtotal'))
    if cfg['desconto_max_pct'] and pct > cfg['desconto_max_pct']:
        avisos.append(f"Desconto de {pct:.1f}% sobre a tabela — acima do limite de {cfg['desconto_max_pct']:g}%. "
                      "O pedido chega marcado para o escritório conferir.")
    if abaixo_limite:
        avisos.append("Preço abaixo do limite de comissão em " + ", ".join(i['descricao'] for i in abaixo_limite)
                      + ": o pedido precisa da autorização da diretoria antes do faturamento e a comissão é reduzida.")
    return avisos


@app.route('/api/vendas/pedidos', methods=['POST'])
@login_required
def api_vendas_pedido_criar():
    if session.get('role') == 'viewer':
        return jsonify({'ok': False, 'error': 'Perfil só de leitura não tira pedido'}), 403
    try:
        cab, itens, totais = _montar_pedido(request.get_json() or {})
    except PermissionError as e:
        return jsonify({'ok': False, 'error': str(e)}), 403
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    c = _db_app()
    try:
        pid, novo = ped_mod.gravar(c, cab, itens, totais, {'id': session.get('user_id'), 'nome': session.get('nome')})
        if novo and cab.get('cliente_novo') and not cab.get('codcli'):
            sinc_mod.registrar_pre_cadastro(c, pid, cab['cliente_novo'], cab.get('codusur'), cab.get('vendedor_nome'),
                                            session.get('user_id'))
        ped = ped_mod.obter(c, pid)
    finally:
        c.close()
    return jsonify({'ok': True, 'novo': novo, 'pedido': ped}), (201 if novo else 200)


def _pode_ver_pedido(ped):
    return not _eh_vendedor() or ped.get('codusur') == int(session['codusur'])


@app.route('/api/vendas/pedidos')
@login_required
def api_vendas_pedidos():
    status = [s for s in (request.args.get('status') or '').split(',') if s in ped_mod.STATUS]
    c = _db_app()
    try:
        rows = ped_mod.listar(c, codusur=int(session['codusur']) if _eh_vendedor() else None,
                              status=status or None, limite=min(int(request.args.get('limit', 200)), 500))
    finally:
        c.close()
    return jsonify({'ok': True, 'pedidos': rows})


def _acao_vendedor(pid, fn):
    """Ação do vendedor no próprio pedido (admin/supervisor também podem, em nome dele)."""
    c = _db_app()
    try:
        ped = ped_mod.obter(c, pid)
        if not ped or not _pode_ver_pedido(ped) or session.get('role') == 'viewer':
            return jsonify({'ok': False, 'error': 'Pedido não encontrado'}), 404
        fn(c)
        ped = ped_mod.obter(c, pid)
    except PermissionError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 403
    except LookupError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 404
    except ValueError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        c.close()
    return jsonify({'ok': True, 'pedido': ped})


@app.route('/api/vendas/pedidos/<int:pid>', methods=['PUT'])
@login_required
def api_vendas_pedido_editar(pid):
    """Edição do pedido ainda A faturar (itens, prazo, observação). O preço é recalculado aqui."""
    body = request.get_json() or {}

    def fn(c):
        ped = ped_mod.obter(c, pid)
        body['codcli'] = ped.get('codcli')
        if not ped.get('codcli'):
            body['cliente_novo'] = ped.get('cliente_novo') or {'nome': ped.get('cliente_nome')}
        cab, itens, totais = _montar_pedido(body, (ped.get('codcli'), ped.get('cliente_nome'), ped.get('codusur')))
        ped_mod.editar(c, pid, cab, itens, totais, _usuario_evento())
    return _acao_vendedor(pid, fn)


@app.route('/api/vendas/pedidos/<int:pid>/cancelar', methods=['POST'])
@login_required
def api_vendas_pedido_cancelar(pid):
    body = request.get_json() or {}
    return _acao_vendedor(pid, lambda c: ped_mod.cancelar(c, pid, body.get('motivo'), _usuario_evento(), por_vendedor=True))


@app.route('/api/vendas/pedidos/<int:pid>/solicitar', methods=['POST'])
@login_required
def api_vendas_pedido_solicitar(pid):
    body = request.get_json() or {}
    return _acao_vendedor(pid, lambda c: ped_mod.solicitar_alteracao(c, pid, body.get('mensagem'), _usuario_evento()))


@app.route('/api/vendas/pedidos/<int:pid>')
@login_required
def api_vendas_pedido(pid):
    c = _db_app()
    try:
        ped = ped_mod.obter(c, pid)
    finally:
        c.close()
    if not ped or not _pode_ver_pedido(ped):
        return jsonify({'ok': False, 'error': 'Pedido não encontrado'}), 404
    return jsonify({'ok': True, 'pedido': ped})


@app.route('/api/vendas/pedidos/<int:pid>/pdf')
@login_required
def api_vendas_pedido_pdf(pid):
    """PDF do pedido para o cliente (layout e dados da empresa em pdf_pedido.py / app/marca/)."""
    import pdf_pedido
    c = _db_app()
    try:
        ped = ped_mod.obter(c, pid)
        if not ped or not _pode_ver_pedido(ped):
            return Response('Pedido não encontrado', status=404)
        cliente = None
        if ped.get('codcli'):
            try:
                with provider_sql.analytics_conn() as ac:
                    cliente = cad_mod.obter(ac, c, int(ped['codcli']))
            except Exception as e:  # noqa: BLE001 — sem o cadastro o PDF sai só com o nome
                print(f"[pdf pedido] cadastro do cliente indisponível ({e})")
    finally:
        c.close()
    cfg = _vendas_config()
    emp = {e['codigo']: e['nome'] for e in cfg['empresas']}.get(ped['empresa'], '')
    pdf = pdf_pedido.gerar(ped, ped['empresa'], emp, cliente)
    resp = Response(pdf, mimetype='application/pdf')
    resp.headers['Content-Disposition'] = f'inline; filename="pedido-{ped["id"]}.pdf"'
    return resp


# ══════════════════════════ Fila do faturamento (/faturamento) ══════════════════════════
# O pedido do app cai aqui como "A faturar". Quem emite a nota no ERP volta e registra o número
# (Faturado ou Faturado parcial), ou cancela com motivo. Admin e supervisor operam; viewer só vê;
# vendedor não entra (ele acompanha os próprios pedidos no app). Toda ação vira evento no histórico.

def _pode_ver_fila():
    return session.get('role') in ('admin', 'supervisor', 'viewer')


def _pode_operar_fila():
    return session.get('role') in ('admin', 'supervisor')


def _usuario_evento():
    return {'id': session.get('user_id'), 'nome': session.get('nome')}


@app.route('/pedidos')
@login_required
def pedidos_page():
    return send_from_directory('.', 'pedidos.html')


@app.route('/api/pedidos/analise')
@login_required
def api_pedidos_analise():
    """Pedidos do app no período, para analisar: cartões, semanas, por vendedor, produtos e a lista.
    Período pela data do PEDIDO (o "hoje" é o de hoje, não o da última venda carregada). Vendedor vê só os dele."""
    from zoneinfo import ZoneInfo
    periodo = _periodo_req('mes_atual')
    hoje = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
    d0, d1 = provider_sql.periodo_sql(periodo, hoje=hoje)
    cu = request.args.get('codusur')
    try:
        cu = int(cu) if cu not in (None, '') else None
    except (TypeError, ValueError):
        cu = None
    meus = _meus_codusur() if _eh_vendedor() else None
    emp = request.args.get('empresa')
    c = _db_app()
    try:
        ped_mod.garantir_tabelas(c)
        r = ped_mod.analise(c, d0, d1, codusur=cu, codusurs=meus, status=request.args.get('status') or None,
                            empresa=int(emp) if emp and emp.isdigit() else None,
                            q=(request.args.get('q') or '').strip() or None)
    finally:
        c.close()
    return jsonify({'ok': True, 'periodo': periodo, 'de': d0.isoformat(), 'ate': d1.isoformat(), **r,
                    'meus': meus,   # vendedor: os códigos que ele enxerga (o filtro de vendedor da tela se ajusta)
                    'pode_ver_fila': _pode_ver_fila(), 'pode_tirar': session.get('role') != 'viewer'})


@app.route('/faturamento')
@login_required
def faturamento_page():
    if not _pode_ver_fila():
        return redirect('/')
    return send_from_directory('.', 'faturamento.html')


@app.route('/api/dados/atualizacao')
@login_required
def api_dados_atualizacao():
    """Selo do cabeçalho: até que dia vão as vendas da base e quando o ERP foi lido."""
    out = {'ok': True, 'vendas_ate': None, 'erp_em': None}
    try:
        out['vendas_ate'] = provider_sql.hoje_analitico().strftime('%d/%m/%Y')
    except Exception as e:  # noqa: BLE001
        print(f"[dados] vendas_ate: {e}")
    a = _athenas_info()
    if a and a.get('carregado_em'):
        from zoneinfo import ZoneInfo
        quando = datetime.fromisoformat(a['carregado_em']).astimezone(ZoneInfo('America/Sao_Paulo'))
        out['erp_em'] = quando.strftime('%d/%m %H:%M')
    return jsonify(out)


@app.route('/api/faturamento/fila')
@login_required
def api_faturamento_fila():
    if not _pode_ver_fila():
        return jsonify({'ok': False, 'error': 'Sem acesso à fila do faturamento'}), 403
    status = [s for s in (request.args.get('status') or 'a_faturar').split(',') if s in ped_mod.STATUS] or ['a_faturar']
    if 'a_faturar' in status and 'em_faturamento' not in status:
        status.append('em_faturamento')            # a aba "A faturar" mostra também os que estão sendo emitidos
    c = _db_app()
    try:
        rows = ped_mod.listar(c, status=status, limite=min(int(request.args.get('limit', 300)), 1000))
        resumo = ped_mod.resumo_fila(c)
    finally:
        c.close()
    notas = _notas_athenas_para(rows) if 'a_faturar' in status else {}
    lim = _vendas_config()['desconto_max_pct']
    for r in rows:
        r['notas_sugeridas'] = notas.get(r['id'], [])
        r['desconto_pct'] = round(_pct_desconto(r.get('desconto_tabela'), r.get('subtotal') or r.get('total')), 1)
        r['desconto_acima_max'] = bool(lim and r['desconto_pct'] > lim)
    return jsonify({'ok': True, 'pedidos': rows, 'resumo': resumo, 'pode_operar': _pode_operar_fila(),
                    'pode_autorizar': session.get('role') == 'admin', 'athenas': _athenas_info()})


@app.route('/api/faturamento/pedidos/<int:pid>')
@login_required
def api_faturamento_pedido(pid):
    if not _pode_ver_fila():
        return jsonify({'ok': False, 'error': 'Sem acesso à fila do faturamento'}), 403
    c = _db_app()
    try:
        ped = ped_mod.obter(c, pid)
    finally:
        c.close()
    if not ped:
        return jsonify({'ok': False, 'error': 'Pedido não encontrado'}), 404
    ped['notas_sugeridas'] = _notas_athenas_para([ped]).get(pid, []) if ped['status'] in ('a_faturar', 'em_faturamento') else []
    ped['pre_cadastro'] = None
    if ped.get('pre_cadastro_id'):
        c = _db_app()
        try:
            ped['pre_cadastro'] = next((x for x in sinc_mod.listar(c) if x['id'] == ped['pre_cadastro_id']), None)
        finally:
            c.close()
    return jsonify({'ok': True, 'pedido': ped, 'pode_operar': _pode_operar_fila(), 'erp': _athenas_info()})


def _acao_fila(pid, fn):
    if not _pode_operar_fila():
        return jsonify({'ok': False, 'error': 'Só admin ou supervisor operam a fila'}), 403
    c = _db_app()
    try:
        out = fn(c)
        ped = ped_mod.obter(c, pid)
    except ped_mod.PedidoAlterado as e:
        # mudou depois que a tela abriu: devolve a versão atual para a tela redesenhar e a pessoa conferir
        c.rollback()
        atual = ped_mod.obter(c, pid)
        c.close()
        return jsonify({'ok': False, 'error': str(e), 'alterado': True, 'pedido': atual}), 409
    except LookupError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 404
    except ValueError as e:
        c.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        c.close()
    return jsonify({'ok': True, 'resultado': out, 'pedido': ped})


@app.route('/api/faturamento/pedidos/<int:pid>/faturar', methods=['POST'])
@login_required
def api_faturamento_faturar(pid):
    body = request.get_json() or {}

    def fn(c):
        try:
            qtds = {int(k): v for k, v in (body.get('qtds') or {}).items()} if body.get('qtds') else None
        except (TypeError, ValueError):
            raise ValueError('Quantidades inválidas')
        return ped_mod.faturar(c, pid, body.get('nf'), _usuario_evento(), qtds, body.get('versao'))
    return _acao_fila(pid, fn)


@app.route('/api/faturamento/pedidos/<int:pid>/cancelar', methods=['POST'])
@login_required
def api_faturamento_cancelar(pid):
    body = request.get_json() or {}
    return _acao_fila(pid, lambda c: ped_mod.cancelar(c, pid, body.get('motivo'), _usuario_evento(), versao=body.get('versao')))


@app.route('/api/faturamento/pedidos/<int:pid>/iniciar', methods=['POST'])
@login_required
def api_faturamento_iniciar(pid):
    body = request.get_json() or {}
    return _acao_fila(pid, lambda c: ped_mod.iniciar_faturamento(c, pid, _usuario_evento(), body.get('versao')))


@app.route('/api/faturamento/pedidos/<int:pid>/autorizar', methods=['POST'])
@login_required
def api_faturamento_autorizar(pid):
    """Preço abaixo do limite de comissão: só ADMINISTRADOR autoriza (a diretoria)."""
    if session.get('role') != 'admin':
        return jsonify({'ok': False, 'error': 'Só um administrador autoriza preço abaixo do limite'}), 403
    body = request.get_json() or {}
    return _acao_fila(pid, lambda c: ped_mod.autorizar(c, pid, _usuario_evento(), body.get('obs')))


@app.route('/api/faturamento/pedidos/<int:pid>/devolver', methods=['POST'])
@login_required
def api_faturamento_devolver(pid):
    return _acao_fila(pid, lambda c: ped_mod.devolver_para_fila(c, pid, _usuario_evento()))


@app.route('/api/faturamento/pedidos/<int:pid>/cancelar-faturamento', methods=['POST'])
@login_required
def api_faturamento_cancelar_faturamento(pid):
    body = request.get_json() or {}
    return _acao_fila(pid, lambda c: ped_mod.cancelar_faturamento(c, pid, body.get('motivo'), _usuario_evento(), body.get('versao')))


@app.route('/api/faturamento/pedidos/<int:pid>/reativar', methods=['POST'])
@login_required
def api_faturamento_reativar(pid):
    return _acao_fila(pid, lambda c: ped_mod.reativar(c, pid, _usuario_evento()))


@app.route('/api/faturamento/pedidos/<int:pid>/resolver-solicitacao', methods=['POST'])
@login_required
def api_faturamento_resolver(pid):
    body = request.get_json() or {}
    return _acao_fila(pid, lambda c: ped_mod.resolver_solicitacao(c, pid, _usuario_evento(), body.get('resposta')))


@app.route('/api/faturamento/pedidos/<int:pid>/reabrir', methods=['POST'])
@login_required
def api_faturamento_reabrir(pid):
    return _acao_fila(pid, lambda c: ped_mod.reabrir(c, pid, _usuario_evento()))


@app.route('/api/faturamento/pedidos/<int:pid>/cliente', methods=['POST'])
@login_required
def api_faturamento_cliente(pid):
    """Vincula o cliente novo do app a um cliente da base (busca por nome)."""
    body = request.get_json() or {}
    try:
        codcli = int(body.get('codcli'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Escolha o cliente da base'}), 400
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT cliente FROM pcclient WHERE codcli = %s", (codcli,))
        r = cur.fetchone()
    if not r:
        return jsonify({'ok': False, 'error': 'Cliente não encontrado na base'}), 404
    def fn(c):
        ped_mod.completar_cliente(c, pid, codcli, r[0], _usuario_evento())
        with provider_sql.analytics_conn() as ac:
            sinc_mod.vincular_manual(c, ac, pid, codcli, _usuario_evento())
    return _acao_fila(pid, fn)


@app.route('/api/faturamento/clientes')
@login_required
def api_faturamento_clientes():
    if not _pode_ver_fila():
        return jsonify({'ok': False, 'error': 'Sem acesso'}), 403
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify({'ok': True, 'clientes': []})
    with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
        cur.execute("SELECT codcli, cliente FROM pcclient WHERE cliente ILIKE %s ORDER BY cliente LIMIT 20", (f'%{q}%',))
        out = [{'codcli': a, 'cliente': b} for a, b in cur.fetchall()]
    return jsonify({'ok': True, 'clientes': out})


# ── Notas do Athenas (tabelas athenas_* gravadas pela carga noturna, carga/athenas.py) ──

def _dia_br(iso):
    """Data (AAAA-MM-DD) de um timestamp ISO no fuso de Brasília — o pedido das 21h30 é do mesmo dia da nota."""
    from zoneinfo import ZoneInfo
    try:
        return datetime.fromisoformat(iso).astimezone(ZoneInfo('America/Sao_Paulo')).date().isoformat()
    except (TypeError, ValueError):
        return str(iso)[:10]


def _athenas_info():
    """Data da última carga do Athenas (ou None se ainda não houve)."""
    try:
        with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
            cur.execute("SELECT to_regclass('athenas_carga')")
            if not cur.fetchone()[0]:
                return None
            cur.execute("SELECT max(carregado_em), max(dados_ate) FROM athenas_carga")
            em, ate = cur.fetchone()
            return {'carregado_em': em.isoformat() if em else None, 'dados_ate': ate.isoformat() if ate else None}
    except Exception as e:  # noqa: BLE001
        print(f"[faturamento] athenas_info: {e}")
        return None


def _notas_athenas_para(pedidos):
    """Para cada pedido em aberto, as notas de venda do Athenas do MESMO cliente emitidas a partir do
    dia do pedido e ainda não usadas por outro pedido. Ordena pela diferença de valor. Só sugere:
    quem confirma é o faturamento."""
    alvos = [p for p in pedidos if p.get('codcli') and p.get('status') in ('a_faturar', 'em_faturamento')]
    if not alvos:
        return {}
    try:
        c = _db_app()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT empresa, nf FROM pedido WHERE nf IS NOT NULL")
                usadas = {(int(emp), n.strip()) for emp, nfs in cur.fetchall() for n in nfs.split(',')}
        finally:
            c.close()
        with provider_sql.analytics_conn() as ac, ac.cursor() as cur:
            cur.execute("SELECT to_regclass('athenas_nota')")
            if not cur.fetchone()[0]:
                return {}
            cur.execute("""SELECT n.empresa, n.numero, n.data, n.valor, n.codcli
                           FROM athenas_nota n
                           WHERE n.venda AND NOT n.cancelada AND n.codcli = ANY(%s)
                             AND n.data >= %s""",
                        ([p['codcli'] for p in alvos], min(_dia_br(p['criado_em']) for p in alvos)))
            notas = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        print(f"[faturamento] notas athenas: {e}")
        return {}
    out = {}
    for p in alvos:
        dia = _dia_br(p['criado_em'])
        cands = []
        for emp, num, data, valor, codcli in notas:
            if codcli != p['codcli'] or int(emp) != int(p['empresa']) or data.isoformat() < dia \
                    or (int(emp), str(num)) in usadas:
                continue
            dif = float(valor) - float(p['total'] or 0)
            cands.append({'nf': str(num), 'data': data.isoformat(), 'valor': float(valor), 'diferenca': round(dif, 2)})
        cands.sort(key=lambda x: (abs(x['diferenca']), x['data']))
        if cands:
            out[p['id']] = cands[:3]
    return out


if __name__ == '__main__':
    print("\n[JOGA Analytics] Backend iniciando...")
    missing = [k for k, v in CONFIG.items() if not v]
    if missing:
        print(f"[AVISO] Vars Power BI faltando: {', '.join(missing)}")
    else:
        print("[OK] Configuracao Power BI carregada")
    try:
        _R.ping()
        print("[OK] Redis conectado")
    except redis.RedisError as e:
        print(f"[AVISO] Redis nao conectou: {e}")
    # Em prod: Waitress (WSGI server). Em dev: Flask dev server com hot-reload.
    IS_PROD = os.getenv('FLASK_ENV') == 'production'
    DEBUG_MODE = not IS_PROD
    # Guard contra double-fire do reloader em dev (Werkzeug spawn pai + filho).
    # Em prod sem reloader → fire sempre.
    if IS_PROD or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        _prewarm_cache_admin()
        _start_scheduler()
    port = int(os.getenv('PORT', 5000))
    if IS_PROD:
        from waitress import serve
        print(f"[INFO] Waitress (production) serving on 0.0.0.0:{port}\n")
        serve(app, host='0.0.0.0', port=port, threads=8)
    else:
        print(f"[INFO] http://localhost:{port}\n")
        app.run(host='0.0.0.0', port=port, debug=DEBUG_MODE)
