#!/usr/bin/env bash
# Información de descubrimiento antigua (F10) con el clúster Docker. Los clientes
# y los workers conocen una lista fija de coordinadores; aquí esa lista está
# desactualizada:
#   1. se mata tm-coordinator-1, el primero de la lista de todos. Un cliente
#      cuya lista empieza por él (y deja al líder para el final) crea un torneo:
#      debe obtener 202 pasando a los siguientes, que reenvían al líder;
#   2. se reinicia un worker, cuya lista también empieza por el caído: debe
#      encontrar al líder y volver a estar disponible;
#   3. un antiguo líder que vuelve como seguidor no reparte trabajo ni acepta
#      resultados: a una espera de trabajo y a una entrega con el token válido
#      responde not_leader y la dirección del líder actual.
# El torneo del paso 1 termina con un único resultado por partida.
# Uso (clúster Docker): bash experiments/scenarios/stale-discovery.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "stale-discovery.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start stale-discovery
for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
use_leader
old_leader=$COORDINATOR
dead=tm-coordinator-1
log "Líder: $old_leader. Se mata $dead, primero de todas las listas"
COORDINATOR=$dead
mark_fault "kill $dead"
coordinator_kill
use_leader
leader=$COORDINATOR
stale="http://127.0.0.1:$((BASE_PORT + 1))"
for ((n = 2; n <= NODES; n++)); do
  [[ $(node_name "$n") == "$leader" ]] || stale+=",http://127.0.0.1:$((BASE_PORT + n))"
done
stale+=",http://127.0.0.1:$((BASE_PORT + $(node_number "$leader")))"
tournament="scn-stale-discovery-$STAMP"
PILES="[5,5,5]"
start=$SECONDS
code=$("$PY" experiments/tools/load.py create "$stale" "$RESULTS" \
  "{\"tournament_id\":\"$tournament\",\"format\":\"round_robin\",\"competitor_ids\":[\"slow-1\",\"slow-2\",\"slow-3\",\"slow-4\"],\"initial_piles\":$PILES,\"first_player\":0,\"seed\":42}")
log "1. Creación con la lista $stale: HTTP $code en $((SECONDS - start)) s"
"$PY" experiments/tools/load.py follow "$stale" "$RESULTS" "$tournament" &
FOLLOWERS+=($!)

worker=tm-worker-1
start=$SECONDS
docker restart "$worker" >/dev/null
rejoined=""
while ((SECONDS - start < 60)); do
  status=$(api /api/v1/workers --max-time 10 | "$PY" -c '
import json, sys
print(next((w["status"] for w in json.load(sys.stdin) if w["worker_id"] == sys.argv[1]), ""))' "$worker")
  [[ $status == available ]] && { rejoined=$((SECONDS - start)); break; }
  sleep 1
done
log "2. $worker reiniciado con $dead caído: disponible en ${rejoined:-más de 60} s"

if [[ $old_leader == "$dead" ]]; then
  returning=$dead
else
  COORDINATOR=$leader
  mark_fault "leader-kill $leader"
  coordinator_kill
  returning=$leader
  use_leader
  leader=$COORDINATOR
  COORDINATOR=$returning
  log "Matado el líder $returning; líder nuevo $leader; vuelve $returning"
  log "$returning listo de nuevo en $(coordinator_restore) s"
fi
COORDINATOR=$dead
[[ "$(docker inspect --format '{{.State.Running}}' "$dead")" == true ]] ||
  log "$dead listo de nuevo en $(coordinator_restore) s"
use_leader
leader=$COORDINATOR
incarnation=$("$PY" -c 'import uuid; print(uuid.uuid4().hex)')
poll=$(worker_post "$(node_number "$returning")" poll \
  "{\"schema_version\":1,\"worker_id\":\"tm-worker-stale\",\"incarnation\":\"$incarnation\",\"slots\":1,\"running\":[],\"draining\":false,\"bye\":false}")
log "3. Espera de trabajo al antiguo líder $returning: $poll"
result=$(worker_post "$(node_number "$returning")" result \
  "{\"schema_version\":1,\"worker_id\":\"tm-worker-stale\",\"incarnation\":\"$incarnation\",\"outcome\":{\"schema_version\":1,\"match_id\":\"m\",\"attempt_id\":\"a\",\"generation\":1,\"worker_id\":\"tm-worker-stale\",\"kind\":\"completed\",\"winner_id\":\"slow-1\",\"reason\":\"last_move\"}}")
log "   Entrega de un resultado al antiguo líder: $result"
log "Estado final: $(wait_terminal "$tournament" 300)"
dump "$tournament"
run_checks "$tournament" "$code" "$rejoined" "$poll" "$result" "$leader" <<'EOF'
import json, sys
from checks import Evidence
results, tournament, code, rejoined, poll, result, leader = sys.argv[1:]
e = Evidence(results, tournament)

def reply(text):
    status, _, body = text.partition(" ")
    return status, (json.loads(body) if body.startswith("{") else {})

e.check(f"1. la creación con una lista que empieza por un caído da 202 ({code})", code == "202")
e.check(f"2. el worker reiniciado vuelve a estar disponible ({rejoined or 'no'} s)", rejoined != "")
for name, text in (("espera de trabajo", poll), ("entrega", result)):
    status, body = reply(text)
    e.check(f"3. el antiguo líder responde not_leader a una {name} ({status} {body.get('status')})",
            status == "200" and body.get("status") == "not_leader")
    e.check(f"   y señala al líder actual {leader} ({body.get('leader_url')})",
            leader in body.get("leader_url", ""))
e.check("el torneo termina completed", e.tournament["state"] == "completed")
e.one_result_per_completed_match()
e.done()
EOF
finish
