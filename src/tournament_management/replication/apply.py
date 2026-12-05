"""Aplicar una orden del log: lo mismo en cada coordinador y en el mismo orden.

Raft llama a `apply` con una transacción abierta en la base local y la confirma
después junto con "aplicada hasta aquí". Cada orden reutiliza la operación del
servicio que antes escribía directamente, sobre una unidad de trabajo que no
confirma y que fija la hora y la identidad de los eventos.

Un rechazo de negocio es un resultado: vuelve al savepoint y quien propuso lo
recibe. Cualquier otro error para el hilo de aplicación, que repite la misma
entrada hasta que pase; nunca se salta una orden.
"""

import json
from typing import Any

from tournament_management.competitors.model import RegisteredCompetitor
from tournament_management.competitors.service import CompetitorService
from tournament_management.database.unit_of_work import ReplicatedUnitOfWork, Stamp
from tournament_management.shared.errors import ConflictError, OverloadedError
from tournament_management.shared.messages import AttemptOutcome, AttemptSpec
from tournament_management.tournaments.model import TournamentSpec
from tournament_management.tournaments.service import PersistentTournamentService

# De la más concreta a la más general: ConflictError también es ValueError.
REJECTIONS = (
    (ConflictError, "conflict"),
    (OverloadedError, "overloaded"),
    (KeyError, "not_found"),
    (ValueError, "invalid"),
)
# Sin efecto: la entrada vacía de cada líder y la orden de prueba de la etapa 1,
# que puede quedar en un volumen viejo.
EMPTY = {"noop", "test"}


def apply(connection: Any, entry: Any) -> Any:
    order = entry.command
    if order["type"] in EMPTY:
        return None
    # Una orden que este código no conoce para el hilo en vez de saltarse.
    handler = HANDLERS[order["type"]]
    stamp = Stamp(order["id"], order["at"])

    def work() -> ReplicatedUnitOfWork:
        return ReplicatedUnitOfWork(connection, stamp)

    try:
        return {"ok": handler(work, order, entry.blob)}
    except tuple(kind for kind, _ in REJECTIONS) as exc:
        reason = next(name for kind, name in REJECTIONS if isinstance(exc, kind))
        return {"rejected": reason, "message": str(exc)}


def _tournaments(work: Any, order: dict) -> PersistentTournamentService:
    # El límite viaja en la orden: la configuración de cada nodo podría diferir.
    return PersistentTournamentService(work, max_active_tournaments=order.get("max_active"))


def _register(work: Any, order: dict, blob: bytes | None) -> dict:
    registered = CompetitorService(work).save(
        RegisteredCompetitor.from_dict(order["competitor"]),
        blob or b"",
        digest=order["digest"],
        idempotency_key=order["key"],
    )
    return json.loads(registered.to_json())


HANDLERS = {
    "competitor.register": _register,
    "tournament.create": lambda work, order, _: _tournaments(work, order).create(
        TournamentSpec.from_dict(order["spec"]), idempotency_key=order["key"]
    ),
    "tournament.cancel": lambda work, order, _: _tournaments(work, order).cancel_tournament(
        order["tournament_id"]
    ),
    "tournament.block": lambda work, order, _: _tournaments(work, order).block(
        order["tournament_id"], order["reason"]
    ),
    "attempt.issue": lambda work, order, _: _tournaments(work, order).issue(
        AttemptSpec.from_dict(order["attempt"])
    ),
    "attempt.dispatched": lambda work, order, _: _tournaments(work, order).dispatched(
        AttemptSpec.from_dict(order["attempt"]), order["worker_id"]
    ),
    "attempt.fail": lambda work, order, _: _tournaments(work, order).finish_failure(
        AttemptOutcome.from_dict(order["outcome"]), retry=order["retry"]
    ),
    "result.report": lambda work, order, _: _tournaments(work, order).accept(
        AttemptOutcome.from_dict(order["outcome"])
    ),
    "attempts.lose": lambda work, order, _: _tournaments(work, order).lose(
        order["tournament_id"], max_retries=order["max_retries"], detail=order["detail"]
    ),
}
