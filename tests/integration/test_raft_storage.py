"""Almacenamiento de Raft contra PostgreSQL real: persiste, relee, recorta y aplica."""

import psycopg
import pytest

from tournament_management.consensus.messages import Entry
from tournament_management.consensus.storage import RaftStorage


@pytest.fixture
def storage(database):
    store = RaftStorage(lambda: psycopg.connect(database))
    yield store
    store.close()


def entries(first, last, term, size=0):
    blob = b"x" * size or None
    return [Entry(i, term, {"type": "test", "i": i}, blob) for i in range(first, last + 1)]


def test_starts_empty_and_requires_a_durable_database(storage):
    storage.check_durable()
    assert storage.load() == (0, None, [], 0)


def test_rejects_a_database_that_does_not_wait_for_the_disk(database):
    def connect():
        connection = psycopg.connect(database)
        connection.execute("SET synchronous_commit = off")
        connection.commit()
        return connection

    store = RaftStorage(connect)
    with pytest.raises(RuntimeError):
        store.check_durable()
    store.close()


def test_term_vote_and_log_survive_a_new_connection(storage, database):
    storage.save_term_vote(3, "c2")
    storage.append(1, entries(1, 3, 2))
    reopened = RaftStorage(lambda: psycopg.connect(database))
    assert reopened.load() == (3, "c2", [2, 2, 2], 0)
    reopened.close()


def test_append_replaces_from_the_conflict_on(storage):
    storage.append(1, entries(1, 5, 1))
    storage.append(4, entries(4, 4, 2))
    assert storage.load()[2] == [1, 1, 1, 2]
    assert [entry.command["i"] for entry in storage.read(1, 4, 10**6)] == [1, 2, 3, 4]


def test_read_stops_at_the_batch_size_but_returns_at_least_one(storage):
    storage.append(1, entries(1, 6, 1, size=1000))
    one = entries(1, 1, 1, size=1000)[0].size()
    assert [entry.index for entry in storage.read(2, 6, 2 * one)] == [2, 3]
    assert [entry.index for entry in storage.read(2, 6, 1)] == [2]
    assert [entry.index for entry in storage.read(5, 5, 10**6)] == [5]
    assert storage.read(1, 1, 10**6)[0].blob == b"x" * 1000


def test_apply_and_last_applied_share_one_transaction(storage):
    storage.append(1, entries(1, 2, 1))
    first, second = storage.read(1, 2, 10**6)
    seen = []
    storage.apply(first, lambda connection, entry: seen.append(entry.index))

    def fail(connection, entry):
        raise ValueError("orden inválida")

    with pytest.raises(ValueError):
        storage.apply(second, fail)
    assert seen == [1]
    assert storage.load()[3] == 1
