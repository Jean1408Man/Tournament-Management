#!/usr/bin/env bash
# Round-robin de cuatro bots lentos (6 partidas, varias a la vez); con intentos
# en curso se mata con SIGKILL al coordinador que juega (en Docker, el líder de
# Raft) y se vuelve a arrancar. Hipótesis: lo aceptado antes sigue aceptado; lo
# que estaba en curso queda attempt.lost (leader_changed con tres coordinadores,
# coordinator_restart con uno solo) y se reintenta con otra generación, salvo un
# resultado que ya iba camino de la mayoría, que se acepta una vez; el cliente
# se reconecta a los eventos, en otra dirección si hace falta, desde su última
# sequence sin ver huecos ni eventos que luego desaparezcan (I6 en tm verify).
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
scenario_start coordinator-restart
down="${TM_DOWN_SECONDS:-10}"
# Con compañeros, otro coordinador retoma; con uno solo, el mismo al reiniciar.
if ((NODES > 1)); then detail=leader_changed; else detail=coordinator_restart; fi
for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
tournament="scn-coordinator-restart-$STAMP"
create "$tournament" round_robin slow-1 slow-2 slow-3 slow-4
event=$(wait_event "$tournament" attempt.dispatched 60)
[[ -n "$event" ]] || { log "No llegó attempt.dispatched"; exit 1; }
sleep 3
attempts_sql="SELECT a.attempt_id FROM attempts a JOIN matches m USING (match_id)
  WHERE m.tournament_id = '$tournament' AND a.state = '%s' ORDER BY a.attempt_id"
use_leader
mark_fault "coordinator-kill $COORDINATOR"
coordinator_freeze
running=$(db_scalar "$(printf "$attempts_sql" running)" | paste -sd, -)
accepted=$(db_scalar "$(printf "$attempts_sql" accepted)" | paste -sd, -)
coordinator_kill
log "Matado $COORDINATOR; en curso: ${running:-ninguno}; aceptados: ${accepted:-ninguno}"
sleep "$down"
log "/ready en otra dirección con $COORDINATOR caído: $(api --code /ready)"
log "Coordinador listo de nuevo en $(coordinator_restore) s"
log "Estado final: $(wait_terminal "$tournament" 300)"
dump "$tournament"
run_checks "$tournament" "$running" "$accepted" "$detail" <<'EOF'
import sys
from checks import Evidence
results, tournament, running, accepted, detail = sys.argv[1:]
running = [a for a in running.split(",") if a]
accepted = [a for a in accepted.split(",") if a]
e = Evidence(results, tournament)
state = {a["attempt_id"]: a["state"] for a in e.attempts()}
lost = {x["attempt_id"]: x["detail"] for x in e.of_type("attempt.lost")}
e.check("había intentos en curso al matar el coordinador", bool(running))
e.check("el torneo termina completed", e.tournament["state"] == "completed")
e.check("lo aceptado antes de morir sigue aceptado",
        all(state.get(a) == "accepted" for a in accepted))
# Un resultado que ya estaba copiado en la mayoría se confirma con el líder
# nuevo: ese intento queda aceptado (una vez) en lugar de perdido.
e.check(f"los intentos en curso al morir quedan perdidos ({detail}) o aceptados una vez",
        all(lost.get(a) == detail and state.get(a) != "accepted" or
            state.get(a) == "accepted" and a not in lost for a in running))
e.check(f"al menos uno de los intentos en curso queda perdido ({detail})",
        any(lost.get(a) == detail for a in running))
print(f"INFO  intentos: {len(state)} para {len(e.matches)} partidas; "
      f"perdidos ({detail}): {sum(d == detail for d in lost.values())}")
e.one_result_per_completed_match()
e.done()
EOF
finish
