"""Etapa 6: o agente como cliente MCP puro, ainda sem A2A.

Descobre as tools, lê a política e faz o ciclo de MRTR respondendo a elicitation
"na mão" (pelo terminal, ou por --escolha para rodar sem interação).

Uso:
  uv run python demo_mcp.py                         # Garagem 14h-15h (ocupada), pergunta no terminal
  uv run python demo_mcp.py --escolha sala-fusca    # responde sem perguntar
  uv run python demo_mcp.py --escolha recusar
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os

from cliente_mcp import (
    ClienteMCP,
    pergunta_de,
    resposta_aceita,
    resposta_recusa,
    trace_id_de,
    novo_traceparent,
    versao_da_politica,
)

URL_MCP = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")


def mostra(titulo: str, dado: object) -> None:
    print(f"\n=== {titulo}\n{json.dumps(dado, ensure_ascii=False, indent=2)}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sala", default="sala-garagem")
    ap.add_argument("--inicio", default="2026-11-03T14:00:00-03:00")
    ap.add_argument("--fim", default="2026-11-03T15:00:00-03:00")
    ap.add_argument("--responsavel", default="Marty")
    ap.add_argument("--escolha", help="sala escolhida ou 'recusar'; sem isto, pergunta no terminal")
    a = ap.parse_args()

    mcp = ClienteMCP(URL_MCP)
    trace_id = trace_id_de(novo_traceparent())  # um trace por "pedido"; o span muda a cada request
    print(f"trace-id deste pedido: {trace_id}")
    try:
        # 1. Descoberta em runtime: nada de lista fixa de tools.
        tools = {t["name"]: t for t in await mcp.listar_tools(trace_id)}
        print(f"\ntools descobertas: {list(tools)}")
        reservar = tools["reservar_sala"]
        print(f"argumentos exigidos por reservar_sala: {reservar['inputSchema']['required']}")

        # 2. Resource escolhido pela aplicação: a versão da política vai para a reserva.
        versao = versao_da_politica(await mcp.ler_resource("politica://uso", trace_id))
        print(f"versao da politica lida do resource: {versao}")

        # 3. Primeira chamada.
        args = {"sala": a.sala, "inicio": a.inicio, "fim": a.fim, "responsavel": a.responsavel}
        result = await mcp.chamar_tool("reservar_sala", args, trace_id)
        if result.get("resultType") == "input_required":
            mostra("input_required CRU vindo do servidor", result)
            chave, opcoes = pergunta_de(result)
            escolha = a.escolha or input(f"\nalternativas: {', '.join(opcoes)}\nescolha (ou 'recusar'): ").strip()
            respostas = resposta_recusa(chave) if escolha == "recusar" else resposta_aceita(chave, escolha)
            mostra("inputResponses que vamos devolver", respostas)
            # 4. Retry: mesmos argumentos, requestState intacto, id JSON-RPC novo (o cliente gera).
            result = await mcp.chamar_tool("reservar_sala", args, trace_id, respostas, result["requestState"])

        if result.get("isError"):
            mostra("erro de execucao da tool (isError)", result["content"][0]["text"])
        else:
            reserva = dict(result["structuredContent"])
            if reserva.get("reservado"):
                reserva["politica"] = versao  # a versão que o agente leu do resource
            mostra("resultado final", reserva)
    finally:
        await mcp.fechar()


if __name__ == "__main__":
    asyncio.run(main())
