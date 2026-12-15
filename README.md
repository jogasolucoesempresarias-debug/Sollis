# Sollis — plataforma comercial

Plataforma web de gestão comercial, força de vendas e CRM da Sollis, complementar ao ERP **Athenas**.
O Athenas continua emitindo as notas fiscais. A plataforma organiza a carteira, diz a cada vendedor
quem atender, recebe o pedido do celular, leva o pedido até o faturamento e mostra à diretoria o
comercial das duas empresas, por vendedor, cliente e produto.

Desenvolvida pela JOGA Soluções Empresariais. Marca na tela: **JOGA Analytics** (web) e **JOGA Vendas** (app).

> **Repositório público.** Nunca commitar `.env`, senha, token, planilha ou qualquer dado real de
> cliente, nem em teste, fixture ou print. Dado real vive só nos bancos do servidor e na pasta de dados
> da implantação (fora do repositório). Antes de cada push: varrer o diff atrás de nome, CNPJ, e-mail e valor.

---

## Sumário

1. [Estado atual](#1-estado-atual)
2. [Telas](#2-telas)
3. [App do vendedor](#3-app-do-vendedor)
4. [Ciclo do pedido](#4-ciclo-do-pedido)
5. [Cliente novo: plataforma ↔ ERP](#5-cliente-novo-plataforma--erp)
6. [Preços, condições e registro de alterações](#6-preços-condições-e-registro-de-alterações)
7. [Arquitetura](#7-arquitetura)
8. [Dados](#8-dados)
9. [Cargas](#9-cargas)
10. [Perfis de acesso](#10-perfis-de-acesso)
11. [Rodar local](#11-rodar-local)
12. [Variáveis de ambiente](#12-variáveis-de-ambiente)
13. [Testes](#13-testes)
14. [Deploy](#14-deploy)
15. [Herança do JOGA Analytics](#15-herança-do-joga-analytics)
16. [Próximos passos](#16-próximos-passos)

---

## 1. Estado atual

Pronto e testado em ambiente local (dezembro/2026), ainda **não publicado** no servidor:

- análises comerciais com a **venda das notas do ERP Athenas** (desde 11/12/2026; antes vinha da planilha "Controle de Vendas"),
  o dono de cada cliente e a divisão de cada produto (vieram da planilha e ficam no banco) e o cadastro do Athenas;
- carga do Athenas a partir de uma **cópia** do banco Firebird (notas, itens, clientes, produtos), com
  vínculo aos códigos da plataforma e sincronia do cliente novo;
- app do vendedor (PWA) com pedido, fila sem sinal, edição/cancelamento, cadastro pelo CNPJ e **plano de ação** do cliente (o mesmo do painel: "+ Plano" na lista de hoje, em Clientes e na ficha; precisa de sinal para gravar);
- fila do faturamento com o ciclo completo do pedido;
- cadastro de clientes editável, preços e condições comerciais editáveis, tudo com registro;
- metas por produto.

Sem integração de **escrita** no Athenas: a nota e o cadastro continuam sendo lançados lá à mão; a
plataforma garante que nada seja redigitado e que tudo se ligue sozinho na leitura seguinte.

## 2. Telas

Menu **lateral** em grupos (Vendas · Análises · Operação · Administração), recolhível (a escolha fica no navegador)
e em faixa de ícones em tela estreita — fonte única em `static/joga-header.js` (`GRUPOS`). Vendedor não vê
Vendedores nem Operação; o grupo Administração só aparece para admin.

**Período:** Dashboard, Vendedores, Cockpit e Pedidos têm seletor de período (`static/periodo.js`: mês atual,
mês anterior, 3/6/12 meses, ano, ano anterior, intervalo). A comparação é com o mesmo período do ano anterior;
nos gráficos mês a mês, a linha tracejada é o mesmo mês do ano anterior e `*` marca o mês em andamento.

**Filtros com lista** (campo + `datalist`, ex.: vendedor da Carteira): escolher na lista aplica na hora e tocar no
campo mostra a lista inteira (`static/joga-header.js`, vale para toda tela). Antes, no tablet, nada acontecia até
sair do campo. **Tablet:** gráfico em grid encolhe junto com a tela (`static/tema.css`) — girar de retrato para
paisagem não deixa mais a fileira de gráficos para fora da tela.

| Tela | Rota | Para que serve |
|---|---|---|
| Dashboard | `/` | Venda, clientes positivados, ticket, mix (produtos por cliente), clientes novos **no período escolhido**; venda mês a mês com o ano anterior, crescimento contra o mesmo período do ano anterior (receita, clientes, mix = pares cliente × produto — segue o período), maiores departamentos, vendedores e clientes |
| Pedidos | `/pedidos` | Pedidos tirados no app (ou pelo botão "Novo pedido"): quanto entrou, faturado, em aberto, aguardando autorização de preço, cancelados, tempo até faturar, semana a semana, por vendedor, produtos mais pedidos e a lista (abre no Faturamento). Período pela data do pedido; vendedor vê só os dele |
| Carteira | `/carteira` | Carteira por RFM (clientes com compra em 24 meses e, ao lado, quantos compraram em 12 — a base do Gerencial), ficha do cliente, **quem atender hoje** (pelo ciclo de recompra, com o vendedor na lista, no CSV e no PDF) e plano por cliente (CRM leve). Pedido do app mais novo que a última nota da base aparece na linha ("🧾 faturado no app" / "🛒 pedido no app"): a venda só entra nos números depois da carga da madrugada |
| Metas | `/metas` | Abas **Venda · Clientes · Mix** (o painel de Metas da Multpel): meta do mês por vendedor **e por empresa** (Sollis, Active; com as duas na tela, a soma) em venda (R$), clientes positivados e mix de produtos, com medidor, realizado, falta, falta por dia útil, projeção, venda por dia e tabela por vendedor com total; editor só admin (✏️ Editar metas) com sugestão pelo histórico (média de 3 meses ou mesmo mês do ano anterior, + crescimento) e cópia do mês anterior. Rentabilidade fica de fora (base sem custo). Clientes e mix contam distinto: o total não é a soma das linhas. Aba **Por produto**: meta em quantidade por produto: realizado, % atingido, projeção por dias úteis, falta por dia; empresa e por vendedor. A meta de cada vendedor é a da tabela de preços ou a ajustada no mês em **Equipe e metas**; na visão da empresa, a soma das metas de quem recebe meta. Dupla não tem meta: a venda da carteira compartilhada conta para quem tirou o pedido no app (NF do pedido faturado); sem pedido do app, fica na dupla |
| Faturamento | `/faturamento` | Fila dos pedidos do app: faturar (total/parcial), cancelar, cadastro do cliente novo para o ERP, histórico |
| Cadastros | `/cadastros` | Cadastro de clientes (ERP + correções), clientes novos do app × ERP, divergências, "a atualizar no Athenas" |
| Vendedores | `/vendedores` | Ranking e indicadores no período escolhido e clientes positivados mês a mês **dos vendedores filtrados**; lista de vendedores no filtro — com um só, o gráfico vira a venda dele mês a mês; **PDF** com o que está na tela (`/api/vendedores/pdf`); aba **Por divisão** (`#divisao`): a mesma venda aberta por divisão, com total e %, clique no valor abre os clientes, PDF próprio (`/api/vendedores/divisoes`); cockpit individual em `/vendedor/<cod>` (venda e positivação mês a mês com o ano anterior) |
| Categorias | `/categorias` | Venda por departamento, com os clientes de cada um |
| Curva ABC | `/abc` | ABC de produtos e clientes; o maior item do escopo é sempre A (com um cliente filtrado, a curva é a das compras dele). Clique no produto: venda mensal, quem vende e os **10 maiores clientes** do item |
| Mix | `/mix` | Clientes que deixaram de comprar uma categoria |
| Radar | `/radar` | Produto × cliente pelo **ciclo de cada cliente**: Comprando (dentro do ritmo dele), Atrasado (passou de 2× o intervalo de compra) e Parou (3× ou mais). Sem ritmo conhecido, a régua é a janela da tela (≤ janela, ≤ 2× janela). Mesma régua do app e da Carteira (`pedido.situacao_radar`) |
| Tendências | `/tendencias` | Cohort de clientes por mês de aquisição |
| Gerencial | `/gerencial` | Cobertura da carteira por vendedor; faixas de recência com total e o "em dia" (0–30) como parte do total |
| Recuperação | `/recuperacao` | Carteira em risco × recuperada |
| Tratativas | `/tratativas` | Histórico do plano de ação para o líder (igual à Multpel): constância por pessoa, conversão em 15 dias por faixa de recência, retornos e transferências pendentes, linha do tempo do cliente (`tratativas.py`) |
| Evolução | `/evolucao` | Evolução mensal da carteira, antes × depois do uso |
| Equipe e metas | `/admin/equipe` | **Só admin.** Cadastrar vendedor novo, desativar quem saiu (com a carteira indo para quem entrou e o login bloqueado), tirar da meta; lançar a meta do mês por vendedor e produto |
| Preços e condições | `/admin/comercial` | **Só admin.** Preços de todos os produtos, condições de pagamento, regras comerciais, **limite de comissão** e registro |
| Registro | `/registro` | **Só admin.** Quem mexeu em quê (ver §9) |
| Uso | `/uso` | Quem está usando (fora do menu de propósito, só admin) |
| Administração | `/admin` | Usuários, perfis, relatórios por e-mail |

Base **sem custo** (`SEM_CUSTO=1`): lucro e margem não aparecem em lugar nenhum (colunas, cartões,
séries de gráfico, textos) — sem custo confiável eles seriam iguais à venda. Ranking por venda.

## 3. App do vendedor

App instalável no celular (`/vendas/`, PWA, nome em `APP_VENDAS_NOME`), com a paleta da plataforma
(tokens de `static/tema.css`). Funciona sem sinal (casca no service worker, dados no aparelho, fila de envio).
Pedido enviado sem sinal fica na fila do aparelho: bolinha com a quantidade na aba Pedidos (vermelha se
o servidor recusou algum), faixa na tela Hoje e aviso "✓ Pedido de … enviado" quando sobe (tenta ao voltar
o sinal e a cada minuto).

**Ligar / WhatsApp** (`cadastro.contato`): telefones limpos no servidor. Tira 55, zero e código de
operadora; celular antigo de 10 dígitos ganha o 9; número sem DDD pega o DDD de outro telefone do
cliente. WhatsApp = campo WhatsApp do cadastro (pode ser fixo, WhatsApp Business); sem ele, o primeiro
celular. Telefone fixo não vira WhatsApp: o botão vira "Cadastrar WhatsApp" (abre o cadastro).

- **Hoje:** quem atender (no ponto de compra), retornos agendados, pedidos em andamento, vendido no mês.
- **Clientes:** busca por nome, CNPJ, telefone ou cidade.
- **Ficha:** ritmo de compra, cadastro do ERP (ligar, WhatsApp, e-mail, endereço), **no ponto de repor**,
  o que costuma comprar, o que parou; "Editar cadastro".
- **Pedido:** busca de produto, sugeridos (no ponto primeiro, com a última quantidade), varejo × atacado,
  preço editável (desconto sobre a tabela em destaque), condição de pagamento com desconto, IPI, aviso de
  desconto acima do limite e de pedido mínimo, rascunho automático.
- **Cliente novo:** digita o CNPJ e o cadastro vem da Receita (BrasilAPI, ReceitaWS de reserva — só CNPJ,
  nunca CPF); avisa se já é cliente ou se já tem pré-cadastro em aberto.

**Ritmo e sugestão** (`rfm.py`, `pedido.py`): notas a até 3 dias uma da outra contam como uma reposição;
ritmo do produto = mediana do último ano (mínimo 3 reposições, senão "esporádico"); situação pela mesma
régua da Carteira (dias ÷ ritmo: <1 no prazo · 1–2 no ponto · 2–3 atrasado · ≥3 parou). Produto já
pedido no app não volta a ser sugerido; cliente com pedido em aberto sai do "atender hoje".

**PDF do pedido** (`pdf_pedido.py`): logo e dados da empresa que fatura (razão social, CNPJ, endereço,
contatos), cliente com documento/endereço/contato (cadastro final, ou o pré-cadastro do cliente novo),
condições, itens, totais, observação e aceite; "sem valor fiscal" no rodapé. No celular o botão
**compartilha** (WhatsApp etc.); no computador **baixa** o arquivo. Os dados e o logo de cada empresa vêm
de `marca/empresas.json` + imagem (pasta **fora do git**, `MARCA_DIR`); sem ela o PDF sai só com o nome.

**O preço é sempre recalculado no servidor** (`pedido.calcular`). O vendedor só vê e só pede para a
própria carteira. O `uuid` do pedido impede duplicar no reenvio da fila.

## 4. Ciclo do pedido

| Situação | Vendedor (app) | Faturamento (web) |
|---|---|---|
| A faturar | edita, cancela (motivo) | inicia o faturamento, fatura, cancela |
| Em faturamento | só **pede alteração** | fatura ou devolve para a fila |
| Faturado parcial | pede alteração | **fatura o restante** (nova NF, soma às anteriores) ou cancela o faturamento |
| Faturado | pede alteração | **cancela o faturamento** (NF cancelada, motivo obrigatório): volta para A faturar |
| Cancelado | consulta | reativa |

- Toda ação vira evento no histórico (`pedido_evento`); o pedido de alteração fica marcado na fila até
  ser resolvido.
- **Concorrência:** toda ação do faturamento leva a versão do pedido aberto (`atualizado_em`). Se o pedido
  mudou depois, o servidor recusa (409) e a tela recarrega com aviso; a gaveta confere a cada 20 s.
- A fila **sugere a nota do Athenas** do mesmo cliente emitida a partir do dia do pedido.

## 5. Cliente novo: plataforma ↔ ERP

`sincronia_clientes.py` — chave **CNPJ/CPF**:

1. Pedido de cliente novo cria um **pré-cadastro** (um por documento em aberto).
2. A gaveta do faturamento mostra os dados prontos para copiar no cadastro do Athenas.
3. Na carga do Athenas (e no botão "Verificar no ERP agora", em Cadastros), achou o documento no ERP:
   o cliente entra na base com código fixo (`codigo_map` `doc:<documento>`, `cliente_extra` sobrevive à
   recarga da planilha), o vendedor do pré-cadastro vira dono na carteira e os pedidos se ligam a ele.
4. **Divergências** vendedor × ERP ficam para decisão ("fica o ERP" / "usar o do vendedor").
5. Correção feita na plataforma vira item **"a atualizar no Athenas"**; quando o ERP fica igual, sai sozinha.

O cadastro editável (`cadastro.py`) guarda as correções **por cima** do ERP (`cliente_cadastro`), com
histórico por campo (`cliente_cadastro_hist`); a carga noturna não apaga correção.

## 6. Preços, condições e registro de alterações

`comercial_admin.py`, tela `/admin/comercial` (só admin):

- **Preços:** todos os produtos (tabela + cadastro de vendas): varejo, atacado, IPI, meta, grupo,
  situação; inclusão de produto fora da tabela. O app passa a usar na hora.
- **Condições de pagamento:** cadastráveis, cada uma com desconto próprio (o "à vista" é uma delas).
- **Regras:** atacado (quantidade mínima, unidade, % de referência), desconto máximo do vendedor
  (acima, o pedido chega marcado na fila) e pedido mínimo.
- **Registro (`alteracao_log`):** toda alteração com quem, quando, antes → depois e motivo.

## 7. Arquitetura

```
navegador ── HTML por tela + static/*.js (joga-header.js: cabeçalho, menu, base sem custo)
   │          vendas/app.html (PWA do vendedor)
   ▼
server.py (Flask) ── rotas /api/*, login, RBAC, cache, agendador
   │   ├── módulos puros: rfm, recuperacao, plano_cliente, curva_abc, cohort, positivacao,
   │   │   cobertura, evolucao_carteira, potencial, performance_comercial, metas
   │   ├── pedido.py (cálculo + ciclo), cadastro.py, comercial_admin.py, sincronia_clientes.py
   │   └── provider_sql.py ── lê o banco ANALÍTICO
   ├── Postgres do APP (DB_*) ── usuários, pedidos, cadastro corrigido, preços, condições, registros
   ├── Postgres ANALÍTICO (ANALYTICS_DB_*) ── vendas, clientes, produtos, tabelas athenas_*
   └── Redis ── cache (sem ele funciona, mais devagar)
carga/ ── planilha_vendas.py, tabela_precos.py, athenas.py (fora do processo web)
```

## 8. Dados

**Banco analítico** (formato Winthor, `_seed_demo/schema.sql`): `faturamento_vendas` (uma linha por
item de nota), `pcclient`, `pcusuari`, `pcprodut`, `pcdepto`… Regras: `codoper='S'` é venda; nota
cancelada fica fora; use `numtransvenda` nos joins, não `numnota`. "Hoje" = última `dtsaida`
(`ANALYTICS_HOJE` força uma data).

**Tabelas do Athenas** (gravadas por `carga/athenas.py`): `athenas_nota` (venda sim/não pela régua de
tipos de movimento), `athenas_item`, `athenas_cliente`, `athenas_produto`, `athenas_carga`; mais
`cliente_extra` e `codigo_map` (códigos estáveis).

**Banco do app:** `pedido`, `pedido_item`, `pedido_evento`, `preco_tabela`, `cliente_cadastro(_hist)`,
`cliente_pre_cadastro`, `condicao_comercial`, `parametro_comercial`, `alteracao_log`, além das
tabelas herdadas (`multpel_users`, `multpel_log`, `multpel_config`…). Todas criadas pelo próprio app
(`CREATE TABLE IF NOT EXISTS`) ou pelo `init_db.py`.

## 9. Cargas

Arquivos de dado e regras ficam **fora do repositório**.

| Carga | Comando | O que faz |
|---|---|---|
| Planilha de vendas | `python -I -X utf8 carga/planilha_vendas.py <planilha.xlsx> <de_para.json> [--aplicar]` | Regrava a base de vendas; linha sem vendedor vai para o dono do cliente (ou `vendedor_sem_dono` das regras) |

Regras do vendedor no `de_para.json` (fora do git):
- `vendedor`: apelidos, resolvidos em cadeia e por parte do nome da dupla, por exemplo `{"fulano": "Beltrano"}` quando
  o Beltrano assume a carteira do Fulano. Uma dupla "Fulano/Ciclano" vira "Beltrano/Ciclano".
- `regua_vendedor`: `"carteira"` faz toda venda do cliente ir para o **dono atual** (aba "Clientes por
  Vendedor"; cliente fora da aba fica com quem mais vendeu para ele); `"linha"` usa o vendedor de cada linha.
  Com a planilha calculando o vendedor por PROCV na aba (dono da carteira), use `"carteira"`: assim o
  histórico anterior fica na mesma régua e a comparação por vendedor entre anos vale.
- `unidade_produto`: unidade forçada por produto quando a planilha lança errado, por exemplo `{"nome do produto": "un"}`.
- `nao_venda`: produtos que não são venda (remessa, retorno, estorno… e bem do ativo vendido pela empresa, como
  um veículo lançado na planilha). As linhas ficam só em `planilha_origem`, com o motivo — fora de venda,
  clientes, Radar e metas.
- **Dupla** ("A/B" na aba): carteira compartilhada. Os dois vendedores veem os clientes no app (marcados
  "compartilhado com…"), cada um tira pedido em nome próprio, e nas análises a dupla é uma linha própria
  (sem contar a venda duas vezes).
| Tabela de preços | `python -I -X utf8 carga/tabela_precos.py <precos.json> [--aplicar]` | Carga da `preco_tabela` pelo mesmo caminho da tela (só o que mudou, com registro "Carga da tabela de preços"); código local de produto sem venda é estável; não desativa nada |
| Athenas — exportar | `python -I -X utf8 carga/athenas.py exportar <copia.fdb> <empresa> <pasta>` | Lê a **cópia** do banco com o isql do Firebird 5 (contêiner) |
| Athenas — exportar direto | `python -I -X utf8 carga/athenas.py exportar-direto <host/porta:banco> <empresa> <pasta>` | Lê o banco **em uso** pela rede (`FB_USUARIO`/`FB_SENHA` de um usuário de leitura; `FB_REDE` = rede do contêiner da VPN), sempre em transação somente leitura e numa foto só. Menos de 1 min (a cópia do arquivo leva horas). Leitura cortada é recusada. No servidor roda de hora em hora no expediente (`carga_direta.sh`); a cópia da noite fica de reserva |
| Athenas — vender | `python -I -X utf8 carga/athenas.py vender` | Refaz vínculo, venda e regras com o que já está em `athenas_*` |
| Athenas — carregar | `python -I -X utf8 carga/athenas.py carregar <pasta> <regras.json> [--aplicar]` | Grava `athenas_*`, preenche cidade/UF/telefone dos clientes, roda a sincronia do cliente novo e **refaz a venda das análises pelas notas do ERP** (`VENDAS_FONTE=planilha` desliga) |
| Conferência da noite | `python -I -X utf8 carga/verificar_noite.py` | Só lê: OK/ALERTA — a carga do Athenas rodou (≤ 30 h), a venda veio do ERP e até que dia, últimos 7 dias por empresa, notas fora, produtos/clientes novos esperando o admin, regras aplicadas. No servidor: `sudo docker exec $(sudo docker ps -q -f name=sollis_sollis-app \| head -1) python -I -X utf8 /app/carga/verificar_noite.py` |
| Conferência ERP × planilha | `python -I -X utf8 carga/conciliar_vendas_erp.py <saida.xlsx>` | Nota a nota até o último dia da planilha: resumo por mês, diferenças, notas sem número, clientes/produtos novos. O Excel tem dado do cliente (não versionar) |

### Venda pelo ERP (11/12/2026)

`athenas.vendas_do_erp` regrava `faturamento_vendas` com as notas do Athenas: **venda** (tipos de movimento de
`athenas_regras.json`), **não cancelada** e **emitida** (sem número = rascunho/rejeitada, várias são cópia de uma nota
emitida; ficam fora e aparecem no resumo), desde 01/2025. Cliente e produto vêm do vínculo da carga (notas em comum com a
planilha, CNPJ — gravado em `codigo_map` como `doc:<cnpj>` para valer quando a planilha sair); vendedor = **dono do
cliente** (régua da carteira, com as trocas da plataforma); divisão = a do **produto** (o grupo do Athenas é vazio ou
numérico). Cliente que só o ERP tem ganha código (`cliente_extra`, dono = Sede até o admin trocar em Cadastros); produto
que só o ERP tem ganha código (`produto_extra`) e fica em "A CLASSIFICAR" até o admin escolher a divisão em Cadastros.
Serviço faturado com o nome do mês ("Serviço de tratamento… 05/2025", "Locação de mão de obra…") vai para "Serviços".
**Serviço com NFS-e da prefeitura** (13/12/2026): a nota não passa pelo Athenas. O vendedor tira o pedido normal no app
(produto da divisão SERVICES), o faturamento digita o número da NFS-e e finaliza; na carga da noite esse pedido
faturado vira venda (preço × quantidade faturada, desconto à vista rateado, data do faturamento, dono da carteira).
Se a mesma nota também estiver no Athenas (empresa + número + ano), vale a do ERP — não conta duas vezes.
Diferenças conhecidas da planilha: variantes que só a planilha separava (o sufixo "Tq") não existem no ERP — viram o
produto único; notas de serviço emitidas fora do Athenas não entram.

### Regras do cliente (Cadastros, só admin)

Na ficha do cliente: **Empresa do grupo** (venda para ele é transferência entre Sollis e Active: as linhas saem para
`faturamento_vendas_interna` e o cliente some de todas as análises; a lista fica no topo de Cadastros para desfazer) e
**Vendedor por linha de produto** (a venda de uma divisão vai para outro vendedor; o dono não muda). Vale na hora, é
reaplicado depois de toda carga e da troca de dono (`regras_cliente.py`), e fica no Registro (área Vendedor).

Sem `--aplicar` cada carga só mostra o relatório. A cópia do banco (de madrugada, com checagem de que
o arquivo não mudou durante a cópia e `gfix`) é feita fora daqui.

### Filtro de empresa (Sollis × Active)

Seletor **Empresa: Ambas · Sollis · Active** no cabeçalho de todas as telas de análise (aparece quando a
tabela `empresa` da base tem mais de uma). A escolha fica no cookie `empresa` e vale para toda consulta
de leitura, inclusive exportações.

- **Como filtra:** a conexão analítica abre com `search_path = empresa_<n>, public`. Em `empresa_<n>`
  ficam **views** de `faturamento_vendas` e das devoluções (por `codfilial`) e de `pcclient` (cliente
  que comprou daquela empresa; cliente sem compra aparece nas duas). Nenhuma consulta precisou mudar.
  As views são recriadas uma vez por processo (`provider_sql.garantir_views_empresa`). **O usuário do
  banco analítico precisa poder criar schema** (ou crie `empresa_1`/`empresa_2` antes).
- **Cache:** a chave do Redis ganha `emp<n>:` (`_cache_ns`).
- **Não vale** no app do vendedor (cabeçalho `X-App: vendas`), nas telas de operação (Faturamento,
  Cadastros, Admin, Preços) nem em gravações (só GET).
- Conferido: em cada tela, Sollis + Active = Ambas. Cliente que compra das duas conta nas duas.

### Troca de vendedor (dono da carteira)

Na tela **Cadastros**, o **admin** troca o vendedor de um cliente (`carteira_dono.py`). A troca fica no banco
do app (`cliente_vendedor` + `cliente_vendedor_hist`) e vale na hora: `pcclient.codusur1` e, com a régua
"carteira" (`carga_parametro.regua_vendedor`), todas as vendas do cliente. As cargas reaplicam a troca; só a
carga da **planilha** a derruba, quando a aba "Clientes por Vendedor" já tiver o mesmo vendedor. O cache de
dados ganha uma nova geração (`multpel:cache:geracao`), para um cálculo em andamento não regravar o dado velho.

### Equipe e metas (`equipe.py`, tela `/admin/equipe`)

Os vendedores vêm da planilha (a carga regrava `pcusuari` inteira); o que é decidido na tela fica no banco do
app e a carga da planilha **reaplica** (antes das trocas de vendedor):

- **Desativar** → `pcusuari.bloqueio = 'S'`, o sinal que o painel já usa para "fora do time": sai do ranking, da
  positivação, das metas e da lista de quem pode receber carteira. Na mesma ação, a carteira pode ir para quem
  entrou no lugar (troca de vendedor de cada cliente, com histórico — `carteira_dono.py`) e o login dele é
  desativado. Usuário desativado **perde a sessão aberta na hora** (painel e app), não só no próximo login.
- **Meta** desmarcado → continua ativo, sem meta (gerente, escritório). Dupla não tem meta (os membros têm).
- **Vendedor novo** → código na hora (próximo número), gravado no `codigo_map` pelo nome normalizado: quando a
  planilha trouxer o **mesmo nome**, a carga usa o mesmo código.
- **Metas do mês** (`meta_mensal`): grade produto × vendedor. Célula vazia = meta padrão da tabela de preços;
  número = ajuste daquele vendedor no mês; `0` = sem meta no produto. "Copiar ajustes do mês anterior".
  Histórico em `meta_mensal_hist`; equipe em `vendedor_cadastro_hist` (os dois entram no Registro).

### Metas por indicador (`/metas`, abas Venda · Clientes · Mix)

Meta do mês por vendedor **e por empresa** em `meta_indicador` (chave `anomes, codusur, codfilial`; banco do app;
vazio ou 0 = sem meta), histórico em `meta_indicador_hist` (aparece no Registro, área "Metas do mês", com a empresa).
O painel segue o filtro de empresa: uma empresa → a meta e o realizado dela; as duas → a **soma** (clientes e mix
também: cliente que compra das duas conta nas duas, a mesma régua na meta e no realizado). O editor tem uma aba por
empresa e salva as duas juntas; a sugestão sai do histórico do vendedor NAQUELA empresa. `codfilial = 0` = meta
lançada antes de 09/12/2026, sem empresa: entra só na soma, o editor mostra e a troca ao salvar o mês. Quem recebe meta e a venda da dupla seguem a
mesma régua das metas por produto (`_universo_meta`, nota do pedido do app). Realizado = notas do mês na base de
vendas; projeção = realizado ÷ dias úteis decorridos × dias úteis do mês (`metas.py`). Rotas: `/api/metas/indicadores`
(painel; vendedor vê só o dele), `/api/admin/metas/indicadores` (GET editor, PUT salvar) e `.../sugestao`.

### Limite de comissão (preço mínimo)

A coluna "Limite" da tabela de preços (`preco_tabela.col_extra`) é o preço mínimo: abaixo dele o vendedor perde
parte da comissão e precisa de autorização. O app avisa no item e no envio; o pedido chega à fila marcado
**aguardando autorização** (`pedido.autorizacao = 'pendente'`) e só pode ser faturado depois que o admin clicar
"Autorizar preço" (`/api/faturamento/pedidos/<id>/autorizar`), com evento no histórico do pedido.

### Registro (quem mexeu em quê)

Página **Registro** (`/registro`, só admin), que junta numa lista só:
- preços, condições e regras (`alteracao_log`);
- usuários, campo a campo: criação, edição, senha redefinida (sem o valor), desativação e desbloqueio;
- cadastro dos clientes (`cliente_cadastro_hist`) e vendedor do cliente (`cliente_vendedor_hist`);
- equipe de vendas (`vendedor_cadastro_hist`) e metas do mês (`meta_mensal_hist`, antes → depois);
- eventos dos pedidos (`pedido_evento`) e contatos/retornos registrados (`cliente_plano`);
- **Ações no sistema** (`registro_acao`): toda gravação (POST/PUT/PATCH/DELETE), inclusive do app do vendedor,
  com quem, quando, rota, resultado e o que foi enviado. Senha, token e afins aparecem como `***`;
- **Acessos**: entradas no sistema e tentativas erradas.

Filtros por área, período e texto, mais exportação CSV.

## 10. Perfis de acesso

| Perfil | Vê / faz |
|---|---|
| `admin` | Tudo, mais Administração, Uso, Registro, **Equipe e metas** e **Preços e condições**; autoriza preço abaixo do limite |
| `supervisor` | Os times dele; opera a fila do faturamento e edita cadastros |
| `vendedor` | Só a própria carteira (app); edita/cancela o próprio pedido enquanto A faturar |
| `viewer` | Leitura da empresa inteira |

O escopo é aplicado no servidor em todas as consultas. A tela só esconde o que o servidor já filtrou.

## 11. Rodar local

Requisitos: Python 3.13, Postgres e, de preferência, Redis.

```bash
python -m venv .venv && .venv/Scripts/activate      # Linux/Mac: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                                # preencher DB_* e ANALYTICS_DB_NAME
python -X utf8 init_db.py                           # tabelas do app e o admin
python -X utf8 server.py                            # http://localhost:5000
```

- No Windows sem Redis, cada operação de cache espera ~2 s pela conexão recusada: suba um Redis ou um
  `fakeredis.TcpFakeServer` e aponte `REDIS_PORT`.
- Em desenvolvimento, `CRON_HABILITADO=false` (com `true` os relatórios saem por e-mail de verdade).

## 12. Variáveis de ambiente

| Variável | Padrão | Uso |
|---|---|---|
| `SECRET_KEY` | — | **Obrigatória em produção.** Assina a sessão |
| `FLASK_ENV` | — | `production` sobe com Waitress |
| `PORT` | `5000` | Porta HTTP |
| `DATA_SOURCE` | `postgres` | Não mudar (seção 15) |
| `DB_*` | — | Postgres do app |
| `ANALYTICS_DB_*` | os do `DB_*` | Postgres analítico. **Definir sempre `ANALYTICS_DB_NAME`** |
| `ANALYTICS_HOJE` | última venda | Data de referência |
| `REDIS_HOST` `REDIS_PORT` | `localhost` `6379` | Cache |
| `RESEND_API_KEY` `RESEND_FROM` | — | E-mail |
| `CRON_HABILITADO` | `false` | Envio automático de relatórios |
| `APP_VENDAS_NOME` | `JOGA Vendas` | Nome do app do vendedor |
| `SEM_CUSTO` | `1` | Base sem custo: esconde lucro/margem/R$ por kg |
| `SEM_FORNECEDOR` | `1` | Fabricante: esconde o filtro e a coluna Fornecedor (repetia o departamento) |
| `VENDEDORES_TECNICOS` | vazio | Códigos que não são vendedor (lista separada por vírgula) |
| `ABC_MIN_PRODUTOS` `ABC_MIN_VENDA` | `10` `20000` | Piso de amostra da Curva ABC (abaixo, a tela avisa) |
| `MARCA_DIR` | `app/marca` | Pasta (fora do git) com `empresas.json` e o logo para o PDF do pedido. No contêiner, montar como volume |
| `METAS_ESCOPO` | `vendedor` | A meta da tabela é por vendedor (`vendedor`) ou da empresa (`empresa`) |

## 13. Testes

```bash
python -X utf8 -m pytest -q
```

- O `tests/conftest.py` fixa o ambiente antes de importar o app (`DATA_SOURCE`, base sintética
  `joga_demo`, `SEM_CUSTO=0`, `VENDEDORES_TECNICOS`, piso da ABC de distribuidor) — a base sintética
  veio da origem e **tem** custo.
- Os testes usam o Postgres do app do `.env` para criar e apagar dados temporários; o teste da sincronia
  cria e apaga um banco analítico próprio. **Nunca rode a suíte contra produção.**
- Testes próprios da Sollis: `test_pedido_calculo`, `test_faturamento_fila`, `test_cadastro`,
  `test_vendas_cnpj`, `test_comercial_admin`, `test_sincronia_clientes`, além de `test_rfm`.
- **Falhas herdadas da origem** (falham igual no commit inicial; dependem da data/base sintética):
  `test_radar_board_export_csv_ordena_e_nomeia`, `test_supervisor_ve_apenas_suas_areas`,
  `test_mix_abandonado_filtra_dias`, `test_tendencias_cohort_estrutura` e, depois da meia-noite,
  `test_lista_traz_ultimo_acesso_e_contagens`.

## 14. Deploy

- **Imagem:** push na `main` → GitHub Actions publica `ghcr.io/jogasolucoesempresarias-debug/sollis:latest`
  (`feat/**` → `:teste`). O `Dockerfile` sobe com Waitress na 5000, usuário sem root, healthcheck `/health`.
- **Stack de produção** (app, Postgres do app, banco analítico, Redis) e **carga noturna do Athenas**
  (cópia do banco pela VPN, exportar, carregar) ainda vão ser montadas no servidor da JOGA.
- Depois de mudança de schema, rodar o `init_db.py` no container (idempotente).

## 15. Herança do JOGA Analytics

- **Caminho Power BI (DAX) dormente.** Com `DATA_SOURCE=postgres`, o `execute_dax` recusa qualquer
  consulta. Sai rota a rota.
- **Nomes internos** `multpel_*` e prefixo de cache `multpel:` ficam (renomear exige migração).
- **Áreas e portal:** com uma área só, o login vai direto e o "Portal de entrada" some do menu.
- A lógica pura (seção 7) segue igual à origem, salvo o ciclo do cliente (`rfm.ciclo_pessoal` junta
  notas a até 3 dias) e os parâmetros por `.env`.

## 16. Próximos passos

1. **Servidor:** stack de produção + carga noturna do Athenas (cópia do banco de madrugada ou leitura
   direta com usuário só de leitura no Firebird, se liberado).
2. **Base das análises:** ~~trocar a planilha pelo Athenas~~ feito em 11/12/2026 (venda pelo ERP). A planilha não é mais
   necessária: o dono de cada cliente, os vendedores e as divisões já estão na base e mudam pela plataforma (Cadastros,
   Equipe e metas). Para desligar, comente `PLANILHA_*` no `.env` do servidor (`/opt/sollis/athenas/.env`).
3. **Filtro Sollis × Active** nas análises.
4. **Metas:** confirmar com a Sollis se a meta da tabela é por vendedor ou da empresa, e a unidade.
5. **"Clientes parecidos também levam"** e o Radar pela régua do produto.
