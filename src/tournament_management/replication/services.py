"""Capa que propone: las mismas escrituras que los servicios, como órdenes de Raft.

El líder fija aquí todo lo que no puede variar entre nodos (identificadores,
hora y límites de configuración), propone la orden y espera a que esté
confirmada y aplicada en su base. Las lecturas heredadas van a la base local.
NotLeader y ProposalTimeout salen tal cual: la API responde 503.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from tournament_management.competitors.model import RegisteredCompetitor
from tournament_management.competitors.service import CompetitorService
from tournament_management.replication.apply import REJECTIONS
from tournament_management.shared.messages import AttemptOutcome, AttemptSpec, Message
from tournament_management.shared.unit_of_work import UnitOfWork
from tournament_management.tournaments.model import TournamentSpec
from tournament_management.tournaments.service import PersistentTournamentService

# Raft: (orden, bytes opcionales) -> (entrada, resultado de aplicarla).
Propose = Callable[[dict, bytes | None], tuple[Any, Any]]
ERRORS = {name: kind for kind, name in REJECTIONS}


def order(kind: str, **data: Any) -> dict:
    """La hora es la del líder al proponer: todos los nodos guardan esa."""
    return {"type": kind, "id": str(uuid4()), "at": datetime.now(UTC).isoformat(), **data}


def run(propose: Propose, command: dict, blob: bytes | None = None) -> Any:
    _, result = propose(command, blob)
    if "rejected" in result:
        raise ERRORS[result["rejected"]](result["message"])
    return result["ok"]


def _plain(message: Message) -> dict:
    return json.loads(message.to_json())


class ReplicatedTournaments(PersistentTournamentService):
    def __init__(
        self,
        work_factory: Callable[[], UnitOfWork],
        propose: Propose,
        *,
        max_active_tournaments: int | None = None,
    ) -> None:
        super().__init__(work_factory, max_active_tournaments=max_active_tournaments)
        self.propose = propose

    def create(self, spec: TournamentSpec, *, idempotency_key: str) -> str:
        return run(self.propose, order(
            "tournament.create", spec=_plain(spec), key=idempotency_key,
            max_active=self.max_active_tournaments,
        ))

    def issue(self, attempt: AttemptSpec) -> None:
        run(self.propose, order("attempt.issue", attempt=_plain(attempt)))

    def dispatched(self, attempt: AttemptSpec, worker_id: str) -> None:
        run(self.propose, order("attempt.dispatched", attempt=_plain(attempt), worker_id=worker_id))

    def accept(self, outcome: AttemptOutcome) -> bool:
        return run(self.propose, order("result.report", outcome=_plain(outcome)))

    def cancel_tournament(self, tournament_id: str) -> None:
        run(self.propose, order("tournament.cancel", tournament_id=tournament_id))

    def block(self, tournament_id: str, reason: str) -> bool:
        return run(self.propose, order(
            "tournament.block", tournament_id=tournament_id, reason=reason
        ))

    def finish_failure(self, outcome: AttemptOutcome, *, retry: bool) -> bool:
        return run(self.propose, order("attempt.fail", outcome=_plain(outcome), retry=retry))

    def lose(self, tournament_id: str, *, max_retries: int, detail: str) -> bool:
        return run(self.propose, order(
            "attempts.lose", tournament_id=tournament_id, max_retries=max_retries, detail=detail,
        ))


class ReplicatedCompetitors(CompetitorService):
    """La validación (.py, UTF-8, sintaxis, tamaño) se queda en el líder."""

    def __init__(
        self, work_factory: Callable[[], UnitOfWork], propose: Propose, *, max_bytes: int
    ) -> None:
        super().__init__(work_factory, max_bytes=max_bytes)
        self.propose = propose

    def save(
        self,
        registered: RegisteredCompetitor,
        content: bytes,
        *,
        digest: str,
        idempotency_key: str,
    ) -> RegisteredCompetitor:
        command = order(
            "competitor.register", competitor=_plain(registered), digest=digest,
            key=idempotency_key,
        )
        return RegisteredCompetitor.from_dict(run(self.propose, command, content))
