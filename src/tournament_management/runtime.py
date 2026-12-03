"""Composición: el único lugar que elige base de datos, almacén y backend de ejecución."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import fields
from tempfile import TemporaryFile

from tournament_management.api.services import ApiServices
from tournament_management.competitors.artifact_store import FileArtifactStore
from tournament_management.competitors.service import CompetitorService
from tournament_management.config import Settings
from tournament_management.consensus.node import RaftNode
from tournament_management.consensus.storage import RaftStorage
from tournament_management.consensus.transport import Peer
from tournament_management.database.connection import check_schema, connect
from tournament_management.database.unit_of_work import PostgresUnitOfWork
from tournament_management.execution.backends.local import LocalExecution
from tournament_management.execution.backends.registered import run_registered_match
from tournament_management.execution.coordinator import TournamentCoordinator
from tournament_management.execution.policy import ExecutionPolicy
from tournament_management.tournaments.queries import TournamentQueries
from tournament_management.tournaments.service import (
    PersistentTournamentService,
)

logger = logging.getLogger(__name__)


def check_storage(settings: Settings, *, create: bool = False) -> None:
    path = settings.data_path
    if create:
        path.mkdir(parents=True, exist_ok=True)
    with TemporaryFile(dir=path) as stream:
        stream.write(b"tm-storage-check")
        stream.flush()


@contextmanager
def raft_node(settings: Settings) -> Iterator[RaftNode | None]:
    """Nodo Raft solo con lista de miembros; sin ella, un coordinador funciona solo."""
    if not settings.raft_members:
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
            # Un nodo sin datos en un clúster existente no hizo nada que limpiar:
            # el proceso sale con 1 al momento (uvicorn convertiría SIGTERM en -15).
            on_refused=lambda: os._exit(1),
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
def application_services(settings: Settings) -> Iterator[ApiServices | None]:
    for message in settings.timing_warnings():
        logger.warning(message)
    with _services(settings) as services:
        yield services


@contextmanager
def _services(settings: Settings) -> Iterator[ApiServices | None]:
    if not settings.database_url:
        yield None
        return

    def work_factory():
        return PostgresUnitOfWork(settings.database_url)

    store = FileArtifactStore(
        settings.data_path / "artifacts", max_bytes=settings.artifact_max_bytes
    )
    results = PersistentTournamentService(
        work_factory, max_active_tournaments=settings.max_active_tournaments
    )
    services = ApiServices(
        competitors=CompetitorService(work_factory, store, max_bytes=settings.artifact_max_bytes),
        tournaments=results,
        queries=TournamentQueries(work_factory),
        work_factory=work_factory,
        max_upload_bytes=settings.artifact_max_bytes,
        artifacts=store,
        internal_token=settings.internal_token,
    )
    try:
        services.backend = LocalExecution(
            lambda attempt, cancel: run_registered_match(
                attempt, store, cancel=cancel, delay_ms=settings.worker_delay_ms
            ),
        )
        policy = ExecutionPolicy(
            **{field.name: getattr(settings, field.name) for field in fields(ExecutionPolicy)}
        )
        services.coordinator = TournamentCoordinator(
            work_factory, services.backend, results, policy
        )
        services.coordinator.start()
        yield services
    finally:
        if services.coordinator:
            services.coordinator.close()
        if services.backend:
            services.backend.close()


def readiness(settings: Settings, services: ApiServices | None) -> dict:
    checks = {"storage": "ready", "database": "not_configured", "execution": "unavailable"}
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
    if services and services.coordinator and services.coordinator.healthy:
        checks["execution"] = "ready"
    return checks
