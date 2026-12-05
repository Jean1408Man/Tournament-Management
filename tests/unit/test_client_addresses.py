"""Clientes con varias direcciones (load.py y lib.sh): si un coordinador no
responde o da 503, la misma petición pasa al siguiente."""

import importlib.util
import json
import os
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("load_tool", ROOT / "experiments/tools/load.py")
load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load)


def server(status):
    """Coordinador de mentira que responde siempre `status` y anota las claves."""
    keys = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            keys.append(self.headers["Idempotency-Key"])
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"status": status}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}", keys


def closed_address():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


@pytest.fixture
def cluster():
    busy, busy_url, busy_keys = server(503)
    good, good_url, good_keys = server(202)
    yield f"{closed_address()},{busy_url},{good_url}", busy_keys, good_keys
    busy.shutdown()
    good.shutdown()


def test_load_tool_moves_to_the_next_address_with_the_same_key(cluster):
    addresses, busy_keys, good_keys = cluster
    api = load.Api(addresses)
    status, _, body = api.request("POST", "/api/v1/tournaments", b"{}", {"Idempotency-Key": "k1"})
    assert (status, body) == (202, {"status": 202})
    assert busy_keys == good_keys == ["k1"]
    # La siguiente empieza por la que respondió.
    api.request("POST", "/api/v1/tournaments", b"{}", {"Idempotency-Key": "k2"})
    assert busy_keys == ["k1"] and good_keys == ["k1", "k2"]


def test_lib_sh_moves_to_the_next_address_with_the_same_key(cluster):
    addresses, busy_keys, good_keys = cluster
    script = (
        'source experiments/tools/lib.sh; '
        'api --code /api/v1/tournaments -H "Idempotency-Key: k1" --data-binary "{}"'
    )
    result = subprocess.run(
        ["bash", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60,
        env={**{k: v for k, v in os.environ.items() if not k.startswith("TM_")},
             "TM_SCENARIO_MODE": "local", "TM_API": addresses},
    )
    assert result.stdout.strip() == "202", result.stderr
    assert busy_keys == good_keys == ["k1"]
