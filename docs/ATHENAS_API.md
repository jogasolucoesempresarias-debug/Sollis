# API do Athenas Online — referência para a integração

O que sabemos da API do ERP Athenas e como ela atende a plataforma. Tudo aqui vem da
**especificação pública** (OpenAPI) e do manual do fornecedor. **Nada foi testado com credencial
ainda**: onde está escrito "a confirmar", só o primeiro acesso responde.

| | |
|---|---|
| Fornecedor | Athenas Tecnologia (Vitória/ES) — produto "Athenas Online", versão web do Athenas 3000 |
| Especificação | `http://api.athenas.online/swagger/swagger.json?h=20261009-01` (OpenAPI 3.0, versão 2.0, ~1 MB) |
| Navegador | `http://api.athenas.online/swagger/` (Swagger UI; carrega por JavaScript) |
| Manual | https://www.athenas.com.br/faq/manual-de-uso-apis-do-athenas-online-swagger |
| Estudada em | 03/11/2026; conferida em 12/11/2026, sem mudança (mesmo `h=20261009-01`, mesmo tamanho) |
| Tamanho | 136 caminhos, 154 operações |

**Baixar de novo:** a página do Swagger UI traz o parâmetro `h` da versão atual.

```bash
H=$(curl -sL http://api.athenas.online/swagger/ | grep -o "swagger.json?h=[^']*")
curl -sL "http://api.athenas.online/swagger/$H" -o swagger.json
```

`swagger.json` sem o `h` responde 301 com uma página HTML. Se o `h` mudar, compare com a versão
anterior antes de confiar neste documento.

---

## 1. Ambientes

| Ambiente | URL base |
|---|---|
| Produção | `https://api.athenas.online/v2` |
| Homologação | `https://apix.hmg.athenas.online/v2` |

As rotas abaixo são relativas à URL base, por exemplo `GET https://api.athenas.online/v2/ws/pessoas`.
O manual mostra exemplos sem o `/v2`; a especificação usa `/v2` nos servidores e em descrições
("URL real: PUT /v2/ws/..."). Usar `/v2` e confirmar no primeiro acesso.

Requisições e respostas em JSON. Erros comuns: 400 (requisição inválida), 401 (token ausente ou
inválido), 403 (sem permissão), 404 (não encontrado), 422 (regra de negócio).

## 2. Autenticação

São duas portas, com alcances diferentes.

### 2.1 Login de usuário (Bearer) — a que a plataforma usa

```
POST /usuarios/auth
Header:  sub: <subdomínio do cliente no Athenas>
Body:    {"login": "...", "password": "..."}
Resposta: token JWT
```

- O cabeçalho **`sub` é obrigatório**. Ele identifica o cliente (o "sub" é o ambiente da empresa no
  Athenas Online). O valor padrão no Swagger é `localhost`. **Pedir ao cliente o valor do `sub`.**
- O corpo usa `login`, e não `username` como aparece no exemplo do manual. Seguir a especificação.
- Nas chamadas seguintes: `Authorization: Bearer <token>`.
- **O token expira todo dia.** A integração precisa renovar sozinha: autenticar de novo ao receber
  401, ou no início de cada carga.
- O token vale para **tudo o que o usuário pode fazer no sistema**, inclusive escrever: emitir NF-e,
  liquidar parcela, lançar contábil. Por isso a plataforma usa um **usuário exclusivo**, com perfil
  só de consulta (notas, produtos, clientes, pedidos) nas duas empresas.
- `GET /usuarios/me` devolve os dados do usuário do token. Serve para testar o acesso.

### 2.2 Chave de API (`X-Api-Key`) — só para o Feed BI

- Gerada pelo próprio cliente em **Configurações › Token de API**, escolhendo as empresas.
- Só aceita `GET`, só enxerga as empresas escolhidas e **só vale nas rotas `/feed-bi/*`**.
- Header: `X-Api-Key: <chave>`.
- O Feed BI traz contábil, financeiro e cabeçalho de notas, mas **não traz itens de nota nem
  produtos**. Para a plataforma, é complementar; o principal é o login (2.1).

### 2.3 Empresa corrente (duas empresas)

Algumas rotas usam a "empresa/filial corrente" do usuário logado. Com duas empresas:

| Rota | Para quê |
|---|---|
| `GET /ws/empresas-filiais/get-all?order=1` | Empresas e filiais visíveis ao usuário do token |
| `PUT /ws/empresas-filiais/alterar-empresa-corrente/{codigousuario}` | Troca a empresa corrente. Body: `codempresacorrente`, `codfilialcorrente` (obrigatórios). `{codigousuario}` é o código do **usuário** do token, não da empresa |

Regra prática: quando a rota aceita `codigoempresa`/`codigofilial` como parâmetro, passar sempre. Só
trocar a empresa corrente quando a rota não aceitar.

## 3. Do que a plataforma precisa, e de onde vem

| Precisamos | Rota | Observações |
|---|---|---|
| Notas de saída (cabeçalho) | `GET /ws/entrada-saida?tipo=S` | Paginada (até 200 por página); janela máxima de 366 dias |
| Itens da nota (produto, quantidade, valor) | `GET /ws/entrada-saida/{chave ou idmaster}/xml` | Os itens só existem no XML. Uma chamada por nota |
| Vendedor da venda | Campo `CODIGOVENDEDOR` do cabeçalho da nota | **A confirmar**: o campo existe no cadastro da nota, mas não sabemos se a Sollis preenche, nem se o `GET` devolve |
| Clientes | `GET /ws/pessoas` | **Exige ao menos um filtro**; não há "listar todos" (veja seção 6) |
| Produtos, preço e custo | `GET /ws/produtos/get` | Preço e custo por filial quando `CODIGOEMPRESA` e `CODIGOFILIAL` vão juntos |
| Limite de crédito do cliente | `GET /ws/limite-credito/cliente/{codigoPessoa}` | Para a tela de pedido |
| PDF da nota (DANFE) | `GET /ws/entrada-saida/{ref}/pdf` | Para mostrar a nota a partir do pedido faturado |
| Enviar pedido ao Athenas | `POST /ws/pedido-venda` + `/detalhe` + `PUT /finalizar` | Etapa futura, com riscos (seção 5) |

Fora do escopo contratado, mas disponível: títulos a pagar e a receber (`/feed-bi/titulos` ou
`GET /ws/financeiro/parcelas/{codigopessoa}/codigopessoa`).

## 4. Rotas em detalhe

### 4.1 Notas — `GET /ws/entrada-saida`

Lista o que foi emitido ou escriturado no sistema (tabela TABENTRADASAIDA), com ou sem chave de
acesso. É a rota certa para as notas da empresa. `GET /fiscal/dfe` só lista o que passou pelo
Document Center.

| Parâmetro | Obrigatório | Valor |
|---|---|---|
| `dataInicio`, `dataFim` | sim | `AAAA-MM-DD`, pela emissão; no máximo 366 dias |
| `tipo` | | `S` saída, `E` entrada |
| `cancelada` | | `S` só canceladas, `N` sem canceladas; omitido traz todas |
| `codigopessoa`, `cnpjCpf` | | Filtra por cliente |
| `codigoempresa`, `codigofilial` | | Filtra por empresa |
| `page`, `limit` | | Padrão 1 e 50; `limit` máximo 200 |

Resposta: `success`, `paginacao` (`paginaAtual`, `itensPorPagina`, `totalRegistros`,
`totalPaginas`) e `dados[]` com:

`IDMASTER`, `CODIGO`, `CODIGOEMPRESA`, `CODIGOFILIAL`, `TIPO`, `MODELO` (NFE, NFC, NFS, NFM, CTE,
CTE_OS), `MODELODESCRICAO`, `CHAVEACESSO`, `NUMERODOCUMENTOFISCAL`, `DATAEMISSAO`, `CODIGOPESSOA`,
`NOMEPESSOA`, `CNPJCPF`, `VALORTOTAL` (texto, ex. `"1500.50"`), `CANCELADA`, `EFETIVADA`, `TEMXML`,
`TEMPDF`.

- **`IDMASTER`** é o identificador interno do Athenas para qualquer documento (nota, pedido, título).
  Usar como chave da nota na nossa base. A NFS-e municipal não tem chave de acesso, só IDMASTER.
- **`GET /ws/entrada-saida/{idmaster}`** devolve um registro, mas a especificação **não descreve a
  resposta**. A confirmar se traz itens e `CODIGOVENDEDOR`.

### 4.2 XML e PDF da nota

`GET /ws/entrada-saida/{referencia}/xml` e `.../pdf`. A `referencia` é a chave de acesso (44 ou 50
dígitos, com ou sem máscara) ou o IDMASTER.

| Campo da resposta (XML) | |
|---|---|
| `xml` | Conteúdo, quando ele não está no storage |
| `linkXml`, `urlXml` | Quando está no storage. **`urlXml` é assinada e vale 60 minutos**: baixar na hora |
| `origem` | `tabxml`, `s3` ou `gerado` (prévia reconstruída, só NF-e) |
| `previa` | `true` quando a nota ainda não está autorizada |
| `idmaster`, `chaveAcesso`, `modelo`, `errosValidacao` | |

Documento sem XML guardado responde 422. No PDF, quando ainda não existe, ele é gerado na chamada
(`gerado: true`) e pode vir em `pdfBase64`. CT-e, MDF-e e BP-e não têm PDF (422).

**Leitura dos itens:** no XML da NF-e, cada `<det>` é um item. Ali estão o código do produto
(`cProd`), a quantidade (`qCom`), o valor (`vProd`) e os impostos. O campo `xPed`/`nItemPed` do item,
ou a observação da nota (`infCpl`), é onde o faturamento pode escrever o número do nosso pedido,
para a conciliação.

### 4.3 Clientes — `GET /ws/pessoas`

**Obrigatório informar ao menos um filtro.** Filtros: `codigo`, `codigoauxiliar`, `cnpjcpf`, `tipo`,
`grupo`, `tipoJuridico`, `codigoEmpresa`, `codigoFilial`, `classe`, `nome` (contém), `dtreg` (igual)
e `dtregmaiorque` (cadastrado depois de).

Campos úteis da resposta (lista): `CODIGO`, `NOME`, `CNPJCPF`, `INSCRICAOESTADUAL`, `EMAIL`,
`TELEFONE`, `TELEFONECELULAR`, `ENDERECO`, `NUMERO`, `BAIRRO`, `CIDADE`, `UF`, `CEP`,
`CODIGOIBGECIDADE`, `TIPO` (N, C, F, O, A, T, V, M, S), `TIPONOME`, `SITUACAO`, `SITUACAONOME`,
`CODIGOEMPRESA`, `CODIGOFILIAL`, `DTREG`, `HORAREG`.

- O `TIPO` tem letras sem legenda na especificação; `TIPONOME` traz a descrição. Presumível que `C`
  seja cliente e `V` vendedor. **A confirmar.**
- Para a carga completa: filtrar por `tipo` (cliente) ou varrer por `dtregmaiorque` desde a data mais
  antiga. Para a carga diária, `dtregmaiorque` = último dia carregado. Alteração de cadastro antigo
  não aparece por esse filtro (o `DTREG` é a data de registro); reler clientes de notas novas cobre
  o caso.
- `GET /ws/pessoas/colaboradores-ativos` (`codigoEmpresa`, `codigoFilial` obrigatórios) lista
  funcionários. Pode ser a origem dos vendedores. A confirmar.

### 4.4 Produtos — `GET /ws/produtos/get`

Filtros: `CODIGO`, `NATUREZA` (1 revenda, 2 matéria-prima, 3 produção própria, 4 consumo,
5 serviço…), `CODIGOGRUPO`, `CODIGOEMPRESA`, `CODIGOFILIAL`.

Campos: `CODIGO`, `NOME`, `NATUREZA`, `NOMENATUREZA`, `CODIGOGRUPO`, `CODIGOSUBGRUPO`,
`CODIGOUNIDADE`, `NCM`, `CEST`, `DATACADASTRO`, `PRECOVENDA`, `PRECOCUSTO` e, só para natureza 3,
`COMPOSICAO[]` (matérias-primas).

- Com `CODIGOEMPRESA` **e** `CODIGOFILIAL`, preço e custo vêm da tabela por filial; sem eles, do
  cadastro geral.
- **Sem paginação documentada.** Testar o volume no primeiro acesso.
- `PRECOCUSTO` é o custo do cadastro, não o custo médio de estoque. Serve para a rentabilidade só se
  a Sollis mantiver esse campo atualizado (o contrato condiciona a rentabilidade a custo confiável).

### 4.5 Limite de crédito — `GET /ws/limite-credito/cliente/{codigoPessoa}`

Resposta: `success`, `cliente{}`, `niveis{}`, `temLimiteConfigurado`. Os campos internos não estão
descritos. "Hierárquico": o limite pode estar no cliente ou num nível acima (grupo).

### 4.6 Pedido de venda

| Rota | O que faz |
|---|---|
| `POST /ws/pedido-venda` | Cria o cabeçalho |
| `POST /ws/pedido-venda/detalhe` | Insere **um** item (uma chamada por item) |
| `PUT /ws/pedido-venda/finalizar/{idmaster}` | "Atualiza os valores do pedido (pedido liberado, valor de produtos…) ao finalizá-lo" |
| `GET /ws/pedido-venda/{idmaster}` | Lê um pedido: `CODIGOEMPRESA`, `CODIGOFILIAL`, `IDMASTER`, `CODIGO`, `DATA`, `CODIGOPESSOA`, `USUARIORESPONSAVEL`, `SITUACAOPED`, `TIPO` |
| `DELETE /ws/pedido-venda/{idmaster}` | Exclui o pedido |

**Cabeçalho (`POST /ws/pedido-venda`).** Obrigatórios: `CODIGOEMPRESA`, `CODIGOFILIAL`, `IDMASTER`,
`CODIGO` (número do pedido), `DATA`, `CODIGOPESSOA` (cliente), `USUARIORESPONSAVEL`.
Opcionais: `CONDICOESDEPAGAMENTO`, `DATAENTREGA`, `CODIGOPESSOATRANSPORTADOR`,
`CODIGOPESSOATRANSPORTAD2`, `FRETEPORCONTA`, `FRETECIF`, `VALORFRETE`, `CODIGOTIPOMOVIMENTO`,
`CODIGOCENTROCUSTO`, `CODIGOATIVIDADE`, `OBSERVACOES`, `NOMEVENDEDOR`, `PEDIDOLIBERADO`,
`NUMEROPEDIDOFORNECEDOR`.
Resposta: `IDMASTER`, `CODIGO`.

**Item (`POST /ws/pedido-venda/detalhe`).** Obrigatórios: `IDMASTER` (do pedido), `CODIGOPRODUTO`,
`NOMEPROD`, `PRECOUNITARIO`, `QUANTIDADE`, `VALORTOTAL`, `PERCDESCONTO`, `VALORDESCONTO`,
`ESTOQUEDISPONIVEL`, `QTDTOTALPEDIDA`, `QTDECOMPRAAUTORIZADA`, `UNIDADE`, `TIPOUNIDADE`, `REFERENCIA`,
`PRECOVOLUME`, `PESOBRUTO`, `VALORIPI`, `ALIQUOTAIPI`, `VALORICMS`, `ALIQUOTAICMS`,
`BASEICMSSTPEDIDO`, `TB`. Opcionais: `NUMEROPEDIDOB2B`, `NUMEROITEMPEDIDOB2B`.
Resposta: `IDMASTER`, `ID`, `CODIGOPRODUTO`.

### 4.7 Cadastro de cliente (consultar, criar, editar)

| Rota | O que faz |
|---|---|
| `GET /ws/pessoas?cnpjcpf=...` | Procura por CNPJ/CPF (ou nome, código…). **Sempre antes de criar**, para não duplicar |
| `GET /ws/pessoa/{id}` | Detalhe de uma pessoa. A especificação tem uma inconsistência (rota com `{id}`, parâmetro chamado `codigo`); testar |
| `POST /ws/pessoa` | Cria. Obrigatórios: `CODIGOEMPRESA`, `CODIGOFILIAL`, `TIPO` (A, C, F, T, V, N, M, S, O), `TIPOJURIDICO`, `NOME`. Resposta: `codigo`, `nome` |
| `PUT /ws/pessoa/{id}` | Edita os mesmos campos |

Campos opcionais da criação e da edição: `FANTASIA`, `CNPJCPF`, `INSCRICAOESTADUAL`,
`INSCRICAOMUNICIPAL`, `ENDERECO`, `BAIRRO`, `CIDADE`, `UF`, `CEP`, `PONTOREFERENCIA`, `TELEFONE`,
`EMAIL`, `SITUACAO`, `CODIGOROTEIROENTREGA`, `DATACADASTRO`, além de campos de pessoa física (CI,
CTPS, filiação, sexo, nascimento, matrícula).

**O que falta para faturar:** a criação **não tem** número do endereço, complemento, celular, e-mail
fiscal nem código IBGE do município. A NF-e exige número e código do município. Um cliente criado
pela API provavelmente precisa ser completado no Athenas antes da primeira nota. Também não há
campos de vendedor, condição de pagamento ou limite de crédito. A confirmar no primeiro acesso:
como o Athenas resolve a cidade a partir do texto, e se `TIPO = C` é cliente.

`POST /pessoas/cadastrar` ("cadastro associado completo") é de outro segmento (associados, com CRM e
especialidades). Não serve para cliente.

### 4.8 Feed BI (chave de API ou login)

| Rota | Conteúdo | Filtro de data |
|---|---|---|
| `GET /feed-bi` | Catálogo: conjuntos, campos, parâmetros e a consulta M do Power BI | — |
| `GET /feed-bi/documentos-fiscais` | Cabeçalho e totais das notas; canceladas com `cancelada = 1` | `dataBase` = `registro` (padrão) ou `emissao` |
| `GET /feed-bi/titulos` | Contas a pagar (P) e a receber (R), uma linha por parcela; `naturezaSituacao` 1 liquidado, 2 descontado, 3 em aberto | `dataBase` = `vencimento` (padrão), `emissao` ou `situacao` (liquidação) |
| `GET /feed-bi/lancamentos` | Partidas contábeis | data do lançamento |
| `GET /feed-bi/saldos` | Saldo por conta e centro de custo | período |
| `GET /feed-bi/plano-contas` | Plano de contas | — |
| `GET /feed-bi/centros-custo` | Centros de custo | — |

Parâmetros comuns: `dataInicio` e `dataFim` (obrigatórios onde há data; no máximo 366 dias),
`empresas` (códigos separados por vírgula; vazio = todas da chave; fora do escopo responde 403),
`pagina` (desde 1) e `tamanho` (1 a 5000, padrão 1000). Resposta: `conjunto`, `pagina`, `tamanho`,
`quantidade`, `temMais`, `proximaPagina`, `filtros`, `geradoEm`, `dados[]`. Continuar enquanto
`temMais` for verdadeiro.

## 5. Enviar o pedido ao Athenas: o que pesa

A rota existe, mas deixa trabalho e risco do nosso lado:

1. **Nós geramos o `IDMASTER` e o número do pedido (`CODIGO`).** Não há rota que entregue o próximo
   número. Se alguém lançar um pedido direto no Athenas ao mesmo tempo, os números podem colidir.
2. **O item exige os impostos prontos**: IPI, ICMS, base de ST e alíquotas são obrigatórios, além do
   estoque disponível e do peso. A especificação não diz se o `finalizar` recalcula. A nota fiscal tem
   rota de recálculo (`PUT /ws/entrada-saida-completo/{idmaster}/recalcular`); o pedido, não. Calcular
   imposto não é papel da plataforma.
3. **Não é atômico**: são 1 + N + 1 chamadas. Se cair no meio, fica pedido pela metade no ERP. A
   plataforma precisa registrar o que já enviou e retomar ou apagar (`DELETE`) o incompleto.
4. **Não há listagem de pedidos.** Só conseguimos conferir o pedido que nós criamos, pelo `IDMASTER`
   guardado. Duplicidade é problema nosso.
5. **Exige login com escrita.** O usuário da integração passa a precisar de permissão de pedido.
6. **Códigos a receber do cliente ou da Athenas:** tipo de movimento, usuário responsável, centro de
   custo e o campo obrigatório `TB`, que não tem descrição.

Caminho seguro: testar na homologação um pedido de um item, finalizar e ver como ele aparece na tela
do Athenas. Se o imposto vier recalculado e o pedido seguir para faturamento, a integração é
tranquila. Senão, a conversa com a Athenas vem antes do código.

## 6. Lacunas da API

- **Pedido de venda, movimentação de estoque e ordem de produção não têm listagem**: só busca por
  `IDMASTER`.
- **Não há saldo de estoque.**
- **Itens de nota só pelo XML**, uma chamada por nota. O Feed BI só tem cabeçalho.
- **Não há aviso de mudança** (webhook) nem leitura incremental: cada carga relê a janela de datas.
  Uma nota cancelada depois da carga só aparece relendo o período.
- **Limite de requisições não documentado.** Começar devagar e medir.
- **`/ws/pessoas` exige filtro** e **`/ws/produtos/get` não tem paginação documentada.**
- **Nada do módulo de rochas ornamentais** (bloco, chapa, rendimento).
- **Custo** só o do cadastro do produto.

## 7. A confirmar no primeiro acesso

1. O valor do `sub` do cliente e se o plano dele inclui o uso da API, com ou sem custo.
2. Se `/v2` é mesmo o prefixo em produção.
3. Se a nota traz `CODIGOVENDEDOR` preenchido, e por qual rota ele sai.
4. O que `GET /ws/entrada-saida/{idmaster}` devolve (itens? vendedor?).
5. As letras de `TIPO` em `/ws/pessoas` (cliente, vendedor).
6. O volume de `/ws/produtos/get` sem paginação.
7. Se o faturamento consegue escrever o número do nosso pedido no XML da nota (`xPed` do item ou
   observação).
8. Para o envio de pedido: se o `finalizar` recalcula impostos, como evitar colisão de numeração, o
   significado de `TB` e o acesso à homologação.

## Apêndice — todas as operações (154)

"Autenticação": `login` = Bearer do `POST /usuarios/auth`; `chave ou login` = aceita também a
`X-Api-Key`; `nenhuma` = rota pública.

| Grupo | Método | Rota | O que faz | Autenticação |
|---|---|---|---|---|
| Boleto | POST | `/financeiro/emissao-boleto/gerar-pdf` | Gera o PDF dos boletos dos títulos informados | login |
| Certificados | GET | `/cadastros/certificados` | Listar certificados | login |
| Certificados | POST | `/cadastros/certificados` | Criar certificado | login |
| Certificados | DELETE | `/cadastros/certificados/{codigo}` | Deletar certificado por codigo | login |
| Certificados | GET | `/cadastros/certificados/{codigo}` | Buscar certificado por codigo | login |
| Certificados | POST | `/cadastros/certificados/{codigo}` | Atualizar certificado | login |
| DocumentCenter | GET | `/DocumentCenter/files` | Lista arquivos do Document Center | login |
| DocumentCenter | GET | `/DocumentCenter/files/{codigoArquivo}` | Obtém informações de um arquivo específico | login |
| DocumentCenter | POST | `/DocumentCenter/paineldfe/lista` | Lista paginada do Painel DFe | login |
| DocumentCenter | DELETE | `/DocumentCenter/paineldfe/{codigoChaveAcesso}` | Excluir documento do Painel DFe (apenas IMPORTADO=0) | login |
| DocumentCenter | POST | `/document-center/paineldfe/nfe/manifestar-classificar` | Manifesta e/ou classifica NF-e do Painel DFe (até 20 por requisição) | login |
| Download de Arquivos Fiscais | GET | `/fiscal/download-arquivos-fiscais` | Lista de agendamentos de download de arquivos fiscais | login |
| Download de Arquivos Fiscais | POST | `/fiscal/download-arquivos-fiscais` | Adiciona agendamentos de download de arquivos fiscais | login |
| Download de Arquivos Fiscais | DELETE | `/fiscal/download-arquivos-fiscais/{codigo}` | Apagar agendamento de download de arquivos fiscais | login |
| Download de Arquivos Fiscais | PUT | `/fiscal/download-arquivos-fiscais/{codigo}` | Atualiza agendamento de download de arquivos fiscais | login |
| Feed BI | GET | `/feed-bi` | Catálogo do feed de leitura para BI | chave ou login |
| Feed BI | GET | `/feed-bi/centros-custo` | Centros de custo de cada empresa | chave ou login |
| Feed BI | GET | `/feed-bi/documentos-fiscais` | Documentos fiscais de entrada e saída | chave ou login |
| Feed BI | GET | `/feed-bi/lancamentos` | Lançamentos contábeis (uma linha por partida) | chave ou login |
| Feed BI | GET | `/feed-bi/plano-contas` | Plano de contas de cada empresa | chave ou login |
| Feed BI | GET | `/feed-bi/saldos` | Saldos contábeis por conta e centro de custo | chave ou login |
| Feed BI | GET | `/feed-bi/titulos` | Títulos a pagar e a receber (uma linha por parcela) | chave ou login |
| Fiscal | GET | `/fiscal/dfe` | Lista documentos fiscais eletrônicos | login |
| Fiscal | POST | `/fiscal/dfe/add` | Adiciona um novo registro xmls NFCe, CFe, CTeOS, CTe, MDFe, NFSe (Padrão nacional), NFCom e BPe | login |
| Fiscal | POST | `/fiscal/dfe/add_zip/por-url` | Ingestão de DFe por zip hospedado em URL externa (chamada única) | login |
| Fiscal | GET | `/fiscal/dfe/add_zip/status/{jobId}` | Status do job de ingestão por zip (polling) | login |
| Fiscal | GET | `/fiscal/dfe/{chave}/pdf` | Obtém o PDF do documento fiscal pela chave de acesso | login |
| Fiscal | GET | `/fiscal/dfe/{chave}/xml` | Obtém o XML do documento fiscal pela chave de acesso | login |
| Fiscal | POST | `/fiscal/registro/add-entrada-saida-produtos` | Adiciona entrada/saída de produtos | login |
| Fiscal | PUT | `/fiscal/registro/atualizar-nota-telecom` | Atualiza nota fiscal telecom não transmitida | login |
| Fiscal | POST | `/fiscal/registro/cancelar-nfcom/{idmaster}` | Cancela a NFCom autorizada na SEFAZ | login |
| Fiscal | GET | `/fiscal/registro/configuracao-nfcom/{empresa}/{filial}` | Configurações da NFCom por empresa/filial (modal da tela Nota Fiscal Telecom) | login |
| Fiscal | POST | `/fiscal/registro/configuracao-nfcom/{empresa}/{filial}` | Grava as configurações da NFCom por empresa/filial | login |
| Fiscal | POST | `/fiscal/registro/consultar-nfcom/{idmaster}` | Consulta a situação da NFCom na SEFAZ | login |
| Fiscal | POST | `/fiscal/registro/gerar-xml-nfcom` | Gera o XML da NFCom sem transmitir (pré-visualização) | login |
| Fiscal | POST | `/fiscal/registro/precificar-servico-telecom` | Detecção e montagem do desdobramento por UF do serviço telecom (NFCom) | login |
| Fiscal | POST | `/fiscal/registro/transmitir-nfcom/{idmaster}` | Transmite a NFCom (modelo 62) à SEFAZ | login |
| Fiscal | POST | `/nfe/baixar/{idmaster}` | Baixa XML e DANFE da NF-e | login |
| Fiscal | POST | `/nfe/cancelar/{idmaster}` | Cancela uma NF-e autorizada | login |
| Fiscal | GET | `/nfe/carta-correcao/{idmaster}` | Última carta de correção registrada | login |
| Fiscal | POST | `/nfe/carta-correcao/{idmaster}` | Transmite uma carta de correção (CC-e) | login |
| Fiscal | GET | `/nfe/consultar/{idmaster}` | Consulta a situação da NF-e na SEFAZ | login |
| Fiscal | GET | `/nfe/danfe/{idmaster}` | Gera o DANFE em PDF | login |
| Fiscal | POST | `/nfe/email/{idmaster}` | Envia a NF-e por e-mail | login |
| Fiscal | GET | `/nfe/emitir/{idmaster}` | Emite e transmite a NF-e para a SEFAZ | login |
| Fiscal | GET | `/nfe/status-servico/{empresa}/{filial}` | Consulta o status do serviço NF-e na SEFAZ | login |
| Fiscal | GET | `/nfe/xml/{idmaster}` | Obtém o XML da NF-e | login |
| Fiscal | POST | `/v2/Fiscal/Movimentacao/ApuracaoDotGi/apurar` | Reapura a DOT/GI do período (recalcula detalhe + cabeçalho) | login |
| Fiscal | POST | `/v2/Fiscal/Movimentacao/ApuracaoDotGi/consultar` | Consulta a DOT/GI gravada (cabeçalho + grids de detalhe) | login |
| Fiscal | POST | `/v2/Fiscal/Movimentacao/ApuracaoDotGi/relatorio` | HTML do demonstrativo DOT/GI para o print preview (ReportViewer) | login |
| Fiscal - Alteração em Lote | POST | `/fiscal/movimentacao/alterar-dados-fiscais-lote/preview-recalcular-por-notas` | Preview do recálculo do registro fiscal por notas (IDMASTER) | login |
| Fiscal - Alteração em Lote | POST | `/fiscal/movimentacao/alterar-dados-fiscais-lote/recalcular-por-notas` | Executa o recálculo do registro fiscal por notas (IDMASTER) | login |
| Fiscal - Alteração em Lote | POST | `/fiscal/movimentacao/alterar-dados-fiscais-lote/resolver-idmaster` | Resolve chave NF-e / número da NF → IDMASTER | login |
| Folha | GET | `/folha/all-by-cpf?cpf={cpf}` | Endpoint para listar folhas pelo cpf | login |
| Folha | GET | `/folha/contracheque/{idmaster}/{cpf}/{mes}/{ano}` | Retorna o contracheque | login |
| Folha | POST | `/folha/list` | Endpoint para listar folhas | login |
| Folha | GET | `/folha/list-recibo-ferias` | Retorna uma lista de recibos de férias | login |
| Folha | GET | `/folha/recibo-ferias?idmaster={idmaster}&cpf={cpf}` | Retorna o recibo de férias | login |
| Pessoas | POST | `/empresas/cadastrar` | Importar empresas (SIMERS) | login |
| Pessoas | POST | `/pessoas/admissao` | Cadastrar admissão de colaborador | login |
| Pessoas | POST | `/pessoas/cadastrar` | Cadastro associado completo | login |
| Pessoas | POST | `/pessoas/dependentes/create-dependentes/{codigoFuncionario}` | Cria um dependente para um funcionário | login |
| Ponto digital | POST | `/ponto/add` | Adicionar o ponto eletrônico | nenhuma |
| Requisição de Material | POST | `/ws/requisicao/add` | Cria uma requisição de material completa | login |
| Usuários | POST | `/usuarios/auth` | Endpoint único para autenticação de usuários e funcionários | nenhuma |
| Usuários | POST | `/usuarios/criar` | Criar novo usuário | login |
| Usuários | PUT | `/usuarios/edit/{codigo}` | Editar usuário | login |
| Usuários | GET | `/usuarios/info-autorizacao` | Informações de autorização do usuário logado | login |
| Usuários | POST | `/usuarios/lembrar-senha` | Endpoint para inicializar o processo de recuperação de senha, onde é enviado um e-mail para o usuário | nenhuma |
| Usuários | GET | `/usuarios/me` | Informações do usuário logado | login |
| Usuários | POST | `/usuarios/trocar-senha` | Troca de senha com senha atual | login |
| Usuários | POST | `/usuarios/trocar-senha/{token}` | Troca de senha com token de parametro | nenhuma |
| Usuários | GET | `/usuarios/verifica-token/{token}` | Verifica se o token corresponde ao usuário | nenhuma |
| Usuários | GET | `cadastros/usuarios/getPermissao` | Obter permissões do usuário logado | login |
| WS | DELETE | `/contabil/apagar-lote` | Apagar lote contabil | login |
| WS | POST | `/contabil/completo-com-lote` | Inserir lançamento contábil completo com lote | login |
| WS | POST | `/contabil/inserir-conta` | Endpoint para inserir uma conta contábil | login |
| WS | POST | `/contabil/inserir-lancamento` | Endpoint para inserir uma lançamento contábil | login |
| WS | POST | `/contabil/inserir-lancamento-detalhe` | Endpoint para inserir uma lançamento contábil | login |
| WS | GET | `/contabil/lancamentos/empresa/{empresa}/filial/{filial}` | Consultar lotes e lançamentos contábeis | login |
| WS | GET | `/contabil/ultima-conta?codigoempresa={empresa}&contaSintetica={contaSintetica}` | Endpoint que retorna a última conta contábil | login |
| WS | POST | `/ws/bancario` | Insere um novo lançamento bancário | login |
| WS | POST | `/ws/bancario/detalhe` | Insere um novo detalhe de lançamento bancário | login |
| WS | GET | `/ws/bancario/{idmaster}` | Obtém um lançamento bancário e seus detalhes | login |
| WS | POST | `/ws/conhecimento-transporte` | Insere um novo conhecimento de transporte | login |
| WS | POST | `/ws/conhecimento-transporte-detalhe` | Insere um novo detalhe de conhecimento de transporte | login |
| WS | GET | `/ws/conhecimento-transporte/{idmaster}` | Obtém um conhecimento de transporte | login |
| WS | PUT | `/ws/conhecimento-transporte/{idmaster}` | Altera a chave de acesso de um conhecimento de transporte | login |
| WS | GET | `/ws/dctf` | Obter lista de DCTF | login |
| WS | POST | `/ws/empresas` | Cadastrar Empresa, Filial e Pessoa vinculada | login |
| WS | PUT | `/ws/empresas-filiais/alterar-empresa-corrente/{codigousuario}` | Altera a empresa/filial corrente do usuário autenticado | login |
| WS | GET | `/ws/empresas-filiais/get-all` | Lista todas as empresas e filiais | login |
| WS | GET | `/ws/entrada-saida` | Lista as notas fiscais do sub por cliente e período | login |
| WS | POST | `/ws/entrada-saida` | Insere entrada ou saída | login |
| WS | POST | `/ws/entrada-saida-completo` | Inserir entrada/saída completa (com produtos, registro fiscal e detalhes) | login |
| WS | PUT | `/ws/entrada-saida-completo/{idmaster}` | Alterar entrada/saída completa (com produtos, registro fiscal e detalhes) | login |
| WS | PUT | `/ws/entrada-saida-completo/{idmaster}/recalcular` | Recalcular o registro fiscal de UMA nota (o servidor reavalia a CST) | login |
| WS | GET | `/ws/entrada-saida/{idmaster}` | Consulta uma entrada/saída pelo IDMASTER | login |
| WS | GET | `/ws/entrada-saida/{referencia}/pdf` | Obtém o PDF de uma nota do sub | login |
| WS | GET | `/ws/entrada-saida/{referencia}/xml` | Obtém o XML de uma nota do sub | login |
| WS | POST | `/ws/financeiro` | Inserir novo registro financeiro | login |
| WS | POST | `/ws/financeiro/add-financeiro-completo` | Inserir financeiro completo com parcelas e custos | login |
| WS | POST | `/ws/financeiro/parcela` | Inserir uma nova parcela financeira | login |
| WS | DELETE | `/ws/financeiro/parcela/{idmaster}/{parcela}/{subparcela}` | Excluir uma parcela financeira | login |
| WS | GET | `/ws/financeiro/parcela/{idmaster}/{parcela}/{subparcela}` | Obter detalhes de uma parcela financeira | login |
| WS | PUT | `/ws/financeiro/parcela/{idmaster}/{parcela}/{subparcela}` | Editar parcela financeira | login |
| WS | DELETE | `/ws/financeiro/parcelas/custos` | Excluir uma parcela de custos existente | login |
| WS | GET | `/ws/financeiro/parcelas/custos` | Obter custos de uma parcela financeira | login |
| WS | POST | `/ws/financeiro/parcelas/custos` | Inserir uma nova parcela de custos | login |
| WS | PUT | `/ws/financeiro/parcelas/custos` | Atualizar uma parcela de custos existente | login |
| WS | PUT | `/ws/financeiro/parcelas/estornar` | Estornar uma ou mais parcelas | login |
| WS | PUT | `/ws/financeiro/parcelas/liquidar` | Liquidar uma ou mais parcelas | login |
| WS | PUT | `/ws/financeiro/parcelas/situacao` | Alterar situacao de uma ou mais parcelas | login |
| WS | GET | `/ws/financeiro/parcelas/{codigopessoa}/codigopessoa` | Listar parcelas financeiras da pessoa | login |
| WS | DELETE | `/ws/financeiro/{idmaster}` | Excluir lançamento financeiro | login |
| WS | GET | `/ws/financeiro/{idmaster}` | Obter dados financeiros | login |
| WS | PUT | `/ws/financeiro/{idmaster}` | Atualizar lançamento financeiro | login |
| WS | POST | `/ws/inventario/add-inventario` | Insere ou atualiza itens de contagem no inventário | login |
| WS | POST | `/ws/inventario/analise-inventario` | Processa e retorna a análise de inventário | login |
| WS | POST | `/ws/inventario/gerar-entrada-saida-inventario` | Gera entrada ou saída de estoque com base na análise de inventário | login |
| WS | GET | `/ws/inventario/get-analise-inventario` | Retorna a análise de inventário já processada | login |
| WS | GET | `/ws/inventario/get-movimentacao-inventario` | Retorna as movimentações de estoque geradas pelo inventário | login |
| WS | GET | `/ws/inventario/log-contagem-estoque` | Retorna o log de contagens de estoque | login |
| WS | DELETE | `/ws/inventario/{codigoempresa}/{codigofilial}/{codigoproduto}/{codigoalmoxarifado}/{datacontagem}` | Remove um item de contagem do inventário | login |
| WS | GET | `/ws/limite-credito/cliente/{codigoPessoa}` | Consulta limite de crédito hierárquico de um cliente | login |
| WS | POST | `/ws/movimentacao-produtos` | Inserir movimentação de produto | login |
| WS | GET | `/ws/movimentacao-produtos/{idmaster}/{id}` | Obter movimentação de produto específica | login |
| WS | POST | `/ws/nota-fiscal/cancelar` | Cancelar nota fiscal | login |
| WS | POST | `/ws/nota-fiscal/gerar-nfe/{idmaster}` | Gera NF-e de uma entrada/saída | login |
| WS | GET | `/ws/ordem-producao/finalizar/{idmaster}` | Finaliza uma ordem de produção | login |
| WS | GET | `/ws/ordem-producao/gerar-entrada-produto-acabado/{idmaster}/{usoreg}` | Gera entrada de produto acabado de uma ordem de produção | login |
| WS | GET | `/ws/ordem-producao/gerar-entrada-sobras/{idmaster}/{usoreg}` | Gera entrada de sobras de uma ordem de produção | login |
| WS | GET | `/ws/ordem-producao/gerar-saida-materia-prima/{idmaster}/{usoreg}` | Gera saída de matéria-prima de uma ordem de produção | login |
| WS | GET | `/ws/ordem-producao/gerar-saida-perdas/{idmaster}/{usoreg}` | Gera saída de perdas de uma ordem de produção | login |
| WS | POST | `/ws/ordem-producao/set-completa` | Insere uma ordem de produção completa com produtos e matérias-primas | login |
| WS | POST | `/ws/pedido-venda` | Insere um novo pedido de venda | login |
| WS | POST | `/ws/pedido-venda/detalhe` | Insere um novo item de pedido de venda (detalhe) | login |
| WS | PUT | `/ws/pedido-venda/finalizar/{idmaster}` | Finaliza um pedido de venda | login |
| WS | DELETE | `/ws/pedido-venda/{idmaster}` | Exclui um pedido de venda | login |
| WS | GET | `/ws/pedido-venda/{idmaster}` | Obtém um pedido de venda pelo IDMASTER | login |
| WS | POST | `/ws/pessoa` | Cadastrar uma nova Pessoa | login |
| WS | GET | `/ws/pessoa/{id}` | Obter detalhes da Pessoa | login |
| WS | PUT | `/ws/pessoa/{id}` | Editar uma Pessoa | login |
| WS | GET | `/ws/pessoas` | Obter lista de Pessoa | login |
| WS | GET | `/ws/pessoas/colaboradores-ativos` | Lista colaboradores ativos | login |
| WS | GET | `/ws/pessoas/colaboradores-inativos` | Lista colaboradores inativos | login |
| WS | POST | `/ws/produtos` | Cadastrar um novo Produto | login |
| WS | GET | `/ws/produtos/composicao/{codigoProduto}` | Listar composições de um produto | login |
| WS | GET | `/ws/produtos/get` | Lista produtos | login |
| WS | POST | `/ws/registro-fiscal` | Inserir registro fiscal | login |
| WS | POST | `/ws/registro-fiscal-detalhe` | Inserir detalhe do registro fiscal | login |
| WS | GET | `/ws/registro-fiscal/{idmaster}` | Obter registro fiscal | login |
| WS | GET | `/ws/requisicao/gerar-saida-material/{idmaster}` | Gera saída de material de uma requisição | login |
| WS | GET | `/ws/situacoes` | Endpoint para Pegar as situacoes do funcionario | login |
