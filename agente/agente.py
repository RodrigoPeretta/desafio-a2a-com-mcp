"""Agente Central de Salas: servidor A2A (porta 7300) com um cliente MCP por dentro.

  GET  /.well-known/agent-card.json   Agent Card
  POST /a2a                           JSON-RPC: SendMessage, GetTask
"""

from __future__ import annotations

import os
import sys

import uvicorn
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.utils.constants import VERSION_HEADER
from starlette.applications import Starlette
from starlette.requests import Request

from cartao import montar_cartao
from cliente_mcp import ClienteMCP
from executor import ExecutorCentralDeSalas
from tarefas import TaskStoreComHistoricoCompleto

PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL", f"http://127.0.0.1:{PORTA}")
URL_MCP = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")


class ContextoVersao10(DefaultServerCallContextBuilder):
    """Sem header A2A-Version, assume 1.0: é a única versão que o card declara.

    O a2a-sdk 1.3.1 trata header ausente como 0.3 e recusa SendMessage/GetTask
    (nomes de método que só existem na v1.0; na 0.3 eram message/send e tasks/get).
    Um cliente que mande o header continua sendo validado normalmente pelo SDK.
    """

    def build(self, request: Request) -> ServerCallContext:
        contexto = super().build(request)
        cabecalhos = contexto.state.setdefault("headers", {})
        if not (cabecalhos.get(VERSION_HEADER) or cabecalhos.get(VERSION_HEADER.lower())):
            cabecalhos[VERSION_HEADER.lower()] = "1.0"
        return contexto


def criar_app() -> Starlette:
    cartao = montar_cartao(URL_PUBLICA)
    handler = DefaultRequestHandler(
        agent_executor=ExecutorCentralDeSalas(ClienteMCP(URL_MCP)),
        task_store=TaskStoreComHistoricoCompleto(),  # Tasks em memória do processo
        agent_card=cartao,
    )
    rotas = create_agent_card_routes(cartao) + create_jsonrpc_routes(
        handler, rpc_url="/a2a", context_builder=ContextoVersao10()
    )
    return Starlette(routes=rotas)


if __name__ == "__main__":
    print(f"[agente] central-de-salas em {URL_PUBLICA} (MCP em {URL_MCP})", file=sys.stderr, flush=True)
    uvicorn.run(criar_app(), host="127.0.0.1", port=PORTA, log_level="warning")
