"""Cliente MCP do agente: JSON-RPC sobre Streamable HTTP, sem sessão.

Escrito à mão (httpx) em vez do cliente do SDK por dois motivos:
- o agente precisa receber o `input_required` CRU para pausar a Task A2A, e não
  responder a elicitation sozinho;
- a capability declarada tem de ser exatamente {"elicitation": {"form": {}}}.

Cada request leva tudo de que o servidor precisa (_meta completo e headers
espelhados), porque nada é inferido de request anterior.
"""

from __future__ import annotations

import itertools
import json
import secrets
from typing import Any

import httpx

VERSAO_PROTOCOLO = "2026-07-28"
CLIENT_INFO = {"name": "agente-central-de-salas", "version": "1.0.0"}
CAPABILITIES = {"elicitation": {"form": {}}}


class ErroMCP(Exception):
    """Erro de protocolo (JSON-RPC error), diferente de isError de tool."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"MCP {code}: {message}")
        self.code, self.message, self.data = code, message, data


def novo_traceparent(trace_id: str | None = None) -> str:
    """W3C traceparent: mantém o trace-id recebido (se houver) e gera um span-id novo."""
    return f"00-{trace_id or secrets.token_hex(16)}-{secrets.token_hex(8)}-01"


def trace_id_de(traceparent: str | None) -> str | None:
    """Extrai o trace-id de um header traceparent válido; None se ausente ou malformado."""
    partes = (traceparent or "").strip().split("-")
    if len(partes) == 4 and len(partes[1]) == 32 and partes[1] != "0" * 32:
        try:
            int(partes[1], 16)
            return partes[1].lower()
        except ValueError:
            return None
    return None


class ClienteMCP:
    """Um objeto vivo por processo (pool de conexões), mas cada request é autossuficiente."""

    def __init__(self, url: str, http: httpx.AsyncClient | None = None) -> None:
        self.url = url
        self.http = http or httpx.AsyncClient(timeout=30)
        self._ids = itertools.count(1)  # id novo a cada request, inclusive no retry

    async def fechar(self) -> None:
        await self.http.aclose()

    async def _request(self, method: str, params: dict, nome: str | None, trace_id: str | None) -> dict:
        id_ = next(self._ids)
        meta = {
            "io.modelcontextprotocol/protocolVersion": VERSAO_PROTOCOLO,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
            "traceparent": novo_traceparent(trace_id),
        }
        corpo = {"jsonrpc": "2.0", "id": id_, "method": method, "params": {**params, "_meta": meta}}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": VERSAO_PROTOCOLO,
            "Mcp-Method": method,
        }
        if nome is not None:  # tools/call e resources/read espelham o alvo no header
            headers["Mcp-Name"] = nome
        resp = await self.http.post(self.url, json=corpo, headers=headers)
        msg = _ler_resposta(resp)
        if "error" in msg:
            e = msg["error"]
            raise ErroMCP(e.get("code"), e.get("message", ""), e.get("data"))
        return msg["result"]

    async def listar_tools(self, trace_id: str | None = None) -> list[dict]:
        return (await self._request("tools/list", {}, None, trace_id))["tools"]

    async def ler_resource(self, uri: str, trace_id: str | None = None) -> str:
        result = await self._request("resources/read", {"uri": uri}, uri, trace_id)
        return result["contents"][0]["text"]

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict,
        trace_id: str | None = None,
        input_responses: dict | None = None,
        request_state: str | None = None,
    ) -> dict:
        """Devolve o result cru: `complete` (com ou sem isError) ou `input_required`."""
        params: dict[str, Any] = {"name": nome, "arguments": argumentos}
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state  # ecoado sem nenhuma modificação
        return await self._request("tools/call", params, nome, trace_id)


def _ler_resposta(resp: httpx.Response) -> dict:
    """Aceita resposta JSON ou SSE (usa o último evento `data:`)."""
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        dados = [linha[5:].strip() for linha in resp.text.splitlines() if linha.startswith("data:")]
        return json.loads(dados[-1])
    return resp.json()


# ------------------------------------------------- leitura do input_required (protocolo, não domínio)
def pergunta_de(result: dict) -> tuple[str, list[str]]:
    """Do input_required, extrai a chave da pergunta e as opções do schema, na ordem do enum.

    A chave é atribuída pelo servidor e volta igual no inputResponses.
    """
    (chave, pedido), = result["inputRequests"].items()
    prop = pedido["params"]["requestedSchema"]["properties"]["sala"]
    opcoes = list(prop["enum"]) if "enum" in prop else [prop["const"]]
    return chave, opcoes


def resposta_aceita(chave: str, sala: str) -> dict:
    return {chave: {"action": "accept", "content": {"sala": sala}}}


def resposta_recusa(chave: str) -> dict:
    return {chave: {"action": "decline"}}


def versao_da_politica(texto: str) -> str:
    """Primeira linha do resource: 'versao: 2026-11-01'."""
    primeira = texto.splitlines()[0]
    return primeira.split(":", 1)[1].strip()
