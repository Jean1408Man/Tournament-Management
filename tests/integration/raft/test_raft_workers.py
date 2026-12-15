"""Tres coordinadores y workers propios, todo en procesos reales.

Cada worker espera TM_WORKER_DELAY_MS antes de cada partida para que haya un
intento en curso cuando se mata o se congela algo. Los plazos de membresía son
cortos para que las pruebas no duren minutos.
"""

import time

NAMES = ("c1", "c2", "c3")
FAST = {
    "TM_EXECUTION_BACKEND": "workers",
    "TM_WORKER_SUSPECT_MS": "1500",
    "TM_WORKER_LOST_MS": "4000",
    "TM_WORKER_POLL_WAIT_MS": "300",
}
SLOW = {"TM_WORKER_DELAY_MS": "4000"}


def others(leader):
    return [name for name in NAMES if name != leader]


def register_bots(cluster, name, bots=("a", "b")):
    for bot in bots:
        assert cluster.command(name, bot)[0] == 201


def available(cluster, name):
    try:
        status, _, body = cluster.request(name, "GET", "/api/v1/workers")
    except OSError:
        return []
    return [w["worker_id"] for w in body if w["status"] == "available"] if status == 200 else []


def start(cluster, workers=("w1", "w2"), **worker_env):
    cluster.start_all(**FAST)
    leader = cluster.wait_leader()
    for name in workers:
        cluster.start_worker(name, **FAST, **worker_env)
    cluster.wait_for(
        lambda: sorted(available(cluster, leader)) == sorted(workers), 30,
        "Los workers no llegaron a estar disponibles",
    )
    return leader


def dispatched_worker(cluster, name, tournament_id):
    for event in cluster.events(name, tournament_id):
        if event["event_type"] == "attempt.dispatched":
            return event["detail"].removeprefix("worker=")
    return None


def attempts(cluster, name, tournament_id):
    _, _, body = cluster.request(name, "GET", f"/api/v1/tournaments/{tournament_id}/matches")
    return [a for match in body["items"] for a in match["attempts"]]


def test_workers_play_a_tournament_created_through_a_follower(raft_cluster):
    leader = start(raft_cluster)
    follower = others(leader)[0]
    register_bots(raft_cluster, follower)
    status, created = raft_cluster.create(follower)
    assert status == 202, created
    final = raft_cluster.wait_finished([follower], created["tournament_id"])
    assert final["state"] == "completed"
    # /workers, pedido a un seguidor, lo atiende el líder.
    _, _, workers = raft_cluster.request(follower, "GET", "/api/v1/workers")
    assert {w["worker_id"]: w["capacity"] for w in workers} == {"w1": 1, "w2": 1}
    assert [a["state"] for a in attempts(raft_cluster, follower, created["tournament_id"])] == [
        "accepted"
    ]


def test_killing_the_worker_that_plays_repeats_the_match_without_a_defeat(raft_cluster):
    leader = start(raft_cluster, **SLOW)
    register_bots(raft_cluster, leader)
    created = raft_cluster.create(leader)[1]
    tournament_id = created["tournament_id"]
    victim = raft_cluster.wait_for(
        lambda: dispatched_worker(raft_cluster, leader, tournament_id), 20,
        "No se envió ningún intento",
    )
    raft_cluster.kill_worker(victim)
    final = raft_cluster.wait_finished([leader], tournament_id, seconds=90)
    assert final["state"] == "completed"
    history = attempts(raft_cluster, leader, tournament_id)
    assert [a["generation"] for a in history] == [1, 2]
    assert [a["state"] for a in history] == ["failed", "accepted"]
    assert history[0]["outcome"]["reason"] in {"worker_lost", "attempt_timeout"}
    assert history[0]["outcome"]["kind"] == "infrastructure_failure"


def test_a_frozen_worker_is_told_to_start_over_and_its_late_result_is_discarded(raft_cluster):
    leader = start(raft_cluster, **SLOW)
    register_bots(raft_cluster, leader)
    tournament_id = raft_cluster.create(leader)[1]["tournament_id"]
    frozen = raft_cluster.wait_for(
        lambda: dispatched_worker(raft_cluster, leader, tournament_id), 20,
        "No se envió ningún intento",
    )
    raft_cluster.pause_worker(frozen)
    final = raft_cluster.wait_finished([leader], tournament_id, seconds=90)
    assert final["state"] == "completed"
    raft_cluster.resume_worker(frozen)
    # Al volver con su encarnación perdida, el líder le ordena presentarse de nuevo.
    raft_cluster.wait_for(
        lambda: any("perdida" in line for line in raft_cluster.worker_log(frozen)), 30,
        "El worker no se presentó de nuevo",
    )
    # Y sigue sirviendo: vuelve a aparecer como disponible.
    raft_cluster.wait_for(lambda: frozen in available(raft_cluster, leader), 30, "No volvió")
    history = attempts(raft_cluster, leader, tournament_id)
    assert [a["state"] for a in history].count("accepted") == 1


def test_killing_the_leader_with_a_match_running_repeats_it_on_the_new_leader(raft_cluster):
    leader = start(raft_cluster, **SLOW)
    register_bots(raft_cluster, leader)
    tournament_id = raft_cluster.create(leader)[1]["tournament_id"]
    raft_cluster.wait_for(
        lambda: dispatched_worker(raft_cluster, leader, tournament_id), 20,
        "No se envió ningún intento",
    )
    raft_cluster.kill(leader)
    rest = others(leader)
    new = raft_cluster.wait_leader(rest)
    final = raft_cluster.wait_finished(rest, tournament_id, seconds=90)
    assert final["state"] == "completed"
    events = raft_cluster.events(new, tournament_id)
    assert [e["detail"] for e in events if e["event_type"] == "attempt.lost"] == [
        "leader_changed"
    ]
    assert sum(e["event_type"] == "result.accepted" for e in events) == 1
    # Los workers se reencontraron con el líder nuevo sin que nadie los tocase.
    raft_cluster.wait_for(
        lambda: sorted(available(raft_cluster, new)) == ["w1", "w2"], 30,
        "Los workers no volvieron a registrarse",
    )


def test_a_worker_with_the_wrong_token_never_joins(raft_cluster):
    leader = start(raft_cluster, workers=("w1",))
    raft_cluster.start_worker("intruso", TM_WORKER_TOKEN="otro-token-" + "z" * 12, **FAST)
    time.sleep(3)
    assert available(raft_cluster, leader) == ["w1"]
