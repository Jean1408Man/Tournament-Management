#!/usr/bin/env bash
# Utilidades comunes de los escenarios de fallo.
# Cada escenario guarda su evidencia en experiments/results/<escenario>-<fecha>/
# y termina con código distinto de 0 si alguna comprobación falla.
# Modo Docker (deploy/docker/start-cluster.sh) o local
# (deploy/local/local-cluster.sh start); ver deploy/ARRANQUE.md.
set -euo pipefail

TOOLS_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$TOOLS_DIR/../.." && pwd)"
# Rutas relativas a la raíz: valen igual para Python de Windows (Git Bash) y de Linux.
cd "$PROJECT_DIR"
API="${TM_API:-http://127.0.0.1:8000}"
PILES="${TM_SCENARIO_PILES:-[10,10,10]}"

PY=""
for candidate in python python3; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import json' >/dev/null 2>&1; then
    PY="$candidate"; break
  fi
done
[[ -n "$PY" ]] || { echo "Se requiere Python 3 en el PATH" >&2; exit 2; }

STAMP="$(date +%Y%m%d-%H%M%S)"
RESULTS=""
FAILURES=0
COMMAND="$0${*:+ $*}"  # lib.sh se carga con source: $@ son los argumentos del escenario
FOLLOWERS=()           # clientes que escuchan cada torneo creado

scenario_start() {  # nombre
  RESULTS="experiments/results/$1-$STAMP"
  mkdir -p "$RESULTS"
  : > "$RESULTS/resumen.txt"
  log "Escenario $1 en modo $MODE (resultados en experiments/results/$1-$STAMP)"
  curl -sf "$API/ready" >/dev/null || { log "La API no está lista en $API"; exit 2; }
  "$PY" "$TOOLS_DIR/meta.py" "$RESULTS" "$MODE" "$COMMAND" || log "Aviso: meta.json incompleto"
}

log() {
  local line
  line="[$(date +%H:%M:%S)] $*"
  printf '%s\n' "$line" >&2
  if [[ -n "$RESULTS" ]]; then printf '%s\n' "$line" >> "$RESULTS/resumen.txt"; fi
}

# Comprobaciones en Python leídas por stdin (heredoc). El script recibe la carpeta
# de resultados y los argumentos; imprime "OK …"/"FALLO …" y sale con el número
# de fallos, que se suman a los del escenario.
run_checks() {
  local out status
  set +e
  out=$(PYTHONPATH=experiments/tools "$PY" - "$RESULTS" "$@")
  status=$?
  set -e
  printf '%s\n' "$out" | tee -a "$RESULTS/resumen.txt"
  FAILURES=$((FAILURES + status))
}

finish() {
  wait_followers
  verify_evidence
  if ((FAILURES)); then
    log "Resultado: $FAILURES comprobación(es) fallida(s)"
    exit 1
  fi
  log "Resultado: todas las comprobaciones correctas"
}

register() {  # id archivo-del-bot
  local status
  status=$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/octet-stream' \
    -H "Idempotency-Key: scenario-$1-$(sha256sum "$2" | cut -c1-16)" \
    --data-binary "@$2" \
    "$API/api/v1/competitors?name=$1&filename=bot.py&competitor_id=$1")
  [[ "$status" == 201 ]] || { log "No se pudo registrar $1 (HTTP $status)"; exit 2; }
}

create() {  # id formato participante... (crea y deja un cliente escuchando: I6)
  local id="$1" format="$2" ids status
  shift 2
  ids=$(printf '"%s",' "$@"); ids="${ids%,}"
  status=$("$PY" experiments/tools/load.py create "$API" "$RESULTS" \
    "{\"tournament_id\":\"$id\",\"format\":\"$format\",\"competitor_ids\":[$ids],\"initial_piles\":$PILES,\"first_player\":0,\"seed\":42}")
  [[ "$status" == 202 ]] || { log "No se pudo crear $id (HTTP $status)"; exit 2; }
  "$PY" experiments/tools/load.py follow "$API" "$RESULTS" "$id" &
  FOLLOWERS+=($!)
}

wait_followers() {  # cada cliente termina cuando su torneo es terminal; une client.jsonl
  local pid deadline=$((SECONDS + 60))
  ((${#FOLLOWERS[@]})) || return 0
  for pid in "${FOLLOWERS[@]}"; do
    while kill -0 "$pid" 2>/dev/null && ((SECONDS < deadline)); do sleep 1; done
    if kill -0 "$pid" 2>/dev/null; then
      log "Aviso: el cliente $pid seguía escuchando a los 60 s; se detiene"
      kill "$pid" 2>/dev/null || true
    fi
  done
  FOLLOWERS=()
  cat "$RESULTS"/client-*.jsonl > "$RESULTS/client.jsonl"
}

state() { curl -s "$API/api/v1/tournaments/$1" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["state"])'; }

wait_terminal() {  # id segundos
  local deadline=$((SECONDS + $2)) s
  while ((SECONDS < deadline)); do
    s=$(state "$1")
    [[ "$s" != running ]] && { echo "$s"; return 0; }
    sleep 1
  done
  echo running
}

wait_event() {  # torneo tipo segundos → imprime el evento (JSON) o nada
  "$PY" - "$API" "$1" "$2" "$3" <<'EOF'
import json, sys, time, urllib.request
api, tournament, kind, seconds = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
deadline = time.monotonic() + seconds
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(f"{api}/api/v1/tournaments/{tournament}/events", timeout=2) as r:
            for raw in r:
                line = raw.decode()
                if line.startswith("data:"):
                    event = json.loads(line[5:])
                    if event["event_type"] == kind:
                        print(json.dumps(event))
                        sys.exit(0)
    except OSError:
        pass  # El flujo de un torneo en curso no se cierra: se vuelve a leer.
    time.sleep(0.2)
EOF
}

field() { "$PY" -c "import json,sys; print(json.loads(sys.argv[1])[sys.argv[2]])" "$1" "$2"; }

sample_workers() {  # etiqueta → añade una muestra con hora a workers.log
  printf '%s %s %s\n' "$(date +%H:%M:%S)" "$1" "$(curl -s --max-time 10 "$API/api/v1/workers")" \
    >> "$RESULTS/workers.log"
}

dump() {  # torneo → guarda torneo, todas las partidas y el historial completo
  "$PY" experiments/tools/load.py dump "$API" "$1" "$RESULTS"
}

verify_evidence() {  # tm verify sobre todo lo guardado; informe en verify.json
  local status
  set +e
  PYTHONPATH=src PYTHONIOENCODING=utf-8 "$PY" -m tournament_management verify \
    --evidence "$RESULTS" > "$RESULTS/verify.json"
  status=$?
  set -e
  if ((status)); then
    log "FALLO tm verify: invariantes violados o evidencia incompleta (verify.json)"
    FAILURES=$((FAILURES + 1))
  else
    log "OK    tm verify: sin violaciones (verify.json; I6 solo con client.jsonl)"
  fi
}

# --- Acciones sobre el clúster: Docker o local (deploy/local/local-cluster.sh) ---
# Se detecta solo: Docker si el contenedor tm-coordinator está en marcha; si no,
# local. TM_SCENARIO_MODE=docker|local lo fuerza.
MODE="${TM_SCENARIO_MODE:-}"
if [[ -z "$MODE" ]]; then
  if [[ "$(docker container inspect --format '{{.State.Running}}' tm-coordinator 2>/dev/null)" == true ]]; then
    MODE=docker
  else
    MODE=local
  fi
fi
[[ "$MODE" == docker || "$MODE" == local ]] || { echo "TM_SCENARIO_MODE debe ser docker o local" >&2; exit 2; }
LOCAL_CLUSTER="bash deploy/local/local-cluster.sh"
LOCAL_HOME="${TM_LOCAL_HOME:-$HOME/.local/share/tournament-management}"
LOCAL_DB="postgresql:///tournament_management?host=$LOCAL_HOME/run&port=${TM_LOCAL_PG_PORT:-5433}&user=tm"

coordinator_freeze() {  
  if [[ $MODE == docker ]]; then
    MSYS_NO_PATHCONV=1 docker exec tm-coordinator python -c '
import os, signal
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    if b"serve" in argv and any(a.endswith(b"/tm") for a in argv):
        os.kill(int(pid), signal.SIGSTOP)'
  else
    $LOCAL_CLUSTER pause coordinator >/dev/null
  fi
}
coordinator_kill() {
  if [[ $MODE == docker ]]; then docker kill --signal KILL tm-coordinator >/dev/null; else $LOCAL_CLUSTER kill coordinator >/dev/null; fi
}
coordinator_restore() {  # arranca el coordinador y espera /ready 200; imprime los segundos
  local start=$SECONDS
  if [[ $MODE == docker ]]; then docker start tm-coordinator >/dev/null; else $LOCAL_CLUSTER restore coordinator >/dev/null; fi
  while ((SECONDS - start < 180)); do
    curl -sf --max-time 5 "$API/ready" >/dev/null && { echo $((SECONDS - start)); return 0; }
    sleep 1
  done
  log "Aviso: el coordinador no quedó listo en 180 s"; echo -1
}
db_scalar() {  
  if [[ $MODE == docker ]]; then
    MSYS_NO_PATHCONV=1 docker exec tm-coordinator psql -h /run/postgresql -U tm \
      -d tournament_management -Atc "$1"
  else
    "$(ls -d /usr/lib/postgresql/*/bin | sort -V | tail -1)/psql" "$LOCAL_DB" -Atc "$1"
  fi
}
