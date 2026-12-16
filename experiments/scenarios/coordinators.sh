#!/usr/bin/env bash
# Dos coordinadores caídos a la vez con cinco en el grupo (la mayoría son tres).
# Round-robin de cuatro bots lentos; con intentos en curso se matan dos
# coordinadores de golpe y el sistema debe seguir:
#   leader-and-follower  el líder y un seguidor. Hay elección; el líder nuevo da por
#                        perdidos los intentos en curso (leader_changed) y los repite.
#   two-followers        dos seguidores. El líder sigue; no se pierde ninguna partida.
# Los caídos se vuelven a arrancar y deben ponerse al día. Necesita 5 coordinadores:
#   TM_COORDINATOR_COUNT=5 bash deploy/docker/start-cluster.sh
# Uso: bash experiments/scenarios/coordinators.sh leader-and-follower|two-followers
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
case="${1:-}"
case "$case" in leader-and-follower | two-followers) ;;
  *) echo "Uso: coordinators.sh leader-and-follower|two-followers" >&2; exit 2 ;;
esac
((NODES >= 5)) || { echo "coordinators.sh necesita 5 coordinadores (hay $NODES)" >&2; exit 2; }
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
if [[ $case == leader-and-follower ]]; then
  use_leader; first=$COORDINATOR
else
  use_follower; first=$COORDINATOR
fi
second=$(follower_excluding "$first") || { log "No hay otro seguidor"; exit 1; }
COORDINATOR=$first;  coordinator_kill
COORDINATOR=$second; coordinator_kill
log "Matados a la vez $first y $second"
log "/ready en otra dirección con dos caídos: $(api --code /ready)"
log "Estado final: $(wait_terminal "$tournament" 300)"
dump "$tournament"
for name in "$first" "$second"; do
  COORDINATOR=$name
  log "$name listo de nuevo en $(coordinator_restore) s"
done
run_checks "$tournament" "$case" <<'EOF2'
import sys
from checks import Evidence
results, tournament, case = sys.argv[1:]
e = Evidence(results, tournament)
lost = [x["detail"] for x in e.of_type("attempt.lost")]
e.check("el torneo termina completed con dos de cinco coordinadores caídos",
        e.tournament["state"] == "completed")
e.one_result_per_completed_match()
if case == "leader-and-follower":
    e.check(f"el líder nuevo da por perdidos los intentos en curso ({lost})",
            "leader_changed" in lost)
print(f"INFO  intentos: {len(e.attempts())} para {len(e.matches)} partidas; perdidos: {lost}")
e.done()
EOF2
finish
