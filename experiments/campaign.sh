#!/usr/bin/env bash
# Campaña: cada escenario con repeticiones y tm verify en cada ejecución.
# Escenarios clave (carga): 5; resto: 3. Los escenarios que provocan fallos con
# Docker (workers, partición, red degradada, mensajes inyectados) solo corren en
# Docker; en Docker la campaña empieza midiendo el arranque (experiments/tools/startup.sh).
# Con 5 coordinadores (TM_COORDINATOR_COUNT=5, el clúster de la Fase 3) corren
# además trace, suspect-load, coordinators, network y pairs.
# Uso: bash experiments/campaign.sh [docker|local]
#   TM_CAMPAIGN_KEY_REPS / TM_CAMPAIGN_REPS cambian las repeticiones (local: 1 y 1).
# Arranca el clúster (deploy/docker/start-cluster.sh o deploy/local/local-cluster.sh), lo
# para al final y deja un registro experiments/results/campaign-<modo>-<fecha>.log;
# el resumen lo da: python experiments/tools/summarize.py <ese registro>.
set -uo pipefail
failures=0
cd "$(dirname -- "${BASH_SOURCE[0]}")/.."
mode="${1:-docker}"
[[ $mode == docker || $mode == local ]] || { echo "Uso: campaign.sh [docker|local]" >&2; exit 2; }
if [[ $mode == local ]]; then key="${TM_CAMPAIGN_KEY_REPS:-1}" rest="${TM_CAMPAIGN_REPS:-1}"
else key="${TM_CAMPAIGN_KEY_REPS:-5}" rest="${TM_CAMPAIGN_REPS:-3}"; fi
mkdir -p experiments/results
log="experiments/results/campaign-$mode-$(date +%Y%m%d-%H%M%S).log"
# Revisión exacta: commit más el diff sin commit de src/ (G1: los commits los hace el usuario).
{ echo "inicio $(date +%Y%m%d-%H%M%S) modo=$mode clave=$key resto=$rest"
  echo "revision $(git rev-parse HEAD 2>/dev/null || echo "${TM_SOURCE_REVISION:-desconocida}")"; } > "$log"
git diff HEAD -- src > "${log%.log}.src.diff" 2>/dev/null || true

cluster() {  # (re)arranca el clúster con las variables dadas
  if [[ $mode == docker ]]; then
    MSYS_NO_PATHCONV=1 bash deploy/docker/stop-cluster.sh >/dev/null 2>&1
    env MSYS_NO_PATHCONV=1 "$@" bash deploy/docker/start-cluster.sh >/dev/null 2>&1
  else
    bash deploy/local/local-cluster.sh stop >/dev/null 2>&1
    env "$@" bash deploy/local/local-cluster.sh start >/dev/null 2>&1
  fi || { echo "ARRANQUE FALLIDO $*" | tee -a "$log"; exit 1; }
  echo "cluster $* $(date +%T)" | tee -a "$log"
}
run() {  # repeticiones [VAR=valor...] comando...
  local n="$1" i status
  shift
  for ((i = 1; i <= n; i++)); do
    env TM_SCENARIO_MODE="$mode" "$@" >/dev/null 2>&1
    status=$?
    if ((status != 0)); then failures=$((failures + 1)); fi
    echo "run rep=$i exit=$status $(date +%T) $*" | tee -a "$log"
  done
}
S=experiments/scenarios
SLOW=(--mix round_robin:6x1,elimination:4x2,elimination:2x1 --bot slow --piles "[5,5,5]")
NIM=(--mix round_robin:16x1,elimination:8x2 --bot optimal)

if [[ $mode == docker ]]; then
  for ((i = 1; i <= rest; i++)); do
    MSYS_NO_PATHCONV=1 bash deploy/docker/stop-cluster.sh >/dev/null 2>&1
    run 1 env MSYS_NO_PATHCONV=1 bash experiments/tools/startup.sh bash deploy/docker/start-cluster.sh
  done
  echo "cluster (arrancado por startup.sh) $(date +%T)" | tee -a "$log"
else
  cluster
fi
run "$key" bash experiments/scenarios/load.sh carga-lenta "${SLOW[@]}"
run "$key" bash experiments/scenarios/load.sh carga-nim "${NIM[@]}"
run "$rest" bash "$S/faulty-bot.sh"
run "$rest" bash "$S/coordinator-restart.sh"
if [[ $mode == docker ]]; then
  for case in loss pause partition drain leader-and-worker; do
    run "$rest" bash "$S/workers.sh" "$case"
  done
  for scenario in late-result cancelled-tournament client-retry stale-discovery retry-storm; do
    run "$rest" bash "$S/$scenario.sh"
  done
fi
# Matriz de pares de la Fase 2 (sección 5.2 del diseño): necesita un clúster de 5
# coordinadores. Cambiar de 3 a 5 exige borrar los volúmenes (stop-cluster.sh --volumes),
# así que la campaña no lo hace sola: si el clúster no es de 5, avisa y salta estos casos.
if [[ $mode == docker ]]; then
  if (($(docker ps --format '{{.Names}}' | grep -cE '^tm-coordinator-[0-9]+$') == 5)); then
    run "$rest" bash "$S/trace.sh"
    run "$rest" bash "$S/suspect-load.sh"
    for case in leader-and-follower two-followers minority-leader; do run "$rest" bash "$S/coordinators.sh" "$case"; done
    for case in slow-follower slow-leader lossy-leader slow-worker very-slow-worker; do
      run "$rest" bash "$S/network.sh" "$case"
    done
    for case in follower-and-worker two-workers same-coordinator-processes \
        coordinator-processes-two-nodes worker-agent-and-node; do
      run "$rest" bash "$S/pairs.sh" "$case"
    done
  else
    echo "Aviso: el clúster no es de 5 coordinadores; se omiten trace, suspect-load, coordinators (también minority-leader), network y pairs" | tee -a "$log"
  fi
fi
cluster TM_MAX_ACTIVE_TOURNAMENTS=3
run "$key" bash experiments/scenarios/load.sh saturacion --mix elimination:4x6 --bot slow --piles "[5,5,5]"
if [[ $mode == docker ]]; then MSYS_NO_PATHCONV=1 bash deploy/docker/stop-cluster.sh >/dev/null 2>&1
else bash deploy/local/local-cluster.sh stop >/dev/null 2>&1; fi
echo "fin $(date +%T)" | tee -a "$log"
echo "escenarios fallidos=$failures" | tee -a "$log"
((failures == 0))
