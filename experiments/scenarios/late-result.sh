#!/usr/bin/env bash
# Resultado tardío y reenvío de resultados con credenciales válidas (F9 del lado
# del worker, F20 y F21). Eliminación de dos bots lentos: con el primer intento en
# curso se mata su worker; el líder lo da por perdido (~10 s) y repite la partida
# en otro worker. Con el reintento ya aceptado se envían al líder, con el token de
# workers válido:
#   1. el resultado del intento viejo, con el nombre y la encarnación del worker
#      al que se asignó: debe quedar result.discarded (stale_attempt);
#   2. otra vez el resultado aceptado, desde su worker y su encarnación (una
#      entrega repetida): result.discarded (duplicate), ningún segundo
#      result.accepted;
#   3. el resultado viejo con un token inválido: 401.
# La partida termina con un único resultado aceptado, el del reintento.
# Uso (clúster Docker): bash experiments/scenarios/late-result.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "late-result.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start late-result
register slow-1 bots/slow.py
register slow-2 bots/slow.py
tournament="scn-late-result-$STAMP"
create "$tournament" elimination slow-1 slow-2
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
victim=$(field "$event" detail); victim=${victim#worker=}
old_attempt=$(field "$event" attempt_id)
victim_incarnation=$(worker_incarnation "$victim")
log "Intento $old_attempt en $victim (encarnación $victim_incarnation); se mata en 3 s"
sleep 3
mark_fault "worker-kill $victim"
docker kill --signal KILL "$victim" >/dev/null
log "Matado $victim"
log "Estado tras el reintento: $(wait_terminal "$tournament" 180)"

# Mensajes construidos desde lo que publica la API: el resultado aceptado tal cual
# y, para el intento viejo, el mismo resultado deportivo con su identidad.
api "/api/v1/tournaments/$tournament/matches" > "$RESULTS/matches-before.json"
read -r old_message replay_message accepted_worker < <("$PY" - "$RESULTS/matches-before.json" \
  "$old_attempt" "$victim" "$victim_incarnation" <<'EOF'
import json, sys
matches, old_id, victim, incarnation = sys.argv[1:]
match = json.load(open(matches))["items"][0]
attempts = {a["attempt_id"]: a for a in match["attempts"]}
accepted = attempts[match["accepted_attempt_id"]]["outcome"]
old = {**accepted, "attempt_id": old_id, "generation": attempts[old_id]["generation"],
       "worker_id": victim}
print(json.dumps({"schema_version": 1, "worker_id": victim, "incarnation": incarnation,
                  "outcome": old}, separators=(",", ":")),
      json.dumps({"schema_version": 1, "worker_id": accepted["worker_id"],
                  "incarnation": "@INCARNATION@", "outcome": accepted}, separators=(",", ":")),
      accepted["worker_id"])
EOF
)
replay_message=${replay_message/@INCARNATION@/$(worker_incarnation "$accepted_worker")}
use_leader
leader=$(node_number "$COORDINATOR")
old_answer=$(worker_post "$leader" result "$old_message")
log "1. Resultado del intento viejo con el token válido: $old_answer"
replay_answer=$(worker_post "$leader" result "$replay_message")
log "2. Entrega repetida del resultado aceptado: $replay_answer"
bad_answer=$(worker_post "$leader" result "$old_message" "token-invalido-0000000000")
log "3. Resultado viejo con un token inválido: $bad_answer"
sleep 2
dump "$tournament"
docker start "$victim" >/dev/null
run_checks "$tournament" "$old_attempt" "$old_answer" "$replay_answer" "$bad_answer" <<'EOF'
import json, sys
from checks import Evidence
results, tournament, old_attempt, old_answer, replay_answer, bad_answer = sys.argv[1:]
e = Evidence(results, tournament)

def answer(text):
    code, _, body = text.partition(" ")
    try:
        return code, json.loads(body).get("status") or json.loads(body).get("error", {}).get("code")
    except ValueError:
        return code, body

e.check("el torneo terminó completed", e.tournament["state"] == "completed")
code, status = answer(old_answer)
e.check(f"el líder no acepta el resultado viejo ({code} {status})",
        code == "200" and status in {"acked", "stale"})
discarded = [d for d in e.of_type("result.discarded") if d["attempt_id"] == old_attempt]
if status == "acked":
    e.check("queda result.discarded del intento viejo por stale_attempt",
            any(d["detail"].endswith("reason=stale_attempt") for d in discarded))
code, status = answer(replay_answer)
e.check(f"la entrega repetida no da error ({code} {status})",
        code == "200" and status in {"acked", "stale"})
if status == "acked":
    e.check("la entrega repetida queda result.discarded por duplicate",
            any(d["detail"].endswith("reason=duplicate") for d in e.of_type("result.discarded")))
e.check(f"el token inválido se rechaza con 401 ({bad_answer[:3]})", bad_answer.startswith("401"))
accepted = [a for a in e.attempts() if a["state"] == "accepted"]
e.check("el resultado aceptado sigue siendo el del reintento",
        len(accepted) == 1 and accepted[0]["attempt_id"] != old_attempt)
e.one_result_per_completed_match()
print(f"INFO  descartes: {[d['detail'] for d in e.of_type('result.discarded')]}")
e.done()
EOF
finish
