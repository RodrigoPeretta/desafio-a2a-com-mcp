"""O executor do agente: recebe a mensagem A2A, fala MCP por dentro e publica a Task.

O agente traduz protocolo, não domínio: não sabe de conflito, política nem
alternativas. Ele só interpreta o pedido em formato fixo, chama a tool e
converte o resultado MCP em estado de Task A2A.

A PONTE (o que dá nome ao desafio) está em dois pontos deste arquivo:
- `_pausar`: o `input_required` do MCP vira TASK_STATE_INPUT_REQUIRED, e o
  requestState fica guardado em `self.pausas`, ligado ao id da Task;
- `_retomar`: o `escolha=` da continuação A2A vira o retry MCP, com id novo,
  inputResponses na mesma chave e o requestState ecoado sem modificação.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass

import httpx
from a2a.helpers.proto_helpers import new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState

from cliente_mcp import (
    ClienteMCP,
    ErroMCP,
    novo_traceparent,
    pergunta_de,
    resposta_aceita,
    resposta_recusa,
    trace_id_de,
    versao_da_politica,
)

CAMPOS_DO_PEDIDO = ("sala", "inicio", "fim", "responsavel")
RECUSAR = "recusar"


class PedidoInvalido(Exception):
    pass


@dataclass(frozen=True)
class Pausa:
    """Tudo que o agente precisa para retomar uma Task pausada. Nunca sai do processo.

    `request_state` é opaco: o agente guarda e devolve, sem abrir nem interpretar.
    """

    argumentos: dict      # os mesmos argumentos do tools/call original
    chave: str            # chave do inputRequests, atribuída pelo servidor MCP
    opcoes: tuple[str, ...]  # o enum da elicitation, na ordem recebida
    request_state: str
    versao_politica: str
    trace_id: str


def interpretar_pedido(texto: str) -> dict:
    """'reservar sala=X inicio=Y fim=Z responsavel=W' -> dict. Formato fixo, sem LLM."""
    palavras = texto.split()
    if not palavras or palavras[0] != "reservar":
        raise PedidoInvalido("Pedido invalido: use 'reservar sala=... inicio=... fim=... responsavel=...'")
    pares = dict(p.split("=", 1) for p in palavras[1:] if "=" in p)
    faltando = [c for c in CAMPOS_DO_PEDIDO if not pares.get(c)]
    if faltando:
        raise PedidoInvalido(f"Pedido invalido: faltam {', '.join(faltando)}")
    return {c: pares[c] for c in CAMPOS_DO_PEDIDO}


def interpretar_escolha(texto: str) -> str | None:
    """'escolha=sala-fusca' -> 'sala-fusca'; qualquer outra coisa -> None."""
    texto = texto.strip()
    return texto.split("=", 1)[1].strip() if texto.startswith("escolha=") else None


def linha_de_alternativas(opcoes: tuple[str, ...]) -> str:
    """Exatamente 'alternativas: a, b', na ordem do enum (o avaliador compara byte a byte)."""
    return "alternativas: " + ", ".join(opcoes)


def log(texto: str) -> None:
    print(f"[agente] {texto}", file=sys.stderr, flush=True)


class ExecutorCentralDeSalas(AgentExecutor):
    def __init__(self, mcp: ClienteMCP) -> None:
        self.mcp = mcp
        # Estado das Tasks pausadas, por id de Task. Em memória do processo do agente.
        self.pausas: dict[str, Pausa] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:  # SendMessage sem taskId: Task nova (SUBMITTED)
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        texto = context.get_user_input()

        try:
            if task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED and task.id in self.pausas:
                await self._retomar(updater, task.id, texto)
            else:
                # traceparent do cliente A2A: o trace-id vale para todos os requests MCP desta Task.
                cabecalhos = context.call_context.state.get("headers", {})
                trace_id = trace_id_de(cabecalhos.get("traceparent")) or trace_id_de(novo_traceparent())
                log(f"task={task.id} trace-id={trace_id} pedido={texto!r}")
                await self._iniciar(updater, task.id, texto, trace_id)
        except PedidoInvalido as e:
            await updater.failed(self._msg(updater, str(e)))
        except ErroMCP as e:
            self.pausas.pop(task.id, None)
            await updater.failed(self._msg(updater, f"Erro no servidor MCP: {e.code} {e.message}"))
        except httpx.HTTPError as e:
            self.pausas.pop(task.id, None)
            await updater.failed(self._msg(updater, f"Servidor MCP indisponivel: {e}"))

    # ------------------------------------------------------------ fluxo
    async def _iniciar(self, updater: TaskUpdater, task_id: str, texto: str, trace_id: str) -> None:
        await updater.start_work()  # WORKING
        pedido = interpretar_pedido(texto)
        tools = {t["name"] for t in await self.mcp.listar_tools(trace_id)}  # descoberta em runtime
        if "reservar_sala" not in tools:
            raise PedidoInvalido("O servidor MCP nao oferece a tool reservar_sala")
        versao = versao_da_politica(await self.mcp.ler_resource("politica://uso", trace_id))
        result = await self.mcp.chamar_tool("reservar_sala", pedido, trace_id)
        await self._tratar_resultado(updater, task_id, result, pedido, versao, trace_id)

    async def _retomar(self, updater: TaskUpdater, task_id: str, texto: str) -> None:
        """Continuação de uma Task pausada: `escolha=<sala>` ou `escolha=recusar`."""
        pausa = self.pausas[task_id]
        escolha = interpretar_escolha(texto)
        log(f"task={task_id} trace-id={pausa.trace_id} continuacao={texto!r}")
        if escolha != RECUSAR and escolha not in pausa.opcoes:
            # Fora do enum: continua pausada e repete a mesma lista.
            await updater.requires_input(self._msg(updater, linha_de_alternativas(pausa.opcoes)))
            return
        await updater.start_work()  # INPUT_REQUIRED -> WORKING
        respostas = resposta_recusa(pausa.chave) if escolha == RECUSAR else resposta_aceita(pausa.chave, escolha)
        del self.pausas[task_id]  # o requestState é de uso único: sai da memória antes do retry
        # Retry: mesma tool e mesmos argumentos, id JSON-RPC novo (o cliente gera), requestState intacto.
        result = await self.mcp.chamar_tool(
            "reservar_sala", pausa.argumentos, pausa.trace_id, respostas, pausa.request_state
        )
        await self._tratar_resultado(
            updater, task_id, result, pausa.argumentos, pausa.versao_politica, pausa.trace_id
        )

    async def _tratar_resultado(
        self, updater: TaskUpdater, task_id: str, result: dict, argumentos: dict, versao: str, trace_id: str
    ) -> None:
        if result.get("resultType") == "input_required":
            await self._pausar(updater, task_id, result, argumentos, versao, trace_id)
        else:
            await self._concluir(updater, result, versao)

    async def _pausar(
        self, updater: TaskUpdater, task_id: str, result: dict, argumentos: dict, versao: str, trace_id: str
    ) -> None:
        """PONTE, ida: input_required do MCP -> TASK_STATE_INPUT_REQUIRED da Task A2A."""
        chave, opcoes = pergunta_de(result)
        self.pausas[task_id] = Pausa(
            argumentos=argumentos,
            chave=chave,
            opcoes=tuple(opcoes),
            request_state=result["requestState"],  # guardado, nunca exposto ao cliente A2A
            versao_politica=versao,
            trace_id=trace_id,
        )
        await updater.requires_input(self._msg(updater, linha_de_alternativas(tuple(opcoes))))

    async def _concluir(self, updater: TaskUpdater, result: dict, versao: str) -> None:
        """Resultado `complete` do MCP -> estado terminal da Task."""
        if result.get("isError"):  # erro de execução da tool: FAILED com a mensagem exata
            texto = " ".join(p.get("text", "") for p in result.get("content", []))
            await updater.failed(self._msg(updater, texto))
            return
        r = result["structuredContent"]
        if not r.get("reservado"):  # o usuário recusou as alternativas
            await updater.cancel(self._msg(updater, "Reserva nao realizada: alternativas recusadas."))
            return
        reserva = {k: r[k] for k in ("reserva", "sala", "inicio", "fim", "responsavel")}
        reserva["politica"] = versao  # a versão que o agente leu do resource
        await updater.add_artifact([new_text_part(json.dumps(reserva, ensure_ascii=False))], name="reserva")
        await updater.complete(self._msg(updater, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}."))

    @staticmethod
    def _msg(updater: TaskUpdater, texto: str):
        return updater.new_agent_message([new_text_part(texto)])

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("CancelTask nao faz parte deste agente")
