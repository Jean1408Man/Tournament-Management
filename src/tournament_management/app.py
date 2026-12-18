"""Factoría HTTP y ciclo de vida. La composición concreta vive en runtime.py."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from tournament_management import __version__
from tournament_management.api.errors import install_error_handlers, storage_error
from tournament_management.api.forwarding import ForwardToLeader
from tournament_management.api.health import router as health_router
from tournament_management.api.routes import router as api_router
from tournament_management.competitors.api import internal_router as internal_artifacts_router
from tournament_management.config import Settings
from tournament_management.consensus.api import router as raft_router
from tournament_management.consensus.node import NotLeader, ProposalTimeout
from tournament_management.database.connection import driver
from tournament_management.execution.api import internal_router as workers_router
from tournament_management.runtime import application_services, raft_node, readiness
from tournament_management.runtime import check_storage as check_storage

logger = logging.getLogger(__name__)


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        check_storage(settings, create=True)
        try:
            if settings.database_url:
                from tournament_management.database.connection import check_schema

                check_schema(settings.database_url)
                logger.info("Conexión PostgreSQL comprobada")
            # Raft arranca antes que los torneos y se para después.
            with raft_node(settings) as raft, application_services(settings, raft) as services:
                app.state.raft = raft
                app.state.services = services
                logger.info("Servicio HTTP iniciado")
                yield
        finally:
            app.state.raft = None
            app.state.services = None
            logger.info("Servicio detenido limpiamente")

    app = FastAPI(
        title="Tournament Management API",
        version="1.2.0",
        lifespan=lifespan,
        openapi_url="/api/v1/openapi.json",
    )
    app.state.services = None
    app.state.raft = None
    app.state.members = settings.members
    app.state.worker_token = settings.worker_token
    app.state.poll_wait_s = settings.worker_poll_wait_ms / 1000
    app.state.package_version = __version__
    app.state.readiness = lambda: readiness(settings, app.state.services, app.state.raft)
    install_error_handlers(app)
    psycopg, _ = driver()
    app.add_exception_handler(psycopg.Error, storage_error)
    # Sin líder o sin mayoría a tiempo: el estado replicado no está disponible.
    # Tras un plazo vencido la orden aún puede confirmarse (resultado desconocido);
    # repetirla con la misma clave es seguro.
    app.add_exception_handler(NotLeader, storage_error)
    app.add_exception_handler(ProposalTimeout, storage_error)
    # Un seguidor reenvía /api/v1 al líder; /health, /ready e /internal son del nodo.
    app.add_middleware(
        ForwardToLeader,
        node_id=settings.node_id,
        members=settings.members,
        token=settings.coordinator_token,
        timeout_s=settings.forward_timeout_ms / 1000,
    )
    app.include_router(health_router)
    app.include_router(api_router)
    app.include_router(internal_artifacts_router)
    app.include_router(raft_router)
    app.include_router(workers_router)
    return app
