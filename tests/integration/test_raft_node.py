"""Nodo Raft con PostgreSQL real: grupo de uno, resultado de aplicar y lecturas confirmadas.

El grupo de tres son tres nodos reales en este proceso, cada uno con su esquema
y su servidor HTTP, que se hablan por las rutas internas como en producción.
Caer un nodo es parar su servidor y su nodo; los cortes con señales están en
tests/integration/raft/.
"""

import socket
import threading
import time
from uuid import uuid4

import psycopg
import pytest
import uvicorn
from fastapi import FastAPI
from psycopg.conninfo import make_conninfo

from tournament_management.consensus.api import router
from tournament_management.consensus.node import NotLeader, ProposalTimeout, RaftNode
from tournament_management.consensus.storage import RaftStorage
from tournament_management.consensus.transport import Peer
from tournament_management.database.connection import migrate

TOKEN = "node-test-" + "x" * 22


def echo(connection, entry):
    """Aplicación de prueba: devuelve el número de la orden; la vacía no tiene."""
    return entry.command.get("n")


def node(conninfo, peers=None, **options):
    defaults = dict(
        token=TOKEN, election_timeout_ms=(1500, 3000), heartbeat_ms=250,
        batch_bytes=4 << 20, propose_timeout_ms=3000, apply=echo,
    )
    return RaftNode("c1", peers or {}, RaftStorage(lambda: psycopg.connect(conninfo)),
                    **{**defaults, **options})


def wait_for(predicate, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    pytest.fail("La condición no se cumplió a tiempo")


@pytest.fixture
def lone(database):
    started = []

    def start():
        raft = node(database)
        raft.start()
        started.append(raft)
        return raft

    yield start
    for raft in started:
        raft.stop()


def test_group_of_one_elects_itself_at_once(lone):
    began = time.monotonic()
    raft = lone()
    wait_for(lambda: raft.status()["leader_ready"])
    # Sin compañeros no espera el temporizador de 1,5–3 s.
    assert time.monotonic() - began < 1.0
    status = raft.status()
    assert (status["role"], status["term"], status["leader_id"]) == ("leader", 1, "c1")
    assert status["last_applied"] == status["last_index"] == 1


def test_propose_returns_what_the_application_returned(lone):
    raft = lone()
    wait_for(lambda: raft.status()["leader_ready"])
    entry, result = raft.propose({"type": "test", "n": 7})
    assert (entry.index, entry.term, result) == (2, 1, 7)
    raft.confirm_read()


def test_group_of_one_keeps_its_log_and_wins_a_new_term_after_restart(lone):
    raft = lone()
    wait_for(lambda: raft.status()["leader_ready"])
    raft.propose({"type": "test", "n": 1})
    raft.stop()
    again = lone()
    wait_for(lambda: again.status()["leader_ready"])
    status = again.status()
    assert (status["term"], status["last_index"], status["last_applied"]) == (2, 3, 3)


def test_a_joining_node_neither_proposes_nor_confirms_reads(database):
    # Compañeros en el puerto 1: nadie escucha y el nodo vacío espera sin votar.
    peers = {name: Peer("http://127.0.0.1:1", TOKEN, 200) for name in ("c2", "c3")}
    raft = node(database, peers)
    raft.start()
    try:
        assert raft.status()["role"] == "joining"
        with pytest.raises(NotLeader):
            raft.confirm_read()
        with pytest.raises(NotLeader):
            raft.propose({"type": "test", "n": 1})
    finally:
        raft.stop()


class Trio:
    """Tres nodos reales con su esquema y su servidor HTTP."""

    names = ("c1", "c2", "c3")

    def __init__(self, server: str) -> None:
        self.server = server
        self.sockets = {}
        for name in self.names:
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
            self.sockets[name] = sock
        self.schemas = {name: f"trio_{name}_{uuid4().hex[:8]}" for name in self.names}
        self.nodes: dict[str, RaftNode] = {}
        self.servers: dict[str, tuple[uvicorn.Server, threading.Thread]] = {}

    def start(self) -> None:
        for name in self.names:
            schema = psycopg.sql.Identifier(self.schemas[name])
            with psycopg.connect(self.server, autocommit=True) as connection:
                connection.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(schema))
            conninfo = make_conninfo(self.server, options=f"-c search_path={self.schemas[name]}")
            migrate(conninfo)
            peers = {
                other: Peer(f"http://127.0.0.1:{self.sockets[other].getsockname()[1]}", TOKEN, 500)
                for other in self.names if other != name
            }
            raft = RaftNode(
                name, peers, RaftStorage(lambda conninfo=conninfo: psycopg.connect(conninfo)),
                token=TOKEN, election_timeout_ms=(1500, 3000), heartbeat_ms=250,
                batch_bytes=4 << 20, propose_timeout_ms=3000, apply=echo,
            )
            app = FastAPI()
            app.state.raft = raft
            app.include_router(router)
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [self.sockets[name]]}, daemon=True
            )
            thread.start()
            self.nodes[name] = raft
            self.servers[name] = (server, thread)
        for server, _ in self.servers.values():
            wait_for(lambda server=server: server.started)
        for raft in self.nodes.values():
            raft.start()

    def crash(self, name: str) -> None:
        server, thread = self.servers.pop(name)
        server.should_exit = True
        thread.join(timeout=10)
        self.sockets[name].close()
        self.nodes[name].stop()

    def leader(self) -> str:
        wait_for(lambda: any(raft.status()["leader_ready"] for raft in self.nodes.values()), 20)
        return next(name for name, raft in self.nodes.items() if raft.status()["leader_ready"])

    def close(self) -> None:
        for name in list(self.servers):
            self.crash(name)
        with psycopg.connect(self.server, autocommit=True) as connection:
            for schema in self.schemas.values():
                connection.execute(psycopg.sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                    psycopg.sql.Identifier(schema)))


@pytest.fixture
def trio(postgres_server):
    group = Trio(postgres_server)
    try:
        group.start()
        yield group
    finally:
        group.close()


def test_reads_are_confirmed_by_the_majority_and_only_on_the_leader(trio):
    leader = trio.leader()
    _, result = trio.nodes[leader].propose({"type": "test", "n": 5})
    assert result == 5
    trio.nodes[leader].confirm_read()
    follower = next(name for name in trio.names if name != leader)
    with pytest.raises(NotLeader) as refused:
        trio.nodes[follower].confirm_read()
    assert refused.value.leader_id == leader


def test_a_leader_without_majority_confirms_no_read(trio):
    leader = trio.leader()
    for name in trio.names:
        if name != leader:
            trio.crash(name)
    # Sin respuesta de la mayoría no hay lectura: o vence el plazo o se retira.
    with pytest.raises((NotLeader, ProposalTimeout)):
        trio.nodes[leader].confirm_read()
    with pytest.raises((NotLeader, ProposalTimeout)):
        trio.nodes[leader].propose({"type": "test", "n": 1})
