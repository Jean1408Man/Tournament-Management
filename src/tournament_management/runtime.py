"""Composición: el único lugar que elige base de datos, almacén y backend de ejecución."""

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import fields
from tempfile import TemporaryFile

from tournament_management.api.services import ApiServices
from tournament_management.competitors.artifact_store import StoredArtifacts
from tournament_management.config import Settings
from tournament_management.consensus.node import RaftNode
from tournament_management.consensus.storage import RaftStorage
from tournament_management.consensus.transport import Peer
from tournament_management.database.connection import check_schema, connect
from tournament_management.database.unit_of_work import PostgresUnitOfWork
from tournament_management.execution.backends.local import LocalExecution
from tournament_management.execution.backends.native import NativeExecution
from tournament_management.execution.backends.registered import run_registered_match
from tournament_management.execution.coordinator import TournamentCoordinator
from tournament_management.execution.membership import WorkerRegistry
from tournament_management.execution.policy import ExecutionPolicy
from tournament_management.replication.apply import apply
from tournament_management.replication.services import (
    ReplicatedCompetitors,
    ReplicatedTournaments,
)
from tournament_management.tournaments.queries import TournamentQueries

logger = logging.getLogger(__name__)


def stop_process() -> None:
    """Sale con 1 sin limpiar nada: uvicorn convertiría SIGTERM en -15. Lo usan el
    nodo sin datos que se niega a unirse y el líder con el bucle caído (X6c)."""
    os._exit(1)


def check_storage(settings: Settings, *, create: bool = False) -> None:
    path = settings.data_path
    if create:
        path.mkdir(parents=True, exist_ok=True)
    with TemporaryFile(dir=path) as stream:
        stream.write(b"tm-storage-check")
        stream.flush()


@contextmanager
def raft_node(settings: Settings) -> Iterator[RaftNode | None]:
    """Nodo Raft de todo coordinador con base; sin lista de miembros, grupo de uno."""
    if not settings.database_url:
        # Sin base no hay dónde guardar término, voto ni log: nada que servir.
        yield None
        return
    storage = RaftStorage(lambda: connect(settings.database_url))
    try:
        storage.check_durable()
        peers = {
            name: Peer(url, settings.coordinator_token, settings.raft_rpc_timeout_ms)
            for name, url in settings.members.items()
            if name != settings.node_id
        }
        node = RaftNode(
            settings.node_id,
            peers,
            storage,
            token=settings.coordinator_token,
            election_timeout_ms=(
                settings.election_timeout_min_ms,
                settings.election_timeout_max_ms,
            ),
            heartbeat_ms=settings.heartbeat_ms,
            batch_bytes=settings.raft_batch_bytes,
            propose_timeout_ms=settings.propose_timeout_ms,
            apply=apply,
            # Un nodo sin datos en un clúster existente no hizo nada que limpiar.
            on_refused=lambda: stop_process(),
        )
    except BaseException:
        storage.close()
        raise
    node.start()
    try:
        yield node
    finally:
        node.stop()


@contextmanager
def application_services(
    settings: Settings, raft: RaftNode | None
) -> Iterator[ApiServices | None]:
    for message in settings.timing_warnings():
        logger.warning(message)
    with _services(settings, raft) as services:
        yield services


class Leadership:
    """Vigilante: el bucle del coordinador vive solo en el líder.

    Al ver este nodo líder y listo en un término, arranca un backend local nuevo y
    un coordinador; arrancar hace la recuperación, que da por perdidos los
    intentos en curso del mandato anterior. Al dejar de ser líder o cambiar de
    término, los cierra y cancela sus partidas. Un líder cuyo bucle sigue caído
    pasado un plazo de elección termina el proceso, para que otro lo relevo.
    """

    def __init__(
        self,
        raft: RaftNode,
        services: ApiServices,
        build: Callable[[], tuple[LocalExecution | NativeExecution, TournamentCoordinator]],
        *,
        interval_s: float,
        grace_s: float,
    ) -> None:
        self._raft = raft
        self._services = services
        self._build = build
        self._interval = interval_s
        self._grace = grace_s
        self._term: int | None = None
        self._dead_since: float | None = None
        self._exited = False
        self.failure: BaseException | None = None
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tm-leadership", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread.ident is not None:
            self._thread.join()
        self._close()

    def wait_running(self, timeout_s: float) -> None:
        """Grupo de uno: la API arranca con su bucle en marcha, como antes de Raft."""
        deadline = time.monotonic() + timeout_s
        while not (self._services.coordinator and self._services.coordinator.healthy):
            if self.failure is not None:
                raise self.failure
            if time.monotonic() > deadline:
                raise RuntimeError("El grupo de uno no llegó a arrancar su bucle")
            time.sleep(self._interval)

    def _run(self) -> None:
        while not self._stopped.wait(self._interval):
            try:
                self._step()
            except Exception:
                logger.exception("Error en el vigilante de liderazgo")

    def _step(self) -> None:
        status = self._raft.status()
        leading = status["role"] == "leader" and status["leader_ready"]
        if self._term is not None and (not leading or status["term"] != self._term):
            logger.info("Bucle del coordinador parado: ya no es líder del término %s", self._term)
            self._close()
        if leading and self._term is None:
            self._open(status["term"])
        coordinator = self._services.coordinator
        if self._term is None or coordinator is None or coordinator.healthy:
            self._dead_since = None
            return
        now = time.monotonic()
        self._dead_since = self._dead_since or now
        # El plazo deja que un líder depuesto se entere y se retire antes.
        if now - self._dead_since >= self._grace and not self._exited:
            self._exited = True
            logger.error(
                "Líder del término %s con el bucle del coordinador caído: el proceso "
                "termina para que otro coordinador lo releve", self._term,
            )
            stop_process()

    def _open(self, term: int) -> None:
        backend, coordinator = self._build()
        # Se publican antes de arrancar: si falla, la API ve un bucle caído (503).
        self._services.backend, self._services.coordinator = backend, coordinator
        self._term = term
        try:
            coordinator.start()
        except Exception as exc:
            self.failure = exc
            logger.exception("No arrancó el bucle del coordinador en el término %s", term)
            return
        logger.info("Bucle del coordinador arrancado en el término %s", term)

    def _close(self) -> None:
        coordinator, backend = self._services.coordinator, self._services.backend
        self._services.coordinator = self._services.backend = None
        self._term = None
        self._dead_since = None
        if coordinator is not None:
            coordinator.close()
        if backend is not None:
            backend.close()


@contextmanager
def _services(settings: Settings, raft: RaftNode | None) -> Iterator[ApiServices | None]:
    if raft is None:
        yield None
        return

    def work_factory():
        return PostgresUnitOfWork(settings.database_url)

    store = StoredArtifacts(work_factory, max_bytes=settings.artifact_max_bytes)
    results = ReplicatedTournaments(
        work_factory, raft.propose, max_active_tournaments=settings.max_active_tournaments
    )
    services = ApiServices(
        competitors=ReplicatedCompetitors(
            work_factory, raft.propose, max_bytes=settings.artifact_max_bytes
        ),
        tournaments=results,
        queries=TournamentQueries(work_factory),
        work_factory=work_factory,
        max_upload_bytes=settings.artifact_max_bytes,
        artifacts=store,
        worker_token=settings.worker_token,
    )
    policy = ExecutionPolicy(
        **{field.name: getattr(settings, field.name) for field in fields(ExecutionPolicy)}
    )
    alone = len(settings.members) == 1
    # Solo un coordinador: los intentos se pierden porque se reinició. Con más,
    # porque el liderazgo pasó a otro término.
    lost_detail = "coordinator_restart" if alone else "leader_changed"

    def build() -> "tuple[LocalExecution | NativeExecution, TournamentCoordinator]":
        backend: LocalExecution | NativeExecution
        if settings.execution_backend == "local":
            # Solo pruebas y desarrollo: el líder juega las partidas, de una en una.
            backend = LocalExecution(
                lambda attempt, cancel: run_registered_match(
                    attempt, store, cancel=cancel, delay_ms=settings.worker_delay_ms
                ),
            )
        else:
            backend = NativeExecution(
                WorkerRegistry(
                    suspect_s=settings.worker_suspect_ms / 1000,
                    lost_s=settings.worker_lost_ms / 1000,
                ),
                declare_grace_s=settings.worker_suspect_ms / 1000,
                poll_wait_s=settings.worker_poll_wait_ms / 1000,
            )
        coordinator = TournamentCoordinator(
            work_factory, backend, results, policy, lost_detail=lost_detail
        )
        return backend, coordinator

    leadership = Leadership(
        raft, services, build,
        interval_s=settings.heartbeat_ms / 5000,
        grace_s=settings.election_timeout_max_ms / 1000,
    )
    leadership.start()
    try:
        if alone:
            leadership.wait_running(
                (settings.election_timeout_max_ms + settings.propose_timeout_ms) / 1000
            )
        yield services
    finally:
        leadership.stop()


def readiness(settings: Settings, services: ApiServices | None, raft: RaftNode | None) -> dict:
    """Salud de este nodo, sea cual sea su rol (decisión 2a)."""
    checks = {
        "storage": "ready",
        "database": "not_configured",
        "execution": "unavailable",
        "consensus": "not_configured",
    }
    try:
        check_storage(settings)
    except OSError:
        checks["storage"] = "unavailable"
    if settings.database_url:
        try:
            check_schema(settings.database_url)
            checks["database"] = "ready"
        except OSError:
            checks["database"] = "unavailable"
    if raft is not None:
        status = raft.status()
        # Esperando para unirse, negado o sin poder aplicar una entrada confirmada.
        healthy = status["role"] not in ("joining", "refused") and not status["apply_failing"]
        checks["consensus"] = "ready" if healthy else "unavailable"
        coordinator = services.coordinator if services else None
        # Un seguidor tiene el bucle parado a propósito; el líder lo necesita vivo.
        if status["role"] != "leader" or (coordinator is not None and coordinator.healthy):
            checks["execution"] = "ready"
    return checks
