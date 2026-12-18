"""Workers propios de verdad: un agente por HTTP contra un coordinador real.

Las partidas las juegan procesos de bot reales; aquí no hay backend local.
"""

import threading
import time

import pytest

from tournament_management.config import Settings
from tournament_management.worker.agent import WorkerAgent

TOKEN = "t" * 16
FAST = {
    "execution_backend": "workers",
    "worker_token": TOKEN,
    "worker_suspect_ms": 600,
    "worker_lost_ms": 1500,
    "worker_poll_wait_ms": 200,
}


@pytest.fixture
def start_worker():
    agents = []

    def start(api, name, **extra):
        settings = Settings(
            role="worker", worker_token=TOKEN, coordinators=api.url, worker_name=name,
            worker_poll_wait_ms=200, worker_suspect_ms=600, worker_lost_ms=1500, **extra,
        )
        agent = WorkerAgent.from_settings(settings)
        thread = threading.Thread(target=agent.run, daemon=True)
        thread.start()
        agents.append((agent, thread))
        return agent

    yield start
    for agent, thread in agents:
        agent.abort()
        thread.join(timeout=10)


def wait_for(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    pytest.fail("No se cumplió la condición a tiempo")


def test_a_tournament_is_played_by_a_real_worker(api_factory, start_worker):
    api = api_factory(**FAST)
    start_worker(api, "w1", worker_slots=2)
    api.register("a")
    api.register("b")
    accepted = api.create()[2]
    tournament = api.terminal(accepted["tournament_id"])
    assert tournament["state"] == "completed"
    assert tournament["champion"] in {"a", "b"}
    match = api.request("GET", accepted["status_url"] + "/matches")[2]["items"][0]
    assert [item["state"] for item in match["attempts"]] == ["accepted"]
    workers = api.request("GET", "/api/v1/workers")[2]
    assert [(w["worker_id"], w["status"], w["capacity"]) for w in workers] == [
        ("w1", "available", 2)
    ]


def test_without_workers_the_tournament_waits_and_then_runs(api_factory, start_worker):
    api = api_factory(**FAST)
    api.register("a")
    api.register("b")
    accepted = api.create()[2]
    time.sleep(1)
    assert api.request("GET", accepted["status_url"])[2]["state"] == "running"
    start_worker(api, "w1")
    assert api.terminal(accepted["tournament_id"])["state"] == "completed"


def test_killed_worker_attempt_is_repeated_elsewhere_without_a_defeat(api_factory, start_worker):
    api = api_factory(**FAST)
    # El primero espera antes de jugar: se le "mata" con la partida asignada.
    first = start_worker(api, "w1", worker_delay_ms=30_000)
    api.register("a")
    api.register("b")
    accepted = api.create()[2]
    wait_for(lambda: first.running)
    first.abort()
    start_worker(api, "w2")
    tournament = api.terminal(accepted["tournament_id"])
    assert tournament["state"] == "completed"
    match = api.request("GET", accepted["status_url"] + "/matches")[2]["items"][0]
    assert [item["generation"] for item in match["attempts"]] == [1, 2]
    assert [item["state"] for item in match["attempts"]] == ["failed", "accepted"]
    assert match["attempts"][0]["outcome"]["reason"] == "worker_lost"


def test_worker_with_the_wrong_token_is_rejected(api_factory):
    api = api_factory(**FAST)
    status, _, _ = api.request(
        "POST", "/internal/workers/poll", body={},
        headers={"Authorization": "Bearer " + "x" * 16},
    )
    assert status == 401
