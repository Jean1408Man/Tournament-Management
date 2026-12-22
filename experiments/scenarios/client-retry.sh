#!/usr/bin/env bash
# Respuesta perdida tras el efecto (F8) y petición duplicada (F9) con clientes
# reales, contra el clúster Docker:
#   F8  el cliente envía la creación de un torneo al líder y cierra la conexión
#       sin leer la respuesta. El torneo existe (se consulta en otro
#       coordinador). Se mata al líder y el cliente repite la misma petición, con
#       la misma Idempotency-Key, en los demás: 202 y el mismo torneo.
#   F9  dos envíos simultáneos de la misma creación, con la misma clave, a dos
#       coordinadores distintos: los dos 202 con la misma respuesta y un único
#       tournament.created. La misma clave con otro contenido: 409.
# Uso (clúster Docker): bash experiments/scenarios/client-retry.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "client-retry.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start client-retry
register opt-a bots/optimal.py
register opt-b bots/optimal.py
body() {  # id semilla
  printf '{"tournament_id":"%s","format":"elimination","competitor_ids":["opt-a","opt-b"],"initial_piles":%s,"first_player":0,"seed":%s}' \
    "$1" "$PILES" "$2"
}
follow() { "$PY" experiments/tools/load.py follow "$API" "$RESULTS" "$1" & FOLLOWERS+=($!); }

log "F8: creación enviada al líder sin leer la respuesta"
lost="scn-client-retry-lost-$STAMP"
use_leader
leader=$COORDINATOR
"$PY" - "$((BASE_PORT + $(node_number "$leader")))" "$lost" "$(body "$lost" 42)" <<'EOF'
import http.client, sys
port, key, body = sys.argv[1:]
connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=10)
connection.request("POST", "/api/v1/tournaments", body=body.encode(),
                   headers={"Content-Type": "application/json", "Idempotency-Key": key})
connection.close()  # la respuesta se pierde: el cliente no la lee
EOF
sleep 2
seen=$(api --code "/api/v1/tournaments/$lost")
log "Consulta del torneo antes de repetir (cualquier coordinador): HTTP $seen"
mark_fault "leader-kill $leader"
coordinator_kill
log "Matado el líder $leader; el cliente repite en los demás"
retry=$("$PY" experiments/tools/load.py create "$API" "$RESULTS" "$(body "$lost" 42)")
log "Repetición con la misma clave: HTTP $retry"
follow "$lost"

log "F9: la misma creación a dos coordinadores a la vez"
twice="scn-client-retry-twice-$STAMP"
use_leader
targets=()
for ((n = 1; n <= NODES && ${#targets[@]} < 2; n++)); do
  [[ -n "$(raft_role_of "$n")" ]] && targets+=("$n")
done
for i in 0 1; do
  curl -s -o "$RESULTS/twice-$i.json" -w '%{http_code}' --max-time 30 -X POST \
    -H 'Content-Type: application/json' -H "Idempotency-Key: $twice" --data "$(body "$twice" 7)" \
    "http://127.0.0.1:$((BASE_PORT + ${targets[i]}))/api/v1/tournaments" > "$RESULTS/twice-$i.code" &
done
wait
log "Coordinadores ${targets[*]}: HTTP $(cat "$RESULTS/twice-0.code") y $(cat "$RESULTS/twice-1.code")"
conflict=$(api --code /api/v1/tournaments -X POST -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $twice" --data "$(body "$twice" 8)")
log "Misma clave con otro contenido: HTTP $conflict"
follow "$twice"
COORDINATOR=$leader
log "$leader listo de nuevo en $(coordinator_restore) s"
wait_terminal "$lost" 120 >/dev/null
wait_terminal "$twice" 120 >/dev/null
dump "$lost"
dump "$twice"
run_checks "$lost" "$twice" "$seen" "$retry" "$conflict" <<'EOF'
import json, sys
from pathlib import Path
from checks import Evidence
results, lost, twice, seen, retry, conflict = sys.argv[1:]
base = Path(results)
f8, f9 = Evidence(results, lost), Evidence(results, twice)
f8.check(f"F8: el torneo existe aunque el cliente no leyó la respuesta (HTTP {seen})",
         seen == "200")
f8.check(f"F8: repetir con la misma clave tras matar al líder da 202 ({retry})", retry == "202")
f8.check("F8: un único tournament.created", len(f8.of_type("tournament.created")) == 1)
f8.check("F8: el torneo termina completed", f8.tournament["state"] == "completed")
f8.one_result_per_completed_match()
codes = [(base / f"twice-{i}.code").read_text() for i in (0, 1)]
bodies = [json.loads((base / f"twice-{i}.json").read_text()) for i in (0, 1)]
f9.check(f"F9: los dos envíos simultáneos dan 202 ({codes})", codes == ["202", "202"])
f9.check("F9: las dos respuestas son iguales", bodies[0] == bodies[1])
f9.check("F9: un único tournament.created", len(f9.of_type("tournament.created")) == 1)
f9.check(f"F9: la misma clave con otro contenido da 409 ({conflict})", conflict == "409")
f9.check("F9: el torneo termina completed", f9.tournament["state"] == "completed")
f9.one_result_per_completed_match()
sys.exit(f8.failures + f9.failures)
EOF
finish
