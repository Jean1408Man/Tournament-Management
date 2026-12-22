#!/usr/bin/env bash
# Dos coordinadores fuera a la vez con cinco en el grupo (la mayoría son tres).
# Round-robin de cuatro bots lentos; con intentos en curso:
#   leader-and-follower  se matan el líder y un seguidor. Hay elección; el líder
#                        nuevo da por perdidos los intentos en curso
#                        (leader_changed) y los repite.
#   two-followers        se matan dos seguidores. El líder sigue; no se pierde
#                        ninguna partida.
#   minority-leader      partición 2|3 (F5, F6 y F7): el líder y un seguidor
#                        quedan sin red. Al líder aislado se le envía enseguida
#                        un registro de bot: lo escribe en su log, pero sin
#                        mayoría no se confirma (503). Los tres del otro lado
#                        eligen líder y el torneo sigue. Al reparar la red, el
#                        antiguo líder sustituye esa entrada no confirmada por
#                        las del líder nuevo; el bot no existe hasta que el
#                        cliente repite el registro con la misma clave.
# Los caídos o aislados vuelven y deben ponerse al día. Necesita 5 coordinadores:
#   TM_COORDINATOR_COUNT=5 bash deploy/docker/start-cluster.sh
# Uso: bash experiments/scenarios/coordinators.sh leader-and-follower|two-followers|minority-leader
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
case="${1:-}"
case "$case" in leader-and-follower | two-followers | minority-leader) ;;
  *) echo "Uso: coordinators.sh leader-and-follower|two-followers|minority-leader" >&2; exit 2 ;;
esac
((NODES >= 5)) || { echo "coordinators.sh necesita 5 coordinadores (hay $NODES)" >&2; exit 2; }
[[ $case != minority-leader || $MODE == docker ]] ||
  { echo "minority-leader necesita el clúster Docker" >&2; exit 2; }
scenario_start "coordinators-$case"
for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
tournament="scn-coordinators-$case-$STAMP"
PILES="[5,5,5]"
create "$tournament" round_robin slow-1 slow-2 slow-3 slow-4
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
sleep 3
follower_excluding() {  # nombre... → un seguidor distinto de esos
  local n name
  for ((n = 1; n <= NODES; n++)); do
    name=$(node_name "$n")
    [[ " $* " == *" $name "* ]] && continue
    [[ "$(raft_role_of "$n")" == follower ]] && { echo "$name"; return 0; }
  done
  return 1
}
if [[ $case == leader-and-follower || $case == minority-leader ]]; then
  use_leader; first=$COORDINATOR
else
  use_follower; first=$COORDINATOR
fi
second=$(follower_excluding "$first") || { log "No hay otro seguidor"; exit 1; }
mark_fault "coordinators-$case $first $second"

# Datos del caso minority-leader (vacíos en los demás).
bot="minority-$STAMP" bot_path="" written_before="" written_after="" first_code="" retry_code=""
replaced="" found_after=""
in_log() {  # cuántas entradas del log de $COORDINATOR registran el bot
  db_scalar "SELECT count(*) FROM raft_log WHERE command::text LIKE '%$bot%'"
}
if [[ $case == minority-leader ]]; then
  bot_path="/api/v1/competitors?name=$bot&filename=bot.py&competitor_id=$bot"
  docker network disconnect tm-net "$first"
  docker network disconnect tm-net "$second"
  log "Partición 2|3: $first (líder) y $second sin red"
  first_code=$(curl -s -o "$RESULTS/minoria.json" -w '%{http_code}' --max-time 30 -X POST \
    -H 'Content-Type: application/octet-stream' -H "Idempotency-Key: scenario-$bot" \
    --data-binary @bots/slow.py "http://127.0.0.1:$((BASE_PORT + $(node_number "$first")))$bot_path")
  log "Registro de $bot en el líder aislado: HTTP $first_code ($(cat "$RESULTS/minoria.json"))"
  COORDINATOR=$first
  written_before=$(in_log)
  log "Entradas con $bot en el log de $first antes de reparar: $written_before"
  sleep 10  # el lado de tres elige líder y el torneo sigue
  docker network connect tm-net "$first"
  docker network connect tm-net "$second"
  log "Red reparada"
  use_leader
  leader=$(node_number "$COORDINATOR")
  deadline=$((SECONDS + 60))
  while ((SECONDS < deadline)); do  # el antiguo líder alcanza al nuevo
    status=$(curl -s --max-time 2 "http://127.0.0.1:$((BASE_PORT + $(node_number "$first")))/internal/raft/status")
    lead=$(curl -s --max-time 2 "http://127.0.0.1:$((BASE_PORT + leader))/internal/raft/status")
    [[ -n $status && "$("$PY" -c 'import json, sys; a, b = map(json.loads, sys.argv[1:]); print(a["role"] == "follower" and a["last_applied"] >= b["commit_index"])' "$status" "$lead" 2>/dev/null)" == True ]] && break
    sleep 1
  done
  COORDINATOR=$first
  written_after=$(in_log)
  replaced=$(docker logs "$first" 2>&1 | grep -c 'Sustituidas las entradas' || true)
  found_after=$(api --code "/api/v1/competitors/$bot")
  log "Tras reparar: entradas con $bot en $first $written_after; sustituciones registradas $replaced; consulta del bot HTTP $found_after"
  retry_code=$(api --code "$bot_path" -X POST -H 'Content-Type: application/octet-stream' \
    -H "Idempotency-Key: scenario-$bot" --data-binary @bots/slow.py)
  log "El cliente repite el registro con la misma clave: HTTP $retry_code"
else
  COORDINATOR=$first;  coordinator_kill
  COORDINATOR=$second; coordinator_kill
  log "Matados a la vez $first y $second"
  log "/ready en otra dirección con dos caídos: $(api --code /ready)"
fi
log "Estado final: $(wait_terminal "$tournament" 300)"
dump "$tournament"
if [[ $case != minority-leader ]]; then
  for name in "$first" "$second"; do
    COORDINATOR=$name
    log "$name listo de nuevo en $(coordinator_restore) s"
  done
fi
run_checks "$tournament" "$case" "$first_code" "$written_before" "$written_after" "$replaced" \
  "$found_after" "$retry_code" <<'EOF2'
import sys
from checks import Evidence
results, tournament, case, first_code, before, after, replaced, found, retry = sys.argv[1:]
e = Evidence(results, tournament)
lost = [x["detail"] for x in e.of_type("attempt.lost")]
e.check("el torneo termina completed con dos de cinco coordinadores fuera",
        e.tournament["state"] == "completed")
e.one_result_per_completed_match()
if case in {"leader-and-follower", "minority-leader"}:
    e.check(f"el líder nuevo da por perdidos los intentos en curso ({lost})",
            "leader_changed" in lost)
if case == "minority-leader":
    e.check(f"el líder aislado no confirma el registro (HTTP {first_code})", first_code == "503")
    e.check(f"la entrada llegó al log del líder aislado ({before}); si no, no hubo divergencia",
            before == "1")
    e.check(f"al reparar, la entrada no confirmada desaparece de su log ({after})", after == "0")
    e.check(f"su registro anota la sustitución ({replaced} líneas)", replaced not in {"", "0"})
    e.check(f"el bot no existe hasta que se repite (HTTP {found})", found == "404")
    e.check(f"repetir con la misma clave lo registra (HTTP {retry})", retry == "201")
print(f"INFO  intentos: {len(e.attempts())} para {len(e.matches)} partidas; perdidos: {lost}")
e.done()
EOF2
finish
