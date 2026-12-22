#!/usr/bin/env bash
# Amplificación por reintentos (F17). Veinte clientes leen un bot cada 0,2 s
# durante 40 s con el cliente de load.py (pasa al siguiente coordinador ante un
# 503 o sin conexión y espera 1 s tras una vuelta entera sin éxito). A los 10 s
# se mata al líder: durante la elección todos reciben 503. Se mide si las
# repeticiones multiplican la carga (peticiones por operación y por segundo en
# los 15 s siguientes al fallo frente a antes) y cuánto tardan en volver las
# respuestas. Un torneo pequeño, creado durante la prueba, sirve de evidencia
# de que el sistema sigue correcto (tm verify).
# Uso (clúster Docker): bash experiments/scenarios/retry-storm.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "retry-storm.sh necesita el clúster Docker" >&2; exit 2; }
scenario_start retry-storm
register opt-a bots/optimal.py
register opt-b bots/optimal.py
"$PY" experiments/tools/storm.py "$API" "$RESULTS" /api/v1/competitors/opt-a \
  --clients "${TM_STORM_CLIENTS:-20}" --interval 0.2 --seconds 40 --window 15 \
  > "$RESULTS/storm-stdout.json" &
storm=$!
tournament="scn-retry-storm-$STAMP"
create "$tournament" elimination opt-a opt-b
sleep 10
use_leader
mark_fault "leader-kill $COORDINATOR"
coordinator_kill
log "Matado el líder $COORDINATOR con los clientes leyendo"
set +e; wait "$storm"; code=$?; set -e
log "$COORDINATOR listo de nuevo en $(coordinator_restore) s"
wait_terminal "$tournament" 120 >/dev/null
dump "$tournament"
run_checks "$tournament" "$code" <<'EOF'
import json, sys
from pathlib import Path
from checks import Evidence
results, tournament, code = sys.argv[1:]
e = Evidence(results, tournament)
storm = json.loads((Path(results) / "storm.json").read_text())
window, before = storm["fault_window"], storm["before_fault"]
e.check(f"los clientes terminan (código {code})", code == "0")
e.check(f"ninguna lectura queda sin respuesta 200 ({storm['all']['failed']} fallidas)",
        storm["all"]["failed"] == 0)
print(f"INFO  antes del fallo: {before['requests_per_s']} peticiones/s, "
      f"amplificación {before['amplification']}")
print(f"INFO  15 s tras el fallo: {window['requests_per_s']} peticiones/s, "
      f"amplificación {window['amplification']}, máximo de repeticiones {storm['max_tries']}, "
      f"la más lenta {storm['slowest_s']} s")
e.check("el torneo termina completed", e.tournament["state"] == "completed")
e.one_result_per_completed_match()
e.done()
EOF
finish
