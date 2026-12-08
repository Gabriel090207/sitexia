# Execução interna de imagens geridas

`ManagedImageWorker.run_once(limit=20, concurrency=2, start_seconds=30, after=None, stop=None)`
executa uma página em um processo confiável do backend. O chamador fornece o bucket e as políticas
existentes de download, validação, isolamento e recursos. As entradas privadas já vinculadas pelo
backend são a origem dos trabalhos. A aplicação HTTP, o navegador e o fluxo público de geração
continuam sem iniciar essa execução.

O retorno contém resultados por trabalho, o estado do ciclo e `next_cursor`. Os resultados são
categorias internas para supervisão. Um cursor delimita uma passagem. Em uma nova passagem,
comece sem cursor para encontrar trabalhos reagendados ou aquisições expiradas que passaram
a preceder a página anterior. O limite aceito é de 1 a 100 trabalhos por página. O supervisor pode
sinalizar um `asyncio.Event` em `stop` para impedir admissões subsequentes. `start_seconds`
limita a admissão de novos trabalhos, inclusive a espera por capacidade. Trabalhos já iniciados
drenam as operações em andamento.

## Descoberta e coordenação

A consulta é limitada a `image_generation_work`, filtra o intervalo de timestamps de `nextCheckAt` e ordena por `nextCheckAt ASC, __name__ ASC`. Empates usam o identificador do
documento como cursor. A projeção inclui somente o horário e o proprietário. O tempo de leitura
do Firestore delimita as entradas vencidas, e a aquisição confere novamente a elegibilidade.
Documentos sem `nextCheckAt` ficam fora da consulta. A ordem utiliza o índice ascendente
de campo único de `nextCheckAt`, com `__name__` na mesma direção. Se a indexação desse campo
estiver desabilitada no ambiente de destino, será necessário reabilitá-la antes de supervisionar
a execução. As consultas e a ordenação foram exercitadas no emulador.

O lease do trabalho dura 60 segundos por padrão, com renovação a cada 15 segundos.
A ordem é capacidade local, aquisição do trabalho, validação de intenção e titularidade,
observação autorizada quando necessária e aquisição do manifesto pelo executor. A aquisição
do trabalho usa o horário de leitura do Firestore e registra executor, sequência monotônica,
nonce e expiração. Aquisição, renovação e despacho usam atualização condicionada à versão
do documento, com até três tentativas em caso de disputa e releitura de confirmação em
caso de resposta inconclusiva. A projeção de progresso e o reagendamento só aceitam a aquisição vigente.
A decisão financeira e a fase são protegidas na mesma transação. Na criação inicial, a
precondição de inexistência do manifesto e a verificação da aquisição do trabalho fazem parte
da mesma transação, sem leitura transacional do manifesto. O lease de mídia continua a
proteger as gravações de evidência, a publicação e a confirmação. A aquisição do trabalho é
revalidada antes de cada execução de mídia. A perda de renovação cancela e drena a execução.
Cada aquisição expirada permite que outro processo retome o trabalho.

O progresso do despacho é uma projeção para agendamento, recalculada a partir das posições
e do lease do manifesto em cada retomada. Uma posição futura aguarda seu `available_at` e uma
posição interrompida pode retomar após a expiração da aquisição. `PARTIAL` pode ser terminal.
Posições `READY`, `REMOVED` e `UNAVAILABLE` não reabrem a agenda. Uma remoção após despacho
terminal pode alterar o estado atual do manifesto. Leituras de disponibilidade devem usar o
manifesto, que permanece a autoridade, inclusive nesse caso.

## Capacidade, origens e recuperação

Mantenha um trabalhador por processo e event loop. A capacidade admitida é o menor valor
entre os limites configurados de trabalhos, posições, downloads, validações, publicações
e `temporary_bytes // (2 * download_limits.byte_limit)`. A concorrência solicitada para o
ciclo pode reduzi-la. Cada trabalho percorre suas posições em sequência. O executor
compartilhado conserva os limites individuais de tempo, tamanho, arquivos temporários e
isolamento, e o orquestrador reserva capacidade de todos os estágios antes da observação.
Com dez posições, o tempo acumulado de operações de mídia ainda importa mesmo sem fila
local de espera por recursos. Lotes que excedem o limite de posições por execução podem
usar mais de uma execução do mesmo executor enquanto a observação original continua válida.

O contexto `ORIGINAL` dura até cinco minutos em memória e só serve ao manifesto vencedor.
Esse prazo não atesta a duração das URLs externas nem garante que todo lote termine sob
latência ou falhas. Após reinício, o executor tenta confirmar o objeto privado primeiro.
Se precisar da origem, `RENEWED` requer SHA-256 e tamanho prévios e a comparação dos bytes
na mesma posição. Sem referência original ou prova suficiente, a posição permanece sem
captura segura. O recuperador não cria nova geração.

O supervisor fornece `MediaOriginPolicy` com hosts exatos revisados e portas autorizadas
(443 por padrão). A configuração padrão tem lista vazia e deixa o ciclo inativo, preservando
trabalhos pendentes. Os hosts de produção precisam de verificação antes de qualquer
ativação. A resposta externa jamais concede autorização a uma origem. O downloader exige
HTTPS, rejeita credenciais na URL e redirecionamentos, valida as respostas DNS e os
endereços não públicos, fixa o endereço da conexão preservando a autoridade TLS, e aplica
limites independentes de tamanho, blocos e tempos de conexão, leitura e operação.

Um trabalho sem manifesto faz uma consulta externa por observação. Um manifesto existente
elimina essa consulta. Quando a recuperação precisa de uma referência renovada, uma lista
válida fica limitada ao resolvedor da execução e à janela efêmera, e pode servir a várias
posições. Há uma leitura paginada por ciclo. Cada trabalho usa leituras diretas da reserva,
do registro privado e do manifesto, gravações de aquisição/renovação/despacho e as
gravações já existentes por posição. Manifestos concluídos não exigem varredura periódica.

`PENDING` e `RUNNING` são reavaliados após 20 segundos, sem gastar tentativas de mídia.
Falhas transitórias de observação e despacho usam atraso exponencial com jitter a partir
de 10 segundos, limitado a 300 segundos, e pausam após oito falhas consecutivas. O progresso
regular zera a sequência. Erros definitivos saem da agenda. A retomada de um trabalho
pausado exige revisão e decisão administrativa sobre seu agendamento e contador privados.
Tentativas por posição e recuperação de objetos já enviados no limite permanecem sob a
política do executor. Reinicializações e falhas de mídia preservam a decisão financeira.

O prazo de admissão não é um limite de encerramento do processo. O cancelamento aguarda a
drenagem de threads e os timeouts das operações correspondentes, incluindo os RPCs de
publicação (30 segundos por chamada). Uma interrupção forçada
depende da expiração dos leases para retomada. Os limites descritos são locais a cada
processo. A execução supervisionada no Render exige configurar políticas de origem,
orçamentos e concorrência por instância e verificar a latência real. Validações locais
exercitam os contratos e não medem capacidade do Render.

`ManagedMediaDeletion` e `ManagedMediaOrphanCleanup` continuam disponíveis para operações
administrativas direcionadas por item. Uma futura supervisão deve acompanhá-los
separadamente, incluindo intenções de exclusão pendentes e proveniência de uploads
tardios. O trabalhador de imagem não agenda essas operações nem varre o bucket.
