#!/usr/bin/env bash
# Tiempo de arranque (comparación con la Fase 1). Con el clúster parado, ejecuta
# el comando de arranque y mide, desde que empieza:
#   command_s         hasta que el comando termina;
#   ready_s           hasta /ready 200 en alguna dirección de la API;
#   first_accepted_s  hasta el primer result.accepted de un torneo mínimo
#                     (registrar dos bots óptimos y crear una eliminación de dos).
# Solo usa la API pública y las funciones de lib.sh que también tiene la Fase 1
# (scenario_start, register, create, wait_event, dump, finish), así que el mismo
# script mide las dos versiones. Deja startup.json y la evidencia del torneo.
# Uso: bash experiments/tools/startup.sh COMANDO [ARGUMENTOS...]
#   ej.: bash experiments/tools/startup.sh bash deploy/docker/start-cluster.sh
set -euo pipefail
(($#)) || { echo "Uso: startup.sh COMANDO [ARGUMENTOS...]" >&2; exit 2; }
now() { date +%s.%N; }
since() { awk -v a="$1" -v b="$(now)" 'BEGIN { printf "%.3f", b - a }'; }

t0=$(now)
"$@" > /tmp/tm-startup-$$.log 2>&1 || { cat /tmp/tm-startup-$$.log >&2; exit 2; }
command_s=$(since "$t0")
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

IFS=, read -r -a addresses <<< "$API"
ready_s=""
while [[ -z $ready_s ]]; do
  for address in "${addresses[@]}"; do
    if [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$address/ready")" == 200 ]]; then
      ready_s=$(since "$t0")
      break
    fi
  done
  [[ -n $ready_s ]] && break
  (($(since "$t0" | cut -d. -f1) < 300)) || { echo "Sin /ready 200 en 300 s" >&2; exit 1; }
  sleep 0.2
done

scenario_start startup
mv /tmp/tm-startup-$$.log "$RESULTS/arranque.log"
register opt-a bots/optimal.py
register opt-b bots/optimal.py
tournament="scn-startup-$STAMP"
create "$tournament" elimination opt-a opt-b
event=$(wait_event "$tournament" result.accepted 120)
[[ -n "$event" ]] || { log "FALLO no llegó result.accepted en 120 s"; exit 1; }
first_accepted_s=$(since "$t0")
log "INFO  arranque: comando $command_s s; /ready $ready_s s; primer resultado $first_accepted_s s"
printf '{"command": %s, "command_s": %s, "ready_s": %s, "first_accepted_s": %s}\n' \
  "$("$PY" -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$*")" \
  "$command_s" "$ready_s" "$first_accepted_s" > "$RESULTS/startup.json"
wait_terminal "$tournament" 60 >/dev/null
dump "$tournament"
finish
