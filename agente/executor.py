"""O executor do agente: recebe a mensagem A2A, fala MCP por dentro e publica a Task.

O agente traduz protocolo, não domínio: não sabe de conflito, política nem
alternativas. Ele só interpreta o pedido em formato fixo, chama a tool e
converte o resultado MCP em estado de Task A2A.
"""

from __future__ import annotations

import json
import sys

import httpx
from a2a.helpers.proto_helpers import new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater

from cliente_mcp import ClienteMCP, ErroMCP, novo_traceparent, trace_id_de, versao_da_politica

CAMPOS_DO_PEDIDO = ("sala", "inicio", "fim", "responsavel")


class PedidoInvalido(Exception):
    pass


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


def log(texto: str) -> None:
    print(f"[agente] {texto}", file=sys.stderr, flush=True)


class ExecutorCentralDeSalas(AgentExecutor):
    def __init__(self, mcp: ClienteMCP) -> None:
        self.mcp = mcp

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:  # SendMessage sem taskId: Task nova (SUBMITTED)
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        def msg(texto: str):
            return updater.new_agent_message([new_text_part(texto)])

        # traceparent do cliente A2A: o trace-id segue para todos os requests MCP desta Task.
        cabecalhos = context.call_context.state.get("headers", {})
        trace_id = trace_id_de(cabecalhos.get("traceparent")) or trace_id_de(novo_traceparent())
        log(f"task={task.id} trace-id={trace_id} texto={context.get_user_input()!r}")

        await updater.start_work()  # WORKING
        try:
            pedido = interpretar_pedido(context.get_user_input())
            tools = {t["name"] for t in await self.mcp.listar_tools(trace_id)}  # descoberta em runtime
            if "reservar_sala" not in tools:
                raise PedidoInvalido("O servidor MCP nao oferece a tool reservar_sala")
            versao = versao_da_politica(await self.mcp.ler_resource("politica://uso", trace_id))
            result = await self.mcp.chamar_tool("reservar_sala", pedido, trace_id)

            if result.get("resultType") == "input_required":
                # Etapa 8 troca isto pela pausa (TASK_STATE_INPUT_REQUIRED).
                await updater.failed(msg("Sala ocupada: a pausa para escolher alternativa ainda nao foi implementada"))
                return
            await self._concluir(updater, msg, result, versao)
        except PedidoInvalido as e:
            await updater.failed(msg(str(e)))
        except ErroMCP as e:
            await updater.failed(msg(f"Erro no servidor MCP: {e.code} {e.message}"))
        except httpx.HTTPError as e:
            await updater.failed(msg(f"Servidor MCP indisponivel: {e}"))

    async def _concluir(self, updater: TaskUpdater, msg, result: dict, versao: str) -> None:
        """Resultado `complete` do MCP -> estado terminal da Task."""
        if result.get("isError"):  # erro de execução da tool: FAILED com a mensagem exata
            texto = " ".join(p.get("text", "") for p in result.get("content", []))
            await updater.failed(msg(texto))
            return
        r = result["structuredContent"]
        if not r.get("reservado"):
            await updater.cancel(msg("Reserva recusada: nenhuma alternativa escolhida."))
            return
        reserva = {k: r[k] for k in ("reserva", "sala", "inicio", "fim", "responsavel")}
        reserva["politica"] = versao  # a versão que o agente leu do resource
        await updater.add_artifact([new_text_part(json.dumps(reserva, ensure_ascii=False))], name="reserva")
        await updater.complete(msg(f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}."))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("CancelTask nao faz parte deste agente")
