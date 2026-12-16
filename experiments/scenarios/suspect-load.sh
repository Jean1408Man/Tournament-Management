#!/usr/bin/env bash
# ¿Hay falsos «sospechoso» bajo carga? Sin inyectar ningún fallo, lanza una carga pesada y
# muestrea el estado de cada worker cada 0,5 s. Cualquier paso a suspected/lost, o cualquier
# intento fallido por worker_lost, es un falso positivo: los workers están sanos.
# Con TM_SUSPECT_LOAD=nim usa la carga de partidas cortas (mide al coordinador); por defecto
# la de bots lentos (varios workers ocupados a la vez). Docker.
# Uso: bash experiments/scenarios/suspect-load.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "suspect-load.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start suspect-load
case "${TM_SUSPECT_LOAD:-slow}" in
  nim) mix=(--mix "round_robin:16x1,elimination:8x2" --bot optimal) ;;
  *) mix=(--mix "round_robin:6x1,elimination:4x2,elimination:2x1" --bot slow --piles "[5,5,5]") ;;
esac
log "Carga: ${mix[*]}"
lost_before=$(db_scalar "SELECT count(*) FROM attempts WHERE outcome->>'reason' = 'worker_lost'")
: > "$RESULTS/worker-status.jsonl"
sampler_stop="$RESULTS/.stop"
rm -f "$sampler_stop"
(
  while [[ ! -e "$sampler_stop" ]]; do
    printf '{"at":%s,"workers":%s}\n' "$(date +%s.%N)" \
      "$(curl -s --max-time 2 "${APIS[0]}/api/v1/workers" || echo null)" >> "$RESULTS/worker-status.jsonl"
    sleep 0.5
  done
) &
sampler=$!
trap 'touch "$sampler_stop"; kill "$sampler" 2>/dev/null || true' EXIT
set +e
PYTHONPATH=src PYTHONIOENCODING=utf-8 "$PY" experiments/tools/load.py --api "$API" \
  --out "$RESULTS" --prefix "suspect-$STAMP" "${mix[@]}" | tee -a "$RESULTS/resumen.txt"
status=${PIPESTATUS[0]}
set -e
touch "$sampler_stop"; wait "$sampler" 2>/dev/null || true
((status == 0)) || { log "FALLO el generador terminó con código $status"; FAILURES=$((FAILURES + 1)); }
lost_after=$(db_scalar "SELECT count(*) FROM attempts WHERE outcome->>'reason' = 'worker_lost'")
run_checks "$((lost_after - lost_before))" <<'EOF2'
import json
import sys
from pathlib import Path
results, lost_attempts = sys.argv[1:]
samples = [json.loads(l) for l in Path(results, "worker-status.jsonl").read_text().splitlines() if l]
samples = [s for s in samples if s["workers"]]
seen = {}
for s in samples:
    for w in s["workers"]:
        seen.setdefault(w["worker_id"], []).append(w["status"])
bad = {w: sum(x != "available" for x in states) for w, states in seen.items()}
busy_peak = max((sum(w["running_attempts"] for w in s["workers"]) for s in samples), default=0)
print(f"INFO  {len(samples)} muestras de {len(seen)} workers; pico de intentos a la vez: {busy_peak}")
print("INFO  muestras no disponibles por worker: " + ", ".join(f"{w}={n}" for w, n in sorted(bad.items())))
ok = not any(bad.values())
print(("OK    " if ok else "FALLO ") + "ningún worker sano pasó a suspected/lost durante la carga")
new_lost = int(lost_attempts)
print(("OK    " if new_lost == 0 else "FALLO ") + f"ningún intento falló por worker_lost durante la carga ({new_lost})")
sys.exit(0 if ok and new_lost == 0 else 1)
EOF2
finish
