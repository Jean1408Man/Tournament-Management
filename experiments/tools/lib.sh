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
PILES="${TM_SCENARIO_PILES:-[10,10,10]}"

# Modo del clúster: Docker o local (deploy/local/local-cluster.sh).
COORDINATOR="${TM_COORDINATOR:-tm-coordinator-1}"
MODE="${TM_SCENARIO_MODE:-}"
if [[ -z "$MODE" ]]; then
  if [[ "$(docker container inspect --format '{{.State.Running}}' "$COORDINATOR" 2>/dev/null)" == true ]]; then
    MODE=docker
  else
    MODE=local
  fi
fi
[[ "$MODE" == docker || "$MODE" == local ]] || { echo "TM_SCENARIO_MODE debe ser docker o local" >&2; exit 2; }
LOCAL_CLUSTER="bash deploy/local/local-cluster.sh"
LOCAL_HOME="${TM_LOCAL_HOME:-$HOME/.local/share/tournament-management}"
# Coordinadores del clúster: tm-coordinator-N (Docker) o coordinator-N (local).
if [[ $MODE == docker ]]; then
  NODES=$(docker ps -a --format '{{.Names}}' 2>/dev/null | grep -cE '^tm-coordinator-[0-9]+$' || true)
else
  NODES=$(ls "$LOCAL_HOME/run" 2>/dev/null | grep -cE '^coordinator-[0-9]+\.pid$' || true)
fi
((NODES > 0)) || NODES=${TM_COORDINATOR_COUNT:-3}
node_name() { if [[ $MODE == docker ]]; then echo "tm-coordinator-$1"; else echo "coordinator-$1"; fi; }

# Direcciones de la API separadas por comas. En Docker cada coordinador publica
# la suya (deploy/docker/start-cluster.sh); en local hay un solo coordinador.
if [[ $MODE == docker ]]; then
  base="${TM_API_BASE_PORT:-8000}"
  # Un coordinador por contenedor tm-coordinator-N en marcha (3 o 5): puerto base + N.
  default_api=""
  for _name in $(docker ps -a --format '{{.Names}}' 2>/dev/null | grep -E '^tm-coordinator-[0-9]+$' | sort -V); do
    default_api+="${default_api:+,}http://127.0.0.1:$((base + ${_name##*-}))"
  done
  API="${TM_API:-${default_api:-http://127.0.0.1:$((base + 1))}}"
else
  # El coordinador N del modo local también sirve en base + N.
  base="${TM_API_BASE_PORT:-8000}" default_api=""
  for ((_n = 1; _n <= NODES; _n++)); do default_api+="${default_api:+,}http://127.0.0.1:$((base + _n))"; done
  API="${TM_API:-$default_api}"
fi
BASE_PORT="${TM_API_BASE_PORT:-8000}"
IFS=, read -r -a APIS <<< "$API"
CLIENT_RETRY_S="${TM_CLIENT_RETRY_S:-30}"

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
  [[ "$(api --code /ready)" == 200 ]] || { log "Ningún coordinador está listo en $API"; exit 2; }
  "$PY" "$TOOLS_DIR/meta.py" "$RESULTS" "$MODE" "$COMMAND" || log "Aviso: meta.json incompleto"
}

# Petición a la API por la lista de direcciones: empieza por la última que
# respondió y pasa a la siguiente si no hay conexión o recibe un 503. Repite la
# misma petición, con la misma Idempotency-Key, hasta TM_CLIENT_RETRY_S segundos.
# Imprime el cuerpo, o con --code solo el código HTTP (000: sin conexión).
# Uso: api [--code] RUTA [opciones de curl]
api() {
  local want=body code=000 body last i k n=${#APIS[@]} deadline=$((SECONDS + CLIENT_RETRY_S))
  if [[ "$1" == --code ]]; then want=code; shift; fi
  body=$(mktemp)
  while :; do
    last=$(cat "$RESULTS/api-last.txt" 2>/dev/null || echo 0)
    for ((k = 0; k < n; k++)); do
      i=$(((last + k) % n))
      code=$(curl -s -o "$body" -w '%{http_code}' --connect-timeout 3 --max-time 30 \
        "${@:2}" "${APIS[i]}$1") || code=000
      if [[ "$code" != 000 && "$code" != 503 ]]; then
        [[ -z "$RESULTS" ]] || echo "$i" > "$RESULTS/api-last.txt"
        break 2
      fi
    done
    ((SECONDS < deadline)) || break
    sleep 1
  done
  if [[ $want == code ]]; then echo "$code"; else cat "$body"; fi
  rm -f "$body"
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

# Guarda los logs de todos los nodos (Docker) antes de que se borre ningún contenedor:
# el servicio de cada coordinador y cada worker, sin las líneas de acceso HTTP, que son
# el 80 % del ruido. Los logs de PostgreSQL de cada coordinador van aparte.
save_node_logs() {
  [[ $MODE == docker ]] || return 0
  local name
  mkdir -p "$RESULTS/logs"
  for name in $(docker ps -a --format '{{.Names}}' | grep -E '^tm-(coordinator|worker)-[0-9]+$' | sort -V); do
    docker logs "$name" 2>&1 | grep '^{' | grep -v 'uvicorn.access' > "$RESULTS/logs/$name.log" || true
    docker logs "$name" 2>&1 | grep -v '^{' > "$RESULTS/logs/$name.stderr.log" || true
  done
  local status deadline
  for n in $(seq 1 "$NODES"); do
    # Un coordinador recién reiniciado puede estar arrancando: se le dan hasta 60 s.
    deadline=$((SECONDS + 60))
    while :; do
      status=$(curl -s --max-time 3 "http://127.0.0.1:$((BASE_PORT + n))/internal/raft/status" || true)
      [[ -n "$status" ]] || ((SECONDS >= deadline)) && break
      sleep 1
    done
    printf 'c%s %s\n' "$n" "${status:-sin respuesta}" >> "$RESULTS/raft-status-final.txt"
  done
}

check_consensus() {  # revisión de los registros de Raft de todos los coordinadores
  [[ $MODE == docker ]] || return 0
  local out status
  set +e
  out=$("$PY" "$TOOLS_DIR/raft_check.py" "$RESULTS")
  status=$?
  set -e
  printf '%s\n' "$out" | tee -a "$RESULTS/resumen.txt"
  FAILURES=$((FAILURES + status))
}

finish() {
  wait_followers
  record_recovery
  save_node_logs
  check_consensus
  verify_evidence
  if ((FAILURES)); then
    log "Resultado: $FAILURES comprobación(es) fallida(s)"
    exit 1
  fi
  log "Resultado: todas las comprobaciones correctas"
}

# --- Tiempo de recuperación (Fase 3) ---
# mark_fault anota la hora exacta de un fallo provocado (reloj de esta máquina,
# el mismo que usa el cliente en client.jsonl); finish calcula con load.py
# recovery cuánto tardó el cliente en recibir el siguiente evento, el siguiente
# result.accepted y el siguiente 202 (recovery.json).
mark_fault() {  # etiqueta...
  printf '%s %s\n' "$("$PY" -c 'import time; print(time.time())')" "$*" >> "$RESULTS/faults.txt"
}
record_recovery() {
  [[ -f "$RESULTS/faults.txt" ]] || return 0
  log "INFO  recuperación: $("$PY" experiments/tools/load.py recovery "$RESULTS")"
}

# Lista de direcciones con el líder de Raft primero (las medidas hablan con el
# líder). Sin Raft (Fase 1) o sin líder visible, la lista tal cual.
leader_first() {
  local n lead rest="" address
  for ((n = 1; n <= NODES; n++)); do
    if [[ "$(raft_role_of "$n")" == leader ]]; then
      lead="http://127.0.0.1:$((BASE_PORT + n))"
      for address in "${APIS[@]}"; do [[ $address == "$lead" ]] || rest+=",$address"; done
      echo "$lead$rest"
      return 0
    fi
  done
  echo "$API"
}

# --- Red degradada con tc netem (F3, F4) ---
# Retrasa o pierde los paquetes que SALEN de un contenedor (necesita iproute2 en
# la imagen y --cap-add NET_ADMIN, ver deploy/docker/common.sh). Cada contenedor
# degradado queda en netem.txt para que net_restore_all lo deje como estaba.
net_degrade() {  # contenedor regla-netem... (p. ej. delay 300ms 50ms, o loss 20%)
  MSYS_NO_PATHCONV=1 docker exec --user root "$1" tc qdisc replace dev eth0 root netem "${@:2}"
  echo "$1" >> "$RESULTS/netem.txt"
}
net_restore() {  # contenedor
  MSYS_NO_PATHCONV=1 docker exec --user root "$1" tc qdisc del dev eth0 root 2>/dev/null || true
}
net_restore_all() {
  local name
  [[ -f "$RESULTS/netem.txt" ]] || return 0
  for name in $(sort -u "$RESULTS/netem.txt"); do net_restore "$name"; done
}

# --- Mensajes de worker inyectados (F21) ---
worker_incarnation() {  # worker → su encarnación actual, según su propio registro
  docker logs "$1" 2>&1 | grep -oE 'encarnación [0-9a-f]{32}\)' | tail -1 | grep -oE '[0-9a-f]{32}'
}
worker_token() {  # token de workers, leído del entorno de un worker en marcha
  docker container inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" |
    sed -n 's/^TM_WORKER_TOKEN=//p' | head -1
}
worker_post() {  # número-de-coordinador ruta cuerpo [token] → "código cuerpo"
  local token="${4:-$(worker_token "$(docker ps --format '{{.Names}}' | grep -m1 -E '^tm-worker-[0-9]+$')")}"
  curl -s -o "$RESULTS/worker-post.json" -w '%{http_code}' --max-time 30 -X POST \
    -H 'Content-Type: application/json' -H "Authorization: Bearer $token" --data "$3" \
    "http://127.0.0.1:$((BASE_PORT + $1))/internal/workers/$2" || printf '000'
  printf ' %s\n' "$(cat "$RESULTS/worker-post.json" 2>/dev/null)"
}

register() {  # id archivo-del-bot
  local status
  status=$(api --code "/api/v1/competitors?name=$1&filename=bot.py&competitor_id=$1" \
    -H 'Content-Type: application/octet-stream' \
    -H "Idempotency-Key: scenario-$1-$(sha256sum "$2" | cut -c1-16)" \
    --data-binary "@$2")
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

state() { api "/api/v1/tournaments/$1" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["state"])'; }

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
import http.client, json, sys, time, urllib.request
apis, tournament, kind = sys.argv[1].split(","), sys.argv[2], sys.argv[3]
deadline, n = time.monotonic() + float(sys.argv[4]), 0
while time.monotonic() < deadline:
    try:
        url = f"{apis[n % len(apis)]}/api/v1/tournaments/{tournament}/events"
        with urllib.request.urlopen(url, timeout=2) as r:
            for raw in r:
                line = raw.decode()
                if line.startswith("data:"):
                    event = json.loads(line[5:])
                    if event.get("event_type") == kind:
                        print(json.dumps(event))
                        sys.exit(0)
    except (OSError, http.client.HTTPException):
        n += 1  # Sin conexión, 503 o flujo cortado: siguiente dirección.
    # El flujo de un torneo en curso no se cierra: se vuelve a leer.
    time.sleep(0.2)
EOF
}

field() { "$PY" -c "import json,sys; print(json.loads(sys.argv[1])[sys.argv[2]])" "$1" "$2"; }

sample_workers() {  # etiqueta → añade una muestra con hora a workers.log
  printf '%s %s %s\n' "$(date +%H:%M:%S)" "$1" "$(api /api/v1/workers --max-time 10)" \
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

# --- Acciones sobre el coordinador: use_leader elige el líder actual ---
# El rol sale de /internal/raft/status (sin token), publicado en cada coordinador.
raft_role_of() {  # número → rol (vacío si no responde)
  curl -s --max-time 2 "http://127.0.0.1:$((BASE_PORT + $1))/internal/raft/status" |
    "$PY" -c 'import json, sys; print(json.load(sys.stdin)["role"])' 2>/dev/null || true
}
node_number() { echo "${1##*-}"; }
use_leader() {  # COORDINATOR pasa a ser el coordinador que es líder ahora
  local n deadline=$((SECONDS + 30))
  while ((SECONDS < deadline)); do
    for ((n = 1; n <= NODES; n++)); do
      if [[ "$(raft_role_of "$n")" == leader ]]; then
        COORDINATOR="$(node_name "$n")"
        return 0
      fi
    done
    sleep 1
  done
  log "No hay líder de Raft en 30 s"; exit 2
}
use_follower() {  # COORDINATOR pasa a ser un seguidor (el que tenga el número menor)
  local n
  for ((n = 1; n <= NODES; n++)); do
    if [[ "$(raft_role_of "$n")" == follower ]]; then COORDINATOR="$(node_name "$n")"; return 0; fi
  done
  log "No hay seguidor en marcha"; exit 2
}
own_ready() {  # /ready del propio COORDINATOR
  curl -sf --max-time 5 "http://127.0.0.1:$((BASE_PORT + $(node_number "$COORDINATOR")))/ready"
}
coordinator_freeze() {
  if [[ $MODE == docker ]]; then
    MSYS_NO_PATHCONV=1 docker exec "$COORDINATOR" python -c '
import os, signal
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    if b"serve" in argv and any(a.endswith(b"/tm") for a in argv):
        os.kill(int(pid), signal.SIGSTOP)'
  else
    $LOCAL_CLUSTER pause "$COORDINATOR" >/dev/null
  fi
}
coordinator_kill() {
  if [[ $MODE == docker ]]; then docker kill --signal KILL "$COORDINATOR" >/dev/null; else $LOCAL_CLUSTER kill "$COORDINATOR" >/dev/null; fi
}
coordinator_restore() {  # arranca el coordinador y espera /ready 200; imprime los segundos
  local start=$SECONDS
  if [[ $MODE == docker ]]; then docker start "$COORDINATOR" >/dev/null; else $LOCAL_CLUSTER restore "$COORDINATOR" >/dev/null; fi
  while ((SECONDS - start < 180)); do
    own_ready >/dev/null 2>&1 && { echo $((SECONDS - start)); return 0; }
    sleep 1
  done
  log "Aviso: el coordinador no quedó listo en 180 s"; echo -1
}
db_scalar() {  # SQL sobre la base del COORDINATOR actual
  if [[ $MODE == docker ]]; then
    MSYS_NO_PATHCONV=1 docker exec "$COORDINATOR" psql -h /run/postgresql -U tm \
      -d tournament_management -Atc "$1"
  else
    "$(ls -d /usr/lib/postgresql/*/bin | sort -V | tail -1)/psql" \
      "postgresql:///tournament_management?host=$LOCAL_HOME/run/pg-$(node_number "$COORDINATOR")&port=${TM_LOCAL_PG_PORT:-5433}&user=tm" \
      -Atc "$1"
  fi
}
