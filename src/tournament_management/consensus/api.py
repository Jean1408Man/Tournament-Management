"""Rutas internas de Raft en el puerto del coordinador, fuera del contrato público.

Voto, copia del log y orden de prueba llevan el token de coordinadores; la
consulta de estado es de solo lectura y va sin token.
"""

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, Request

from tournament_management.api.errors import ApiError
from tournament_management.consensus.messages import AppendRequest, VoteRequest
from tournament_management.consensus.node import NotLeader, ProposalTimeout, RaftNode

router = APIRouter(prefix="/internal/raft", include_in_schema=False)


def node(request: Request) -> RaftNode:
    raft = request.app.state.raft
    if raft is None:
        raise ApiError(404, "not_found", "Raft no está activo en este coordinador")
    return raft


Node = Annotated[RaftNode, Depends(node)]


def member(raft: Node, authorization: Annotated[str | None, Header()] = None) -> RaftNode:
    expected = f"Bearer {raft.token}".encode()
    if not hmac.compare_digest((authorization or "").encode(), expected):
        raise ApiError(401, "unauthorized", "Token de coordinadores ausente o inválido")
    return raft


Member = Annotated[RaftNode, Depends(member)]
Message = Annotated[dict, Body()]


def parse(kind: Any, body: dict) -> Any:
    try:
        return kind.from_dict(body)
    except ValueError as exc:
        raise ApiError(400, "invalid_message", str(exc)) from exc


@router.get("/status")
def status(raft: Node) -> dict:
    return raft.status()


@router.post("/vote")
def vote(raft: Member, body: Message) -> dict:
    return raft.on_vote(parse(VoteRequest, body)).to_dict()


@router.post("/append")
def append(raft: Member, body: Message) -> dict:
    return raft.on_append(parse(AppendRequest, body)).to_dict()


@router.post("/test-command")
def test_command(raft: Member, body: Message) -> dict:
    # Orden sin efecto en los torneos: algo que replicar en la etapa 1.
    try:
        entry = raft.propose({"type": "test", "payload": body})
    except NotLeader as exc:
        raise ApiError(503, "not_leader", str(exc)) from exc
    except ProposalTimeout as exc:
        raise ApiError(503, "not_committed", str(exc)) from exc
    return {"index": entry.index, "term": entry.term}
