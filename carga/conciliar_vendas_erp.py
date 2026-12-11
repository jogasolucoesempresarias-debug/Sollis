"""Compara a venda das análises vinda do ERP (faturamento_vendas, depois de athenas.py carregar) com a planilha
(planilha_origem, a carga anterior), nota a nota, até o último dia da planilha. Gera um Excel com:
  Resumo       — por empresa e mês: planilha × ERP, diferença e quantas notas em cada situação
  Diferenças   — cada nota que não bateu: só no ERP, só na planilha, valor diferente, cliente/vendedor diferente
  Sem número   — notas de venda do ERP sem número (não emitidas: ficam fora)
  Novos        — clientes e produtos que só o ERP tem (código novo; produto em "A CLASSIFICAR")
Não leva dado nenhum no código; o Excel gerado tem dado do cliente (não versionar). No servidor:
    docker exec <app> python -I -X utf8 /app/carga/conciliar_vendas_erp.py /tmp/conciliacao.xlsx
A chave é empresa + número + ANO (a numeração das notas de serviço recomeça)."""
import os
import sys
from collections import defaultdict
from decimal import Decimal

from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
load_dotenv(APP / '.env')
import provider_sql  # noqa: E402

EMP = {1: 'Sollis', 2: 'Active'}
TOL = Decimal('1.00')


def main(saida):
    with provider_sql._conectar() as c, c.cursor() as cur:
        cur.execute("SELECT max(data) FROM planilha_origem WHERE motivo_fora IS NULL")
        fim = cur.fetchone()[0]
        cur.execute("""SELECT empresa, nota, min(data), sum(valor_total), max(cliente), max(codcli),
                              string_agg(DISTINCT vendedor, '/'), max(codusur)
                       FROM planilha_origem WHERE motivo_fora IS NULL AND nota IS NOT NULL
                       GROUP BY 1, 2, extract(year FROM data)""")
        pla = {(e, int(n), d.year): dict(data=d, valor=v or Decimal(0), cliente=cl, codcli=cc, vendedor=vd, codusur=cu)
               for e, n, d, v, cl, cc, vd, cu in cur.fetchall()}
        cur.execute("""SELECT f.codfilial::int, f.numnota, min(f.dtsaida), sum(f.vlvenda), max(f.cliente), max(f.codcli),
                              max(u.nome), max(f.codusur), max(n.tipo_nome)
                       FROM faturamento_vendas f LEFT JOIN pcusuari u ON u.codusur = f.codusur
                       LEFT JOIN athenas_nota n ON n.empresa = f.codfilial::int AND n.numero = f.numnota AND n.venda
                                                  AND n.data = f.dtsaida
                       WHERE f.dtsaida <= %s GROUP BY 1, 2, extract(year FROM f.dtsaida)""", (fim,))
        erp = {(e, int(n), d.year): dict(data=d, valor=v or Decimal(0), cliente=cl, codcli=cc, vendedor=vd, codusur=cu, tipo=t)
               for e, n, d, v, cl, cc, vd, cu, t in cur.fetchall()}
        cur.execute("""SELECT n.empresa, n.data, n.tipo_nome, n.valor, a.nome FROM athenas_nota n
                       LEFT JOIN athenas_cliente a ON a.empresa = n.empresa AND a.codpessoa = n.codpessoa
                       WHERE n.venda AND NOT coalesce(n.cancelada, false) AND n.numero IS NULL AND n.data >= '2025-01-01'
                       ORDER BY n.data""")
        sem_numero = cur.fetchall()
        cur.execute("""SELECT 'cliente', e.codcli, e.cliente, e.documento, coalesce(round(sum(f.vlvenda)), 0) FROM cliente_extra e
                       LEFT JOIN faturamento_vendas f ON f.codcli = e.codcli WHERE e.origem = 'ERP' GROUP BY 1, 2, 3, 4
                       UNION ALL
                       SELECT 'produto', e.codprod, e.descricao, e.embalagem, coalesce(round(sum(f.vlvenda)), 0) FROM produto_extra e
                       LEFT JOIN faturamento_vendas f ON f.codprod = e.codprod WHERE e.origem = 'ERP' GROUP BY 1, 2, 3, 4""")
        novos = cur.fetchall()

    resumo = defaultdict(lambda: {'pla': Decimal(0), 'erp': Decimal(0), 'igual': 0, 'valor': 0, 'so_erp': 0, 'so_pla': 0,
                                  'cliente': 0})
    difs = []
    for k in sorted(set(pla) | set(erp)):
        p, e = pla.get(k), erp.get(k)
        data = (e or p)['data']
        r = resumo[(k[0], data.strftime('%Y-%m'))]
        r['pla'] += p['valor'] if p else 0
        r['erp'] += e['valor'] if e else 0
        if p and e:
            if abs(p['valor'] - e['valor']) > TOL:
                sit = 'Valor diferente'
                r['valor'] += 1
            elif p['codcli'] != e['codcli']:
                sit = 'Cliente diferente'
                r['cliente'] += 1
            else:
                r['igual'] += 1
                continue
        elif e:
            sit = 'Só no ERP'
            r['so_erp'] += 1
        else:
            sit = 'Só na planilha'
            r['so_pla'] += 1
        difs.append([sit, EMP.get(k[0], k[0]), k[1], data, (p or {}).get('valor'), (e or {}).get('valor'),
                     ((e or {}).get('valor') or 0) - ((p or {}).get('valor') or 0),
                     (p or {}).get('cliente'), (e or {}).get('cliente'), (p or {}).get('vendedor'), (e or {}).get('vendedor'),
                     (e or {}).get('tipo')])

    wb = Workbook()
    ws = wb.active
    ws.title = 'Resumo'
    ws.append([f'Planilha × ERP — notas até {fim:%d/%m/%Y} (a planilha termina aí)'])
    ws.append(['Empresa', 'Mês', 'Planilha (R$)', 'ERP (R$)', 'Diferença (R$)', 'Dif. %', 'Notas iguais',
               'Valor diferente', 'Cliente diferente', 'Só no ERP', 'Só na planilha'])
    tot = defaultdict(Decimal)
    for (emp, mes), r in sorted(resumo.items()):
        d = r['erp'] - r['pla']
        ws.append([EMP.get(emp, emp), mes, float(r['pla']), float(r['erp']), float(d),
                   float(d / r['pla']) if r['pla'] else None, r['igual'], r['valor'], r['cliente'], r['so_erp'], r['so_pla']])
        for x in ('pla', 'erp'):
            tot[(emp, x)] += r[x]
    for emp in EMP:
        if tot[(emp, 'pla')]:
            d = tot[(emp, 'erp')] - tot[(emp, 'pla')]
            ws.append([f'TOTAL {EMP[emp]}', '', float(tot[(emp, 'pla')]), float(tot[(emp, 'erp')]), float(d),
                       float(d / tot[(emp, 'pla')])])
            for cel in ws[ws.max_row]:
                cel.font = Font(bold=True)

    w2 = wb.create_sheet('Diferenças')
    w2.append(['Situação', 'Empresa', 'NF', 'Data', 'Planilha (R$)', 'ERP (R$)', 'Diferença (R$)', 'Cliente na planilha',
               'Cliente no ERP', 'Vendedor na planilha', 'Vendedor (ERP, dono do cliente)', 'Tipo de movimento (ERP)'])
    for d in sorted(difs, key=lambda x: (x[0], -abs(x[6] or 0))):
        w2.append([float(v) if isinstance(v, Decimal) else v for v in d])

    w3 = wb.create_sheet('Sem número')
    w3.append(['Empresa', 'Data', 'Tipo de movimento', 'Valor (R$)', 'Cliente'])
    for e, d, t, v, cl in sem_numero:
        w3.append([EMP.get(e, e), d, t, float(v or 0), cl])

    w4 = wb.create_sheet('Novos')
    w4.append(['Tipo', 'Código', 'Nome', 'Documento / unidade', 'Venda (R$)'])
    for row in novos:
        w4.append([float(v) if isinstance(v, Decimal) else v for v in row])

    for w in wb.worksheets:
        hdr = 2 if w.title == 'Resumo' else 1
        for cel in w[hdr]:
            cel.font = Font(bold=True, color='FFFFFF')
            cel.fill = PatternFill('solid', fgColor='1E293B')
        for i, col in enumerate(w.columns, 1):
            w.column_dimensions[get_column_letter(i)].width = min(45, max(10, *(len(str(c.value or '')) + 2 for c in col)))
            for c in col:
                if isinstance(c.value, float):
                    c.number_format = '0.0%' if w.title == 'Resumo' and i == 6 else '#,##0.00'
    ws.column_dimensions['A'].width = 16
    wb.save(saida)
    n = defaultdict(int)
    for d in difs:
        n[d[0]] += 1
    print(f'até {fim}: {len(pla)} notas na planilha, {len(erp)} no ERP · diferenças: {dict(n)} · sem número: {len(sem_numero)}')
    for emp in EMP:
        if tot[(emp, 'pla')]:
            print(f"  {EMP[emp]}: planilha R$ {tot[(emp, 'pla')]:,.0f} · ERP R$ {tot[(emp, 'erp')]:,.0f} "
                  f"({(tot[(emp, 'erp')] / tot[(emp, 'pla')] - 1) * 100:+.1f}%)")
    print('arquivo:', saida)


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'conciliacao.xlsx')
