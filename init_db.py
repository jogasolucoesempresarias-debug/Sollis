"""Inicializa banco multpel_db. Rode 1x: python -X utf8 init_db.py
Idempotente: pode rodar quantas vezes quiser sem efeito colateral."""
import os
import psycopg2
from werkzeug.security import generate_password_hash
from dotenv import load_dotenv

load_dotenv()

conn = psycopg2.connect(
    host=os.getenv('DB_HOST', 'localhost'),
    port=os.getenv('DB_PORT', '5432'),
    dbname=os.getenv('DB_NAME', 'multpel_db'),
    user=os.getenv('DB_USER', 'postgres'),
    password=os.getenv('DB_PASSWORD', ''),
)
cur = conn.cursor()

cur.execute("""
    CREATE TABLE IF NOT EXISTS multpel_users (
        id              SERIAL PRIMARY KEY,
        nome            VARCHAR(255) NOT NULL,
        email           VARCHAR(255) UNIQUE NOT NULL,
        password_hash   VARCHAR(255) NOT NULL,
        role            VARCHAR(20) DEFAULT 'viewer',
        ativo           BOOLEAN DEFAULT true,
        must_change_password BOOLEAN DEFAULT true,
        codusur         INTEGER,
        codsupervisor   INTEGER,
        criado_em       TIMESTAMP DEFAULT NOW()
    );
""")
cur.execute("CREATE INDEX IF NOT EXISTS ix_users_email ON multpel_users(email);")

# Migrations Onda F — campos pra envio de email/cron
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS telefone        VARCHAR(30);")
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS cron_enabled    BOOLEAN DEFAULT false;")
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS cron_horario    TIME DEFAULT '08:00';")
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS cron_frequencia VARCHAR(15) DEFAULT 'diaria';")

# Patch J — destinatários extras (CC) pro envio de relatório
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS email_cc        JSONB DEFAULT '[]'::jsonb;")

# Patch K — filtro de segmento RFM (comma-separated: 'champions,loyal,lost' ou '' = carteira completa)
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS segmentos_rfm   TEXT DEFAULT '';")

# Supervisor multi-área — lista de codsupervisores (JSONB array). Coluna legada codsupervisor
# segue existindo e recebe o 1º elemento (compatibilidade com RBAC single).
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS codsupervisores JSONB DEFAULT '[]'::jsonb;")

# Aba Próximo Pedido — incluir a "Lista do Dia" (clientes a contatar + top produtos) no email
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS email_proximo_pedido BOOLEAN DEFAULT false;")

# Página Gerencial (Cobertura) — opt-in do alerta de baixa performance de cobertura por email
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS email_alerta_cobertura BOOLEAN DEFAULT false;")

# ── Fusão Comercial + Compras ──
# `areas` = o que a PESSOA acessa; o que a EMPRESA comprou vem da env MODULOS. O acesso
# efetivo é a interseção dos dois. DEFAULT ["comercial"] é deliberado: numa base existente
# ninguém ganha acesso ao Compras por acidente — o admin libera um a um.
cur.execute("""ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS areas JSONB
               DEFAULT '["comercial"]'::jsonb;""")
# Destino pós-login p/ quem tem as 2 áreas: 'portal' (escolhe toda vez) | 'comercial' | 'compras'.
# É o "fixar" da tela de portal.
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS area_padrao VARCHAR(20) DEFAULT 'portal';")
# Comprador vinculado (PCEMPR.MATRICULA). Filtro DEFAULT do módulo Compras, não trava:
# o usuário pode trocar e ver os outros compradores.
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS codcomprador INTEGER;")
# Quais relatórios de compras o usuário recebe por email (lista de views: ["reposicao",...]).
cur.execute("""ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS relatorios_estoque JSONB
               DEFAULT '[]'::jsonb;""")
# Preferência de tema: 'escuro' (padrão — ninguém é surpreendido) | 'claro'.
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS tema VARCHAR(10) DEFAULT 'escuro';")

# ── Quem pode gravar a régua OFICIAL do ⚙ Parâmetros (Compras) ──
# ⚠️ Flag PRÓPRIA, e não `role='admin'`: a base tem vários admins, e a régua de compra da empresa
# não pode depender de quem por acaso recebeu o papel. Medido em 28/08/2026: trocar a régua move
# R$ 808.930,86 na sugestão de compra. Default `false` — ninguém ganha por acidente, igual à
# política do `areas` (que nasce só com "comercial").
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS pode_parametrizar BOOLEAN DEFAULT false;")

# ── Proteção contra força bruta no login ──
# Fonte de verdade no Postgres (e não só no Redis) de propósito: é o controle de segurança
# principal e precisa sobreviver a queda/restart do cache. Falha de login é evento raro,
# então o custo de escrita é irrelevante.
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS tentativas_falhas INTEGER DEFAULT 0;")
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS bloqueado_ate TIMESTAMP;")
# Quantos bloqueios a conta já sofreu — é o que faz o castigo escalonar (15min → 1h → 4h)
# em vez de o atacante poder tentar 5 senhas a cada 15 minutos, para sempre.
cur.execute("ALTER TABLE multpel_users ADD COLUMN IF NOT EXISTS bloqueios_seguidos INTEGER DEFAULT 0;")

# (as migrations de multpel_log ficam logo APÓS o CREATE dela, mais abaixo — em banco novo
#  a tabela ainda não existe neste ponto)

# Config global chave/valor (ex.: limiar de cobertura editável no Admin, sem redeploy)
cur.execute("""
    CREATE TABLE IF NOT EXISTS multpel_config (
        chave         TEXT PRIMARY KEY,
        valor         TEXT,
        atualizado_em TIMESTAMP DEFAULT NOW()
    );
""")
# Seeds idempotentes (não sobrescreve valor já ajustado pelo diretor)
cur.execute("INSERT INTO multpel_config (chave, valor) VALUES ('cobertura_limiar_pct', '60') ON CONFLICT (chave) DO NOTHING;")
cur.execute("INSERT INTO multpel_config (chave, valor) VALUES ('cobertura_coberto_dias', '30') ON CONFLICT (chave) DO NOTHING;")
# Limiares do bloqueio de login — ajustáveis sem redeploy, mesmo padrão da cobertura
cur.execute("INSERT INTO multpel_config (chave, valor) VALUES ('login_max_tentativas', '5') ON CONFLICT (chave) DO NOTHING;")
cur.execute("INSERT INTO multpel_config (chave, valor) VALUES ('login_bloqueio_min', '15') ON CONFLICT (chave) DO NOTHING;")
# 50 e não 20: um escritório inteiro costuma sair por um único IP (NAT). Força bruta faz
# centenas/milhares de tentativas, então 50 ainda pega o ataque sem punir quem só digitou errado.
cur.execute("INSERT INTO multpel_config (chave, valor) VALUES ('login_max_por_ip', '50') ON CONFLICT (chave) DO NOTHING;")

cur.execute("""
    CREATE TABLE IF NOT EXISTS multpel_log (
        id            SERIAL PRIMARY KEY,
        usuario_id    INTEGER REFERENCES multpel_users(id),
        rota          VARCHAR(120),
        parametros    TEXT,
        duracao_ms    INTEGER,
        erro          TEXT,
        acessado_em   TIMESTAMP DEFAULT NOW()
    );
""")

# Foto MENSAL do cadastro de clientes (dono = CODUSUR1). O BI só guarda o dono ATUAL — sem esta
# foto não existe "quem saiu da carteira de quem" (régua única de cobertura, João 29/09/2026,
# regra 3: transferência só para vendedor ativo). Gravada todo dia pelo agendador; a última
# gravação do mês é a foto dele. Sem tela: o relatório sai por consulta quando for pedido.
cur.execute("""
    CREATE TABLE IF NOT EXISTS carteira_foto (
        anomes        INTEGER NOT NULL,
        codcli        INTEGER NOT NULL,
        codusur       INTEGER,
        codsupervisor INTEGER,
        gravado_em    TIMESTAMP DEFAULT NOW(),
        PRIMARY KEY (anomes, codcli)
    );
""")
# Evolução da carteira (10/2026): vendedor → time também é POSIÇÃO (PCUSUARI sobrescreve), e o
# multpel_log é expurgado aos 12 meses — o resumo mensal de uso é o que sobra de "quem usava".
# O job das 23h50 grava as duas (e cria as tabelas, caso o init_db não tenha rodado).
cur.execute("""
    CREATE TABLE IF NOT EXISTS vendedor_foto (
        anomes INTEGER NOT NULL, codusur INTEGER NOT NULL, codsupervisor INTEGER, tipovend VARCHAR(5),
        bloqueio VARCHAR(5), nome VARCHAR(120), gravado_em TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (anomes, codusur)
    );
""")
cur.execute("""
    CREATE TABLE IF NOT EXISTS uso_mensal (
        anomes INTEGER NOT NULL, usuario_id INTEGER NOT NULL, role VARCHAR(20), codusur INTEGER,
        codsupervisores JSONB DEFAULT '[]'::jsonb, dias_ativos INTEGER NOT NULL DEFAULT 0,
        logins INTEGER NOT NULL DEFAULT 0, downloads INTEGER NOT NULL DEFAULT 0,
        plano_registros INTEGER NOT NULL DEFAULT 0, atualizado_em TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (anomes, usuario_id)
    );
""")
# carteira_foto.gravado_em nasceu sem fuso (banco em UTC) — mesma correção do multpel_log/plano
cur.execute("""DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_name = 'carteira_foto' AND column_name = 'gravado_em'
                  AND data_type = 'timestamp without time zone') THEN
        ALTER TABLE carteira_foto ALTER COLUMN gravado_em TYPE TIMESTAMPTZ
            USING gravado_em AT TIME ZONE current_setting('TimeZone');
    END IF;
END $$;""")

# Plano de ação por cliente (CRM leve, João 29/09/2026). O acompanhamento "zera" quando o cliente
# compra pela DATA (registros até a última compra viram histórico anterior) — nada é apagado.
cur.execute("""
    CREATE TABLE IF NOT EXISTS cliente_plano (
        id          SERIAL PRIMARY KEY,
        codcli      INTEGER NOT NULL,
        data_acao   DATE NOT NULL,
        status      VARCHAR(30) NOT NULL,
        descricao   TEXT,
        autor_id    INTEGER,
        autor_nome  VARCHAR(120),
        criado_em   TIMESTAMP DEFAULT NOW()
    );
""")
cur.execute("CREATE INDEX IF NOT EXISTS ix_cliente_plano_codcli ON cliente_plano (codcli, criado_em);")
# 05/10/2026: "registrado em 13:38" eram 10:38 — criado_em nasceu sem fuso e o NOW() roda no banco
# (UTC). Mesma correção do multpel_log (ver "Fuso (08/2026)" abaixo), guardada por tipo. + exclusão
# LÓGICA do registro preenchido errado (o rastro fica).
cur.execute("""DO $$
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
ALTER TABLE cliente_plano ADD COLUMN IF NOT EXISTS excluido_por INTEGER;""")

# ── Migrations de multpel_log ──
# Ficam AQUI, logo após o CREATE, e não junto das colunas de multpel_users lá em cima: num
# banco novo a tabela ainda não existe naquele ponto e o init_db quebrava com
# "relation multpel_log does not exist". Em base existente passava despercebido.

# Rastro de tentativas de login (com IP) — sem isso não há como constatar um ataque depois.
cur.execute("ALTER TABLE multpel_log ADD COLUMN IF NOT EXISTS ip VARCHAR(45);")

# A FK do log era RESTRICT (padrão): com o log de login gravando por usuário, apagar um
# usuário de fato passou a ser barrado pelas linhas de auditoria. Tabela de auditoria não pode
# impedir a exclusão — vira SET NULL: o evento e o e-mail (em `parametros`) permanecem, só o
# vínculo com a linha de usuário se desfaz.
cur.execute("ALTER TABLE multpel_log DROP CONSTRAINT IF EXISTS multpel_log_usuario_id_fkey;")
cur.execute("""ALTER TABLE multpel_log ADD CONSTRAINT multpel_log_usuario_id_fkey
               FOREIGN KEY (usuario_id) REFERENCES multpel_users(id) ON DELETE SET NULL;""")

# ── Fuso (08/2026) ──
# `acessado_em` nasceu TIMESTAMP WITHOUT TIME ZONE. O NOW() executa no servidor do BANCO — que é
# outra stack (postgres_postgres) e roda em UTC — enquanto o app roda em America/Sao_Paulo. Sem
# fuso na coluna, o valor viajava cru e o navegador o lia como hora local: todo horário aparecia
# 3h adiantado, e o acesso mais recente chegava a ficar "no futuro" (a tela mostrou "há -1 dias").
# Passa a TIMESTAMPTZ interpretando o histórico no fuso do próprio banco — que é exatamente o que
# o NOW() usou ao gravar, então a conversão preserva o instante real de cada registro.
# Guardado por tipo: reaplicar sobre uma coluna já convertida faria a volta e corromperia tudo.
cur.execute("""
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_name = 'multpel_log' AND column_name = 'acessado_em'
                  AND data_type = 'timestamp without time zone') THEN
        ALTER TABLE multpel_log
            ALTER COLUMN acessado_em TYPE TIMESTAMPTZ
            USING acessado_em AT TIME ZONE current_setting('TimeZone');
        RAISE NOTICE 'multpel_log.acessado_em convertida para TIMESTAMPTZ';
    END IF;
END $$;
""")

# ── Índices (07/2026) ──
# A tabela nasceu write-only e ficou anos SEM ÍNDICE nenhum além do PK. Com a página /uso ela
# passou a ser lida, e a consulta é sempre "eventos de um tipo, num período, agrupados por
# usuário" — sem estes dois índices a tela degrada conforme o log cresce, exatamente no cliente
# que mais usa o app.
cur.execute("""CREATE INDEX IF NOT EXISTS ix_log_usuario_data
               ON multpel_log (usuario_id, acessado_em DESC);""")
cur.execute("""CREATE INDEX IF NOT EXISTS ix_log_rota_data
               ON multpel_log (rota, acessado_em DESC);""")

# ── Expurgo (07/2026) ──
# Também não havia limpeza: o log crescia para sempre. 12 meses cobrem a comparação ano-a-ano de
# adoção e mantêm a tabela pequena. Roda a cada deploy (idempotente) E diariamente pelo scheduler
# (server._expurgar_log), para não depender de haver deploy.
cur.execute("DELETE FROM multpel_log WHERE acessado_em < NOW() - INTERVAL '12 months';")
if cur.rowcount and cur.rowcount > 0:
    print(f"[OK] multpel_log: {cur.rowcount} registros com mais de 12 meses expurgados.")

# Admin semeado. E-mail e senha vêm do ENV: o repositório é público, então não há senha padrão.
# Sem ADMIN_SENHA, gera uma aleatória e mostra uma única vez no terminal.
admin_email = os.getenv('ADMIN_EMAIL', 'admin@jogasolucoes.com.br')
admin_senha = os.getenv('ADMIN_SENHA', '')
cur.execute("SELECT id FROM multpel_users WHERE email = %s", (admin_email,))
if not cur.fetchone():
    if not admin_senha:
        import secrets
        admin_senha = secrets.token_urlsafe(12)
        print(f"[OK] ADMIN_SENHA vazia: senha gerada para {admin_email}: {admin_senha}")
    cur.execute(
        """INSERT INTO multpel_users (nome, email, password_hash, role, must_change_password)
           VALUES (%s, %s, %s, 'admin', true)""",
        ('Administrador', admin_email, generate_password_hash(admin_senha))
    )
    print(f"[OK] Admin criado: {admin_email} -- TROCAR a senha no primeiro login!")
else:
    print(f"[OK] Admin {admin_email} ja existe.")

# A conta admin nasce com a permissão de definir as parametrizações oficiais (régua de cobertura
# e afins). Idempotente e ADITIVO: nunca REVOGA de quem já recebeu pela tela de Administração.
cur.execute("UPDATE multpel_users SET pode_parametrizar = true "
            "WHERE email = %s AND pode_parametrizar IS DISTINCT FROM true", (admin_email,))
if cur.rowcount:
    print(f"[OK] {admin_email} agora define as parametrizações oficiais.")

# App do vendedor: pedido, itens, eventos e tabela de preços (DDL único em pedido.py).
import pedido
cur.execute(pedido.DDL)
print("[OK] Tabelas do app do vendedor (pedido, preco_tabela) criadas/atualizadas.")

conn.commit()
cur.close()
conn.close()
print("[OK] Banco pronto. Rode: python -X utf8 server.py")
