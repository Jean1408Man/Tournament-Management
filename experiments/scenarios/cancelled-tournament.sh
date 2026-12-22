#!/usr/bin/env bash
# Torneo cancelado con partidas en curso. Round-robin de tres bots lentos (las
# tres partidas a la vez); con la primera en curso se cancela el torneo y se envía
# al líder, con el token de workers válido y desde el worker y la encarnación a
# los que se asignó, un resultado deportivo de ese intento. Se comparan los
# intentos al cancelar y 20 s después. Se espera: el torneo sigue cancelled, sin
# intentos ni resultados aceptados nuevos; el resultado enviado queda descartado
# (tournament_not_running) y los workers paran lo que jugaban.
# Uso (clúster Docker): bash experiments/scenarios/cancelled-tournament.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "cancelled-tournament.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start cancelled-tournament
for id in slow-1 slow-2 slow-3; do register "$id" bots/slow.py; done
tournament="scn-cancelled-$STAMP"
create "$tournament" round_robin slow-1 slow-2 slow-3
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
worker=$(field "$event" detail); worker=${worker#worker=}
attempt=$(field "$event" attempt_id)
incarnation=$(worker_incarnation "$worker")
count_attempts() {
  api "/api/v1/tournaments/$tournament/matches" |
    "$PY" -c 'import json, sys; print(sum(len(m["attempts"]) for m in json.load(sys.stdin)["items"]))'
}
sleep 2
mark_fault "cancel $tournament"
log "Cancelar: $(api "/api/v1/tournaments/$tournament/cancel" -X POST)"
attempts_at_cancel=$(count_attempts)
message=$(api "/api/v1/tournaments/$tournament/matches" | "$PY" -c '
import json, sys
attempt, worker, incarnation = sys.argv[1:]
for match in json.load(sys.stdin)["items"]:
    for a in match["attempts"]:
        if a["attempt_id"] == attempt:
            outcome = {"schema_version": 1, "match_id": match["match_id"], "attempt_id": attempt,
                       "generation": a["generation"], "worker_id": worker, "kind": "completed",
                       "winner_id": match["spec"]["competitor_ids"][0], "reason": "last_move"}
            print(json.dumps({"schema_version": 1, "worker_id": worker,
                              "incarnation": incarnation, "outcome": outcome}))' \
  "$attempt" "$worker" "$incarnation")
use_leader
injection=$(worker_post "$(node_number "$COORDINATOR")" result "$message")
log "Resultado del intento $attempt enviado tras cancelar: $injection"
sleep 20
attempts_after=$(count_attempts)
log "Intentos al cancelar: $attempts_at_cancel; 20 s después: $attempts_after"
dump "$tournament"
run_checks "$tournament" "$attempt" "$injection" "$attempts_at_cancel" "$attempts_after" <<'EOF'
import json, sys
from checks import Evidence
results, tournament, attempt, injection, attempts_at_cancel, attempts_after = sys.argv[1:]
e = Evidence(results, tournament)
code, _, body = injection.partition(" ")
status = json.loads(body).get("status") if body.startswith("{") else body
e.check("el torneo sigue cancelled", e.tournament["state"] == "cancelled")
e.check("todas las partidas quedaron cancelled",
        {m["state"] for m in e.matches} == {"cancelled"})
e.check(f"no se emitieron intentos después de cancelar ({attempts_at_cancel} al cancelar)",
        attempts_after == attempts_at_cancel)
e.check("ningún resultado aceptado", not e.of_type("result.accepted"))
e.check(f"el líder no acepta el resultado enviado ({code} {status})",
        code == "200" and status in {"acked", "stale"})
if status == "acked":
    e.check("queda result.discarded por tournament_not_running",
            any(d["attempt_id"] == attempt and d["detail"].endswith("reason=tournament_not_running")
                for d in e.of_type("result.discarded")))
print(f"INFO  descartes: {[d['detail'] for d in e.of_type('result.discarded')]}")
e.done()
EOF
finish
