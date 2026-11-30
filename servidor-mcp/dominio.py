"""Regras do domínio de salas: dados, política de uso e reservas em memória.

Nada aqui sabe de MCP. As mensagens de erro são as do enunciado, letra por letra.
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

DADOS = Path(__file__).resolve().parent.parent / "dados"
FUSO_SP = timezone(timedelta(hours=-3))

ERRO_SALA = "Sala inexistente: {sala}"
ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"

ABRE, FECHA = time(8, 0), time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)


class RegraVioladaError(Exception):
    """Pedido que fere uma regra do domínio; a mensagem vai para o cliente como está."""


SALAS: list[dict] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
# Reservas vivem só em memória: as criadas valem para o processo atual e somem no restart.
RESERVAS: list[dict] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()  # "versao: 2026-11-01"


def _instante(valor: str) -> datetime:
    """Converte ISO 8601 para datetime com fuso; sem fuso, assume São Paulo."""
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError:
        raise RegraVioladaError(f"Data/hora invalida: {valor}") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=FUSO_SP)


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as regras na ordem: sala, intervalo, janela, duração. Devolve o intervalo."""
    if sala not in SALAS_POR_ID:
        raise RegraVioladaError(ERRO_SALA.format(sala=sala))
    ini, fi = _instante(inicio), _instante(fim)
    if fi <= ini:
        raise RegraVioladaError(ERRO_INTERVALO)
    ini_sp, fim_sp = ini.astimezone(FUSO_SP), fi.astimezone(FUSO_SP)
    dentro = ini_sp.date() == fim_sp.date() and ini_sp.time() >= ABRE and fim_sp.time() <= FECHA
    if not dentro:
        raise RegraVioladaError(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise RegraVioladaError(ERRO_DURACAO)
    return ini, fi


def criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> dict:
    """Grava a reserva em memória com o próximo id (res-NNNN) e a devolve.

    Quem chama já validou as regras e confirmou que o intervalo está livre.
    """
    proximo = max((int(r["id"].split("-")[1]) for r in RESERVAS), default=0) + 1
    reserva = {"id": f"res-{proximo:04d}", "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    return reserva


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres no intervalo com capacidade >= a pedida: até 3, por capacidade e depois id."""
    minima = SALAS_POR_ID[sala]["capacidade"]
    candidatas = [
        s for s in SALAS
        if s["id"] != sala and s["capacidade"] >= minima and not conflitos(s["id"], ini, fi)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:3]]


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict]:
    """Reservas da sala que se sobrepõem ao intervalo [ini, fi)."""
    return [
        r for r in RESERVAS
        if r["sala"] == sala and _instante(r["inicio"]) < fi and ini < _instante(r["fim"])
    ]
