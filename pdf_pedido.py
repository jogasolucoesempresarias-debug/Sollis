"""PDF do pedido de venda (o que o vendedor manda ao cliente pelo WhatsApp / baixa no computador).

Os dados de cada empresa que fatura (razão social, CNPJ, endereço, contatos, logo) NÃO ficam no código:
vêm de `<MARCA_DIR>/empresas.json` (padrão `app/marca/`, fora do git). Sem o arquivo, o PDF sai só
com o nome da empresa. Formato:

    {"1": {"nome": "...", "razao_social": "...", "cnpj": "...", "endereco": "...", "bairro": "...",
           "cidade": "...", "uf": "..", "cep": "...", "telefone": "...", "whatsapp": "...",
           "email": "...", "site": "...", "logo": "arquivo.png", "cor": "#1C1C1C"}, "2": {...}}
"""
import json
import os
from datetime import datetime
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

MARCA_DIR = Path(os.getenv('MARCA_DIR') or Path(__file__).resolve().parent / 'marca')

TINTA = colors.HexColor('#1C1C1C')
CINZA = colors.HexColor('#6B6B6B')
LINHA = colors.HexColor('#DEDCD8')
FUNDO = colors.HexColor('#F4F3F1')

ROTULO_STATUS = {'a_faturar': 'Aguardando faturamento', 'em_faturamento': 'Em faturamento', 'faturado': 'Faturado',
                 'parcial': 'Faturado parcialmente', 'cancelado': 'Cancelado'}


def empresas():
    try:
        return {int(k): v for k, v in json.loads((MARCA_DIR / 'empresas.json').read_text(encoding='utf-8')).items()}
    except (OSError, ValueError):
        return {}


def _x(v):
    return escape(str(v)) if v not in (None, '') else ''


def _brl(v):
    return ('R$ ' + f"{float(v or 0):,.2f}").replace(',', 'X').replace('.', ',').replace('X', '.')


def _qtd(v):
    s = f"{float(v):,.3f}".rstrip('0').rstrip('.')
    return s.replace(',', 'X').replace('.', ',').replace('X', '.')


def _doc(v):
    d = ''.join(ch for ch in str(v or '') if ch.isdigit())
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    return str(v or '')


def _cep(v):
    d = ''.join(ch for ch in str(v or '') if ch.isdigit())
    return f"{d[:5]}-{d[5:]}" if len(d) == 8 else str(v or '')


def _fone(v):
    d = ''.join(ch for ch in str(v or '') if ch.isdigit())
    if d.startswith('55') and len(d) > 11:
        d = d[2:]
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    return str(v or '')


def _junta(*partes, sep=' · '):
    return sep.join(p for p in partes if p)


def _estilos():
    base = dict(fontName='Helvetica', textColor=TINTA, fontSize=8.6, leading=11.2)
    return {
        'n': ParagraphStyle('n', **base),
        'pq': ParagraphStyle('pq', **{**base, 'fontSize': 7.8, 'leading': 10, 'textColor': CINZA}),
        'emp': ParagraphStyle('emp', **{**base, 'fontSize': 7.8, 'leading': 10.4, 'textColor': CINZA, 'alignment': TA_RIGHT}),
        'emp_nome': ParagraphStyle('emp_nome', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 9, 'leading': 12,
                                                   'alignment': TA_RIGHT}),
        'marca_txt': ParagraphStyle('marca_txt', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 20, 'leading': 24}),
        'rot': ParagraphStyle('rot', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 6.8, 'leading': 9,
                                         'textColor': CINZA}),
        'titulo': ParagraphStyle('titulo', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 15, 'leading': 19}),
        'num': ParagraphStyle('num', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 15, 'leading': 19,
                                         'alignment': TA_RIGHT}),
        'dir': ParagraphStyle('dir', **{**base, 'alignment': TA_RIGHT}),
        'forte': ParagraphStyle('forte', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 10, 'leading': 13}),
        'th': ParagraphStyle('th', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 7.4, 'leading': 9,
                                       'textColor': colors.white}),
        'th_d': ParagraphStyle('th_d', **{**base, 'fontName': 'Helvetica-Bold', 'fontSize': 7.4, 'leading': 9,
                                         'textColor': colors.white, 'alignment': TA_RIGHT}),
    }


def _logo(emp, largura_max, altura_max):
    arq = emp.get('logo')
    if not arq:
        return None
    p = MARCA_DIR / Path(arq).name
    if not p.is_file():
        return None
    w, h = ImageReader(str(p)).getSize()
    esc = min(largura_max / w, altura_max / h)
    return Image(str(p), width=w * esc, height=h * esc, hAlign='LEFT')


def gerar(ped, empresa_codigo, empresa_nome, cliente=None):
    """`ped` = pedido.obter(); `cliente` = cadastro final do cliente (cadastro.obter) ou None.
    Devolve os bytes do PDF."""
    E = _estilos()
    emp = empresas().get(int(empresa_codigo or 0), {})
    nome_emp = emp.get('nome') or empresa_nome or ''
    largura = A4[0] - 28 * mm - 12  # o quadro da página tem 6 pt de margem interna de cada lado

    # ── cabeçalho: logo (ou nome) | dados da empresa ──
    marca = _logo(emp, 62 * mm, 17 * mm) or Paragraph(_x(nome_emp), E['marca_txt'])
    linhas_emp = [Paragraph(_x(emp.get('razao_social') or nome_emp), E['emp_nome'])]
    if emp.get('cnpj'):
        linhas_emp.append(Paragraph('CNPJ ' + _x(_doc(emp['cnpj'])), E['emp']))
    rua = _junta(emp.get('endereco'), emp.get('bairro'), sep=', ')
    if rua:
        linhas_emp.append(Paragraph(_x(rua), E['emp']))
    cidade = _junta(_junta(emp.get('cidade'), emp.get('uf'), sep='/'), ('CEP ' + _cep(emp['cep'])) if emp.get('cep') else '')
    if cidade:
        linhas_emp.append(Paragraph(_x(cidade), E['emp']))
    contato = _junta(_fone(emp.get('telefone')), ('WhatsApp ' + _fone(emp['whatsapp'])) if emp.get('whatsapp') else '')
    if contato:
        linhas_emp.append(Paragraph(_x(contato), E['emp']))
    web = _junta(emp.get('email'), (emp.get('site') or '').replace('https://', '').replace('http://', '').rstrip('/'))
    if web:
        linhas_emp.append(Paragraph(_x(web), E['emp']))
    cab = Table([[marca, linhas_emp]], colWidths=[largura * 0.45, largura * 0.55])
    cab.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                             ('RIGHTPADDING', (0, 0), (-1, -1), 0), ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
                             ('LINEBELOW', (0, 0), (-1, 0), 1.4, TINTA)]))

    # ── título ──
    criado = datetime.fromisoformat(ped['criado_em'])
    situacao = ROTULO_STATUS.get(ped.get('status'), ped.get('status') or '')
    titulo = Table([[Paragraph('Pedido de venda', E['titulo']), Paragraph(f"Nº {int(ped['id']):06d}", E['num'])],
                    [Paragraph(_x(f"Emitido em {criado.strftime('%d/%m/%Y às %H:%M')}"), E['pq']),
                     Paragraph(_x(situacao), ParagraphStyle('sit', parent=E['pq'], alignment=TA_RIGHT,
                                                            fontName='Helvetica-Bold', textColor=TINTA))]],
                   colWidths=[largura * 0.6, largura * 0.4])
    titulo.setStyle(TableStyle([('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                                ('TOPPADDING', (0, 0), (-1, 0), 9), ('BOTTOMPADDING', (0, 0), (-1, 0), 0),
                                ('BOTTOMPADDING', (0, 1), (-1, 1), 8)]))

    # ── cliente | condições ──
    cli = dict(cliente or {})
    novo = ped.get('cliente_novo') or {}
    for k_cli, k_novo in (('cnpj', 'cnpj'), ('telefone', 'telefone'), ('whatsapp', 'whatsapp'), ('email', 'email'),
                          ('endereco', 'endereco'), ('bairro', 'bairro'), ('cidade', 'cidade'), ('uf', 'uf'),
                          ('cep', 'cep'), ('razao_social', 'razao_social')):
        if not cli.get(k_cli) and novo.get(k_novo):
            cli[k_cli] = novo[k_novo]
    if novo.get('numero') and cli.get('endereco') and novo.get('numero') not in str(cli['endereco']):
        cli['endereco'] = f"{cli['endereco']}, {novo['numero']}"
    nome_cli = ped.get('cliente_nome') or cli.get('fantasia') or cli.get('razao_social') or ''
    bloco_cli = [Paragraph('CLIENTE', E['rot']), Paragraph(_x(nome_cli), E['forte'])]
    if cli.get('razao_social') and cli['razao_social'].strip().upper() != str(nome_cli).strip().upper():
        bloco_cli.append(Paragraph(_x(cli['razao_social']), E['n']))
    if cli.get('cnpj'):
        d = ''.join(ch for ch in str(cli['cnpj']) if ch.isdigit())
        bloco_cli.append(Paragraph(_x(('CPF ' if len(d) == 11 else 'CNPJ ') + _doc(cli['cnpj'])), E['n']))
    rua_cli = _junta(cli.get('endereco'), cli.get('bairro'), sep=', ')
    if rua_cli:
        bloco_cli.append(Paragraph(_x(rua_cli), E['n']))
    cid_cli = _junta(_junta(cli.get('cidade'), cli.get('uf'), sep='/'), ('CEP ' + _cep(cli['cep'])) if cli.get('cep') else '')
    if cid_cli:
        bloco_cli.append(Paragraph(_x(cid_cli), E['n']))
    cont_cli = _junta(_fone(cli.get('telefone')),
                      ('WhatsApp ' + _fone(cli['whatsapp'])) if cli.get('whatsapp') and
                      _fone(cli['whatsapp']) != _fone(cli.get('telefone')) else '',
                      ', '.join(e.strip() for e in str(cli.get('email') or '').replace(',', ';').split(';') if e.strip()))
    if cont_cli:
        bloco_cli.append(Paragraph(_x(cont_cli), E['n']))
    if ped.get('codcli'):
        bloco_cli.append(Paragraph(_x(f"Código {ped['codcli']}"), E['pq']))
    elif novo:
        bloco_cli.append(Paragraph('Cliente novo (cadastro em andamento)', E['pq']))

    cond = [Paragraph('CONDIÇÕES', E['rot'])]
    for rot, val in (('Vendedor', ped.get('vendedor_nome')),
                     ('Pagamento', 'À vista' if ped.get('a_vista') else
                      (f"{ped['prazo']} dias" if str(ped.get('prazo') or '').strip().isdigit() else ped.get('prazo') or '')),
                     ('Empresa', nome_emp), ('Nota fiscal', ped.get('nf'))):
        if val:
            cond.append(Paragraph(f"<font color='#6B6B6B'>{rot}</font>&nbsp;&nbsp;<b>{_x(val)}</b>", E['n']))
    quadros = Table([[bloco_cli, '', cond]], colWidths=[largura * 0.62, largura * 0.03, largura * 0.35])
    quadros.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BACKGROUND', (0, 0), (0, 0), FUNDO),
                                 ('BACKGROUND', (2, 0), (2, 0), FUNDO), ('LEFTPADDING', (0, 0), (-1, -1), 8),
                                 ('RIGHTPADDING', (0, 0), (-1, -1), 8), ('TOPPADDING', (0, 0), (-1, -1), 7),
                                 ('BOTTOMPADDING', (0, 0), (-1, -1), 8), ('LEFTPADDING', (1, 0), (1, 0), 0),
                                 ('RIGHTPADDING', (1, 0), (1, 0), 0)]))

    # ── itens ──
    th = [Paragraph('#', E['th']), Paragraph('PRODUTO', E['th']),
          Paragraph('QTD', E['th_d']), Paragraph('UN.', E['th']), Paragraph('PREÇO UNIT.', E['th_d']),
          Paragraph('TOTAL', E['th_d'])]
    linhas = [th]
    for n, it in enumerate(ped['itens'], 1):
        desc = _x(it['descricao'])
        if it.get('tipo_preco') == 'atacado':
            desc += " <font size='7' color='#6B6B6B'>· atacado</font>"
        if float(it.get('ipi_pct') or 0):
            desc += f" <font size='7' color='#6B6B6B'>· IPI {_qtd(it['ipi_pct'])}%</font>"
        linhas.append([str(n), Paragraph(desc, E['n']),
                       _qtd(it['qtd']), it.get('unidade') or '', _brl(it['preco_unit']), _brl(it['total'])])
    # sem coluna de código: o código da base de análise é interno (não é o do Athenas) e não diz nada ao cliente
    cw = [8 * mm, None, 18 * mm, 12 * mm, 28 * mm, 30 * mm]
    cw[1] = largura - sum(c for c in cw if c)
    tb = Table(linhas, colWidths=cw, repeatRows=1)
    est = [('BACKGROUND', (0, 0), (-1, 0), TINTA), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
           ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'), ('FONTSIZE', (0, 1), (-1, -1), 8.6),
           ('TEXTCOLOR', (0, 1), (-1, -1), TINTA), ('TEXTCOLOR', (0, 1), (0, -1), CINZA),
           ('ALIGN', (2, 1), (2, -1), 'RIGHT'), ('ALIGN', (4, 1), (-1, -1), 'RIGHT'),
           ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
           ('LINEBELOW', (0, 1), (-1, -1), 0.4, LINHA)]
    for i in range(2, len(linhas), 2):
        est.append(('BACKGROUND', (0, i), (-1, i), FUNDO))
    tb.setStyle(TableStyle(est))

    # ── totais ──
    tot = [['Subtotal', _brl(ped['subtotal'])]]
    if ped.get('desconto_avista'):
        tot.append(['Desconto', '- ' + _brl(ped['desconto_avista'])])
    if ped.get('ipi'):
        tot.append(['IPI', _brl(ped['ipi'])])
    tot.append(['TOTAL', _brl(ped['total'])])
    tt = Table(tot, colWidths=[30 * mm, 34 * mm], hAlign='RIGHT')
    tt.setStyle(TableStyle([('ALIGN', (1, 0), (1, -1), 'RIGHT'), ('FONTSIZE', (0, 0), (-1, -1), 8.6),
                            ('TEXTCOLOR', (0, 0), (-1, -2), CINZA), ('TOPPADDING', (0, 0), (-1, -1), 3),
                            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                            ('BACKGROUND', (0, -1), (-1, -1), TINTA), ('TEXTCOLOR', (0, -1), (-1, -1), colors.white),
                            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'), ('FONTSIZE', (0, -1), (-1, -1), 10.5),
                            ('TOPPADDING', (0, -1), (-1, -1), 6), ('BOTTOMPADDING', (0, -1), (-1, -1), 6),
                            ('LEFTPADDING', (0, -1), (0, -1), 8), ('RIGHTPADDING', (1, -1), (1, -1), 8)]))

    el = [cab, titulo, quadros, Spacer(1, 6 * mm), tb, Spacer(1, 3 * mm), KeepTogether(tt)]
    if ped.get('observacao'):
        obs = Table([[[Paragraph('OBSERVAÇÃO', E['rot']), Paragraph(_x(ped['observacao']).replace('\n', '<br/>'), E['n'])]]],
                    colWidths=[largura])
        obs.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 0.6, LINHA), ('LEFTPADDING', (0, 0), (-1, -1), 8),
                                 ('RIGHTPADDING', (0, 0), (-1, -1), 8), ('TOPPADDING', (0, 0), (-1, -1), 6),
                                 ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
        el += [Spacer(1, 6 * mm), KeepTogether(obs)]
    aceite = Table([['', ''], [Paragraph('Aceite do cliente', E['pq']), Paragraph('Data', E['pq'])]],
                   colWidths=[largura * 0.62, largura * 0.38], rowHeights=[14 * mm, None])
    aceite.setStyle(TableStyle([('LINEBELOW', (0, 0), (0, 0), 0.6, CINZA), ('LINEBELOW', (1, 0), (1, 0), 0.6, CINZA),
                                ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (0, -1), 14 * mm)]))
    el += [Spacer(1, 8 * mm), KeepTogether(aceite)]

    def rodape(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(LINHA)
        canvas.setLineWidth(0.5)
        canvas.line(14 * mm, 13 * mm, A4[0] - 14 * mm, 13 * mm)
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(CINZA)
        canvas.drawString(14 * mm, 9 * mm, 'Documento sem valor fiscal. A nota fiscal é emitida no faturamento.')
        canvas.drawRightString(A4[0] - 14 * mm, 9 * mm, f"Pedido nº {int(ped['id']):06d} · página {doc.page}")
        canvas.restoreState()

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=12 * mm,
                            bottomMargin=18 * mm, title=f"Pedido {ped['id']} - {nome_cli}", author=nome_emp)
    doc.build(el, onFirstPage=rodape, onLaterPages=rodape)
    return buf.getvalue()
