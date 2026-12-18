"""Todo pasa por el log: un torneo jugado se reconstruye aplicando solo su log."""

import time

import psycopg

from tournament_management.consensus.messages import Entry
from tournament_management.consensus.storage import RaftStorage
from tournament_management.database.connection import connect
from tournament_management.replication.apply import apply


def scalar(database, sql):
    with psycopg.connect(database) as connection:
        return connection.execute(sql).fetchone()[0]


def test_a_whole_tournament_can_be_rebuilt_from_the_log(api, database, other_database, dump):
    assert api.register("a")[0] == 201
    assert api.register("b")[0] == 201
    status, _, created = api.create(identifiers=("a", "b"))
    assert status == 202
    assert api.terminal(created["tournament_id"])["state"] == "completed"
    # El bucle confirma lo último antes de que la consulta lo vea; se espera al log quieto.
    deadline = time.monotonic() + 5
    while True:
        applied = scalar(database, "SELECT last_applied FROM raft_applied")
        time.sleep(0.2)
        if applied == scalar(database, "SELECT last_applied FROM raft_applied") or (
            time.monotonic() > deadline
        ):
            break
    with psycopg.connect(database) as connection:
        entries = [
            Entry(index, term, command, None if blob is None else bytes(blob))
            for index, term, command, blob in connection.execute(
                "SELECT log_index, term, command, blob FROM raft_log "
                "WHERE log_index <= (SELECT last_applied FROM raft_applied) ORDER BY log_index"
            )
        ]
    storage = RaftStorage(lambda: connect(other_database))
    try:
        for entry in entries:
            storage.apply(entry, apply)
    finally:
        storage.close()
    assert dump(other_database) == dump(database)
