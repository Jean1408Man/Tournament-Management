#!/usr/bin/env bash
# Traza manual de la sección 4 del diseño sobre el clúster Docker: crea un torneo de
# eliminación entre dos bots por un SEGUIDOR, lo sigue por el flujo de eventos y contrasta
# cada paso (fila del diseño → qué se observó) en traza.md. Sin fallos inyectados.
# La traza de la sección 5.3 (líder + worker) sale de workers.sh leader-and-worker.
# Uso: bash experiments/scenarios/trace.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "trace.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start trace-normal
register trace-a bots/optimal.py
register trace-b bots/slow.py
tournament="scn-trace-$STAMP"
set +e
out=$(cd "$PROJECT_DIR" && "$PY" experiments/tools/trace.py "$RESULTS" "$tournament" trace-a trace-b)
status=$?
set -e
printf '%s\n' "$out" | tee -a "$RESULTS/resumen.txt"
FAILURES=$((FAILURES + status))
dump "$tournament"
finish
