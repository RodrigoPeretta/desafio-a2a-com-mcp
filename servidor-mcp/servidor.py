"""Servidor MCP da Central de Salas (Streamable HTTP, porta 7301, endpoint /mcp)."""

from __future__ import annotations

import json
import os
import sys
from typing import Annotated, Any, Literal

import dominio
from mcp.server.elicitation import CancelledElicitation, DeclinedElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from pydantic import BaseModel, Field, create_model

PORTA = int(os.environ.get("MCP_PORT", "7301"))
VALIDADE_DO_REQUEST_STATE = 600  # segundos (10 min); o enunciado pede entre 5 e 30 min


def _seguranca_do_request_state() -> RequestStateSecurity:
    """Chave fixa vinda do ambiente: o lacre continua válido depois de reiniciar o processo.

    (O padrão do SDK gera uma chave aleatória por processo, o que quebraria o retry pós-restart.)
    """
    segredo = os.environ.get("REQUEST_STATE_SECRET")
    if not segredo or len(segredo.encode()) < 32:
        sys.exit(
            "[mcp] defina REQUEST_STATE_SECRET com pelo menos 32 bytes. Gere com:\n"
            '      python -c "import secrets; print(secrets.token_hex(32))"'
        )
    return RequestStateSecurity(keys=[segredo], ttl=VALIDADE_DO_REQUEST_STATE)


# ---------------------------------------------------------------- log no stderr
def _registrar(corpo: bytes) -> None:
    """Escreve no stderr método, id e traceparent (do _meta) de um request JSON-RPC."""
    try:
        msg = json.loads(corpo)
    except ValueError:
        print("[mcp] request com corpo que nao e JSON", file=sys.stderr, flush=True)
        return
    for m in msg if isinstance(msg, list) else [msg]:
        if not isinstance(m, dict):
            continue
        params = m.get("params") if isinstance(m.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        print(
            f"[mcp] method={m.get('method')} id={m.get('id')} traceparent={meta.get('traceparent', '-')}",
            file=sys.stderr,
            flush=True,
        )


class RegistrarRequests:
    """Wrapper ASGI: registra TODO request recebido, inclusive os que o SDK recusa antes do handler."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        partes, mais = [], True
        while mais:
            evento = await receive()
            partes.append(evento.get("body", b""))
            mais = evento.get("more_body", False)
        corpo = b"".join(partes)
        _registrar(corpo)
        entregue = False

        async def reenviar() -> Any:  # devolve ao SDK o corpo já lido, intacto
            nonlocal entregue
            if not entregue:
                entregue = True
                return {"type": "http.request", "body": corpo, "more_body": False}
            return await receive()

        await self.app(scope, reenviar, send)


mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=_seguranca_do_request_state(),
)


# ---------------------------------------------------------------- resource
@mcp.resource("politica://uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    """Texto da política de uso das salas; a primeira linha traz a versão."""
    return dominio.POLITICA_TEXTO


# ---------------------------------------------------------------- tools
class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in dominio.SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    try:
        ini, fi = dominio.validar(sala, inicio, fim)
    except dominio.RegraVioladaError as e:
        raise ToolError(str(e)) from None  # vira isError: true com a mensagem exata
    em_conflito = dominio.conflitos(sala, ini, fi)
    return Disponibilidade(
        sala=sala,
        livre=not em_conflito,
        conflitos=[ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in em_conflito],
    )


class ReservaOut(BaseModel):
    # Todos opcionais: o mesmo formato serve para "reservado" e, na etapa 5, para "recusado".
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


class EscolhaDeSala(BaseModel):
    """Forma da resposta à pergunta; o schema real restringe `sala` às alternativas (enum)."""

    sala: str


def _schema_da_escolha(opcoes: list[str]) -> type[EscolhaDeSala]:
    """Modelo com `sala` restrita às alternativas calculadas: vira o enum do requestedSchema."""
    return create_model(
        "EscolhaDeSala",
        __base__=EscolhaDeSala,
        sala=(Literal[tuple(opcoes)], Field(title="Sala", description="Sala alternativa escolhida")),
    )


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[EscolhaDeSala] | None:
    """Resolver MRTR: roda antes da tool. Sala livre → None (nada a perguntar).

    Ocupada → devolve um Elicit; o SDK responde input_required com a pergunta e um
    requestState lacrado. No retry, este resolver roda de novo, gera a MESMA pergunta,
    e o SDK entrega a resposta do cliente para a tool. Nada fica guardado em memória.
    """
    try:
        ini, fi = dominio.validar(sala, inicio, fim)
    except dominio.RegraVioladaError as e:
        raise ToolError(str(e)) from None
    if not dominio.conflitos(sala, ini, fi):
        return None
    opcoes = dominio.alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(dominio.ERRO_SEM_ALTERNATIVA)
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", _schema_da_escolha(opcoes))


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[EscolhaDeSala], Resolve(escolha_de_sala)],
) -> ReservaOut:
    if isinstance(escolha, (DeclinedElicitation, CancelledElicitation)):
        return ReservaOut(reservado=False, motivo="recusado")
    destino = escolha.data.sala if escolha.data is not None else sala
    # Revalida a sala final: entre a pergunta e o retry, ela pode ter sido ocupada.
    ini, fi = dominio.validar(destino, inicio, fim)
    if dominio.conflitos(destino, ini, fi):
        raise ToolError(f"Sala ocupada no intervalo: {destino}")
    r = dominio.criar_reserva(destino, inicio, fim, responsavel)
    return ReservaOut(
        reserva=r["id"], sala=destino, inicio=inicio, fim=fim, responsavel=responsavel,
        politica=dominio.POLITICA_VERSAO,
    )


if __name__ == "__main__":
    import uvicorn

    app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)
    print(f"[mcp] central-de-salas ouvindo em http://127.0.0.1:{PORTA}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(RegistrarRequests(app), host="127.0.0.1", port=PORTA, log_level="warning")
