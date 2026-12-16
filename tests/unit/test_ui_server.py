"""Panel de observación (ui/server.py): órdenes validadas contra el estado del clúster."""

import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "ui_server", Path(__file__).parents[2] / "ui" / "server.py")
ui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ui)

NODES = [
    {"name": "coordinator-1", "number": 1, "up": True, "role": "follower"},
    {"name": "coordinator-2", "number": 2, "up": True, "role": "leader"},
    {"name": "coordinator-3", "number": 3, "up": False, "role": ""},
]
WORKERS = [{"name": "tm-worker-1", "up": True}, {"name": "tm-worker-2", "up": False}]


def build(command, arg=None, mode="docker"):
    argv, env = ui.build_command(mode, command, arg, WORKERS, NODES)
    return argv[1:], env


def test_kill_leader_targets_the_current_leader():
    assert build("coordinator-kill-leader") == (
        ["deploy/docker/coordinator.sh", "kill", "2"], {"TM_SCENARIO_MODE": "docker",
                                                         "MSYS_NO_PATHCONV": "1"})
    assert build("coordinator-kill-follower")[0] == ["deploy/docker/coordinator.sh", "kill", "1"]


def test_stop_and_recover_only_accept_coordinators_in_the_right_state():
    assert build("coordinator-stop", "coordinator-1")[0][-2:] == ["stop", "1"]
    assert build("coordinator-recover", "coordinator-3")[0][-2:] == ["start", "3"]
    with pytest.raises(ValueError):
        build("coordinator-stop", "coordinator-3")  # ya está caído
    with pytest.raises(ValueError):
        build("coordinator-recover", "coordinator-1")  # ya está en marcha
    with pytest.raises(ValueError):
        build("coordinator-stop", "coordinator-9")


def test_kill_leader_without_a_leader_is_rejected():
    nodes = [{**n, "role": ""} for n in NODES]
    with pytest.raises(ValueError):
        ui.build_command("docker", "coordinator-kill-leader", None, WORKERS, nodes)


def test_worker_commands_use_the_worker_script():
    assert build("worker-fail", "tm-worker-1")[0] == ["deploy/docker/worker.sh", "kill", "1"]
    assert build("worker-remove", "tm-worker-1")[0] == ["deploy/docker/worker.sh", "remove", "1"]
    assert build("worker-recover", "tm-worker-2")[0] == ["deploy/docker/worker.sh", "start", "2"]
    assert build("worker-add", "tm-worker-3")[0] == ["deploy/docker/worker.sh", "add", "3"]
    with pytest.raises(ValueError):
        build("worker-remove", "tm-worker-2")  # caído


def test_local_mode_uses_the_local_cluster_script():
    argv, _ = build("coordinator-recover", "coordinator-3", mode="local")
    assert argv == ["deploy/local/local-cluster.sh", "restore", "coordinator-3"]
    argv, _ = build("worker-remove", "tm-worker-1", mode="local")
    assert argv == ["deploy/local/local-cluster.sh", "remove-worker", "1"]


def test_cluster_start_validates_and_passes_the_group_size():
    _, env = build("cluster-start", {"delay": 2, "coordinators": 5, "workers": 4})
    assert (env["TM_COORDINATOR_COUNT"], env["TM_WORKERS"], env["TM_WORKER_DELAY_MS"]) == (
        "5", "4", "2000")
    _, env = build("cluster-start", 0)  # forma antigua: solo la espera
    assert env["TM_COORDINATOR_COUNT"] == "3"
    for bad in ({"coordinators": 4}, {"workers": 99}, {"delay": 999}, {"workers": "2"}):
        with pytest.raises(ValueError):
            build("cluster-start", bad)


def test_every_catalog_command_is_buildable_or_rejected_cleanly():
    for item in ui.catalog("docker"):
        if item["id"].startswith("coordinator-") or item["id"].startswith("worker-"):
            try:
                ui.build_command("docker", item["id"], None, WORKERS, NODES)
            except ValueError:
                pass  # sin argumento válido: se rechaza, nunca llega a la shell


def test_api_addresses_come_from_the_environment_or_the_detected_cluster(monkeypatch):
    monkeypatch.setattr(ui, "API_ENV", "http://a:1/, http://b:2")
    assert ui.api_urls("docker") == ["http://a:1", "http://b:2"]
    monkeypatch.setattr(ui, "API_ENV", "")
    monkeypatch.setattr(ui, "coordinators", lambda mode: NODES)
    assert ui.api_urls("docker") == [f"http://127.0.0.1:{ui.BASE_PORT + n}" for n in (1, 2, 3)]


def test_log_sources_accept_each_coordinator_and_worker_only():
    for ok in ("coordinator-1", "coordinator-5", "tm-worker-12", "head"):
        assert ui.LOG_SOURCE.match(ok)
    for bad in ("coordinator", "coordinator-9", "../etc", "tm-worker-1; ls"):
        assert not ui.LOG_SOURCE.match(bad)
