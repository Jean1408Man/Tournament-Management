"""Con tres coordinadores reales: estado replicado, bucle solo en el líder,
lecturas confirmadas y reenvío al líder desde cualquier coordinador.

Las partidas llevan una espera de laboratorio (TM_WORKER_DELAY_MS) para que haya
un intento en curso cuando se mata o se congela al líder. Al terminar cada
prueba, los tres coordinadores (los muertos se vuelven a arrancar) aplican lo
mismo y sus bases quedan iguales.
"""

import json
import re
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

NAMES = ("c1", "c2", "c3")
TOKEN = "raft-test-" + "x" * 22  # el de conftest.py

LOOP_STARTED = re.compile(r"^Bucle del coordinador arrancado en el término (\d+)$")
SLOW = {"TM_WORKER_DELAY_MS": "3000"}


@pytest.fixture(autouse=True)
def same_databases(raft_cluster, dump):
    yield
    for name, process in raft_cluster.processes.items():
        if process.poll() is not None:
            raft_cluster.start(name)
    raft_cluster.resume(*raft_cluster.processes)
    raft_cluster.wait_same_log(seconds=60)
    tables = [dump(raft_cluster.conninfo(name)) for name in NAMES]
    assert tables[0] == tables[1] == tables[2]


def others(leader, among=NAMES):
    return [name for name in among if name != leader]


def register_bots(cluster, name, bots=("a", "b")):
    for bot in bots:
        assert cluster.command(name, bot)[0] == 201


def sse_blocks(response):
    """Bloques SSE de una respuesta abierta: {"id", "event", "data"}."""
    block = {}
    for raw in response:
        line = raw.decode().rstrip("\n")
        if not line:
            if block:
                yield block
            block = {}
            continue
        key, _, value = line.partition(": ")
        if key in {"id", "event", "data"}:
            block[key] = value
    if block:
        yield block


def open_stream(cluster, name, tournament_id, last=None):
    headers = {"Last-Event-ID": last} if last else {}
    url = f"http://127.0.0.1:{cluster.ports[name]}/api/v1/tournaments/{tournament_id}/events"
    try:
        return urlopen(Request(url, headers=headers), timeout=20)
    except (HTTPError, OSError):
        return None


def sequence(block):
    return int(block["id"].rsplit(":", 1)[1])


def test_any_coordinator_writes_reads_and_plays_the_same_tournament(raft_cluster):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    first, second = others(leader)
    # Registrar y crear en seguidores: lo reenvían al líder.
    register_bots(raft_cluster, first)
    status, created = raft_cluster.create(second)
    assert status == 202, created
    tournament_id = created["tournament_id"]
    # Leer en otro nodo justo después de escribir nunca da un estado anterior.
    assert raft_cluster.tournament(first, tournament_id) is not None
    final = raft_cluster.wait_finished([first], tournament_id)
    assert final["state"] == "completed"
    views = [raft_cluster.tournament(name, tournament_id) for name in NAMES]
    assert views == [final] * 3
    # Repetir la creación con la misma clave, en otro nodo, da el mismo torneo.
    assert raft_cluster.create(first)[1] == created
    _, _, workers = raft_cluster.request(first, "GET", "/api/v1/workers")
    assert [worker["worker_id"] for worker in workers] == ["local"]
    # Una petición ya reenviada que llega a un seguidor no se reenvía otra vez.
    status, headers, body = raft_cluster.request(
        first, "GET", f"/api/v1/tournaments/{tournament_id}",
        headers={"X-TM-Forwarded": TOKEN},
    )
    assert (status, body["error"]["code"], headers["Retry-After"]) == (
        503, "storage_unavailable", "1",
    )
    # El bucle solo arrancó en el líder.
    started = {name: [m for m in raft_cluster.messages(name) if LOOP_STARTED.match(m)]
               for name in NAMES}
    assert [name for name, lines in started.items() if lines] == [leader]


def test_killing_the_leader_mid_tournament_replays_its_attempt(raft_cluster):
    raft_cluster.start_all(**SLOW)
    leader = raft_cluster.wait_leader()
    register_bots(raft_cluster, leader)
    status, created = raft_cluster.create(leader)
    assert status == 202
    tournament_id = created["tournament_id"]
    raft_cluster.wait_for(
        lambda: any(e["event_type"] == "attempt.dispatched"
                    for e in raft_cluster.events(leader, tournament_id)),
        20, "No llegó a enviarse ningún intento",
    )
    raft_cluster.kill(leader)
    rest = others(leader)
    new = raft_cluster.wait_leader(rest)
    final = raft_cluster.wait_finished(rest, tournament_id)
    assert final["state"] == "completed"
    events = raft_cluster.events(new, tournament_id)
    lost = [e for e in events if e["event_type"] == "attempt.lost"]
    assert [e["detail"] for e in lost] == ["leader_changed"]
    assert sum(e["event_type"] == "result.accepted" for e in events) == 1
    assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
    # Repetir la creación tras matar al líder devuelve el mismo torneo.
    assert raft_cluster.create(rest[0])[1] == created
    # Un solo bucle por término, y solo en quien fue líder de ese término.
    terms: dict[int, list[str]] = {}
    for name in NAMES:
        for message in raft_cluster.messages(name):
            if match := LOOP_STARTED.match(message):
                terms.setdefault(int(match[1]), []).append(name)
    assert all(len(names) == 1 for names in terms.values()), terms
    assert len(terms) >= 2


def test_a_create_answered_503_by_timeout_is_safe_to_repeat_on_another_leader(raft_cluster):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    register_bots(raft_cluster, leader)
    rest = others(leader)
    # Sin mayoría, la creación no se confirma a tiempo: 503, resultado desconocido.
    raft_cluster.pause(*rest)
    try:
        status, body = raft_cluster.create(leader, key="t-plazo")
    finally:
        raft_cluster.resume(*rest)
    assert (status, body["error"]["code"]) == (503, "storage_unavailable")
    raft_cluster.kill(leader)
    new = raft_cluster.wait_leader(rest)
    # La orden pudo quedar en los logs y confirmarse con el líder nuevo, o no:
    # repetir con la misma clave da el mismo torneo en los dos casos. Como un
    # cliente, se reintenta el 503 de un líder cuyo bucle aún arranca.
    _, created = raft_cluster.wait_for(
        lambda: (answer := raft_cluster.create(rest[0], key="t-plazo"))[0] == 202 and answer,
        20, "La repetición no dio 202",
    )
    assert raft_cluster.create(rest[1], key="t-plazo") == (202, created)
    final = raft_cluster.wait_finished(rest, created["tournament_id"])
    assert final["state"] == "completed"
    assert raft_cluster.query(new, "SELECT count(*) FROM tournaments")[0][0] == 1


def test_a_frozen_leader_stops_its_loop_and_no_result_counts_twice(raft_cluster):
    raft_cluster.start_all(**SLOW)
    old = raft_cluster.wait_leader()
    register_bots(raft_cluster, old)
    tournament_id = raft_cluster.create(old)[1]["tournament_id"]
    raft_cluster.wait_for(
        lambda: any(e["event_type"] == "attempt.dispatched"
                    for e in raft_cluster.events(old, tournament_id)),
        20, "No llegó a enviarse ningún intento",
    )
    raft_cluster.pause(old)
    raft_cluster.wait_leader(others(old))
    raft_cluster.resume(old)
    final = raft_cluster.wait_finished(NAMES, tournament_id)
    assert final["state"] == "completed"
    raft_cluster.wait_for(
        lambda: any(m.startswith("Bucle del coordinador parado") for m in
                    raft_cluster.messages(old)),
        15, "El líder viejo no paró su bucle",
    )
    log = raft_cluster.wait_same_log()
    assert log
    for name in NAMES:
        events = raft_cluster.events(name, tournament_id)
        assert sum(e["event_type"] == "result.accepted" for e in events) == 1
        assert raft_cluster.query(name, "SELECT count(*) FROM results")[0][0] == 1
    # El proceso viejo sigue vivo: un líder depuesto no termina, solo para su bucle.
    assert raft_cluster.processes[old].poll() is None


def test_a_leader_in_the_minority_answers_503_instead_of_data(raft_cluster):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    register_bots(raft_cluster, leader, ("a",))
    assert raft_cluster.request(leader, "GET", "/api/v1/competitors/a")[0] == 200
    raft_cluster.pause(*others(leader))
    try:
        status, headers, body = raft_cluster.request(leader, "GET", "/api/v1/competitors/a")
        assert (status, body["error"]["code"]) == (503, "storage_unavailable")
        assert headers["Retry-After"] == "1"
    finally:
        raft_cluster.resume(*others(leader))


def test_an_event_stream_through_a_follower_survives_a_leader_change(raft_cluster):
    raft_cluster.start_all(**SLOW)
    leader = raft_cluster.wait_leader()
    follower, spare = others(leader)
    register_bots(raft_cluster, follower)
    tournament_id = raft_cluster.create(follower)[1]["tournament_id"]
    seen = []
    with open_stream(raft_cluster, follower, tournament_id) as stream:
        blocks = sse_blocks(stream)
        for block in blocks:
            seen.append(block)
            if block.get("event") == "attempt.dispatched":
                break
        raft_cluster.kill(leader)
        rest = list(blocks)
    # El seguidor no puede seguir leyendo del líder muerto: avisa y cierra.
    assert rest and rest[-1]["event"] == "stream.error"
    assert json.loads(rest[-1]["data"]) == {"code": "leader_changed"}
    seen += [block for block in rest if "id" in block]
    last = seen[-1]["id"]
    # Se reconecta en el otro superviviente con el último ID recibido.
    resumed = raft_cluster.wait_for(
        lambda: open_stream(raft_cluster, spare, tournament_id, last), 30,
        "No se pudo reabrir el flujo",
    )
    with resumed:
        after = [block for block in sse_blocks(resumed) if "id" in block]
    numbers = [sequence(block) for block in seen + after]
    assert numbers == list(range(1, len(numbers) + 1))
    # El flujo reanudado llega hasta el resultado y se cierra al terminar el torneo.
    assert [block["event"] for block in seen + after].count("result.accepted") == 1
