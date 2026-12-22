#!/usr/bin/env bash
# Pares de fallos simultáneos de la matriz del diseño (sección 5.2) en Docker, con 5
# coordinadores y 3 o más workers. Round-robin de cuatro bots lentos (6 partidas, 4 a la
# vez); con intentos en curso se provocan DOS fallos a la vez:
#   follower-and-worker           un seguidor + un worker que juega. El líder no cambia.
#   two-workers                   dos workers que juegan. Sus partidas se repiten.
#   same-coordinator-processes    servicio + PostgreSQL del mismo coordinador (el líder):
#                                 equivale a un nodo caído; hay elección.
#   coordinator-processes-two-nodes  servicio del líder + PostgreSQL de un seguidor:
#                                 dos nodos afectados; hay elección y sigue la mayoría.
#   worker-agent-and-node         el agente de un worker + otro worker entero (en este
#                                 despliegue el agente es el proceso principal del
#                                 contenedor, así que los dos se matan con SIGKILL).
# Los pares ya cubiertos están en coordinators.sh (dos coordinadores, con y sin líder) y
# workers.sh leader-and-worker (líder + worker). Al terminar se restaura todo y se exige que
# los coordinadores converjan y los workers vuelvan a estar disponibles.
# Uso: bash experiments/scenarios/pairs.sh CASO
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "pairs.sh necesita el clúster Docker" >&2; exit 2; }
case="${1:-}"
case "$case" in
  follower-and-worker | two-workers | same-coordinator-processes | \
    coordinator-processes-two-nodes | worker-agent-and-node) ;;
  *) echo "Uso: pairs.sh follower-and-worker|two-workers|same-coordinator-processes|coordinator-processes-two-nodes|worker-agent-and-node" >&2; exit 2 ;;
esac
((NODES >= 5)) || { echo "pairs.sh necesita 5 coordinadores (hay $NODES)" >&2; exit 2; }
WORKERS_UP=$(docker ps --format '{{.Names}}' | grep -cE '^tm-worker-[0-9]+$' || true)
((WORKERS_UP >= 3)) || { echo "pairs.sh necesita al menos 3 workers (hay $WORKERS_UP)" >&2; exit 2; }
scenario_start "pair-$case"

busy_workers() {  # nombres de los workers que juegan ahora, uno por línea
  api /api/v1/workers --max-time 10 | "$PY" -c '
import json, sys
for w in json.load(sys.stdin):
    if w["running_attempts"] > 0:
        print(w["worker_id"])'
}
workers_available() {
  api /api/v1/workers --max-time 10 | "$PY" -c '
import json, sys
print(sum(w["status"] == "available" for w in json.load(sys.stdin)))'
}
# Mata un proceso concreto dentro de un contenedor coordinador (SIGKILL).
#   service   el servicio (tm serve)      postgres   el postmaster de su PostgreSQL
# El entrypoint vigila ambos: si uno muere, para el otro y el contenedor sale.
kill_process() {  # contenedor service|postgres
  MSYS_NO_PATHCONV=1 docker exec "$1" python -c '
import os, signal, sys
what = sys.argv[1]
if what == "postgres":
    data = os.environ.get("TM_PGDATA", "/var/lib/postgresql/data")
    os.kill(int(open(data + "/postmaster.pid").readline()), signal.SIGKILL)
else:
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        except OSError:
            continue
        if b"serve" in argv and any(a.endswith(b"/tm") for a in argv):
            os.kill(int(pid), signal.SIGKILL)' "$2"
}
applied_of() {  # número → last_applied (vacío si no responde)
  curl -s --max-time 3 "http://127.0.0.1:$((BASE_PORT + $1))/internal/raft/status" |
    "$PY" -c 'import json, sys; print(json.load(sys.stdin)["last_applied"])' 2>/dev/null || true
}
converged() {  # todos los coordinadores en marcha con el mismo last_applied
  local n first="" v
  for ((n = 1; n <= NODES; n++)); do
    v=$(applied_of "$n")
    [[ -n "$v" ]] || return 1
    [[ -n "$first" ]] || first=$v
    [[ "$v" == "$first" ]] || return 1
  done
}

for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
tournament="scn-pair-$case-$STAMP"
PILES="[5,5,5]"
create "$tournament" round_robin slow-1 slow-2 slow-3 slow-4
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
for _ in $(seq 1 20); do
  mapfile -t busy < <(busy_workers)
  ((${#busy[@]} >= 2)) && break
  sleep 0.5
done
((${#busy[@]} >= 2)) || { log "Menos de dos workers jugando"; exit 1; }
sample_workers antes
log "Workers que juegan: ${busy[*]}"
restore=()
leader=$(bash deploy/docker/coordinator.sh leader)
mark_fault "pair $case"
case "$case" in
  follower-and-worker)
    follower=$(bash deploy/docker/coordinator.sh follower)
    docker kill --signal KILL "$follower" "${busy[0]}" >/dev/null
    log "Matados a la vez el seguidor $follower y el worker ${busy[0]} (líder: $leader)"
    restore=("$follower" "${busy[0]}") ;;
  two-workers)
    docker kill --signal KILL "${busy[0]}" "${busy[1]}" >/dev/null
    log "Matados a la vez los workers ${busy[0]} y ${busy[1]}"
    restore=("${busy[0]}" "${busy[1]}") ;;
  same-coordinator-processes)
    kill_process "$leader" service & kill_process "$leader" postgres &
    wait
    log "Matados a la vez el servicio y PostgreSQL de $leader"
    restore=("$leader") ;;
  coordinator-processes-two-nodes)
    follower=$(bash deploy/docker/coordinator.sh follower)
    kill_process "$leader" service & kill_process "$follower" postgres &
    wait
    log "Matados a la vez el servicio de $leader y PostgreSQL de $follower"
    restore=("$leader" "$follower") ;;
  worker-agent-and-node)
    docker kill --signal KILL "${busy[0]}" >/dev/null &
    docker kill --signal KILL "${busy[1]}" >/dev/null &
    wait
    log "Matados a la vez el agente de ${busy[0]} y el nodo ${busy[1]}"
    restore=("${busy[0]}" "${busy[1]}") ;;
esac
sleep 2
log "/ready con dos componentes caídos: $(api --code /ready)"
sample_workers durante
log "Estado final: $(wait_terminal "$tournament" 300)"
dump "$tournament"
# Se devuelve el clúster a como estaba y se exige que converja.
for name in "${restore[@]}"; do
  [[ "$(docker inspect --format '{{.State.Running}}' "$name")" == true ]] || docker start "$name" >/dev/null
  if [[ $name == tm-coordinator-* ]]; then
    COORDINATOR=$name
    log "$name listo de nuevo en $(coordinator_restore) s"
  fi
done
want=$WORKERS_UP
for _ in $(seq 1 90); do [[ "$(workers_available)" == "$want" ]] && break; sleep 1; done
available=$(workers_available)
[[ "$available" == "$want" ]] && log "OK    $want workers disponibles otra vez" ||
  { log "FALLO solo $available de $want workers disponibles"; FAILURES=$((FAILURES + 1)); }
for _ in $(seq 1 60); do converged && break; sleep 1; done
converged && log "OK    los $NODES coordinadores aplicaron lo mismo (last_applied igual)" ||
  { log "FALLO los coordinadores no convergieron"; FAILURES=$((FAILURES + 1)); }
sample_workers despues
run_checks "$tournament" "$case" <<'EOF2'
import sys
from checks import Evidence
results, tournament, case = sys.argv[1:]
e = Evidence(results, tournament)
attempts = e.attempts()
lost = [x["detail"] for x in e.of_type("attempt.lost")]
failed = [a for a in attempts if a["state"] == "failed"]
reasons = [(a.get("outcome") or {}).get("reason") for a in failed]
e.check("el torneo termina completed con dos componentes caídos a la vez",
        e.tournament["state"] == "completed")
e.check("ningún bot pierde por un fallo de infraestructura",
        all((a.get("outcome") or {}).get("kind") != "bot_failure" for a in attempts))
e.one_result_per_completed_match()
if case in {"two-workers", "worker-agent-and-node"}:
    e.check(f"dos workers perdidos: al menos dos intentos worker_lost ({reasons})",
            reasons.count("worker_lost") >= 2)
    e.check("el líder no cambia (no hay leader_changed)", "leader_changed" not in lost)
if case == "follower-and-worker":
    e.check(f"el intento del worker queda worker_lost ({reasons})", "worker_lost" in reasons)
    e.check("el líder no cambia (no hay leader_changed)", "leader_changed" not in lost)
if case in {"same-coordinator-processes", "coordinator-processes-two-nodes"}:
    e.check(f"el nuevo líder da por perdidos los intentos en curso ({lost})",
            "leader_changed" in lost)
e.check("las partidas afectadas se repiten con generación mayor y terminan aceptadas",
        any(a["state"] == "accepted" and a["generation"] > 1 for a in attempts))
print(f"INFO  intentos: {len(attempts)} para {len(e.matches)} partidas; perdidos: {lost}; "
      f"descartes tardíos: {len(e.of_type('result.discarded'))}")
e.done()
EOF2
finish
