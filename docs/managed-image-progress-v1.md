# Consulta de imagens geridas · versão 1

`GET /image-generation/v1/tasks/{task_id}` consulta o progresso persistido de uma tarefa
`MANAGED`. Envie o token da sessão em `Authorization: Bearer <token>`. Trate `task_id`
como uma string opaca e codifique-a como um segmento de URL. Preserve zeros à esquerda e
identificadores maiores que a precisão numérica do JavaScript.

O servidor extrai o UID da sessão e valida a titularidade no vínculo oficial, o tipo
`image-generation`, a modalidade persistida, o trabalho associado e a versão do contrato.
Consultar uma tarefa de outro usuário produz o mesmo `404` de uma tarefa inexistente.
O endpoint lê uma visão consistente do Firestore. Consultas simultâneas ou repetidas
apenas leem dados. Observação externa, processamento, retomada e cobrança seguem a
infraestrutura interna.

## Campos da resposta

| Campo | Tipo | Semântica |
|---|---|---|
| `contractVersion` | inteiro literal `1` | Versão obrigatória do contrato. |
| `taskId` | string | Identificador obrigatório da tarefa vinculada. |
| `generation.status` | `PENDING \| RUNNING \| SUCCEEDED \| FAILED \| UNKNOWN` | Estado obrigatório com base em evidência autorizada. Uma decisão financeira isolada não certifica o estado da geração. |
| `isPaused` | booleano | Campo obrigatório. `true` indica que a recuperação está suspensa e depende de intervenção administrativa. |
| `waitReason` | `BACKOFF \| RECOVERY \| null` | Campo obrigatório. `BACKOFF` indica retomada adiada. `RECOVERY` indica execução interrompida com retomada possível. `null` cobre atividade normal, pausa e trabalho terminal. |
| `transfer` | objeto ou `null` | Campo obrigatório. `null` indica que uma transferência ainda não se aplica. |
| `transfer.status` | `PENDING_MANIFEST \| QUEUED \| PROCESSING \| PARTIAL \| READY \| UNAVAILABLE \| REMOVED` | Obrigatório quando há transferência. |
| `transfer.isTerminal` | booleano | Obrigatório quando há transferência. `true` indica que a transferência não tem posições por processar. |
| `transfer.items` | lista | Obrigatória quando há transferência. Pode estar vazia antes de um manifesto ou quando os resultados se tornaram indisponíveis antes dele. |
| `items[].position` | inteiro a partir de zero | Índice original obrigatório. |
| `items[].role` | `result \| montage` | Papel obrigatório definido no manifesto. |
| `items[].status` | `PENDING \| PROCESSING \| READY \| UNAVAILABLE \| REMOVED` | Estado obrigatório da posição. |
| `items[].itemId` | string | Presente somente em `READY` com associação oficial verificada. |
| `items[].code` | `image_result_unavailable` | Presente em `UNAVAILABLE`. Categoria pública genérica. |

`generation.status` e `transfer.status` descrevem etapas diferentes. Um sucesso de
geração pode permanecer `SUCCEEDED` mesmo quando nenhum resultado ficou disponível. Um
trabalho recém-vinculado fica `PENDING` enquanto aguarda a primeira observação. Trabalhos
históricos em andamento sem um estado observado específico podem retornar `UNKNOWN`.
Uma observação incompatível com a decisão persistida produz uma resposta controlada,
preservando a decisão financeira.

`PENDING_MANIFEST` indica sucesso confirmado com preparação do manifesto ainda pendente.
Com manifesto, suas posições definem a disponibilidade. Uma posição aguardando nova
tentativa ou backoff aparece como `PENDING`. Uma posição interrompida cuja execução
expirou também pode retornar a `PENDING`. `PARTIAL` admite resultados prontos
junto de posições pendentes ou indisponíveis. Consulte `isTerminal` para saber se ainda
há processamento a fazer. Um trabalho com `isPaused: true` pode voltar após ação
administrativa. Uma transferência pausada e recuperável mantém `isTerminal: false`.
Se a disponibilização falhar antes da criação do manifesto, o contrato pode devolver
`UNAVAILABLE` terminal com a lista vazia.

`waitReason` distingue o trabalho adiado de uma execução interrompida enquanto ainda
há trabalho pendente. `BACKOFF` cobre novas tentativas adiadas pelo despacho ou
pelas posições. A espera regular entre observações de uma geração em curso deixa o
campo nulo. Reduza a frequência de polling em `BACKOFF` ou `RECOVERY`. A pausa
administrativa usa `isPaused` e deixa `waitReason` nulo.

Em uma posição `READY`, o identificador vem da associação entre posição, prova de publicação,
documento oficial da biblioteca e índice privado. Uma associação inconsistente produz
`409`. O estado `REMOVED` preserva a posição e deixa de fornecer um identificador de
acesso. Os itens removidos ficam na lista com o índice original. O estado agregado se
baseia nas posições restantes e fica `REMOVED` quando todas tiverem sido removidas.
O endpoint preserva a ordem e as posições com conteúdo repetido.
Em lotes de quatro ou nove com uma posição adicional marcada como `montage`, a posição
zero permanece na resposta e na biblioteca. A futura galeria imediata poderá omiti-la
da visualização usando `role`.

## Polling e erros

Encerre o polling regular em `FAILED`, quando `transfer.isTerminal` for `true` ou quando
`isPaused` for `true`. No último caso, mostre que a recuperação está suspensa e permita
uma nova consulta explícita. Continue em `PENDING`, `RUNNING`, `UNKNOWN` e durante
transferências ativas, inclusive parciais e aguardando manifesto. Mantenha os itens
disponíveis na interface enquanto aguarda as demais posições.

Como ponto de partida para a integração futura, use cerca de 5 segundos entre consultas
ativas e aumente gradualmente para 15 a 30 segundos quando o progresso permanecer estável.
Acrescente variação entre clientes e mantenha apenas uma consulta em trânsito por tarefa.
Em `503`, preserve o último estado confirmado e respeite `Retry-After` antes de tentar
novamente. A falha temporária da consulta não equivale à falha da geração. Pause a consulta
em `401` até restaurar a sessão. Trate versões, modalidades e inconsistências em `409`
como estados explícitos e preserve a modalidade original.

| HTTP | Código ou detalhe | Significado |
|---|---|---|
| `200` | DTO v1 | Progresso válido, inclusive geração com falha, lote parcial, mídia indisponível ou removida. |
| `400` | `image_progress_invalid_task_id` | Identificador inválido. |
| `401` | Detalhe de autenticação da API | Sessão ausente ou inválida. |
| `404` | `image_progress_not_found` | Tarefa inexistente ou indisponível ao titular. |
| `409` | `image_progress_incompatible_mode` | Tarefa incompatível com a modalidade gerida. |
| `409` | `image_progress_incompatible_version` | Versão incompatível. |
| `409` | `image_progress_inconsistent` | Evidências persistidas inconsistentes. |
| `503` | `image_progress_unavailable` | Consulta temporariamente indisponível. Inclui `Retry-After: 5`. |

As respostas de progresso e os erros controlados da rota usam
`Cache-Control: private, no-store`. Os erros da rota têm a forma
`{"detail":{"code":"...","message":"..."}}`. A autenticação mantém o formato de erro
existente e o cabeçalho `WWW-Authenticate: Bearer`.

## Exemplos HTTP 200

### Geração pendente

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "PENDING"},
  "isPaused": false,
  "waitReason": null,
  "transfer": null
}
```

### Geração em andamento

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "RUNNING"},
  "isPaused": false,
  "waitReason": null,
  "transfer": null
}
```

### Sucesso aguardando manifesto

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "PENDING_MANIFEST",
    "isTerminal": false,
    "items": []
  }
}
```

### Transferência em processamento

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "PROCESSING",
    "isTerminal": false,
    "items": [{"position": 0, "role": "result", "status": "PROCESSING"}]
  }
}
```

### Resultado parcial ainda ativo

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "PARTIAL",
    "isTerminal": false,
    "items": [
      {"position": 0, "role": "result", "status": "READY", "itemId": "item-exemplo-0"},
      {"position": 1, "role": "result", "status": "PENDING"},
      {"position": 2, "role": "result", "status": "PENDING"},
      {"position": 3, "role": "result", "status": "UNAVAILABLE", "code": "image_result_unavailable"}
    ]
  }
}
```

### Resultado parcial terminal

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "PARTIAL",
    "isTerminal": true,
    "items": [
      {"position": 0, "role": "result", "status": "READY", "itemId": "item-exemplo-0"},
      {"position": 1, "role": "result", "status": "REMOVED"},
      {"position": 2, "role": "result", "status": "READY", "itemId": "item-exemplo-2"},
      {"position": 3, "role": "result", "status": "UNAVAILABLE", "code": "image_result_unavailable"}
    ]
  }
}
```

### Resultado totalmente disponível com montagem

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "READY",
    "isTerminal": true,
    "items": [
      {"position": 0, "role": "montage", "status": "READY", "itemId": "item-exemplo-montagem"},
      {"position": 1, "role": "result", "status": "READY", "itemId": "item-exemplo-1"},
      {"position": 2, "role": "result", "status": "READY", "itemId": "item-exemplo-2"},
      {"position": 3, "role": "result", "status": "READY", "itemId": "item-exemplo-3"},
      {"position": 4, "role": "result", "status": "READY", "itemId": "item-exemplo-4"}
    ]
  }
}
```

### Resultado indisponível

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "UNAVAILABLE",
    "isTerminal": true,
    "items": [{"position": 0, "role": "result", "status": "UNAVAILABLE", "code": "image_result_unavailable"}]
  }
}
```

### Resultado removido

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": {
    "status": "REMOVED",
    "isTerminal": true,
    "items": [{"position": 0, "role": "result", "status": "REMOVED"}]
  }
}
```

### Trabalho aguardando uma nova tentativa

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": "BACKOFF",
  "transfer": {
    "status": "QUEUED",
    "isTerminal": false,
    "items": [{"position": 0, "role": "result", "status": "PENDING"}]
  }
}
```

### Execução interrompida com retomada possível

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": false,
  "waitReason": "RECOVERY",
  "transfer": {
    "status": "QUEUED",
    "isTerminal": false,
    "items": [{"position": 0, "role": "result", "status": "PENDING"}]
  }
}
```

### Trabalho pausado aguardando recuperação

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "SUCCEEDED"},
  "isPaused": true,
  "waitReason": null,
  "transfer": {
    "status": "QUEUED",
    "isTerminal": false,
    "items": [{"position": 0, "role": "result", "status": "PENDING"}]
  }
}
```

### Falha autorizada da geração

```json
{
  "contractVersion": 1,
  "taskId": "000123456789012345678901",
  "generation": {"status": "FAILED"},
  "isPaused": false,
  "waitReason": null,
  "transfer": null
}
```

## Exemplo HTTP 503

```json
{
  "detail": {
    "code": "image_progress_unavailable",
    "message": "Não foi possível consultar o progresso. Tente novamente em instantes."
  }
}
```

## Custo e consistência da leitura

Cada consulta abre uma leitura consistente com uma busca exata do vínculo por `taskId`
limitada a dois resultados. Para uma tarefa gerida, lê também o trabalho e o manifesto.
Cada posição `READY` acrescenta duas leituras de documento, agrupadas em lote, para
verificar o registro oficial e o índice. Um lote totalmente pronto de dez posições
acrescenta até 20 leituras, além das três leituras do vínculo único, do trabalho e do
manifesto. Lotes pendentes e removidos dispensam essa verificação por posição. O endpoint
evita buscas globais, chamadas ao fornecedor, leituras de objetos no Storage, downloads,
revalidação dos bytes e gravações.

Uma consulta que coincide com exclusão pode apresentar o retrato coerente anterior à
remoção ou o posterior. A autorização de acesso ao objeto deve ser confirmada no
momento da leitura da mídia. A emissão de URLs temporárias pertence ao PASSO 7.2.5.F.
O DTO usa campos explícitos e fornece apenas o identificador oficial nos itens disponíveis.

## Adesão futura e rollback

O futuro frontend deverá anunciar suporte ao contrato gerido v1 na negociação de capacidade.
O formato do anúncio ficará definido na etapa de adesão. O servidor deverá combinar
configuração, coorte autorizada, capacidade anunciada e versão suportada. A modalidade
escolhida deve ser persistida antes da criação externa. O cliente deverá validar
`contractVersion` e usar a rota versionada para tarefas geridas. Clientes antigos em cache
continuarão no fluxo legado da modalidade que receberam.

A adesão exige proteção de leitura e integração do frontend concluídas. Nesta etapa o
POST público segue legado, e a rota de progresso somente consulta tarefas geridas
existentes. Suspender novas adesões futuramente preserva a consulta de tarefas geridas
em andamento, concluídas, recuperáveis, pausadas ou afetadas por exclusão. O GET legado
continua bloqueando essas tarefas, inclusive em rollback, e a modalidade original segue
sem conversão.
