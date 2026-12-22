#!/usr/bin/env bash
# Una ronda de medidas para comparar la Fase 1 con la Fase 2 (nativa) en
# Docker. Mide la versión de este checkout: el mismo script, copiado a la rama
# de la Fase 1, mide aquella. Para que la deriva de la máquina afecte a las dos
# por igual, se alternan las versiones: ronda en la Fase 1, ronda en la Fase 2,
# y así hasta completar las repeticiones.
# Cada ronda:
#   arranque (startup.sh) con el clúster parado;
#   carga lenta y carga Nim (las mismas mezclas que la campaña);
#   pérdida de un worker con su tiempo de recuperación;
#   saturación, con TM_MAX_ACTIVE_TOURNAMENTS=3.
# load.sh guarda docker stats (CPU y memoria por contenedor) y load.py habla
# con el líder si hay Raft.
# Variables: TM_COMPARE_REPS (1 por defecto) repite la ronda; TM_COMPARE_ENV
# ("VAR=valor ...") se añade al arranque, p. ej. el backend de la Fase 1. Los
# límites de recursos y el número de coordinadores pasan tal cual al arranque
# (TM_COORDINATOR_COUNT, TM_COORDINATOR_CPUS, TM_WORKER_CPUS...).
# Uso: bash experiments/compare.sh
# Registro: experiments/results/compare-<fase>-<fecha>.log; resumen con
#   python experiments/tools/summarize.py <ese registro>
set -uo pipefail
cd "$(dirname -- "${BASH_SOURCE[0]}")/.."
failures=0
# La Fase 2 tiene workers propios (workers.sh); la Fase 1, worker-loss.sh.
if [[ -f experiments/scenarios/workers.sh ]]; then phase=fase2; else phase=fase1; fi
read -r -a backend <<< "${TM_COMPARE_ENV:-}"

reps="${TM_COMPARE_REPS:-1}"
mkdir -p experiments/results
log="experiments/results/compare-$phase-$(date +%Y%m%d-%H%M%S).log"
{ echo "inicio $(date +%Y%m%d-%H%M%S) fase=$phase repeticiones=$reps"
  echo "revision $(git rev-parse HEAD 2>/dev/null || echo desconocida)"; } > "$log"
git diff HEAD -- src > "${log%.log}.src.diff" 2>/dev/null || true

stop() { MSYS_NO_PATHCONV=1 bash deploy/docker/stop-cluster.sh >/dev/null 2>&1; }
cluster() {  # (re)arranca el clúster con las variables dadas
  stop
  env MSYS_NO_PATHCONV=1 "${backend[@]}" "$@" bash deploy/docker/start-cluster.sh >/dev/null 2>&1 ||
    { echo "ARRANQUE FALLIDO $*" | tee -a "$log"; exit 1; }
  echo "cluster $* $(date +%T)" | tee -a "$log"
}
run() {  # [VAR=valor...] comando...
  env TM_SCENARIO_MODE=docker "$@" >/dev/null 2>&1
  local status=$?
  ((status == 0)) || failures=$((failures + 1))
  echo "run exit=$status $(date +%T) $*" | tee -a "$log"
}
if [[ -f experiments/scenarios/workers.sh ]]; then loss=(experiments/scenarios/workers.sh loss)
else loss=(experiments/scenarios/worker-loss.sh); fi
SLOW=(--mix round_robin:6x1,elimination:4x2,elimination:2x1 --bot slow --piles "[5,5,5]")
NIM=(--mix round_robin:16x1,elimination:8x2 --bot optimal)

for ((i = 1; i <= reps; i++)); do
  stop
  run env MSYS_NO_PATHCONV=1 "${backend[@]}" bash experiments/tools/startup.sh \
    bash deploy/docker/start-cluster.sh
  run bash experiments/scenarios/load.sh carga-lenta "${SLOW[@]}"
  run bash experiments/scenarios/load.sh carga-nim "${NIM[@]}"
  run bash "${loss[@]}"
  cluster TM_MAX_ACTIVE_TOURNAMENTS=3
  run bash experiments/scenarios/load.sh saturacion --mix elimination:4x6 --bot slow --piles "[5,5,5]"
done
stop
echo "fin $(date +%T)" | tee -a "$log"
echo "escenarios fallidos=$failures" | tee -a "$log"
((failures == 0))
