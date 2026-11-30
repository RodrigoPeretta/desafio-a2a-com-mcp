# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio **A Ponte** (MBA Engenharia de Software com IA, Full Cycle). São dois processos Python:

- **`servidor-mcp/`**: servidor MCP da Central de Salas, em Streamable HTTP na porta **7301** (`/mcp`). Tem 3 tools, 1 resource e o ciclo completo de MRTR na reserva.
- **`agente/`**: agente que é **host MCP por dentro** (descobre e chama as tools do servidor por HTTP) e **servidor A2A v1.0 por fora**, na porta **7300**. O card fica em `/.well-known/agent-card.json` e o JSON-RPC em `/a2a`. Quando o servidor MCP responde `input_required`, a Task A2A pausa em `TASK_STATE_INPUT_REQUIRED`; a continuação `escolha=<sala>` refaz o pedido MCP com um id novo.

| Item | Resultado |
|---|---|
| Validador do starter (`validador/validar.py`) | **36/36**, saída 0, com os dois processos recém-iniciados ([saída completa](#saída-do-validador)) |
| `traceparent` do cliente A2A até o servidor MCP | mesmo trace-id em todos os requests MCP da Task, com span-id novo em cada um |
| Retry do MRTR depois de reiniciar o servidor MCP | conclui a reserva, inclusive quando as alternativas mudaram com o restart |
| `requestState` adulterado, vencido ou com argumentos trocados | `-32602` |
| LLM no caminho de execução | nenhum: o agente interpreta um pedido em formato fixo |

Versões fixas: `mcp==2.3.0` (servidor), `a2a-sdk[http-server]==1.3.1`, `httpx==0.29.0` e `uvicorn==0.55.0` (agente). `dados/`, `validador/` e `exemplos/` não foram alterados.

---

## Como rodar

**Pré-requisitos:**
- **Python 3.11+**. O servidor MCP roda em 3.10+, mas o `uvicorn` do agente exige 3.11.
- **[uv](https://docs.astral.sh/uv/getting-started/installation/)**, que cria os ambientes e instala as versões travadas nos `uv.lock`. Instale com `pip install uv`, `winget install astral-sh.uv` ou `brew install uv`.

Nos exemplos, `python3` é o nome no Linux e no macOS; no Windows, use `python`.

### 1. Clonar

```bash
git clone https://github.com/RodrigoPeretta/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
```

### 2. Terminal 1: servidor MCP (porta 7301)

O servidor exige a variável `REQUEST_STATE_SECRET`, com no mínimo 32 bytes aleatórios, e não sobe sem ela. Gere a sua; o valor nunca vai para o repositório.

```bash
cd servidor-mcp
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run python servidor.py
```

No PowerShell:

```powershell
cd servidor-mcp
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
uv run python servidor.py
```

O stderr deste terminal registra cada request: `[mcp] method=... id=... traceparent=...`.

> Para testar o retry depois de um restart, reinicie o servidor **neste mesmo terminal**, com a mesma variável exportada. Um segredo diferente invalida, de propósito, os `requestState` emitidos antes.

### 3. Terminal 2: agente (porta 7300)

```bash
cd agente
uv run python agente.py
```

O agente procura o servidor MCP em `http://127.0.0.1:7301/mcp`. As variáveis opcionais são `MCP_URL`, `AGENTE_PORT` e `AGENTE_URL`.

### 4. Terminal 3: validador

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

O validador imprime um trace-id. Procure esse valor no stderr do terminal 1 para ver a propagação do `traceparent`.

### 5. Conferências manuais (opcional)

As reservas vivem em memória e o validador ocupa a Fusca e a Mirante das 14h às 15h. Por isso, **antes deste roteiro, reinicie os dois processos**; sem isso, a Garagem das 14h não terá alternativas.

```bash
# Agent Card
curl -s http://localhost:7300/.well-known/agent-card.json

# Pedido de sala ocupada (corpo do exemplo 08): Task em TASK_STATE_INPUT_REQUIRED
# com a mensagem "alternativas: sala-fusca, sala-mirante"
python3 -c "import json; print(json.dumps(json.load(open('exemplos/wire/08-a2a-send-message.json'))['request']['body']))" > /tmp/pedido.json
curl -s -X POST http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' -d @/tmp/pedido.json

# Continuação (troque <TASK_ID> pelo id devolvido): COMPLETED com o artifact "reserva"
curl -s -X POST http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":2,"method":"SendMessage","params":{"message":{"messageId":"m2","role":"ROLE_USER","parts":[{"text":"escolha=sala-mirante"}],"taskId":"<TASK_ID>"}}}'
curl -s -X POST http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":3,"method":"GetTask","params":{"id":"<TASK_ID>"}}'
```

No servidor MCP direto, os corpos de `exemplos/wire/03`, `04`, `06` e `11` funcionam como estão. Para o retry, troque só o `requestState` do `04` pelo devolvido pelo `03`. A chave da pergunta é a mesma dos exemplos: `__main__:escolha_de_sala`.

---

## Onde a ponte acontece

A ponte está em [`agente/executor.py`](agente/executor.py), em dois métodos do `ExecutorCentralDeSalas`.

**Ida:** em `_pausar` (linhas 159–172), o resultado `input_required` que o cliente MCP devolve cru vira `TASK_STATE_INPUT_REQUIRED`.
- O agente lê a chave da pergunta e o `enum` da elicitation.
- Guarda numa `Pausa` (linha 47) os argumentos originais, a chave, as opções, o `requestState` (linha 168), a versão da política e o trace-id, em `self.pausas[task_id]`. É um dicionário privado do processo (linha 92) e nunca aparece no card, no artifact ou em mensagem A2A.
- Publica `requires_input` com a linha exata `alternativas: <ids>`, na ordem do enum (linha 172).

**Volta:** em `_retomar` (linhas 131–150), o `SendMessage` de continuação com `taskId` traz `escolha=<id>` ou `escolha=recusar`.
- Escolha fora do enum: a Task continua pausada e a lista se repete.
- Escolha válida: a Task volta a `WORKING`, a pausa sai da memória e o agente repete o `tools/call` com os mesmos argumentos, um id JSON-RPC novo (o cliente em [`agente/cliente_mcp.py`](agente/cliente_mcp.py) numera cada request, linha 57), `inputResponses` na mesma chave e o `requestState` ecoado sem modificação (linha 145).
- O resultado vira `COMPLETED` com o artifact `reserva`, `CANCELED` (recusa) ou `FAILED` (`isError` da tool).

No servidor, o outro lado do MRTR está em `reservar_sala` ([`servidor-mcp/servidor.py`](servidor-mcp/servidor.py), linha 240):
- Na primeira rodada, havendo conflito, `_perguntar` (linha 215) devolve um `InputRequiredResult` com a elicitation em form mode e o estado `{args, opcoes}`.
- No retry (`ctx.request_state is not None`, linha 242), o pedido é **reconstruído do próprio `requestState`**: argumentos e alternativas selados, e não os reenviados.

---

## Decisões técnicas

### Proteção do `requestState` e por quanto tempo ele vale

- **Integridade e sigilo:** o estado é selado pelo `RequestStateBoundary` do SDK MCP com **AES-256-GCM**, que cifra e autentica. A chave vem de `REQUEST_STATE_SECRET` e é derivada por HKDF-SHA256 ([`servidor.py`](servidor-mcp/servidor.py), linhas 30–43). O cliente vê só um token opaco `v1.…`.
- **Por que uma chave fixa:** o padrão do SDK é uma chave aleatória por processo (`RequestStateSecurity.ephemeral()`), o que invalidaria todo retry depois de um restart. Com a chave vinda do ambiente, o estado continua válido no processo novo.
- **Validade de 10 minutos** (`ttl=600`, linha 27), dentro da faixa de 5 a 30 minutos pedida. Depois disso, o token é rejeitado.
- **Amarração ao pedido:** o envelope também guarda o método, a tool e um digest dos argumentos. Token adulterado, vencido ou reapresentado com argumentos diferentes recebe `-32602` ("Invalid or expired requestState"), e o motivo real só vai para o log do servidor.
- **O estado carrega o pedido inteiro** (argumentos e alternativas oferecidas), e o servidor não guarda nada entre as rodadas. No retry, só vale uma das alternativas seladas.

### Onde fica o estado das Tasks

- **Tasks A2A:** ficam em memória do processo do agente, num `InMemoryTaskStore` do `a2a-sdk` ([`agente/tarefas.py`](agente/tarefas.py)).
- **Pausas:** ficam num dicionário do executor, `self.pausas`, indexado pelo id da Task. Assim duas Tasks pausadas ao mesmo tempo nunca trocam de `requestState`. As pausas não vão nos metadados da Task porque o `GetTask` os exporia.
- **Reservas:** ficam em memória do servidor MCP, sem persistência em disco (fora de escopo).

### MRTR com `InputRequiredResult` no corpo da tool, e não com resolvers

A primeira versão usava os resolvers do SDK (`Resolve(...)` + `Elicit`), que **recalculam a pergunta a cada rodada** e só aceitam a resposta se a pergunta for idêntica à feita antes. Isso quebra um caso exigido:
1. a Mirante está reservada, então a pergunta oferece `[sala-fusca]`;
2. o servidor reinicia, as reservas em memória somem e a Mirante fica livre;
3. no retry, a pergunta recalculada vira `[sala-fusca, sala-mirante]`;
4. o SDK pergunta de novo em vez de concluir.

Como o enunciado pede que o servidor "reconstrua o pedido a partir do próprio `requestState`", a tool passou a devolver um `InputRequiredResult` com o estado próprio. O SDK continua selando, conferindo e vencendo esse estado. O `-32021` (cliente sem elicitation em form mode) passou a ser verificado na tool, com `data.requiredCapabilities`.

### Cliente MCP próprio no agente (httpx), e não o cliente do SDK

- O cliente do SDK, com callback de elicitation, **responde a pergunta sozinho**, e a Task nunca pausaria.
- Ele também declara `{"elicitation": {"form": {}, "url": {}}}`, enquanto o enunciado pede exatamente `{"elicitation": {"form": {}}}`.
- Por isso, [`agente/cliente_mcp.py`](agente/cliente_mcp.py) fala JSON-RPC por HTTP e devolve o `input_required` cru. Cada request leva o `_meta` completo (`protocolVersion`, `clientInfo`, `clientCapabilities`, `traceparent`) e os headers espelhados (`MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`). Nada é inferido de request anterior.

### `traceparent`

O trace-id vem do header `traceparent` da chamada A2A; sem ele, o agente gera um novo. Esse trace-id fica fixo para a Task inteira, inclusive na continuação, e cada request MCP leva um span-id novo. O servidor registra o valor no stderr.

### Duas adaptações ao `a2a-sdk` 1.3.1 (com a evidência)

**1. Header `A2A-Version` ausente.** O SDK trata a ausência do header como versão 0.3 e recusa `SendMessage` e `GetTask` com `-32009`. Trecho de `a2a/utils/version_validator.py`:

```python
if not actual_version:
    return constants.PROTOCOL_VERSION_0_3
```

O validador não envia esse header. O agente usa o ponto de extensão `context_builder` do próprio SDK (`ContextoVersao10` em [`agente/agente.py`](agente/agente.py)): sem header, assume `1.0`, a única versão que o card declara. Isso é seguro porque `SendMessage` e `GetTask` só existem na v1.0 (na 0.3 eram `message/send` e `tasks/get`), e um cliente que envia o header continua sendo validado pelo SDK.

**2. Mensagem corrente no `history`.** O SDK só move `status.message` para o `history` quando chega o status seguinte. Trecho de `a2a/server/tasks/task_manager.py`:

```python
if task.status.HasField('message'):
    task.history.append(task.status.message)
```

Com isso, a última mensagem do agente (a pausa, a confirmação ou o erro da tool) ficaria fora do histórico, e o enunciado pede o erro da tool "visível no histórico da Task". `TaskStoreComHistoricoCompleto` ([`agente/tarefas.py`](agente/tarefas.py)) mantém a mensagem corrente também no `history`, sem duplicatas (por `messageId`). A resposta do `SendMessage` e o `GetTask` mostram o mesmo histórico.

### Outras decisões

- **Verificações por Task:** o agente rediscobre as tools (`tools/list`) e relê `politica://uso` a cada Task nova. O custo é trivial e nenhuma Task depende de estado de outra.
- **Ordem das validações:** sala, depois intervalo, janela e duração ([`servidor-mcp/dominio.py`](servidor-mcp/dominio.py), `validar`). Um pedido que viola mais de uma regra recebe a mensagem da primeira violada. O enunciado não fixa essa ordem.
- **Mensagens próprias**, onde o enunciado não fixa texto:
  - `Data/hora invalida: <valor>` (data malformada);
  - `Escolha invalida: ...` e `Sala ocupada no intervalo: ...` (retry);
  - `Pedido invalido: ...` (pedido A2A fora do formato);
  - `Reserva nao realizada: alternativas recusadas.` (CANCELED).
- **Formatos do SDK:** o `GetTask` devolve a Task direto em `result` (o exemplo 09 usa `result.task`; o validador aceita os dois), e os ids de Task são UUIDs.

---

## Saída do validador

Última execução, numa cópia limpa do repositório (sem `.venv`, seguindo os passos acima) e com os dois processos recém-iniciados:

```text
trace-id desta execucao: 9a6a9625fc3a7205bf7499f660e2135a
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
