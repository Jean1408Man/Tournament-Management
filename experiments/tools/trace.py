"""Traza manual de la sección 4 del diseño: crear un torneo de eliminación entre dos bots
a través de un SEGUIDOR y seguirlo hasta el resultado aceptado, contrastando cada paso.

Escribe <resultados>/traza.md (paso del diseño · qué se observó · veredicto) y
<resultados>/traza.json. Código de salida = pasos que no coinciden.
Uso: python trace.py CARPETA TORNEO BOT_A BOT_B   (los bots ya registrados)
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

RESULTS, T, BOT_A, BOT_B = sys.argv[1:5]
BASE = 8000
rows: list[tuple[str, str, str, bool]] = []


def get(url, headers=None, timeout=15):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def post(url, body, key):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Idempotency-Key": key})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def status(n):
    try:
        code, _, body = get(f"http://127.0.0.1:{BASE + n}/internal/raft/status", timeout=3)
        return json.loads(body) if code == 200 else None
    except (OSError, ValueError):
        return None


def sql(n, query):
    out = subprocess.run(
        ["docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
         f"tm-coordinator-{n}", "psql", "-h", "/run/postgresql", "-U", "tm",
         "-d", "tournament_management", "-Atc", query],
        capture_output=True, text=True, timeout=15)
    return out.stdout.strip()


def step(design: str, observed: str, ok: bool) -> None:
    rows.append((design, observed, "OK" if ok else "DIFERENCIA", ok))
    print(("OK    " if ok else "FALLO ") + f"{design} — {observed}")


nodes = [n for n in range(1, 8) if status(n)]
roles = {n: status(n)["role"] for n in nodes}
leader = next(n for n in nodes if roles[n] == "leader")
follower = next(n for n in nodes if roles[n] == "follower")
before = {n: status(n) for n in nodes}
step("Punto de partida: un líder, el resto seguidores; el cliente usa un seguidor",
     f"{len(nodes)} coordinadores; líder c{leader} (término {before[leader]['term']}); "
     f"el cliente usa c{follower}", len(nodes) >= 3 and roles[follower] == "follower")

# 1-2. Cliente → seguidor → líder
body = {"tournament_id": T, "format": "elimination", "competitor_ids": [BOT_A, BOT_B],
        "initial_piles": [5, 5, 5], "first_player": 0, "seed": 42}
key = f"trace-{T}"
url = f"http://127.0.0.1:{BASE + follower}"
started = time.time()
code, created = post(f"{url}/api/v1/tournaments", body, key)
step("1-2. Crear con clave K por un seguidor; este reenvía al líder sin cambios",
     f"POST a c{follower} → HTTP {code}, torneo {created.get('tournament_id')}",
     code == 202 and created.get("tournament_id") == T)

# 4-5. Confirmación y aplicación en todos los nodos
deadline = time.time() + 20
while time.time() < deadline:
    after_create = {n: status(n) for n in nodes}
    if all(after_create[n] and after_create[n]["last_applied"] == after_create[n]["commit_index"]
           for n in nodes) and len({after_create[n]["last_applied"] for n in nodes}) == 1 and \
            after_create[nodes[0]]["last_applied"] > before[nodes[0]]["last_applied"]:
        break
    time.sleep(0.3)
delta = after_create[nodes[0]]["last_applied"] - before[nodes[0]]["last_applied"]
step("4. Confirmación por mayoría y aplicación en los cinco con el mismo índice",
     f"last_applied de {', '.join(f'c{n}' for n in nodes)} = "
     f"{sorted({after_create[n]['last_applied'] for n in nodes})}; entradas nuevas: {delta}",
     len({after_create[n]["last_applied"] for n in nodes}) == 1 and delta >= 1)
rows_in_db = {
    n: sql(n, f"SELECT count(*) FROM tournaments WHERE tournament_id = '{T}'") for n in nodes}
created_events = {n: sql(n, "SELECT count(*) FROM domain_events WHERE tournament_id = "
                         f"'{T}' AND payload->>'event_type' = 'tournament.created'") for n in nodes}
step("5. Cada coordinador creó T y el evento «torneo creado» en su propia base",
     f"filas torneo por nodo {list(rows_in_db.values())}; "
     f"eventos creado {list(created_events.values())}",
     set(rows_in_db.values()) == {"1"} and set(created_events.values()) == {"1"})

# 6. Idempotencia
code2, again = post(f"{url}/api/v1/tournaments", body, key)
step("6. Repetir la petición con K devuelve el mismo T",
     f"segunda petición → HTTP {code2}, torneo {again.get('tournament_id')}",
     code2 in (200, 202) and again.get("tournament_id") == T)

# 7-8. Flujo de eventos por el seguidor (SSE)
stream_file = Path(RESULTS) / "sse-follower.txt"
with stream_file.open("wb") as sink:
    stream = subprocess.Popen(
        ["curl", "-sN", "--max-time", "90", f"{url}/api/v1/tournaments/{T}/events"], stdout=sink)

# 9-14. Esperar a que se juegue: intento emitido → entregado (con worker) → resultado
deadline = time.time() + 120
tournament = {}
while time.time() < deadline:
    code, _, raw = get(f"{url}/api/v1/tournaments/{T}")
    tournament = json.loads(raw) if code == 200 else {}
    if tournament.get("state") in ("completed", "cancelled", "blocked"):
        break
    time.sleep(1)
try:
    stream.wait(timeout=30)
    closed = True
except subprocess.TimeoutExpired:
    stream.kill()
    closed = False
events = []
for line in stream_file.read_text(errors="replace").splitlines():
    if line.startswith("data:"):
        try:
            events.append(json.loads(line[5:]))
        except ValueError:
            pass
kinds = [e.get("event_type") for e in events]
step("7-8. El seguidor sirve el flujo desde el evento 1 («torneo creado»)",
     f"primer evento: sequence {events[0].get('sequence') if events else None}, "
     f"{kinds[0] if kinds else None}", bool(events) and events[0].get("sequence") == 1
     and kinds[0] == "tournament.created")
issued = next((e for e in events if e.get("event_type") == "attempt.issued"), {})
dispatched = next((e for e in events if e.get("event_type") == "attempt.dispatched"), {})
step("9. El planificador emite el intento X (generación 1): «intento emitido»",
     f"evento {issued.get('sequence')} attempt.issued", bool(issued))
workers_seen = dispatched.get("detail", "")
step("10. El líder asigna X a un worker y lo anota en el evento «intento entregado» "
     "(en la implementación el evento se llama attempt.dispatched)",
     f"evento {dispatched.get('sequence')} attempt.dispatched, detalle «{workers_seen}»",
     workers_seen.startswith("worker=tm-worker-"))
accepted = next((e for e in events if e.get("event_type") == "result.accepted"), {})
step("15-17. El worker entrega, el líder propone «informar resultado» y se acepta",
     f"evento {accepted.get('sequence')} result.accepted", bool(accepted))
sequences = [e.get("sequence") for e in events]
step("Los eventos llegan en orden y sin huecos",
     f"sequence {sequences}", sequences == list(range(1, len(sequences) + 1)))
step("19. Al terminar el torneo el flujo se cierra solo",
     "el flujo se cerró" if closed else "el flujo seguía abierto a los 30 s", closed)

# 20. Consulta del resultado por el seguidor
code, _, raw = get(f"{url}/api/v1/tournaments/{T}")
final = json.loads(raw)
step("20. Consultar el torneo en el seguidor: completado, con ganador",
     f"HTTP {code}, estado {final.get('state')}, campeón {final.get('champion')}",
     code == 200 and final.get("state") == "completed" and final.get("champion") == BOT_A)

# Índices de Raft usados en total
time.sleep(1)
end = {n: status(n) for n in nodes}
used = end[nodes[0]]["last_applied"] - before[nodes[0]]["last_applied"]
types = sql(nodes[0], "SELECT string_agg(command->>'type', ', ' ORDER BY log_index) FROM raft_log "
            f"WHERE log_index > {before[nodes[0]]['last_applied']}")
step("Cada coordinador terminó con el mismo último índice aplicado",
     f"last_applied {sorted({end[n]['last_applied'] for n in nodes})}; entradas nuevas del log: "
     f"{used} ({types}); el diseño ilustra 4: crear, emitir, entregar, informar",
     len({end[n]["last_applied"] for n in nodes}) == 1)
row_counts = {
    n: sql(n, f"SELECT count(*) FROM domain_events WHERE tournament_id = '{T}'") for n in nodes}
step("Los cinco coordinadores guardaron el mismo número de eventos del torneo",
     f"eventos por nodo {list(row_counts.values())}", len(set(row_counts.values())) == 1)

out = ["# Traza de la sección 4 (crear y seguir un torneo)", "",
       f"Torneo `{T}`; líder c{leader}, cliente en c{follower}, "
       f"{time.time() - started:.0f} s de traza.", "",
       "| Paso del diseño | Observado | Veredicto |", "|---|---|---|"]
out += [f"| {d} | {o} | {v} |" for d, o, v, _ in rows]
Path(RESULTS, "traza.md").write_text("\n".join(out) + "\n")
Path(RESULTS, "traza.json").write_text(json.dumps(
    [{"design": d, "observed": o, "verdict": v} for d, o, v, _ in rows],
    ensure_ascii=False, indent=1))
sys.exit(sum(not ok for *_, ok in rows))
