#!/usr/bin/env bash
# Nodo lento y pérdida de paquetes (F3, F4) con tc netem en el clúster Docker.
# Round-robin de cuatro bots lentos; con intentos en curso se degrada la red de
# salida de un contenedor durante TM_NET_SECONDS (30) y después se restaura:
#   slow-follower     un seguidor con 300 ms ± 50 ms de retraso. El latido es de
#                     250 ms y la elección de 1,5 a 3 s: no debe haber elecciones
#                     y las escrituras no se notan (confirman los demás).
#   slow-leader       el líder con 300 ms ± 50 ms: sin elecciones, pero cada
#                     escritura espera al menos ese retraso.
#   lossy-leader      el líder pierde el 30 % de los paquetes: TCP repite, así que
#                     llegan tarde. Puede haber alguna elección y 503 pasajeros;
#                     ningún resultado duplicado ni perdido.
#   slow-worker       el worker que juega, con 300 ms: no pasa a sospechoso y su
#                     partida se acepta sin repetirse.
#   very-slow-worker  el worker que juega, con 4 s (más que los 3 s de
#                     sospecha): pasa a sospechoso sin estar caído; si además
#                     llega a perdido, su partida se repite. Ninguna derrota.
# Antes y durante la degradación se miden 10 escrituras (registros de bots) contra
# el líder; quedan en network.json con su código y su duración.
# TM_NET_DELAY / TM_NET_LOSS cambian el retraso o la pérdida del caso.
# Uso (clúster Docker, 5 coordinadores en la campaña):
#   bash experiments/scenarios/network.sh slow-follower|slow-leader|lossy-leader|slow-worker|very-slow-worker
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "network.sh necesita el clúster Docker" >&2; exit 2; }
case="${1:-}"
case "$case" in
  slow-follower | slow-leader | slow-worker) rule=(delay "${TM_NET_DELAY:-300ms}" 50ms) ;;
  very-slow-worker) rule=(delay "${TM_NET_DELAY:-4000ms}") ;;
  lossy-leader) rule=(loss "${TM_NET_LOSS:-30%}") ;;
  *) echo "Uso: network.sh slow-follower|slow-leader|lossy-leader|slow-worker|very-slow-worker" >&2
     exit 2 ;;
esac
seconds="${TM_NET_SECONDS:-30}"
scenario_start "network-$case"
trap 'net_restore_all' EXIT

term_of_leader() {  # término del líder actual
  use_leader
  curl -s --max-time 3 "http://127.0.0.1:$((BASE_PORT + $(node_number "$COORDINATOR")))/internal/raft/status" |
    "$PY" -c 'import json, sys; print(json.load(sys.stdin)["term"])'
}
probe() {  # etiqueta → 10 registros de bots contra el líder, uno tras otro
  local i id port
  use_leader
  port=$((BASE_PORT + $(node_number "$COORDINATOR")))
  for i in $(seq 1 10); do
    id="probe-$case-$1-$i-$STAMP"
    printf '%s %s\n' "$1" "$(curl -s -o /dev/null -w '%{http_code} %{time_total}' --max-time 30 \
      -X POST -H 'Content-Type: application/octet-stream' -H "Idempotency-Key: $id" \
      --data-binary @bots/optimal.py \
      "http://127.0.0.1:$port/api/v1/competitors?name=$id&filename=bot.py&competitor_id=$id" ||
      echo "000 30")" >> "$RESULTS/probes.txt"
  done
}
busy_worker() {
  api /api/v1/workers --max-time 10 | "$PY" -c '
import json, sys
print(next((w["worker_id"] for w in json.load(sys.stdin) if w["running_attempts"] > 0), ""))'
}

for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
probe antes
term_before=$(term_of_leader)
tournament="scn-network-$case-$STAMP"
PILES="[5,5,5]"
create "$tournament" round_robin slow-1 slow-2 slow-3 slow-4
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
sleep 2
case "$case" in
  slow-follower) use_follower; target=$COORDINATOR ;;
  slow-leader | lossy-leader) use_leader; target=$COORDINATOR ;;
  *)
    target=""
    for _ in $(seq 1 20); do target=$(busy_worker); [[ -n "$target" ]] && break; sleep 0.5; done
    [[ -n "$target" ]] || { log "Ningún worker estaba jugando"; exit 1; } ;;
esac
sample_workers antes
mark_fault "netem-$case $target ${rule[*]}"
net_degrade "$target" "${rule[@]}"
log "Red de $target degradada: netem ${rule[*]} durante $seconds s"
start=$SECONDS
probe durante
while ((SECONDS - start < seconds)); do sample_workers durante; sleep 2; done
net_restore "$target"
log "Red de $target restaurada"
term_after=$(term_of_leader)
log "Término del líder: $term_before antes, $term_after después"
log "Estado final: $(wait_terminal "$tournament" 300)"
sample_workers despues
dump "$tournament"
run_checks "$tournament" "$case" "$target" "$term_before" "$term_after" <<'EOF'
import json, statistics, sys
from pathlib import Path
from checks import Evidence
results, tournament, case, target, term_before, term_after = sys.argv[1:]
e = Evidence(results, tournament)
attempts = e.attempts()
probes = {"antes": [], "durante": []}
for line in (Path(results) / "probes.txt").read_text().splitlines():
    phase, code, seconds = line.split()
    probes[phase].append((code, float(seconds)))

def stats(items):
    times = [t for _, t in items]
    return {"ok": sum(c == "201" for c, _ in items), "n": len(items),
            "p50_s": round(statistics.median(times), 3) if times else None,
            "max_s": round(max(times), 3) if times else None}

summary = {phase: stats(items) for phase, items in probes.items()}
elections = int(term_after) - int(term_before)
reasons = [(a.get("outcome") or {}).get("reason") for a in attempts if a["state"] == "failed"]
mine = [a for a in attempts if e.dispatched_worker(a["attempt_id"]) == target]
(Path(results) / "network.json").write_text(json.dumps(
    {"case": case, "target": target, "elections": elections, "probes": summary,
     "failed_reasons": reasons}, indent=1))
e.check("el torneo termina completed", e.tournament["state"] == "completed")
e.check("ningún bot pierde por la red",
        all((a.get("outcome") or {}).get("kind") != "bot_failure" for a in attempts))
e.one_result_per_completed_match()
e.check(f"todas las escrituras de prueba acaban registradas ({summary})",
        all(s["ok"] == s["n"] for s in summary.values()) or case == "lossy-leader")
if case in {"slow-follower", "slow-leader", "slow-worker"}:
    e.check(f"sin elecciones nuevas (término {term_before} → {term_after})", elections == 0)
if case == "slow-leader":
    e.check(f"las escrituras durante el retraso tardan más (p50 {summary['antes']['p50_s']} s "
            f"→ {summary['durante']['p50_s']} s)",
            summary["durante"]["p50_s"] > summary["antes"]["p50_s"])
if case == "slow-worker":
    e.check(f"ninguna partida se repite por la lentitud del worker ({reasons})", not reasons)
if case in {"slow-worker", "very-slow-worker"}:
    seen = []
    for line in (Path(results) / "workers.log").read_text().splitlines():
        _, label, raw = line.split(" ", 2)
        try:
            status = next((w["status"] for w in json.loads(raw) if w["worker_id"] == target), "")
        except ValueError:
            continue
        if not seen or seen[-1] != (label, status):
            seen.append((label, status))
    print(f"INFO  estados de {target}: {seen}")
    print(f"INFO  intentos de {target}: {[(a['generation'], a['state']) for a in mine]}")
if case == "slow-worker":
    e.check(f"{target} no pasa a sospechoso con 300 ms ({seen})",
            all(status == "available" for _, status in seen))
print(f"INFO  elecciones durante la prueba: {elections}; fallos de intento: {reasons}")
print(f"INFO  escrituras de prueba: {summary}")
e.done()
EOF
finish
