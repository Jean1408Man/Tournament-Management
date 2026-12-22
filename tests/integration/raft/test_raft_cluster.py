"""Criterio de finalizado de la etapa 1 con tres coordinadores reales.

Lo replicado son órdenes reales: registrar un bot.
"""

import re

LEADER_ELECTED = re.compile(r"^Líder elegido en el término (\d+)$")
APPLIED = re.compile(r"^Aplicada la entrada (\d+) del término (\d+)$")
REPLACED = re.compile(
    r"^Sustituidas las entradas (\d+) a (\d+) por las del líder del término (\d+)$")


def commands_in(log):
    """Identificadores de los bots registrados, en el orden del log."""
    return [
        command["competitor"]["competitor_id"]
        for _, _, command in log
        if command["type"] == "competitor.register"
    ]


def test_leader_is_elected_and_entries_reach_all_three(raft_cluster, dump):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    replies = [raft_cluster.command(leader, f"n{n}") for n in range(5)]
    assert [status for status, _ in replies] == [201] * 5
    log = raft_cluster.wait_same_log()
    assert commands_in(log) == [f"n{n}" for n in range(5)]
    # Las tres bases quedan iguales, con los bytes de los bots.
    tables = [dump(raft_cluster.conninfo(name)) for name in ("c1", "c2", "c3")]
    assert len(tables[0]["competitors"]) == 5
    assert tables[0] == tables[1] == tables[2]
    follower = next(name for name in ("c1", "c2", "c3") if name != leader)
    assert raft_cluster.command(follower, "seguidor")[0] == 201
    assert commands_in(raft_cluster.wait_same_log())[-1] == "seguidor"


def test_killing_the_leader_elects_another_and_keeps_what_was_committed(raft_cluster):
    raft_cluster.start_all()
    first = raft_cluster.wait_leader()
    assert raft_cluster.command(first, "antes")[0] == 201
    raft_cluster.kill(first)
    rest = [name for name in ("c1", "c2", "c3") if name != first]
    second = raft_cluster.wait_leader(rest)
    assert raft_cluster.status(second)["term"] > 1
    assert raft_cluster.command(second, "despues")[0] == 201
    log = raft_cluster.wait_same_log(rest)
    assert commands_in(log) == ["antes", "despues"]


def test_isolated_follower_commits_nothing_and_catches_up_on_return(raft_cluster):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    isolated = next(name for name in ("c1", "c2", "c3") if name != leader)
    before = raft_cluster.applied(isolated)
    raft_cluster.pause(isolated)
    # Con dos de tres el líder sigue confirmando.
    assert [raft_cluster.command(leader, f"n{n}")[0] for n in range(3)] == [201] * 3
    assert raft_cluster.applied(isolated) == before
    raft_cluster.resume(isolated)
    log = raft_cluster.wait_same_log()
    assert commands_in(log) == [f"n{n}" for n in range(3)]


def test_minority_leader_steps_down_and_its_uncommitted_suffix_is_replaced(raft_cluster):
    raft_cluster.start_all()
    old = raft_cluster.wait_leader()
    others = [name for name in ("c1", "c2", "c3") if name != old]
    # Se matan, no se congelan: un proceso congelado guarda en su búfer de red
    # las copias que le llegan y al reanudarse las procesa, así que la orden
    # acabaría confirmada. Un 503 por plazo significa "resultado desconocido".
    for name in others:
        raft_cluster.kill(name)
    # Se escribe en su log, pero sin mayoría no se confirma.
    thread, result = raft_cluster.command_in_background(old, "sin-mayoria")
    raft_cluster.wait_for(
        lambda: (raft_cluster.status(old) or {}).get("role") == "follower", 10,
        "El líder en minoría no se retiró",
    )
    thread.join(timeout=20)
    (status, body), = result
    assert (status, body["error"]["code"]) == (503, "storage_unavailable")
    assert "sin-mayoria" in commands_in(raft_cluster.log(old))
    # Con el viejo líder congelado, los otros dos vuelven con sus datos, eligen a
    # uno de ellos y su entrada vacía ocupa ese índice: al volver, el viejo
    # pierde su sufijo.
    raft_cluster.pause(old)
    for name in others:
        raft_cluster.start(name)
    new = raft_cluster.wait_leader(others)
    assert raft_cluster.command(new, "mayoria")[0] == 201
    raft_cluster.resume(old)
    log = raft_cluster.wait_same_log()
    assert commands_in(log) == ["mayoria"]
    # La sustitución queda en el registro del viejo líder (evidencia de raft_check.py).
    assert any(REPLACED.match(m) for m in raft_cluster.messages(old))


def test_restarted_node_keeps_its_term_vote_and_log(raft_cluster):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    assert raft_cluster.command(leader, "n1")[0] == 201
    follower = next(name for name in ("c1", "c2", "c3") if name != leader)
    raft_cluster.wait_same_log()
    raft_cluster.kill(follower)
    state_sql = "SELECT current_term, voted_for FROM raft_state"
    ((term, voted_for),) = raft_cluster.query(follower, state_sql)
    entries = len(raft_cluster.log(follower))
    assert term >= 1 and entries >= 2
    raft_cluster.start(follower)
    state = raft_cluster.wait_for(lambda: raft_cluster.status(follower), 15, "No volvió")
    # Arranca con lo que tenía en disco, no como un nodo vacío.
    assert state["role"] != "joining"
    assert state["term"] >= term and state["last_index"] >= entries
    assert commands_in(raft_cluster.wait_same_log()) == ["n1"]
    ((now_term, now_voted),) = raft_cluster.query(follower, state_sql)
    if now_term == term:
        assert now_voted == voted_for


def test_node_with_an_empty_database_refuses_to_join(raft_cluster):
    raft_cluster.start_all()
    leader = raft_cluster.wait_leader()
    victim = next(name for name in ("c1", "c2", "c3") if name != leader)
    raft_cluster.kill(victim)
    raft_cluster.empty(victim)
    raft_cluster.start(victim)
    assert raft_cluster.processes[victim].wait(timeout=30) == 1
    assert any("se niega a unirse" in message for message in raft_cluster.messages(victim))
    assert raft_cluster.log(victim) == []


def test_two_members_are_enough_to_create_the_cluster(raft_cluster):
    raft_cluster.start("c1")
    raft_cluster.start("c2")
    leader = raft_cluster.wait_leader(("c1", "c2"))
    assert raft_cluster.command(leader, "con-dos")[0] == 201
    # El tercero llega vacío después de la primera elección: no se distingue de
    # uno que perdió su disco, así que se niega.
    raft_cluster.start("c3")
    assert raft_cluster.processes["c3"].wait(timeout=30) == 1


def test_logs_show_one_leader_per_term_and_the_same_applied_sequence(raft_cluster):
    raft_cluster.start_all()
    first = raft_cluster.wait_leader()
    assert raft_cluster.command(first, "n1")[0] == 201
    raft_cluster.kill(first)
    rest = [name for name in ("c1", "c2", "c3") if name != first]
    second = raft_cluster.wait_leader(rest)
    assert raft_cluster.command(second, "n2")[0] == 201
    raft_cluster.start(first)
    raft_cluster.wait_same_log()
    raft_cluster.stop_all()
    leaders: dict[int, list[str]] = {}
    applied: dict[str, list[tuple[int, int]]] = {}
    for name in ("c1", "c2", "c3"):
        for message in raft_cluster.messages(name):
            if match := LEADER_ELECTED.match(message):
                leaders.setdefault(int(match[1]), []).append(name)
            elif match := APPLIED.match(message):
                applied.setdefault(name, []).append((int(match[1]), int(match[2])))
    assert len(leaders) >= 2
    assert all(len(names) == 1 for names in leaders.values()), leaders
    # Cada índice se aplica una vez por nodo y con el mismo término en todos.
    sequences = [sorted(set(entries)) for entries in applied.values()]
    assert all(len(entries) == len(set(index for index, _ in entries)) for entries in sequences)
    assert all(sequence == sequences[0] for sequence in sequences)
