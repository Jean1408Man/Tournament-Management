"""Capacidad observada del backend de ejecución y rutas internas de los workers.

Las rutas /internal/workers/* van en el puerto del coordinador y fuera del contrato
público. Solo el líder con su planificador en marcha atiende; cualquier otro nodo
indica quién es el líder. Van con el token de workers. La espera de trabajo es
asíncrona: no ocupa un hilo del servidor mientras espera.
"""

import asyncio
import hmac
import json
import time
from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, Request
from pydantic import BaseModel

from tournament_management.api.dependencies import Services
from tournament_management.api.errors import ApiError
from tournament_management.execution.backend import ExecutionError
from tournament_management.execution.backends.native import NativeExecution
from tournament_management.execution.protocol import (
    PollRequest,
    PollResponse,
    PollStatus,
    ResultRequest,
    ResultResponse,
    ResultStatus,
)


# Identidad y capacidad propias, sin detalles del backend. Comentario y no
# docstring: Pydantic publicaría el docstring en el OpenAPI congelado.
class WorkerResponse(BaseModel):
    schema_version: Literal[1]
    worker_id: str
    status: Literal["available", "suspected", "lost"]
    capacity: int
    running_attempts: int


router = APIRouter(tags=["workers"])


@router.get("/workers", response_model=list[WorkerResponse])
def workers(runtime: Services) -> list[dict]:
    if not runtime.backend:
        return []
    try:
        return [asdict(worker) for worker in runtime.backend.workers()]
    except ExecutionError as exc:
        # Si el backend no puede dar su membresía, no hay nada que mostrar.
        raise ApiError(
            503, "execution_unavailable", "La membresía de workers no está disponible"
        ) from exc


internal_router = APIRouter(prefix="/internal/workers", include_in_schema=False)
# Cada cuánto mira una espera abierta si ya hay algo que contestar.
SPIN_S = 0.02
# Cuánto espera un resultado a su acuse antes de pedir que se repita la entrega.
ACK_WAIT_S = 15.0


def authorized(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    token = request.app.state.worker_token
    if not token or not hmac.compare_digest(
        (authorization or "").encode(), f"Bearer {token}".encode()
    ):
        raise ApiError(401, "unauthorized", "Token de workers ausente o inválido")


Authorized = Depends(authorized)
Body_ = Annotated[dict, Body()]


def parse(kind: Any, body: dict) -> Any:
    try:
        return kind.from_dict(body)
    except ValueError as exc:
        raise ApiError(400, "invalid_message", str(exc)) from exc


def leadership(request: Request) -> tuple[PollStatus, int, str, NativeExecution | None]:
    """(estado, término, dirección del líder, backend si este nodo lidera)."""
    raft = request.app.state.raft
    if raft is None:
        raise ApiError(404, "not_found", "Raft no está activo")
    status = raft.status()
    members: dict[str, str] = request.app.state.members
    term = status["term"]
    leader = status["leader_id"]
    hint = members.get(leader, "") if leader else ""
    if status["role"] != "leader":
        return PollStatus.NOT_LEADER, term, hint, None
    services = request.app.state.services
    backend = getattr(services, "backend", None) if services is not None else None
    if not isinstance(backend, NativeExecution) or not backend.ready:
        return PollStatus.NOT_READY, term, hint, None
    return PollStatus.OK, term, hint, backend


@internal_router.post("/poll", dependencies=[Authorized])
async def poll(request: Request, body: Body_) -> dict:
    message: PollRequest = parse(PollRequest, body)
    deadline = time.monotonic() + request.app.state.poll_wait_s
    while True:
        status, term, hint, backend = leadership(request)
        if backend is None:
            return PollResponse(
                status=status, term=term, leader_url=hint, work=(), cancel=()
            ).to_dict()
        reset, work, cancel = backend.exchange(
            message.worker_id,
            message.incarnation,
            slots=message.slots,
            running=message.running,
            draining=message.draining,
            bye=message.bye,
        )
        if reset or work or cancel or message.bye or time.monotonic() >= deadline:
            return PollResponse(
                status=PollStatus.RESET if reset else PollStatus.OK,
                term=term, leader_url=hint,
                work=tuple(json.loads(item.to_json()) for item in work), cancel=cancel,
            ).to_dict()
        await asyncio.sleep(SPIN_S)


@internal_router.post("/result", dependencies=[Authorized])
async def result(request: Request, body: Body_) -> dict:
    message: ResultRequest = parse(ResultRequest, body)
    status, term, hint, backend = leadership(request)
    if backend is None:
        reply = ResultStatus.NOT_LEADER if status is PollStatus.NOT_LEADER else ResultStatus.RETRY
        return ResultResponse(status=reply, term=term, leader_url=hint).to_dict()
    attempt_id = message.outcome.attempt_id
    if not backend.deliver(message.worker_id, message.incarnation, message.outcome):
        return ResultResponse(status=ResultStatus.STALE, term=term, leader_url=hint).to_dict()
    # El acuse sale cuando el coordinador ya confirmó el resultado con la mayoría.
    deadline = time.monotonic() + ACK_WAIT_S
    while not backend.settled(attempt_id):
        if time.monotonic() >= deadline:
            return ResultResponse(status=ResultStatus.RETRY, term=term, leader_url=hint).to_dict()
        await asyncio.sleep(SPIN_S)
    return ResultResponse(status=ResultStatus.ACKED, term=term, leader_url=hint).to_dict()
