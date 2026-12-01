# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio do MBA Engenharia de Software com IA (curso de MCP e A2A).

Dois processos Python independentes, que conversam só por HTTP:

| Processo | Porta | Endpoints | Papel |
|---|---|---|---|
| `servidor-mcp/servidor.py` | `7301` | `POST /mcp` (Streamable HTTP, MCP `2026-07-28`) | Domínio das salas: três tools, o resource `politica://uso`, os erros e o ciclo de MRTR |
| `agente/agente.py` | `7300` | `GET /.well-known/agent-card.json`, `POST /a2a` (A2A 1.0, JSON-RPC) | Servidor A2A por fora e host MCP por dentro. Traduz protocolo e não conhece regra de sala |

O agente não importa nada do servidor. Ele descobre a tool por `tools/list`, lê a política por `resources/read` e chama `tools/call` como qualquer cliente MCP.

## Como rodar

Pré-requisitos: [uv](https://docs.astral.sh/uv/) 0.13 ou superior. O `uv` baixa o Python 3.11 se ele não estiver instalado. O validador precisa de Python 3.10 ou superior e não tem dependências.

```bash
git clone https://github.com/jrmsz1/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
```

**1. Gere a chave de integridade do `requestState`** (32 bytes aleatórios, em hex). Ela nunca entra no repositório. Guarde o valor fora do repositório se quiser que um `requestState` continue válido entre reinícios do servidor:

```bash
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
```

No PowerShell:

```powershell
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
```

**2. Terminal 1, servidor MCP** (o log de requests sai no stderr deste terminal):

```bash
cd servidor-mcp
uv run python servidor.py
```

Sem `REQUEST_STATE_SECRET`, ou com menos de 32 bytes, o processo se recusa a subir.

**3. Terminal 2, agente A2A:**

```bash
cd agente
uv run python agente.py
```

Na primeira execução, `uv run` cria o `.venv` de cada processo a partir do `uv.lock`.

**4. Terminal 3, validador** (com os dois processos recém-iniciados):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

As reservas ficam em memória. Para rodar o validador de novo, reinicie os dois processos antes.

### Variáveis de ambiente

| Variável | Padrão | Processo |
|---|---|---|
| `REQUEST_STATE_SECRET` | nenhum (obrigatória) | servidor MCP |
| `MCP_HOST`, `MCP_PORT` | `127.0.0.1`, `7301` | servidor MCP |
| `AGENTE_HOST`, `AGENTE_PORT` | `127.0.0.1`, `7300` | agente |
| `AGENTE_URL` | `http://<AGENTE_HOST>:<AGENTE_PORT>` (URL pública usada no Agent Card) | agente |
| `MCP_URL` | `http://127.0.0.1:7301/mcp` | agente |

### Versões travadas

Cada processo tem o próprio `pyproject.toml`, com as dependências diretas fixadas com `==`, e o próprio `uv.lock`.

| Pacote | Versão | Uso |
|---|---|---|
| `mcp` (SDK oficial Python, v2) | `2.3.0` | servidor MCP e cliente MCP do agente |
| `mcp-types` | `2.3.0` | dependência do `mcp` |
| `a2a-sdk[http-server]` (SDK oficial, A2A 1.0) | `1.4.0` | servidor A2A |
| `starlette` / `uvicorn` | `1.10.0` / `0.55.0` | HTTP |
| `pydantic` | `2.14.4` | schemas |
| `cryptography` | `50.0.2` | AES-256-GCM do `requestState`, via SDK |

Não há SDK de provedor de LLM em nenhum dos dois locks. O agente decide por regra fixa e responde sempre igual ao mesmo pedido.

## Onde a ponte acontece

Tudo fica em `agente/agente.py`, na classe `AgenteDeSalas`.

**De `input_required` para `TASK_STATE_INPUT_REQUIRED`.** O agente chama `reservar_sala` com `session.call_tool(..., allow_input_required=True)`. Não registra callback de elicitation, então o `InputRequiredResult` chega cru, em vez de o SDK responder a pergunta sozinho. Em `_traduzir` (`agente/agente.py:243`), o ramo `isinstance(resultado, mcp_types.InputRequiredResult)` (linha 246) faz quatro coisas:

1. Confere que veio uma única elicitation em form mode.
2. Lê as opções do `requestedSchema`: o `enum`, ou o `const` quando há uma alternativa só.
3. Guarda uma `Pausa` em `self.pausas[task_id]` (linha 253). Ela leva os argumentos originais, a chave do `inputRequests`, o `requestState` opaco, as opções, a versão da política e o trace-id.
4. Põe a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem exata `alternativas: <ids>`, na ordem do enum.

**O `requestState` voltando para o servidor.** O `SendMessage` de continuação traz o `taskId` e cai em `_continuacao` (`agente/agente.py:204`):

- Com uma escolha fora das opções, a Task continua pausada e a mesma linha de alternativas é repetida.
- Com uma escolha válida, ou com `escolha=recusar` (que vira `action: decline`), o agente repete o `tools/call` original. Ele leva `inputResponses={chave: resposta}` e `request_state=pausa.request_state` sem modificação (linhas 231 e 232).

O SDK cria um id JSON-RPC novo a cada request, então o retry nunca reaproveita o id do request inicial. O resultado volta por `_traduzir`:

| Resultado do retry | Estado final da Task |
|---|---|
| Reserva criada | `TASK_STATE_COMPLETED`, com o artifact `reserva` |
| `reservado: false` | `TASK_STATE_CANCELED` |
| `isError: true` | `TASK_STATE_FAILED`, com a mensagem da tool |

**Do lado do servidor**, o MRTR é a forma nativa do SDK. O resolver `escolha_de_sala` (`servidor-mcp/servidor.py:176`) roda antes do corpo de `reservar_sala` a cada rodada:

- Sem conflito, devolve `None` e não pergunta nada.
- Com conflito e alternativas, devolve `Elicit(...)` com o enum calculado. O SDK transforma isso em `input_required`, e a chave do `inputRequests` é `__main__:escolha_de_sala`.
- Sem alternativas, levanta `ToolError("Sem alternativas disponiveis no intervalo")`.

No retry, o SDK injeta a resposta da elicitation no parâmetro `escolha` da tool, como `ElicitationResult`. Accept reserva a sala escolhida. Decline e cancel devolvem `reservado: false` e `motivo: "recusado"`, sem `isError`.

## Decisões técnicas

### Proteção do `requestState`

A proteção usa `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)` (`servidor-mcp/servidor.py:154`), que é o utilitário do próprio SDK MCP. O `RequestStateBoundary` do SDK sela cada `requestState` que sai e verifica cada um que volta:

- **Algoritmo:** AES-256-GCM, com chave derivada do segredo por HKDF-SHA256. É AEAD, então o token sai cifrado e autenticado, e não apenas assinado.
- **Envelope:** o token carrega `iat`, `exp`, método, nome da tool, digest dos argumentos e audiência (`central-de-salas`).
- **Validade:** 600 segundos (10 minutos), dentro da faixa de 5 a 30 minutos.
- **Rejeição:** um token adulterado, expirado ou apresentado com argumentos diferentes dos selados recebe `-32602` com a mensagem `Invalid or expired requestState`. O motivo real vai só para o log do servidor (`seal`, `expired`, `request binding`).
- **Argumentos adulterados no retry:** o servidor recusa o estado, que é um dos dois caminhos aceitos pelo enunciado.
- **Sem memória entre rodadas:** o servidor não guarda nada entre o `input_required` e o retry. O pedido é reconstruído a partir dos argumentos autenticados pelo digest selado e da resposta da elicitation. Por isso um retry funciona depois de reiniciar o processo, desde que a chave seja a mesma.
- **Chave:** vem só do ambiente. Não há segredo no código nem no repositório.

### Estado das Tasks

As Tasks ficam no `InMemoryTaskStore` do SDK A2A. O estado da ponte (`Pausa`) fica num dicionário em memória do agente, indexado pelo id da Task. Cada Task tem a própria `Pausa`, então duas Tasks pausadas ao mesmo tempo não trocam de `requestState`. Esse dicionário nunca é serializado para o cliente A2A: o `requestState` não aparece no card, nas mensagens, no histórico nem no artifact.

Estado terminal é definitivo. O handler do SDK recusa um `SendMessage` para uma Task `COMPLETED`, `CANCELED` ou `FAILED` com o erro `-32004`. As reservas também ficam em memória no servidor MCP, e o enunciado permite isso.

### Contexto, descoberta e log

- **Descoberta:** a cada Task, o agente faz `tools/list` e confere que `reservar_sala` está anunciada. Depois lê `politica://uso` e extrai a versão da primeira linha. Só então chama a tool. Não existe lista fixa de tools no código.
- **Trace context:** o `traceparent` do header A2A é propagado no `_meta` de todo request MCP daquela Task. O trace-id é o mesmo e o span-id é novo a cada request. Se a continuação chegar sem header, vale o trace-id da Task. Se o cliente A2A não mandar `traceparent`, o agente cria um trace-id para a Task.
- **Log:** o servidor MCP registra no stderr cada POST, inclusive os rejeitados antes do dispatch, numa linha `mcp method=... id=... name=... traceparent=... caps=...`. Quem faz isso é um middleware ASGI de leitura (`LogDeRequests`, `servidor-mcp/servidor.py:227`). Não é usado o logging depreciado do protocolo.
- **Validações de protocolo:** todo o resto fica a cargo do SDK MCP: `_meta` obrigatório (`-32602`/400), headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name` que divergem do corpo (`-32020`/400), capability ausente (`-32021`/400 com `data.requiredCapabilities`) e resource inexistente (`-32602`).

### Dois ajustes mínimos sobre os SDKs

O resto é uso direto das APIs. Estes são os dois únicos ajustes:

1. **Capabilities do cliente MCP** (`ClienteMCP`, `agente/agente.py:69`). O `ClientSession` do SDK só anuncia elicitation quando há um callback registrado, e nesse caso anuncia `{"form": {}, "url": {}}`. O agente não pode usar callback, porque precisa enxergar o `input_required` cru, e só atende form mode. A subclasse fixa as capabilities em exatamente `{"elicitation": {"form": {}}}`.
2. **Header `A2A-Version` ausente** (`ContextoSomenteV1`, `agente/agente.py:294`). O SDK A2A 1.4.0 segue a regra da spec 1.0: sem o header, assume `0.3` e recusa o request com `-32009 VERSION_NOT_SUPPORTED`. O validador oficial envia requests 1.0 (`SendMessage`, `ROLE_USER`) sem esse header. Como o endpoint `/a2a` só serve o binding 1.0, um `ServerCallContextBuilder` trata o header ausente como `1.0`. Esse builder é o ponto de extensão público do SDK. Um header explícito com outra versão continua sendo recusado pelo SDK.

### Divergências aceitas pelo enunciado

- **Tool inexistente:** o SDK MCP Python devolve `isError: true` com `Unknown tool: ...`, e não `-32602`. O enunciado aceita as duas formas.
- **Mensagens de erro:** o SDK prefixa os erros de execução com `Error executing tool <nome>: `. O enunciado aceita o prefixo, e o texto da regra aparece exatamente como definido.
- **`GetTask`:** o SDK A2A devolve a `Task` diretamente em `result`, como manda a spec 1.0. O exemplo `09` mostra `result.task`, e o validador aceita as duas formas. O `SendMessage` devolve `result.task`.
- **`MCP-Protocol-Version: 2025-11-25`:** o SDK MCP roteia o request pela era indicada no header. Um header de era anterior vai para o transporte legado, em vez de ser comparado com o `_meta`. Dentro da era `2026-07-28`, um header que diverge da versão no `_meta` recebe `-32020`, como foi verificado.

### Limitações aceitas

- As reservas e as Tasks vivem em memória e se perdem num restart.
- Sem streaming, push notification, autenticação ou card estendido. Tudo isso está fora de escopo.
- O pedido A2A só é aceito no formato fixo `reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>`. A resposta à pausa é `escolha=<id>` ou `escolha=recusar`.
- A janela de uso é avaliada no fuso fixo `-03:00`, como diz a política. O Brasil não tem horário de verão desde 2019.

## Verificações manuais (Fluxo do avaliador)

Executadas contra os dois processos, além do validador:

| Verificação | Resultado observado |
|---|---|
| Passo 3: Agent Card | `supportedInterfaces[0]` = `{"url": "http://127.0.0.1:7300/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}` e skill `reservar-sala` |
| Passo 5: `tools/list` antes do primeiro `tools/call`, com o trace-id do validador | stderr: `tools/list id=1`, depois `resources/read id=2`, depois `tools/call id=3`, todos com o mesmo trace-id e span-ids diferentes |
| Passo 6: retry com id novo | stderr da execução final do validador: `tools/call id=6` (input_required) e depois `tools/call id=7` (retry da verificação 30). Na execução manual: `id=3` e depois `id=4` |
| Passo 7: sala-garagem das 14h às 15h | `TASK_STATE_INPUT_REQUIRED`, mensagem `alternativas: sala-fusca, sala-mirante` |
| Passo 8: `escolha=sala-mirante` e `GetTask` | `TASK_STATE_COMPLETED`, artifact `{"reserva": "res-0003", "sala": "sala-mirante", ..., "politica": "2026-11-01"}` |
| Passo 9: `escolha=recusar` | `TASK_STATE_CANCELED` |
| Passo 10: `sala=sala-inexistente` | `TASK_STATE_FAILED`, mensagem `Error executing tool reservar_sala: Sala inexistente: sala-inexistente` |
| Passo 11: `requestState` com um caractere trocado | HTTP 400, `-32602 Invalid or expired requestState` (log: `seal`) |
| Passo 12: retry depois de reiniciar o servidor MCP | HTTP 200, `resultType: complete`, reserva criada na sala escolhida |
| Passo 13: conflito sem capability de elicitation | HTTP 400, `-32021`, `data.requiredCapabilities = {"elicitation": {"form": {}}}` |
| TTL vencido: token resselado com a mesma chave e `exp` no passado | HTTP 400, `-32602` (log: `expired`) |
| Retry com argumentos diferentes dos selados | HTTP 400, `-32602` (log: `request binding`), sem reserva |
| `Mcp-Name` ou `Mcp-Method` divergente do corpo | HTTP 400, `-32020` |
| Capabilities declaradas pelo agente | stderr: `caps={"elicitation":{"form":{}}}` em todos os requests do agente |
| Continuação em Task terminal | erro `-32004` (`Task ... is in terminal state`) |
| Vazamento | nem `GetTask` de uma Task pausada nem o card contêm `requestState` ou o token |

## Saída do validador

Última execução, com os dois processos recém-iniciados (`exit code 0`):

```text
trace-id desta execucao: 2735604c09d7961ad82b02c898e2637c
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

O trace-id `2735604c09d7961ad82b02c898e2637c` aparece em 8 linhas do stderr do servidor MCP. Por exemplo:

```text
mcp method=tools/list id=1 name=- traceparent=00-2735604c09d7961ad82b02c898e2637c-ac747b26c7f7946e-01 caps={"elicitation":{"form":{}}}
mcp method=resources/read id=2 name=politica://uso traceparent=00-2735604c09d7961ad82b02c898e2637c-aef63341a0ff9a9b-01 caps={"elicitation":{"form":{}}}
mcp method=tools/call id=3 name=reservar_sala traceparent=00-2735604c09d7961ad82b02c898e2637c-bc6321128defcbb1-01 caps={"elicitation":{"form":{}}}
```
