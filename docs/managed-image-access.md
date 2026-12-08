# Visualização privada de imagens geridas

O backend autoriza acesso temporário a imagens de geração independente já publicadas.
Use o `itemId` da posição `READY` no [contrato de progresso v1](managed-image-progress-v1.md).
A rota permanece disponível para itens legítimos existentes independentemente da adesão
a novas gerações. Envie a sessão da Xia no cabeçalho `Authorization: Bearer <token>`
da chamada ao backend.

## Contrato HTTP

`POST /media/{item_id}/image-access` usa o identificador oficial do item na biblioteca.
O cliente não envia URL, caminho, geração, bucket ou prazo. Um sucesso retorna:

```json
{
  "itemId": "xia-media-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "url": "<URL V4 temporária do GCS>",
  "expiresAt": "2026-12-08T15:05:00Z",
  "mimeType": "image/png"
}
```

`POST /media/image-access/batch` aceita `{"itemIds":[...]}`, de 1 a 10 identificadores.
Retorna HTTP `200` com `{"items":[...]}`, na ordem solicitada, inclusive repetições.
Cada resultado tem `status: "AVAILABLE"` com os quatro campos da resposta individual,
ou `status: "UNAVAILABLE"` com `itemId` e `code`. A falha de um item não autoriza
os demais. Resultados desconhecidos, não oficiais, removidos ou pertencentes a outro
usuário usam a mesma categoria de indisponibilidade. A API não retorna diagnósticos
individuais nem metadados de outro titular.

| HTTP individual | Código | Tratamento |
|---|---|---|
| `400` | `image_access_invalid_item_id` ou `image_access_invalid_batch` | Corrija o identificador ou o corpo do lote. |
| `401` | Autenticação existente | Restaure a sessão. |
| `404` | `image_access_not_found` | Remova a visualização, inclusive para aliases ou após exclusão lógica. |
| `409` | `image_access_inconsistent` | Preserve o estado em progresso e apresente indisponibilidade da visualização. |
| `503` | `image_access_unavailable` | Respeite `Retry-After: 5` quando a falha abranger a requisição. |

O lote usa os mesmos códigos nas falhas por item. Respostas de autorização usam
`Cache-Control: private, no-store`. As URLs expiram em cinco minutos e autorizam somente
`GET` para a geração registrada. Esse prazo é independente do contexto `ORIGINAL` usado
pelo executor para capturar a mídia. Solicite uma nova autorização pelo mesmo `itemId`
perto da expiração, ou uma vez após uma falha compatível com expiração. Nova autorização
sempre revalida a associação oficial.

## Exclusão, concorrência e regras

A leitura inicial verifica o documento oficial do proprietário, o índice privado e o
manifesto em uma visão consistente do Firestore. Em seguida, o backend verifica metadados
do objeto ativo no bucket autorizado. A geração entra no cálculo da assinatura V4,
junto do método e do tipo de resposta. Outra leitura dos registros oficiais e dos
metadados detecta alterações durante a preparação da URL. Nenhuma operação de GCS
ou assinatura é executada dentro da transação do Firestore.

Um tombstone, um documento ausente ou uma prova divergente observados antes da última
verificação bloqueiam a entrega. Há uma janela entre essa verificação, a resposta HTTP
e o uso da URL. Uma URL já entregue continua sendo uma credencial temporária. Pode
funcionar até expirar se a geração antiga estiver acessível no bucket. A exclusão física,
a política de versões do bucket e as permissões da conta de serviço também influenciam
quando os bytes deixam de ser recuperáveis. Uma geração substituta não é autorizada
pela assinatura anterior.

As regras locais retiram a concessão recursiva de leitura que abrangia `managed`.
Sob `users/{uid}/{swaps,images,videos}/managed/`, o SDK cliente fica sem leitura de
bytes, metadados, listagem ou escrita, inclusive para o titular. Listagens nos diretórios
superiores de resultados também ficam bloqueadas, pois uma permissão de lista não filtra
itens individuais. Objetos e subdiretórios legados continuam com o acesso do titular,
incluindo `managed.png`, `managed-old/` e `batch/managed/`. A biblioteca atual consulta
o Firestore e não depende da listagem da raiz do Storage. Endereços já presentes em
registros da biblioteca podem continuar conhecidos pelo titular, sem permitir a leitura
direta. Essas regras não revogam assinaturas V4, tokens preexistentes ou acesso
administrativo.

Um upload tardio pode criar outra geração física após a remoção lógica. O novo acesso
continua dependente da posição oficial `READY`, e um alias legado para o prefixo
reservado não passa pela resolução existente. A limpeza direcionada de órfãos continua
separada e não é disparada pelo acesso de visualização.

## Entrega no navegador

Mantenha as URLs apenas em memória. Evite persistência, analytics, logs e repasse em
referrers. O backend registra o tipo da exceção em falhas de infraestrutura. Em ambientes
com tracing, mantenha a resposta de autorização e as query strings assinadas fora do
conteúdo coletado. Use a URL em `<img>` para exibição direta e ampliação. Para `fetch`, leitura
dos bytes ou criação de Blob, use a origem autorizada e revogue a URL local do Blob quando
ela deixar de ser usada.
A URL já contém a autorização do GCS e a requisição ao GCS não precisa do token de sessão
da Xia. Limite lotes a dez e mantenha concorrência moderada. Trabalhos com `isTerminal`
ou `isPaused` dispensam polling regular. Para `waitReason` em backoff ou recuperação,
reduza a frequência e mantenha os resultados já disponíveis.

A rota existente de download mantém os modos de entrega, MIME, extensão canônica e
`Content-Disposition`. Continue usando o fallback de extensão do download existente
e preserve o caminho de leitura atual para imagens legadas. URLs V4 de vídeo, validade,
Range e renovação seguem seus contratos anteriores.

O JSON privado e o Cache-Control dos bytes são independentes. Novos uploads de geração
independente gravam `private, no-store, no-transform` no objeto. Se um objeto gerido
anterior estiver sem a política exigida ou com token permanente, a autorização de
visualização falha de forma controlada. Isso pede inspeção administrativa pontual da
geração e da metageração antes da ativação; o GET existente de download preserva seu
comportamento. O backend entrega apenas o descritor, e o GCS entrega os bytes originais.
[Metadados de objetos no Cloud Storage](https://docs.cloud.google.com/storage/docs/metadata).

Antes da ativação, valide CORS no endpoint XML do GCS para as origens reais da interface,
em especial `GET` por fetch/Blob. Libere apenas origens e cabeçalhos necessários.
Verifique o cabeçalho Cache-Control do próprio objeto, a resposta MIME, o comportamento
de versões e a assinatura no ambiente real. Os emuladores e o transporte HTTP simulado
não testam a configuração real do bucket.
[CORS no Cloud Storage](https://docs.cloud.google.com/storage/docs/cross-origin).

## Operação e rollout

A autorização individual usa dois retratos de leitura das associações oficiais, antes
e depois de assinar. As leituras de biblioteca e índice são agrupadas, e o manifesto é
lido uma vez por vínculo em cada retrato. São até seis leituras para um item, 42 para
dez itens do mesmo manifesto e 60 para dez manifestos distintos. Um lote faz até
duas consultas de metadados e uma assinatura por item distinto. Repetições no mesmo
lote compartilham a operação, conservando as posições da resposta. Há até quatro
seções de validação de objeto ou assinatura simultâneas por processo. O backend não
baixa as imagens para autorizar uma visualização e não mantém cache global de URLs.
Em saturação, use os códigos temporários para espaçar novas solicitações.

A ordem prevista é publicar backend compatível, efetivar as regras, integrar o frontend e
validar a visualização autenticada antes de habilitar novas tarefas. Clientes antigos
continuam usando resultados legados. Se já houver itens geridos em algum ambiente,
a aplicação antiga perde o acesso direto a esses itens quando a regra passa a valer.
Planeje a integração do leitor antes de disponibilizar esses itens aos usuários. Se a adesão
for suspensa, mantenha consulta, acesso, exclusão e recuperação de tarefas geridas existentes. A execução supervisionada ainda
requer validar a configuração de origem, as credenciais de assinatura do serviço e o
orçamento de concorrência no Render. Nenhuma regra, configuração de bucket ou serviço
é publicado nesta etapa.
