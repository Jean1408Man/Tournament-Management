"""Reconstrucción desde lo confirmado, antes de ejecutar intentos nuevos.

Cada torneo en curso pierde sus intentos en vuelo (nadie los está jugando ya) y
vuelve a la cola. Con Raft, cada torneo es una orden replicada y la hace cada
líder nuevo al arrancar su bucle.
"""

from collections.abc import Callable

from tournament_management.shared.unit_of_work import UnitOfWork
from tournament_management.tournaments.service import PersistentTournamentService


class StartupRecovery:
    def __init__(
        self,
        work_factory: Callable[[], UnitOfWork],
        *,
        max_retries: int,
        results: PersistentTournamentService | None = None,
        detail: str = "coordinator_restart",
    ) -> None:
        self.work_factory = work_factory
        self.max_retries = max_retries
        self.results = results or PersistentTournamentService(work_factory)
        # Motivo de attempt.lost: reinicio de un coordinador solo, o cambio de líder.
        self.detail = detail

    def recover(self) -> tuple[str, ...]:
        with self.work_factory() as work:
            identifiers = work.tournaments.recoverable_ids()
        return tuple(
            identifier
            for identifier in identifiers
            if self.results.lose(identifier, max_retries=self.max_retries, detail=self.detail)
        )
