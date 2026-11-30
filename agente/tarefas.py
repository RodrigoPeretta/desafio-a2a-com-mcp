"""Onde as Tasks A2A ficam guardadas: em memória do processo do agente."""

from __future__ import annotations

from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Message, Task


class TaskStoreComHistoricoCompleto(InMemoryTaskStore):
    """InMemoryTaskStore que mantém a mensagem de status corrente também no history.

    O a2a-sdk só move `status.message` para o history quando chega o próximo status,
    então a última mensagem do agente (a pausa, a confirmação ou o erro da tool)
    ficaria fora do history. O enunciado pede o erro da tool "visível no histórico
    da Task", e o exemplo de wire mostra as mensagens do agente no history.
    Duplicatas são removidas pelo messageId.
    """

    async def save(self, task: Task, context: ServerCallContext) -> None:
        # Normaliza o próprio objeto (não uma cópia): o SDK monta a resposta do
        # SendMessage a partir dele, e assim resposta e GetTask mostram o mesmo history.
        mensagens = [_copiar(m) for m in task.history]
        if task.status.HasField("message"):
            mensagens.append(_copiar(task.status.message))
        vistos: set[str] = set()
        unicas = []
        for m in mensagens:
            if m.message_id not in vistos:
                vistos.add(m.message_id)
                unicas.append(m)
        del task.history[:]
        task.history.extend(unicas)
        await super().save(task, context)


def _copiar(m: Message) -> Message:
    copia = Message()
    copia.CopyFrom(m)
    return copia
