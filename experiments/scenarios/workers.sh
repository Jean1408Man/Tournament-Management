#!/usr/bin/env bash
# Fallos de workers con el clúster Docker (3 coordinadores + workers propios).
# Round-robin de cuatro bots lentos (6 partidas de ≈7,5 s, varias a la vez); con
# intentos en curso se provoca el fallo sobre un worker que está jugando:
#   loss              docker kill del worker. Se espera: el líder lo da por perdido
#                     (~10 s sin señal), su intento queda fallido (worker_lost) y se
#                     repite con generación mayor en otro worker, sin derrota.
#   pause             docker pause 14 s (como un proceso congelado) y docker unpause.
#                     Pasa a sospechoso, luego a perdido; al volver se presenta de nuevo
#                     con encarnación nueva. Una partida, un resultado aceptado.
#   partition         el worker se desconecta de la red 14 s y vuelve. Igual que pause:
#                     su resultado tardío, si llega, se descarta por la generación.
#   drain             docker stop (SIGTERM): retirada ordenada. Termina su partida, la
#                     entrega, sale con código 0 y la partida NO se repite.
#   leader-and-worker kill del líder y del worker que juega a la vez (par de la
#                     sección 5.3 del diseño). Otro líder da todo por perdido
#                     (leader_changed) y el torneo termina.
# Uso: bash experiments/scenarios/workers.sh loss|pause|partition|drain|leader-and-worker
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "workers.sh necesita el clúster Docker" >&2; exit 2; }
case="${1:-}"
case "$case" in loss | pause | partition | drain | leader-and-worker) ;;
  *) echo "Uso: workers.sh loss|pause|partition|drain|leader-and-worker" >&2; exit 2 ;;
esac
scenario_start "worker-$case"
suspect_wait="${TM_FAULT_SECONDS:-14}"   # más que los 10 s de "perdido"

busy_worker() {  # nombre del worker que juega ahora (vacío si ninguno)
  api /api/v1/workers --max-time 10 | "$PY" -c '
import json, sys
print(next((w["worker_id"] for w in json.load(sys.stdin) if w["running_attempts"] > 0), ""))'
}
worker_status() {  # worker → su estado en /workers ("" si no figura)
  api /api/v1/workers --max-time 10 | "$PY" -c '
import json, sys
print(next((w["status"] for w in json.load(sys.stdin) if w["worker_id"] == sys.argv[1]), ""))' "$1"
}
wait_worker_status() {  # worker estado segundos
  local deadline=$((SECONDS + $3))
  while ((SECONDS < deadline)); do
    [[ "$(worker_status "$1")" == "$2" ]] && return 0
    sleep 1
  done
  return 1
}

for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
tournament="scn-worker-$case-$STAMP"
PILES="[5,5,5]"
create "$tournament" round_robin slow-1 slow-2 slow-3 slow-4
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
victim=""
for _ in $(seq 1 20); do victim=$(busy_worker); [[ -n "$victim" ]] && break; sleep 0.5; done
[[ -n "$victim" ]] || { log "Ningún worker estaba jugando"; exit 1; }
sample_workers antes
log "Worker que juega: $victim"
restore=("$victim")
leader=""
mark_fault "worker-$case $victim"
case "$case" in
  loss)
    docker kill --signal KILL "$victim" >/dev/null
    log "Matado $victim" ;;
  pause)
    docker pause "$victim" >/dev/null
    log "Congelado $victim"
    wait_worker_status "$victim" suspected 15 && log "OK    $victim pasó a sospechoso" ||
      { log "FALLO $victim no pasó a sospechoso"; FAILURES=$((FAILURES + 1)); }
    sleep "$suspect_wait"
    docker unpause "$victim" >/dev/null
    log "Descongelado $victim" ;;
  partition)
    docker network disconnect tm-net "$victim"
    log "$victim sin red"
    sleep "$suspect_wait"
    docker network connect tm-net "$victim"
    log "$victim con red otra vez" ;;
  drain)
    docker stop --timeout 90 "$victim" >/dev/null &
    stopper=$!
    log "Retirada ordenada de $victim (SIGTERM)" ;;
  leader-and-worker)
    use_leader
    leader=$COORDINATOR
    docker kill --signal KILL "$leader" "$victim" >/dev/null
    log "Matados a la vez el líder $leader y el worker $victim"
    restore+=("$leader") ;;
esac
sample_workers durante
log "Estado final: $(wait_terminal "$tournament" 300)"
if [[ $case == drain ]]; then wait "$stopper" || true; fi
exit_code=$(docker inspect --format '{{.State.ExitCode}}' "$victim")
sample_workers despues
dump "$tournament"
# Se devuelve el clúster a como estaba: los contenedores parados se vuelven a arrancar.
for name in "${restore[@]}"; do
  [[ "$(docker inspect --format '{{.State.Running}}' "$name")" == true ]] || docker start "$name" >/dev/null
done
if [[ $case == partition || $case == pause ]]; then
  wait_worker_status "$victim" available 60 && log "OK    $victim vuelve a estar disponible" ||
    { log "FALLO $victim no volvió a estar disponible"; FAILURES=$((FAILURES + 1)); }
fi
run_checks "$tournament" "$case" "$victim" "$exit_code" <<'EOF2'
import sys
from checks import Evidence
results, tournament, case, victim, exit_code = sys.argv[1:]
e = Evidence(results, tournament)
attempts = e.attempts()
lost = {x["attempt_id"]: x["detail"] for x in e.of_type("attempt.lost")}
failed = [a for a in attempts if a["state"] == "failed"]
mine = [a for a in attempts if e.dispatched_worker(a["attempt_id"]) == victim]
e.check("el torneo termina completed", e.tournament["state"] == "completed")
e.check("ningún bot pierde por un fallo de infraestructura",
        all((a.get("outcome") or {}).get("kind") != "bot_failure" for a in attempts))
e.one_result_per_completed_match()
if case in {"loss", "pause", "partition"}:
    reasons = [(a.get("outcome") or {}).get("reason") for a in failed]
    e.check(f"el intento de {victim} queda fallido por worker_lost ({reasons})",
            "worker_lost" in reasons)
    e.check("la partida afectada se repite con generación mayor y termina aceptada",
            any(a["state"] == "accepted" and a["generation"] > 1 for a in attempts))
if case == "drain":
    e.check(f"{victim} sale con código 0 ({exit_code})", exit_code == "0")
    e.check("la retirada no gasta ningún reintento (todos los intentos aceptados)",
            all(a["state"] == "accepted" for a in attempts))
    e.check("el intento que jugaba al retirarse termina aceptado",
            any(a["state"] == "accepted" and a in mine for a in attempts))
if case == "leader-and-worker":
    e.check(f"el nuevo líder da intentos por perdidos (leader_changed: "
            f"{sum(d == 'leader_changed' for d in lost.values())})",
            any(d == "leader_changed" for d in lost.values()))
    e.check("las partidas afectadas se repiten con generación mayor",
            any(a["state"] == "accepted" and a["generation"] > 1 for a in attempts))
print(f"INFO  intentos: {len(attempts)} para {len(e.matches)} partidas; "
      f"descartes tardíos: {len(e.of_type('result.discarded'))}")
e.done()
EOF2
finish
