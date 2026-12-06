"""Cálculo do pedido do app do vendedor (pedido.py, puro). O servidor recalcula tudo a partir da
tabela: estes testes travam a conta que o vendedor e o faturamento enxergam."""
from decimal import Decimal

import pytest

import pedido

TAB = {'varejo': 50.00, 'atacado': 46.50}   # valores fictícios (repo público: nada da tabela real)


def test_referencia_varejo_atacado_e_fora_da_tabela():
    assert pedido.preco_referencia(TAB, 'varejo') == (Decimal('50.0'), 'varejo')
    assert pedido.preco_referencia(TAB, 'atacado') == (Decimal('46.5'), 'atacado')
    # atacado pedido para produto sem atacado cai no varejo
    assert pedido.preco_referencia({'varejo': 7.0, 'atacado': None}, 'atacado') == (Decimal('7.0'), 'varejo')
    # fora da tabela: último do cliente, depois último praticado, depois livre
    assert pedido.preco_referencia(None, 'varejo', 12.5, 11) == (Decimal('12.5'), 'ultimo_cliente')
    assert pedido.preco_referencia(None, 'varejo', None, 11) == (Decimal('11'), 'ultimo_geral')
    assert pedido.preco_referencia(None, 'varejo') == (None, 'livre')


def test_totais_com_ipi_e_desconto_sobre_a_tabela():
    itens = [{'qtd': 4, 'preco_ref': 46.50, 'ipi_pct': 0},
             {'qtd': 2, 'preco_ref': 120, 'preco_unit': 100, 'ipi_pct': 3.25},
             {'qtd': 100, 'preco_ref': 7.0, 'ipi_pct': 0}]
    calc, t = pedido.calcular(itens)
    assert t['subtotal'] == Decimal('1086.00')
    assert t['ipi'] == Decimal('6.50')
    assert t['desconto_tabela'] == Decimal('40.00')
    assert t['total'] == Decimal('1092.50')
    assert calc[1]['desconto_pct'] == pytest.approx(16.67, abs=0.01)
    assert calc[0]['desconto'] == 0


def test_a_vista_desconta_e_reduz_o_ipi_na_proporcao():
    itens = [{'qtd': 2, 'preco_ref': 100, 'ipi_pct': 3.25}]
    _, t = pedido.calcular(itens, a_vista=True, desconto_avista_pct=5)
    assert t['desconto_avista'] == Decimal('10.00')
    assert t['ipi'] == Decimal('6.18')          # 3,25% de 190
    assert t['total'] == Decimal('196.18')


def test_preco_acima_da_tabela_nao_vira_desconto():
    _, t = pedido.calcular([{'qtd': 1, 'preco_ref': 10, 'preco_unit': 12}])
    assert t['desconto_tabela'] == 0 and t['total'] == Decimal('12.00')


@pytest.mark.parametrize('item', [{'qtd': 0, 'preco_ref': 10}, {'qtd': -1, 'preco_ref': 10},
                                  {'qtd': None, 'preco_ref': 10}, {'qtd': 1, 'preco_ref': None},
                                  {'qtd': 1, 'preco_ref': 10, 'preco_unit': 0}])
def test_item_invalido_recusado(item):
    with pytest.raises(ValueError):
        pedido.calcular([item])


# ── ritmo do produto e situação (régua da Carteira) ──
from datetime import date, timedelta  # noqa: E402


def test_ritmo_produto_mediana_do_ultimo_ano_juntando_notas():
    hoje = date(2026, 11, 13)
    # a cada 14 dias no último ano, com uma reposição dividida em duas notas (dia 0 e dia 2)
    datas = [hoje - timedelta(days=d) for d in (70, 56, 42, 40, 28, 14)]
    # compras antigas (mais de 1 ano) não entram no ritmo
    datas += [date(2024, 1, 10), date(2024, 6, 10)]
    assert pedido.ritmo_produto(datas, hoje) == 14


def test_ritmo_produto_esporadico_com_menos_de_3_reposicoes():
    hoje = date(2026, 11, 13)
    assert pedido.ritmo_produto([hoje - timedelta(days=40), hoje - timedelta(days=10)], hoje) is None
    # duas notas coladas são UMA reposição
    assert pedido.ritmo_produto([hoje - timedelta(days=12), hoje - timedelta(days=11), hoje - timedelta(days=10)], hoje) is None


@pytest.mark.parametrize('dias,ritmo,esperado', [
    (10, 14, 'no_prazo'), (14, 14, 'no_ponto'), (27, 14, 'no_ponto'), (28, 14, 'atrasado'),
    (42, 14, 'parou'), (5, None, 'esporadico')])
def test_situacao_do_produto(dias, ritmo, esperado):
    assert pedido.situacao_produto(dias, ritmo) == esperado


# ── Radar: mesma régua do app (dias ÷ ritmo do cliente) ──
def test_situacao_radar_pelo_ciclo_do_cliente():
    hoje = date(2026, 11, 13)
    cada_30 = [hoje - timedelta(days=d) for d in (300, 270, 240, 210, 180, 150, 120, 90)]   # ritmo 30, última há 90
    assert pedido.situacao_radar(cada_30, hoje, 60) == ('parou', 90, 30)                    # 3× o ciclo
    assert pedido.situacao_radar(cada_30[:-1] + [hoje - timedelta(days=70)], hoje, 60)[0] == 'atrasado'
    assert pedido.situacao_radar(cada_30[:-1] + [hoje - timedelta(days=50)], hoje, 60)[0] == 'ativo'
    # cliente de ciclo longo (a cada 90 d), 150 dias sem comprar: ainda "atrasado", não "perdido"
    cada_90 = [hoje - timedelta(days=d) for d in (510, 420, 330, 240, 150)]
    assert pedido.situacao_radar(cada_90, hoje, 60)[0] == 'ativo'      # 150 / 90 < 2
    # sem ritmo (1 compra): a janela faz o papel do ciclo
    assert pedido.situacao_radar([hoje - timedelta(days=40)], hoje, 60)[0] == 'ativo'
    assert pedido.situacao_radar([hoje - timedelta(days=100)], hoje, 60)[0] == 'atrasado'
    assert pedido.situacao_radar([hoje - timedelta(days=130)], hoje, 60)[0] == 'parou'
    # compra "no futuro" (pedido do app depois da última venda carregada) não dá dias negativos
    assert pedido.situacao_radar([hoje + timedelta(days=5)], hoje, 60) == ('ativo', 0, None)
