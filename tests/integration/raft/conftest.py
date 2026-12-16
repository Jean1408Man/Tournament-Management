"""Grupo Raft de tres `tm serve` reales sobre un único PostgreSQL, un esquema por nodo.

Los cortes se simulan con SIGSTOP/SIGCONT: un proceso congelado no responde ni
envía nada, como un nodo aislado. Las particiones de red reales se prueban en
Docker.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from tournament_management.database.connection import migrate

TOKEN = "raft-test-" + "x" * 22
WORKER_TOKEN = "worker-test-" + "y" * 20
NAMES = ("c1", "c2", "c3")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class RaftCluster:
    def __init__(self, server: str, root: Path) -> None:
        self.server = server
        self.root = root
        self.ports = {name: free_port() for name in NAMES}
        self.schemas = {name: f"raft_{name}_{uuid4().hex[:8]}" for name in NAMES}
        self.processes: dict[str, subprocess.Popen] = {}
        self.workers: dict[str, subprocess.Popen] = {}
        self.members = ",".join(f"{n}=http://127.0.0.1:{p}" for n, p in self.ports.items())
        for name in NAMES:
            self.empty(name)

    # --- Base de cada nodo ---

    def conninfo(self, name: str) -> str:
        return make_conninfo(self.server, options=f"-c search_path={self.schemas[name]}")

    def empty(self, name: str) -> None:
        """Esquema nuevo y migrado: un nodo sin datos."""
        schema = psycopg.sql.Identifier(self.schemas[name])
        with psycopg.connect(self.server, autocommit=True) as connection:
            connection.execute(psycopg.sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))
            connection.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(schema))
        migrate(self.conninfo(name))

    def query(self, name: str, sql: str) -> list[tuple]:
        with psycopg.connect(self.conninfo(name)) as connection:
            return connection.execute(sql).fetchall()

    def log(self, name: str) -> list[tuple]:
        return self.query(name, "SELECT log_index, term, command FROM raft_log ORDER BY log_index")

    def drop(self) -> None:
        with psycopg.connect(self.server, autocommit=True) as connection:
            for schema in self.schemas.values():
                connection.execute(
                    psycopg.sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                        psycopg.sql.Identifier(schema)
                    )
                )

    # --- Procesos ---

    def start(self, name: str, **extra: str) -> None:
        env = {key: value for key, value in os.environ.items() if not key.startswith("TM_")}
        env.update(
            TM_NODE_ID=name,
            TM_RAFT_MEMBERS=self.members,
            TM_COORDINATOR_TOKEN=TOKEN,
            TM_WORKER_TOKEN=WORKER_TOKEN,
            TM_DATABASE_URL="postgresql:///?"
            + urlencode(conninfo_to_dict(self.conninfo(name)), quote_via=quote),
            TM_HTTP_PORT=str(self.ports[name]),
            TM_DATA_DIR=str(self.root / f"data-{name}"),
            # Plazo corto para que una orden sin mayoría falle pronto en las pruebas.
            TM_PROPOSE_TIMEOUT_MS="4000",
            TM_RETRY_DELAY_MS="0",
            TM_EXECUTION_BACKEND="local",
        )
        env.update(extra)
        stream = (self.root / f"{name}.log").open("a")
        self.processes[name] = subprocess.Popen(
            [sys.executable, "-m", "tournament_management", "serve"],
            env=env, stdout=stream, stderr=stream,
        )

    def start_worker(self, name: str, **extra: str) -> None:
        """Un `tm worker` real, con la lista de los tres coordinadores."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("TM_")}
        env.update(
            TM_ROLE="worker",
            TM_WORKER_NAME=name,
            TM_WORKER_TOKEN=WORKER_TOKEN,
            TM_COORDINATORS=",".join(f"http://127.0.0.1:{p}" for p in self.ports.values()),
            TM_WORKER_DELAY_MS="0",
        )
        env.update(extra)
        stream = (self.root / f"{name}.log").open("a")
        self.workers[name] = subprocess.Popen(
            [sys.executable, "-m", "tournament_management", "worker"],
            env=env, stdout=stream, stderr=stream,
        )

    def kill_worker(self, name: str) -> None:
        process = self.workers[name]
        process.send_signal(signal.SIGCONT)
        process.kill()
        process.wait(timeout=10)

    def pause_worker(self, name: str) -> None:
        self.workers[name].send_signal(signal.SIGSTOP)

    def resume_worker(self, name: str) -> None:
        self.workers[name].send_signal(signal.SIGCONT)

    def worker_log(self, name: str) -> list[str]:
        path = self.root / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []

    def start_all(self, **extra: str) -> None:
        for name in NAMES:
            self.start(name, **extra)

    def kill(self, name: str) -> None:
        process = self.processes[name]
        process.send_signal(signal.SIGCONT)
        process.kill()
        process.wait(timeout=10)

    def pause(self, *names: str) -> None:
        for name in names:
            self.processes[name].send_signal(signal.SIGSTOP)

    def resume(self, *names: str) -> None:
        for name in names:
            self.processes[name].send_signal(signal.SIGCONT)

    def stop_all(self) -> None:
        for process in self.workers.values():
            if process.poll() is None:
                process.send_signal(signal.SIGCONT)
                process.kill()
                process.wait(timeout=10)
        for process in self.processes.values():
            if process.poll() is None:
                process.send_signal(signal.SIGCONT)
                process.terminate()
        for process in self.processes.values():
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    # --- HTTP ---

    def status(self, name: str) -> dict | None:
        try:
            url = f"http://127.0.0.1:{self.ports[name]}/internal/raft/status"
            with urlopen(url, timeout=1) as response:
                return json.load(response)
        except OSError:
            return None

    def command(self, name: str, label: str) -> tuple[int, dict]:
        """Una escritura real: registrar en ese nodo un bot jugable con ese identificador."""
        query = f"name={label}&filename=bot.py&competitor_id={label}"
        source = (Path(__file__).resolve().parents[3] / "bots" / "optimal.py").read_bytes()
        request = Request(
            f"http://127.0.0.1:{self.ports[name]}/api/v1/competitors?{query}",
            data=source + f"# {label}\n".encode(),
            method="POST",
            headers={"Idempotency-Key": label, "Content-Type": "application/octet-stream"},
        )
        try:
            with urlopen(request, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.loads(error.read() or b"{}")

    def request(
        self, name: str, method: str, path: str, *, body=None, data=None, headers=None
    ) -> tuple[int, object, object]:
        """Petición a la API pública de un nodo: (estado, cabeceras, JSON)."""
        headers = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(
            f"http://127.0.0.1:{self.ports[name]}{path}", data=data, headers=headers,
            method=method,
        )
        try:
            response = urlopen(request, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            payload = response.read()
            return response.status, response.headers, json.loads(payload or b"null")

    def create(self, name: str, bots=("a", "b"), key: str = "t1") -> tuple[int, dict]:
        status, _, body = self.request(
            name, "POST", "/api/v1/tournaments",
            body={"format": "elimination", "competitor_ids": list(bots)},
            headers={"Idempotency-Key": key},
        )
        return status, body

    def tournament(self, name: str, tournament_id: str) -> dict | None:
        try:
            status, _, body = self.request(name, "GET", f"/api/v1/tournaments/{tournament_id}")
        except OSError:
            return None
        return body if status == 200 else None

    def wait_finished(self, names, tournament_id: str, seconds: float = 60) -> dict:
        def finished():
            for name in names:
                state = self.tournament(name, tournament_id)
                if state and state["state"] in {"completed", "blocked", "cancelled"}:
                    return state
            return None

        return self.wait_for(finished, seconds, "El torneo no terminó")

    def events(self, name: str, tournament_id: str) -> list[dict]:
        rows = self.query(
            name,
            "SELECT payload FROM domain_events WHERE tournament_id = "
            f"'{tournament_id}' ORDER BY sequence",
        )
        return [row[0] for row in rows]

    def command_in_background(self, name: str, label: str) -> tuple[threading.Thread, list]:
        result: list = []
        thread = threading.Thread(target=lambda: result.append(self.command(name, label)))
        thread.start()
        return thread, result

    # --- Esperas y evidencia ---

    @staticmethod
    def wait_for(predicate, seconds: float, message: str):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        pytest.fail(message)

    def leader(self, among=NAMES) -> str | None:
        states = {name: self.status(name) for name in among}
        leaders = [name for name, state in states.items() if state and state["role"] == "leader"]
        return leaders[0] if len(leaders) == 1 else None

    def wait_leader(self, among=NAMES, seconds: float = 20) -> str:
        """Líder con su bucle del coordinador ya en marcha (/ready 200). Elegido pero
        sin bucle, crear un torneo da 503 execution_unavailable."""
        def ready_leader():
            name = self.leader(among)
            return name if name and self.request(name, "GET", "/ready")[0] == 200 else None

        return self.wait_for(ready_leader, seconds, f"Sin líder listo entre {among}")

    def applied(self, name: str) -> int:
        return self.query(name, "SELECT last_applied FROM raft_applied")[0][0]

    def wait_same_log(self, names=NAMES, seconds: float = 20) -> list[tuple]:
        def same():
            logs = [self.log(name) for name in names]
            applied = {self.applied(name) for name in names}
            return logs[0] if all(log == logs[0] for log in logs) and applied == {len(logs[0])} \
                else None

        return self.wait_for(same, seconds, "Los logs no llegaron a coincidir")

    def messages(self, name: str) -> list[str]:
        path = self.root / f"{name}.log"
        return [json.loads(line)["message"] for line in path.read_text().splitlines()
                if line.startswith("{")]


@pytest.fixture
def raft_cluster(postgres_server, tmp_path):
    cluster = RaftCluster(postgres_server, tmp_path)
    try:
        yield cluster
    finally:
        cluster.stop_all()
        cluster.drop()
