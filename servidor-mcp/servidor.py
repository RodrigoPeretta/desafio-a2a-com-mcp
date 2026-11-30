"""Servidor MCP da Central de Salas (Streamable HTTP, porta 7301, endpoint /mcp)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Literal

import dominio
from mcp.server.elicitation import render_elicitation_schema
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from pydantic import BaseModel, Field, create_model

PORTA = int(os.environ.get("MCP_PORT", "7301"))
VALIDADE_DO_REQUEST_STATE = 600  # segundos (10 min); o enunciado pede entre 5 e 30 min


def _seguranca_do_request_state() -> RequestStateSecurity:
    """Chave fixa vinda do ambiente: o lacre continua válido depois de reiniciar o processo.

    O SDK cifra e autentica o requestState (AES-256-GCM), amarra o token à tool e ao
    digest dos argumentos, e o rejeita depois da validade (-32602 nos três casos).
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


# Chave da pergunta no inputRequests. O enunciado deixa livre; usamos a mesma dos
# exemplos de wire para que os corpos de exemplos/wire/04 e 11 funcionem como estão.
CHAVE_DA_PERGUNTA = "__main__:escolha_de_sala"
MENSAGEM_DA_PERGUNTA = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
VERSAO_DO_ESTADO = 1


def _reservar(sala: str, inicio: str, fim: str, responsavel: str) -> ReservaOut:
    """Valida, confere conflito e grava. Erros de regra viram isError com a mensagem exata."""
    try:
        ini, fi = dominio.validar(sala, inicio, fim)
    except dominio.RegraVioladaError as e:
        raise ToolError(str(e)) from None
    if dominio.conflitos(sala, ini, fi):
        raise ToolError(f"Sala ocupada no intervalo: {sala}")
    r = dominio.criar_reserva(sala, inicio, fim, responsavel)
    return ReservaOut(
        reserva=r["id"], sala=sala, inicio=inicio, fim=fim, responsavel=responsavel,
        politica=dominio.POLITICA_VERSAO,
    )


def _exigir_elicitation_form(ctx: Context) -> None:
    """Sem a capability de elicitation em form mode, não há pergunta: -32021 (HTTP 400)."""
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    if elicitation is not None and (elicitation.form is not None or elicitation.url is None):
        return  # `elicitation: {}` sem modos conta como form; só `url` não conta
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message="Client did not declare the form elicitation capability required by reservar_sala",
        data={"requiredCapabilities": {"elicitation": {"form": {}}}},
    )


def _perguntar(args: dict, opcoes: list[str]) -> InputRequiredResult:
    """MRTR, 1ª rodada: devolve a pergunta e o estado. O SDK sela o estado (AES-GCM + validade)
    antes de enviar; o cliente só vê um token opaco."""
    estado = {"v": VERSAO_DO_ESTADO, "args": args, "opcoes": opcoes}
    pergunta = ElicitRequest(
        params=ElicitRequestFormParams(
            message=MENSAGEM_DA_PERGUNTA,
            requested_schema=render_elicitation_schema(_schema_da_escolha(opcoes)),
        )
    )
    return InputRequiredResult(input_requests={CHAVE_DA_PERGUNTA: pergunta}, request_state=json.dumps(estado))


def _ler_estado(texto: str) -> dict:
    """O estado chega já verificado e decifrado pelo SDK; aqui só conferimos a forma."""
    try:
        estado = json.loads(texto)
        if estado["v"] != VERSAO_DO_ESTADO:
            raise ValueError("versao")
        return {"args": dict(estado["args"]), "opcoes": list(estado["opcoes"])}
    except (ValueError, KeyError, TypeError):
        raise MCPError(code=INVALID_PARAMS, message="Invalid or expired requestState") from None


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(sala: str, inicio: str, fim: str, responsavel: str, ctx: Context) -> ReservaOut | InputRequiredResult:
    # ---- retry (2ª rodada): o pedido é reconstruído do requestState, não dos argumentos reenviados
    if ctx.request_state is not None:
        estado = _ler_estado(ctx.request_state)
        args, opcoes = estado["args"], estado["opcoes"]
        resposta = (ctx.input_responses or {}).get(CHAVE_DA_PERGUNTA)
        if not isinstance(resposta, ElicitResult):  # retry sem resposta: repete a mesma pergunta
            _exigir_elicitation_form(ctx)
            return _perguntar(args, opcoes)
        if resposta.action != "accept":  # decline ou cancel: conclui sem reservar
            return ReservaOut(reservado=False, motivo="recusado")
        escolhida = (resposta.content or {}).get("sala")
        if escolhida not in opcoes:  # só vale uma das alternativas seladas
            raise ToolError(f"Escolha invalida: {escolhida}. Alternativas: {', '.join(opcoes)}")
        return _reservar(escolhida, args["inicio"], args["fim"], args["responsavel"])

    # ---- 1ª rodada
    try:
        ini, fi = dominio.validar(sala, inicio, fim)
    except dominio.RegraVioladaError as e:
        raise ToolError(str(e)) from None
    if not dominio.conflitos(sala, ini, fi):
        return _reservar(sala, inicio, fim, responsavel)
    opcoes = dominio.alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(dominio.ERRO_SEM_ALTERNATIVA)
    _exigir_elicitation_form(ctx)
    args = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    return _perguntar(args, opcoes)


if __name__ == "__main__":
    import uvicorn

    app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)
    print(f"[mcp] central-de-salas ouvindo em http://127.0.0.1:{PORTA}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(RegistrarRequests(app), host="127.0.0.1", port=PORTA, log_level="warning")
