"""Despliegue sin Docker ni descargas: contratos de roles, límites y propiedad."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COORDINATORS = ["tm-coordinator-1", "tm-coordinator-2", "tm-coordinator-3"]


@pytest.fixture
def fake_commands(tmp_path):
    # Doble de proceso: registra argumentos; no usa daemon ni red.
    program = (
        "#!" + str(Path(sys.executable).resolve()) + "\n"
        "import json, os, sys\n"
        "with open(os.environ['COMMAND_LOG'], 'a') as f:\n"
        "    f.write(json.dumps(sys.argv) + '\\n')\n"
        "if os.path.basename(sys.argv[0]) == 'docker' and 'inspect' in sys.argv:\n"
        "    if os.environ.get('TEST_START') and sys.argv[1:3] == ['container', 'inspect']:\n"
        "        calls = [json.loads(line) for line in open(os.environ['COMMAND_LOG'])]\n"
        "        created = [c[c.index('--name')+1] for c in calls if '--name' in c]\n"
        "        created += os.environ.get('TEST_PRESENT', '').split(',')\n"
        "        if sys.argv[-1] not in created:\n"
        "            sys.exit(1)\n"
        "    if not os.environ.get('TEST_OWNED'):\n"
        "        print('foreign-project')\n"
        "    elif any('.Labels' in a for a in sys.argv):\n"
        "        print('tournament-management')\n"
        "    elif '{{.Driver}}' in sys.argv:\n"
        "        print('bridge')\n"
        "    elif '{{.State.Running}}' in sys.argv:\n"
        "        print('true')\n"
        "    else:\n"
        "        print('same-image')\n"
    )
    for name in ("tm", "docker"):
        path = tmp_path / name
        path.write_text(program)
        path.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("TM_")}
    env.update(PATH=str(tmp_path) + ":" + env["PATH"], COMMAND_LOG=str(tmp_path / "calls"))
    return env, tmp_path / "calls"


def test_entrypoint_serves_the_coordinator(fake_commands):
    env, calls = fake_commands
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/entrypoint.sh"), "coordinator"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    args = json.loads(calls.read_text().splitlines()[0])
    assert args[1:] == ["serve", "--http-host", "0.0.0.0"]


@pytest.mark.parametrize("role", ["unknown", "worker"])
def test_unknown_role_fails(fake_commands, role):
    env, calls = fake_commands
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/entrypoint.sh"), role], env=env, capture_output=True
    )
    assert result.returncode == 2
    assert not calls.exists()


def test_stop_refuses_foreign_container(fake_commands):
    env, calls = fake_commands
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/stop-cluster.sh")], env=env, capture_output=True
    )
    assert result.returncode != 0
    commands = [json.loads(line)[1:] for line in calls.read_text().splitlines()]
    assert not any("stop" in args or "rm" in args for args in commands)


def test_status_checks_the_local_database_and_runs_doctor(fake_commands):
    env, calls = fake_commands
    env.update(TEST_OWNED="1")
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/cluster-status.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    commands = [json.loads(line)[1:] for line in calls.read_text().splitlines()]
    for name in COORDINATORS:
        assert ["exec", name, "pg_isready", "-h", "/run/postgresql", "-U", "tm",
                "-d", "tournament_management"] in commands
        # El rol y el término de cada uno, por la consulta de estado sin token.
        assert any(args[:3] == ["exec", name, "python"] and "/internal/raft/status" in args[-1]
                   for args in commands)
    assert ["exec", "tm-coordinator-1", "tm", "doctor", "--http-host", "0.0.0.0"] in commands


def test_dotenv_read_as_data_and_environment_wins(fake_commands, tmp_path):
    env, _ = fake_commands
    config = tmp_path / "settings.env"
    marker = tmp_path / "executed"
    config.write_text(f"TM_API_BASE_PORT=8765\nTM_IMAGE=fromfile\nIGNORED=$(touch {marker})\n")
    env.update(TM_ENV_FILE=str(config), TM_IMAGE="fromenvironment")
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s %s" "$TM_API_BASE_PORT" "$TM_IMAGE"',
            "test",
            str(ROOT / "deploy/docker/common.sh"),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "8765 fromenvironment"
    assert not marker.exists()


def test_stop_uses_timeout_and_preserves_volume(fake_commands):
    env, calls = fake_commands
    env["TEST_OWNED"] = "1"
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/stop-cluster.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    commands = [json.loads(line)[1:] for line in calls.read_text().splitlines()]
    stops = [args for args in commands if args[0] == "stop"]
    # tm-coordinator, tm-head y tm-postgres solo pueden quedar de versiones anteriores.
    assert [args[-1] for args in stops] == [
        *COORDINATORS, "tm-coordinator", "tm-head", "tm-postgres",
    ]
    assert all(args[1:3] == ["--timeout", "20"] for args in stops)
    assert not any(args[0] in {"volume", "network"} for args in commands)


def start_runs(fake_commands, **extra):
    env, calls = fake_commands
    env.update(TEST_OWNED="1", TEST_START="1", **extra)
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/start-cluster.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    commands = [json.loads(line)[1:] for line in calls.read_text().splitlines()]
    return {args[args.index("--name") + 1]: args for args in commands if args[0] == "run"}


def env_value(args, name):
    values = [arg.split("=", 1)[1] for arg in args if arg.startswith(f"{name}=")]
    return values[0] if values else None


def test_start_runs_three_raft_coordinators_each_with_its_database(fake_commands):
    runs = start_runs(fake_commands)
    assert list(runs) == COORDINATORS
    members = "c1=http://tm-coordinator-1:8000,c2=http://tm-coordinator-2:8000," \
        "c3=http://tm-coordinator-3:8000"
    token = env_value(runs["tm-coordinator-1"], "TM_COORDINATOR_TOKEN")
    assert token and len(token) >= 16
    for i, name in enumerate(COORDINATORS, start=1):
        coordinator = runs[name]
        assert coordinator[coordinator.index("--cpus") + 1] == "2"
        assert coordinator[coordinator.index("--memory") + 1] == "2g"
        assert f"source=tm-postgres-data-{i},target=/var/lib/postgresql/data" in coordinator
        # Los bots viven en la base replicada: no hay volumen de artefactos.
        assert not any("tm-artifacts" in arg for arg in coordinator)
        assert f"source=tm-state-{i},target=/var/lib/tm" in coordinator
        # La URL de la base la fija la imagen del coordinador: no viaja en el arranque.
        assert env_value(coordinator, "TM_DATABASE_URL") is None
        assert env_value(coordinator, "TM_NODE_ID") == f"c{i}"
        assert env_value(coordinator, "TM_RAFT_MEMBERS") == members
        assert env_value(coordinator, "TM_COORDINATOR_TOKEN") == token
        # Cada coordinador publica su puerto, del 8001 al 8003.
        assert coordinator[coordinator.index("--publish") + 1] == f"127.0.0.1:{8000 + i}:8000"
    commands = [json.loads(line)[1:] for line in fake_commands[1].read_text().splitlines()]
    images = [args[-1] for args in commands if args[:2] == ["image", "inspect"]]
    assert images == ["tournament-management:step-1.5-coordinator"]
    # Los volúmenes del coordinador único de antes no se tocan.
    volumes = [args[-1] for args in commands if args[:2] == ["volume", "create"]]
    assert not {"tm-state", "tm-postgres-data", "tm-artifacts"} & set(volumes)


@pytest.mark.parametrize("leftover", ["tm-postgres", "tm-head", "tm-coordinator"])
def test_start_refuses_while_old_containers_exist(fake_commands, leftover):
    env, calls = fake_commands
    env.update(TEST_OWNED="1", TEST_START="1", TEST_PRESENT=leftover)
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/start-cluster.sh")],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode != 0
    assert leftover in result.stderr
    commands = [json.loads(line)[1:] for line in calls.read_text().splitlines()]
    assert not any(args[0] in {"run", "volume", "network"} for args in commands)


def test_build_creates_the_coordinator_image(fake_commands):
    env, calls = fake_commands
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/docker/build-image.sh")],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    builds = [json.loads(line)[1:] for line in calls.read_text().splitlines()]
    assert [
        (args[args.index("--target") + 1], args[args.index("--tag") + 1])
        for args in builds
        if args[0] == "build"
    ] == [("coordinator", "tournament-management:step-1.5-coordinator")]


def test_only_the_coordinator_image_installs_postgresql():
    text = (ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
    stages = {}
    for block in text.split("\nFROM ")[1:]:
        header, _, body = block.partition("\n")
        stages[header.split(" AS ")[1].strip()] = body
    assert stages.keys() == {"base", "worker", "coordinator"}
    assert '"postgresql-$PG_MAJOR"' in stages["coordinator"]
    assert "postgresql" not in stages["base"].lower()
    assert "postgresql" not in stages["worker"].lower()


@pytest.mark.parametrize("key", ["TM_INTERNAL_TOKEN", "TM_COORDINATOR_TOKEN"])
def test_start_generates_new_tokens_unless_exported(fake_commands, tmp_path, key):
    first = env_value(start_runs(fake_commands)["tm-coordinator-1"], key)
    (tmp_path / "calls").unlink()
    second = env_value(start_runs(fake_commands)["tm-coordinator-1"], key)
    assert first != second
    (tmp_path / "calls").unlink()
    fixed = start_runs(fake_commands, **{key: "a" * 32})["tm-coordinator-2"]
    assert env_value(fixed, key) == "a" * 32


@pytest.fixture
def local_database(tmp_path):
    # Dobles de PostgreSQL y tm en Python: atrapan SIGINT aunque bash lo ignore en
    # sus procesos en segundo plano, igual que el PostgreSQL real.
    program = (
        "#!" + str(Path(sys.executable).resolve()) + "\n"
        "import json, os, signal, sys, time\n"
        "name, args = os.path.basename(sys.argv[0]), sys.argv[1:]\n"
        "role = 'serve' if name == 'tm' and args[:1] == ['serve'] else name\n"
        "def log(text):\n"
        "    with open(os.environ['LOG'], 'a') as f:\n"
        "        f.write(text + '\\n')\n"
        "def stop(sig, _):\n"
        "    log(f'{role}-{signal.Signals(sig).name}')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGINT, stop)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "if name == 'setpriv':\n"
        "    rest = args[args.index('--') + 1:]\n"
        "    os.execvp(rest[0], rest)\n"
        "log(json.dumps([name, *args]))\n"
        "if name == 'initdb':\n"
        "    with open(os.path.join(args[args.index('-D') + 1], 'PG_VERSION'), 'w') as f:\n"
        "        f.write('17\\n')\n"
        "if role in ('postgres', 'serve'):\n"
        "    code = os.environ.get('FAKE_EXIT_' + role.upper())\n"
        "    if code:\n"
        "        time.sleep(3)\n"
        "        log(role + '-exit')\n"
        "        sys.exit(int(code))\n"
        "    while True:\n"
        "        time.sleep(0.1)\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("setpriv", "chown", "initdb", "postgres", "pg_isready", "psql", "createdb", "tm"):
        path = bin_dir / name
        path.write_text(program)
        path.chmod(0o755)
    data = tmp_path / "data"
    data.mkdir()
    log = tmp_path / "log"
    env = {key: value for key, value in os.environ.items() if not key.startswith("TM_")}
    env.update(
        PATH=str(bin_dir) + ":" + env["PATH"], LOG=str(log), TM_PGDATA=str(data), PG_MAJOR="17",
        TM_DATABASE_URL="postgresql:///tournament_management?host=/run/postgresql&user=tm",
    )
    return env, data, log


def coordinator_with_local_database(env):
    return subprocess.Popen(
        ["bash", str(ROOT / "deploy/docker/entrypoint.sh"), "coordinator"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )


def logged(log):
    return log.read_text().splitlines() if log.exists() else []


def test_local_database_starts_before_the_server_and_stops_after_it(local_database):
    env, _, log = local_database
    process = coordinator_with_local_database(env)
    deadline = time.monotonic() + 15
    while not any(line.startswith('["tm", "serve"') for line in logged(log)):
        assert process.poll() is None and time.monotonic() < deadline, process.stderr.read()
        time.sleep(0.1)
    process.send_signal(signal.SIGTERM)  # lo que hace docker stop
    assert process.wait(timeout=15) == 0, process.stderr.read()
    lines = logged(log)
    calls = [json.loads(line) for line in lines if line.startswith("[")]
    initdb = next(call for call in calls if call[0] == "initdb")
    assert initdb[initdb.index("-A") + 1] == "trust"
    postgres = next(call for call in calls if call[0] == "postgres")
    assert "listen_addresses=" in postgres  # sin puerto: solo el socket
    # Raft confía en que lo confirmado está en disco.
    assert {"fsync=on", "synchronous_commit=on"} <= set(postgres)
    assert any(call[0] == "createdb" for call in calls)
    order = [call[:2] for call in calls if call[0] == "tm"]
    assert order == [["tm", "migrate"], ["tm", "serve"]]
    # Primero el servidor, después la base: nadie escribe con la base parada.
    assert lines[-2:] == ["serve-SIGTERM", "postgres-SIGINT"]


def test_local_database_of_another_version_is_never_used(local_database):
    env, data, log = local_database
    (data / "PG_VERSION").write_text("16\n")
    process = coordinator_with_local_database(env)
    assert process.wait(timeout=15) == 1
    assert "PostgreSQL 16" in process.stderr.read()
    assert not any(line.startswith(('["initdb"', '["postgres"', '["tm"')) for line in logged(log))
    assert (data / "PG_VERSION").read_text() == "16\n"


def test_server_stops_when_local_database_dies(local_database):
    env, _, log = local_database
    process = coordinator_with_local_database({**env, "FAKE_EXIT_POSTGRES": "7"})
    assert process.wait(timeout=20) == 1
    assert "PostgreSQL terminó" in process.stderr.read()
    assert logged(log)[-2:] == ["postgres-exit", "serve-SIGTERM"]


def test_local_database_stops_when_server_ends(local_database):
    env, _, log = local_database
    process = coordinator_with_local_database({**env, "FAKE_EXIT_SERVE": "3"})
    assert process.wait(timeout=20) == 3
    assert logged(log)[-2:] == ["serve-exit", "postgres-SIGINT"]
