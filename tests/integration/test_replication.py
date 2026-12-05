"""Estado replicado con PostgreSQL real: aplicar el mismo log da las mismas filas.

Un "log" de prueba aplica cada orden en dos bases, como dos coordinadores. No
hay red ni elección: eso lo prueban las pruebas de Raft.
"""

import hashlib
import io
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from tournament_management.consensus.messages import Entry
from tournament_management.consensus.storage import RaftStorage
from tournament_management.database.connection import connect
from tournament_management.database.unit_of_work import (
    PostgresUnitOfWork,
    ReplicatedUnitOfWork,
    Stamp,
)
from tournament_management.replication.apply import apply
from tournament_management.replication.services import (
    ReplicatedCompetitors,
    ReplicatedTournaments,
    order,
)
from tournament_management.shared.errors import ConflictError, OverloadedError
from tournament_management.shared.messages import AttemptOutcome, AttemptSpec, OutcomeKind
from tournament_management.tournaments.model import TournamentSpec

ROOT = Path(__file__).resolve().parents[2]
AT = "2026-12-04T10:00:00+00:00"


def scalar(database, sql, *params):
    with psycopg.connect(database) as connection:
        return connection.execute(sql, params).fetchone()[0]


class Log:
    """Cada orden se aplica en todas las bases y todas deben devolver lo mismo."""

    def __init__(self, *databases):
        self.storages = [RaftStorage(lambda database=database: connect(database))
                         for database in databases]
        self.index = 0

    def propose(self, command, blob=None):
        self.index += 1
        entry = Entry(self.index, 1, command, blob)
        results = [storage.apply(entry, apply) for storage in self.storages]
        assert all(result == results[0] for result in results)
        return entry, results[0]

    def close(self):
        for storage in self.storages:
            storage.close()


@pytest.fixture
def log(database, other_database):
    log = Log(database, other_database)
    yield log
    log.close()


def services(database, log, *, limit=16):
    work = lambda: PostgresUnitOfWork(database)  # noqa: E731
    return (
        ReplicatedCompetitors(work, log.propose, max_bytes=1_048_576),
        ReplicatedTournaments(work, log.propose, max_active_tournaments=limit),
    )


def register(competitors, identifier):
    source = (ROOT / "bots" / "optimal.py").read_bytes() + f"# {identifier}\n".encode()
    return competitors.register(
        io.BytesIO(source), filename="bot.py", name=identifier, idempotency_key=identifier,
        competitor_id=identifier,
    )


def spec(registered, identifier="t1"):
    return TournamentSpec(
        tournament_id=identifier,
        format_name="elimination",
        competitor_ids=tuple(item.competitor_id for item in registered),
        artifact_hashes=tuple(item.artifact.artifact_hash for item in registered),
        initial_piles=(3, 5, 7),
        first_player=0,
        seed=42,
    )


def attempt(match, generation):
    return AttemptSpec(
        attempt_id=f"{match.match_id}-a{generation}", generation=generation, match=match,
        turn_timeout_ms=100, match_timeout_ms=1000, memory_limit_bytes=1_000_000,
        output_limit_bytes=1024,
    )


def outcome(attempt):
    return AttemptOutcome(
        match_id=attempt.match.match_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, worker_id="local", kind=OutcomeKind.COMPLETED,
        winner_id=attempt.match.competitor_ids[0], reason="last_move",
    )


# --- Paso 3: hora de la orden y savepoint ---


def test_tm_now_is_the_order_time_and_otherwise_the_clock(database):
    with psycopg.connect(database) as connection:
        connection.execute("SELECT set_config('tm.now', %s, true)", (AT,))
        assert connection.execute("SELECT tm_now()").fetchone()[0] == datetime.fromisoformat(AT)
        connection.rollback()
        clock = connection.execute("SELECT tm_now()").fetchone()[0]
    assert abs((clock - datetime.now(UTC)).total_seconds()) < 60


def test_savepoint_keeps_after_commit_and_undoes_otherwise(database):
    connection = connect(database)
    try:
        stamp = Stamp("orden-1", AT)
        with ReplicatedUnitOfWork(connection, stamp) as work:
            work.idempotency.claim("scope", "kept", "a" * 64, "r1")
            work.commit()
        with ReplicatedUnitOfWork(connection, stamp) as work:
            work.idempotency.claim("scope", "dropped", "a" * 64, "r2")
        with pytest.raises(RuntimeError), ReplicatedUnitOfWork(connection, stamp) as work:
            work.idempotency.claim("scope", "failed", "a" * 64, "r3")
            work.commit()
            raise RuntimeError("después del commit no se deshace")
        with pytest.raises(ValueError), ReplicatedUnitOfWork(connection, stamp) as work:
            work.idempotency.claim("scope", "broken", "a" * 64, "r4")
            raise ValueError("rechazo")
        connection.commit()
    finally:
        connection.close()
    keys = scalar(database, "SELECT string_agg(key, ',' ORDER BY key) FROM idempotency_keys")
    assert keys == "failed,kept"
    created = scalar(database, "SELECT min(created_at) FROM idempotency_keys")
    assert created == datetime.fromisoformat(AT)


# --- Paso 4: catálogo de órdenes y determinismo ---


def test_the_same_orders_leave_identical_databases(database, other_database, log, dump):
    competitors, tournaments = services(database, log)
    bots = [register(competitors, name) for name in ("a", "b", "c", "d")]
    # Repetir con la misma clave da el mismo bot, aunque no se repita su id.
    assert register(competitors, "a") == bots[0]
    identifier = tournaments.create(spec(bots), idempotency_key="t1")
    assert tournaments.create(spec(bots), idempotency_key="t1") == identifier
    with pytest.raises(ConflictError):
        tournaments.create(spec(bots[:2]), idempotency_key="t1")
    first = tournaments.pending("t1")[0]
    old = attempt(first, 1)
    tournaments.issue(old)
    tournaments.dispatched(old, "local")
    crash = replace(
        outcome(old), kind=OutcomeKind.INFRASTRUCTURE_FAILURE, winner_id="", reason="crash"
    )
    assert tournaments.finish_failure(crash, retry=True)
    new = attempt(first, 2)
    tournaments.issue(new)
    assert tournaments.accept(outcome(new))
    # El resultado del intento viejo llega tarde: se descarta y queda su evento.
    assert not tournaments.accept(outcome(old))
    tournaments.cancel_tournament("t1")
    with pytest.raises(KeyError):
        tournaments.cancel_tournament("no-existe")
    assert dump(database) == dump(other_database)
    events = scalar(
        database, "SELECT string_agg(payload->>'event_type', ',' ORDER BY sequence) "
        "FROM domain_events WHERE tournament_id = 't1'"
    )
    assert events.split(",") == [
        "tournament.created", "attempt.issued", "attempt.dispatched", "attempt.failed",
        "attempt.issued", "result.accepted", "result.discarded", "tournament.cancelled",
    ]
    # Bytes de los bots en las dos bases, con su hash.
    content = scalar(other_database, "SELECT content FROM artifacts LIMIT 1")
    assert hashlib.sha256(content).hexdigest() in {bot.artifact.artifact_hash for bot in bots}


def test_over_the_limit_nothing_is_saved_not_even_the_key(database, log):
    competitors, tournaments = services(database, log, limit=1)
    bots = [register(competitors, name) for name in ("a", "b")]
    tournaments.create(spec(bots, "t1"), idempotency_key="t1")
    with pytest.raises(OverloadedError):
        tournaments.create(spec(bots, "t2"), idempotency_key="t2")
    assert scalar(database, "SELECT count(*) FROM tournaments") == 1
    assert scalar(database, "SELECT count(*) FROM idempotency_keys WHERE key = 't2'") == 0
    # La entrada rechazada cuenta como aplicada: el log sigue adelante.
    assert scalar(database, "SELECT last_applied FROM raft_applied") == log.index


def test_recovery_order_loses_the_attempt_in_flight(database, other_database, log, dump):
    competitors, tournaments = services(database, log)
    bots = [register(competitors, name) for name in ("a", "b")]
    tournaments.create(spec(bots), idempotency_key="t1")
    running = attempt(tournaments.pending("t1")[0], 1)
    tournaments.issue(running)
    assert tournaments.lose("t1", max_retries=1, detail="coordinator_restart")
    assert scalar(database, "SELECT state FROM attempts") == "lost"
    assert dump(database) == dump(other_database)


def test_empty_and_old_test_orders_change_nothing_and_unknown_ones_stop(database, log, dump):
    before = dump(database)
    assert log.propose({"type": "noop"})[1] is None
    assert log.propose({"type": "test", "payload": {"n": 1}})[1] is None
    assert dump(database) == before
    with pytest.raises(KeyError):
        log.propose(order("orden.futura"))
