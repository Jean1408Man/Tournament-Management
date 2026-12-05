"""Rutas internas de Raft en el puerto del coordinador, fuera del contrato público.

Voto y copia del log llevan el token de coordinadores; la consulta de estado
es de solo lectura y va sin token.
"""

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, Request

from tournament_management.api.errors import ApiError
from tournament_management.consensus.messages import AppendRequest, VoteRequest
from tournament_management.consensus.node import RaftNode

router = APIRouter(prefix="/internal/raft", include_in_schema=False)


def node(request: Request) -> RaftNode:
    raft = request.app.state.raft
    if raft is None:
        raise ApiError(404, "not_found", "Raft no está activo: falta PostgreSQL")
    return raft


Node = Annotated[RaftNode, Depends(node)]


def member(raft: Node, authorization: Annotated[str | None, Header()] = None) -> RaftNode:
    expected = f"Bearer {raft.token}".encode()
    # Un grupo de uno no tiene token: nadie de fuera puede votar ni copiar.
    if not raft.token or not hmac.compare_digest((authorization or "").encode(), expected):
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
