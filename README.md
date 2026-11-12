# Sollis — plataforma comercial

Plataforma web de gestão comercial, força de vendas e CRM da Sollis, complementar ao ERP Athenas.
Feita pela JOGA Soluções Empresariais.

## Origem

Começou em 12/11/2026 como cópia do app Comercial do JOGA Analytics (repositório `multpelhtlm`,
commit `18067d9`). Na cópia ficaram só o Comercial e o que ele usa. Saíram:

- o módulo Compras / Gestão de Estoque;
- Metas e Performance;
- o agente de IA;
- a base de demonstração da Multpel e a documentação dela.

A lógica pura (`rfm.py`, `recuperacao.py`, `plano_cliente.py`, `curva_abc.py`, `cohort.py`,
`positivacao.py`, `cobertura.py`, `evolucao_carteira.py`, `potencial.py`,
`performance_comercial.py`) ficou **sem alteração**. Assim, uma correção feita num repositório
pode ser copiada para o outro.

## Telas

| Tela | Rota |
|---|---|
| Dashboard | `/` |
| Carteira (com próximo pedido e plano por cliente) | `/carteira` |
| Vendedores e cockpit do vendedor | `/vendedores`, `/vendedor/<cod>` |
| Categorias, Curva ABC, Mix, Radar | `/categorias`, `/abc`, `/mix`, `/radar` |
| Tendências (cohort) | `/tendencias` |
| Gerencial (cobertura da carteira) | `/gerencial` |
| Recuperação | `/recuperacao` |
| Evolução da carteira | `/evolucao` |
| Administração e uso | `/admin`, `/uso` |

## Dados

O app lê um banco Postgres **analítico** no formato das tabelas do Winthor (`faturamento_vendas`,
`pcclient`, `pcprodut`, `pcusuari`…). O formato está em `_seed_demo/schema.sql`. A carga do
Athenas preenche essas tabelas, e o `provider_sql.py` lê delas.

O caminho Power BI (DAX) herdado do Multpel continua no código, **dormente**. Com
`DATA_SOURCE=postgres`, que é o padrão, nenhuma consulta chega a um Power BI: o `execute_dax`
recusa. Ele vai saindo rota a rota, conforme cada tela for adaptada ao Athenas.

## Rodar local

```
cp .env.example .env            # preencher DB_* e ANALYTICS_DB_NAME
python -X utf8 init_db.py       # cria as tabelas do app e o admin
python -X utf8 server.py        # http://localhost:5000
```

Sem uma carga do Athenas, aponte `ANALYTICS_DB_NAME` para uma base sintética no mesmo formato.
**Nunca use dado real de cliente neste repositório: ele é público.**

## Testes

```
python -X utf8 -m pytest -q
```

O `tests/conftest.py` fixa o ambiente dos testes (`DATA_SOURCE=powerbi`, `MODULOS=comercial`).
A maior parte da suíte exercita a lógica pelo DAX simulado (`mock_dax`), e os testes do modo
Postgres ligam esse modo explicitamente. Os testes usam um Postgres real para os usuários
temporários: o do `.env`.

## Próximos passos

1. Carga do Athenas para o banco analítico: notas, itens do XML, clientes e produtos.
2. Pedido no celular, com o ciclo A faturar → Faturado.
3. Conciliação do pedido com a nota fiscal.
4. Duas empresas como dimensão em filtros, consolidação e permissão.
