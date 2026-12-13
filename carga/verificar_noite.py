"""Conferência da carga da madrugada (Sollis) — uma tela com OK / ALERTA e o motivo. No servidor:

    sudo docker exec $(sudo docker ps -q -f name=sollis_sollis-app | head -1) python -I -X utf8 /app/carga/verificar_noite.py

Só LÊ a base (nada é gravado). Confere: a carga do Athenas rodou nas últimas 30 h; a venda das análises veio do
ERP; até que dia vai a venda; o que entrou nos últimos 7 dias por empresa; notas deixadas de fora; produtos e
clientes novos do ERP esperando o admin; regras dos clientes (empresa do grupo / vendedor por divisão) aplicadas."""
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(APP / '.env')
import psycopg2  # noqa: E402

import provider_sql  # noqa: E402

EMP = {'1': 'Sollis', '2': 'Active'}


def _brl(v):
    return 'R$ ' + f'{float(v or 0):,.0f}'.replace(',', '.')


def _um(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()


def _existe(cur, tab):
    return _um(cur, "SELECT to_regclass(%s)", ('public.' + tab,))[0] is not None


def main():
    alertas, linhas = [], []
    agora = datetime.now(timezone.utc)
    with provider_sql._conectar() as c, c.cursor() as cur:
        # 1. a carga do Athenas rodou?
        if not _existe(cur, 'athenas_carga'):
            alertas.append('nunca houve carga do Athenas nesta base')
        else:
            em, ate, notas = _um(cur, "SELECT carregado_em, dados_ate, notas FROM athenas_carga ORDER BY id DESC LIMIT 1")
            horas = (agora - em).total_seconds() / 3600
            linhas.append(f"Última carga do Athenas: {em.astimezone(timezone(timedelta(hours=-3))):%d/%m %H:%M} "
                          f"(há {horas:.0f} h) · notas no ERP até {ate:%d/%m/%Y} · {notas} notas lidas")
            if horas > 30:
                alertas.append(f'a carga do Athenas não roda há {horas:.0f} h (ver /opt/sollis/athenas/carga.log)')
        # 2. a venda veio do ERP?
        fonte = None
        if _existe(cur, 'carga_parametro'):
            r = _um(cur, "SELECT valor FROM carga_parametro WHERE chave = 'fonte_vendas'")
            fonte = r[0] if r else None
        linhas.append(f"Fonte da venda das análises: {'ERP (notas do Athenas)' if fonte == 'erp' else 'PLANILHA'}")
        if fonte != 'erp':
            alertas.append('a venda das análises não veio do ERP (passo "venda pelo ERP" não rodou ou VENDAS_FONTE=planilha)')
        # 3. a venda
        n, total, de, ate_v = _um(cur, "SELECT count(*), sum(vlvenda), min(dtsaida), max(dtsaida) FROM faturamento_vendas")
        if not n:
            alertas.append('a tabela de vendas está VAZIA')
        else:
            linhas.append(f"Venda nas análises: {de:%d/%m/%Y} a {ate_v:%d/%m/%Y} · {_brl(total)} · {n} linhas")
            if _existe(cur, 'athenas_carga'):
                atras = (ate - ate_v).days
                if atras > 0:
                    alertas.append(f'a venda vai até {ate_v:%d/%m}, mas o ERP tem notas até {ate:%d/%m} ({atras} dia(s) faltando)')
            cur.execute("""SELECT trim(codfilial::text), dtsaida, count(DISTINCT numtransvenda), sum(vlvenda)
                           FROM faturamento_vendas WHERE dtsaida > (SELECT max(dtsaida) FROM faturamento_vendas) - 7
                           GROUP BY 1, 2 ORDER BY 2 DESC, 1""")
            ult = cur.fetchall()
            linhas.append('Últimos 7 dias com venda:')
            for emp, d, nn, v in ult:
                linhas.append(f"   {d:%d/%m} {EMP.get(emp, emp):7} {nn:3} nota(s)  {_brl(v)}")
        # 4. o que ficou de fora / esperando o admin
        if _existe(cur, 'athenas_nota'):
            nf, vf = _um(cur, """SELECT count(*), sum(valor) FROM athenas_nota WHERE venda AND NOT coalesce(cancelada, false)
                                  AND data >= '2025-01-01' AND (numero IS NULL OR codcli IS NULL)""")
            linhas.append(f"Notas de venda do ERP fora (sem número = não emitida, ou sem cliente): {nf} · {_brl(vf)}")
            sem_cli = _um(cur, """SELECT count(*) FROM athenas_nota WHERE venda AND NOT coalesce(cancelada, false)
                                   AND data >= '2025-01-01' AND numero IS NOT NULL AND codcli IS NULL""")[0]
            if sem_cli:
                alertas.append(f'{sem_cli} nota(s) emitida(s) sem cliente casado — ficaram fora da venda')
        ns, vs = _um(cur, "SELECT count(DISTINCT numtransvenda), sum(vlvenda) FROM faturamento_vendas WHERE numtransvenda >= 900000000")
        linhas.append(f"Serviços com NFS-e da prefeitura (pedidos do app faturados): {ns} · {_brl(vs)}")
        if _existe(cur, 'produto_extra'):
            pa = _um(cur, "SELECT count(*) FROM produto_extra WHERE codepto IS NULL")[0]
            linhas.append(f"Produtos novos do ERP sem divisão (Cadastros): {pa}")
        if _existe(cur, 'cliente_extra'):
            ce = _um(cur, """SELECT count(*) FROM cliente_extra e JOIN pcclient p ON p.codcli = e.codcli
                              JOIN pcusuari u ON u.codusur = p.codusur1 WHERE e.origem = 'ERP' AND lower(u.nome) = 'sede'""")[0]
            linhas.append(f"Clientes novos do ERP ainda com a Sede (trocar em Cadastros): {ce}")
    # 5. regras dos clientes (banco do app) aplicadas?
    try:
        app = psycopg2.connect(host=os.getenv('DB_HOST', 'localhost'), port=os.getenv('DB_PORT', '5432'),
                               user=os.getenv('DB_USER', 'postgres'), password=os.getenv('DB_PASSWORD', ''),
                               dbname=os.getenv('DB_NAME'))
        with app, app.cursor() as cur:
            cur.execute("SELECT to_regclass('cliente_regra_interno'), to_regclass('cliente_regra_divisao')")
            ti, td = cur.fetchone()
            internos = []
            if ti:
                cur.execute("SELECT codcli FROM cliente_regra_interno")
                internos = [r[0] for r in cur.fetchall()]
            ndiv = 0
            if td:
                cur.execute("SELECT count(*) FROM cliente_regra_divisao")
                ndiv = cur.fetchone()[0]
        app.close()
        with provider_sql._conectar() as c, c.cursor() as cur:
            if internos:
                vaz = _um(cur, "SELECT count(*) FROM faturamento_vendas WHERE codcli = ANY(%s)", (internos,))[0]
                linhas.append(f"Regras: {len(internos)} empresa(s) do grupo, {ndiv} vendedor(es) por divisão")
                if vaz:
                    alertas.append(f'{vaz} linha(s) de venda para empresa do grupo ainda nas análises (regras não reaplicadas)')
            else:
                linhas.append(f"Regras: nenhuma empresa do grupo marcada · {ndiv} vendedor(es) por divisão")
    except psycopg2.Error as e:
        alertas.append(f'banco do app indisponível para conferir as regras ({str(e).strip()[:80]})')

    print('=' * 72)
    print('CARGA DA NOITE —', 'OK' if not alertas else f'ALERTA ({len(alertas)})')
    print('=' * 72)
    for a in alertas:
        print('  !!', a)
    if alertas:
        print('-' * 72)
    for l in linhas:
        print(' ', l)
    print('Log completo: tail -n 40 /opt/sollis/athenas/carga.log')
    return 1 if alertas else 0


if __name__ == '__main__':
    sys.exit(main())
