#!/usr/bin/env bash
# Biblioteca compartida; no inicia servicios al cargarla.
set -euo pipefail

TM_SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
TM_PROJECT_DIR="$(cd -- "$TM_SCRIPT_DIR/../.." && pwd)"
# Leer solo datos, sin ejecutar el archivo como código shell. El entorno prevalece.
TM_ENV_FILE="${TM_ENV_FILE:-$TM_PROJECT_DIR/.env}"
if [[ -f "$TM_ENV_FILE" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    if [[ "$line" =~ ^(TM_IMAGE|TM_COORDINATOR_COUNT|TM_COORDINATOR_CPUS|TM_WORKER_CPUS|TM_WORKERS|TM_WORKER_SLOTS|TM_WORKER_MEMORY|TM_API_BASE_PORT|TM_START_TIMEOUT|TM_ARTIFACT_MAX_BYTES|TM_MAX_RUNNING_ATTEMPTS|TM_MAX_ACTIVE_TOURNAMENTS|TM_WORKER_DELAY_MS)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      value="${BASH_REMATCH[2]}"
      if [[ ! -v "$key" ]]; then
        printf -v "$key" '%s' "$value"
        export "$key"
      fi
    fi
  done < "$TM_ENV_FILE"
fi
TM_IMAGE="${TM_IMAGE:-tournament-management:step-1.5}"
# El coordinador usa la variante con su base local (L2); el worker, sin base,
# la imagen -worker.
TM_COORDINATOR_IMAGE="${TM_IMAGE}-coordinator"
TM_WORKER_IMAGE="${TM_IMAGE}-worker"
TM_LABEL_KEY="org.tournament-management.project"
TM_LABEL_VALUE="tournament-management"
# Grupo Raft fijo: 3 coordinadores (tolera 1 caída) o 5 (tolera 2). Cambiar de uno
# a otro exige volúmenes nuevos: stop-cluster.sh --volumes.
# Sin variable, el tamaño del clúster ya creado (stop, status, coordinator.sh, worker.sh);
# si no hay ninguno, 3.
if [[ -z "${TM_COORDINATOR_COUNT:-}" ]]; then
  TM_COORDINATOR_COUNT="$(docker ps -a --format '{{.Names}}' 2>/dev/null |
    grep -cE '^tm-coordinator-[0-9]+$' || true)"
  [[ "$TM_COORDINATOR_COUNT" =~ ^[35]$ ]] || TM_COORDINATOR_COUNT=3
fi
[[ "$TM_COORDINATOR_COUNT" =~ ^(3|5)$ ]] || {
  printf 'TM_COORDINATOR_COUNT debe ser 3 o 5.\n' >&2
  exit 1
}
TM_CONTAINERS=()
for ((_i = 1; _i <= TM_COORDINATOR_COUNT; _i++)); do TM_CONTAINERS+=("tm-coordinator-$_i"); done
# El coordinador N publica su API en 127.0.0.1:(TM_API_BASE_PORT + N): 8001 a 8003.
TM_API_BASE_PORT="${TM_API_BASE_PORT:-8000}"
TM_START_TIMEOUT="${TM_START_TIMEOUT:-180}"
TM_ARTIFACT_MAX_BYTES="${TM_ARTIFACT_MAX_BYTES:-1048576}"
# Workers que arranca start-cluster.sh y huecos (partidas a la vez) de cada uno.
TM_WORKERS="${TM_WORKERS:-3}"
TM_WORKER_SLOTS="${TM_WORKER_SLOTS:-1}"
TM_WORKER_MEMORY="${TM_WORKER_MEMORY:-1g}"
# Topes de CPU: 2 por coordinador (la base comparte contenedor con la API) y 1 por
# worker, recortados a las CPU que ve Docker (rechaza un tope mayor). Con varias
# variables se cambian: TM_COORDINATOR_CPUS y TM_WORKER_CPUS.
cpu_limit() {  # deseado -> min(deseado, CPU visibles); sin dato, el deseado
  local want="$1" have
  have="$(docker info --format '{{.NCPU}}' 2>/dev/null || true)"
  if [[ "$have" =~ ^[1-9][0-9]*$ ]] && ((have < want)); then want=$have; fi
  printf '%s' "$want"
}
# Cuánto espera `docker stop` a un worker que se retira: debe cubrir una partida entera.
TM_WORKER_STOP_TIMEOUT="${TM_WORKER_STOP_TIMEOUT:-90}"
# Espera de laboratorio antes de cada partida (0 = ninguna, máx. 60 s); la aplica
# cada worker.
TM_WORKER_DELAY_MS="${TM_WORKER_DELAY_MS:-0}"
if [[ ! "$TM_WORKER_DELAY_MS" =~ ^[0-9]+$ ]] || ((10#$TM_WORKER_DELAY_MS > 60000)); then
  printf 'TM_WORKER_DELAY_MS debe ser un entero entre 0 y 60000.\n' >&2
  exit 1
fi

# NET_ADMIN deja al contenedor cambiar solo su propia red: lo usan los escenarios
# de red (tc netem en experiments/scenarios/network.sh), no el sistema.
TM_RUN_BASE=(--detach --pull never --init --network tm-net --label "$TM_LABEL_KEY=$TM_LABEL_VALUE"
             --cap-add NET_ADMIN --log-opt max-size=10m --log-opt max-file=3
             --env "TM_ARTIFACT_MAX_BYTES=$TM_ARTIFACT_MAX_BYTES")

die() { printf '%s\n' "$*" >&2; exit 1; }

require_docker() {
  command -v docker >/dev/null || die "Docker no está instalado."
  docker info >/dev/null || die "No se puede acceder al daemon Docker."
}

owned() {
  local kind="$1" name="$2" label
  label="$(docker "$kind" inspect --format "{{index .Labels \"$TM_LABEL_KEY\"}}" "$name")"
  [[ "$label" == "$TM_LABEL_VALUE" ]] || die "$name existe pero no pertenece a este proyecto."
}

owned_container() {
  local label
  label="$(docker container inspect --format "{{index .Config.Labels \"$TM_LABEL_KEY\"}}" "$1")"
  [[ "$label" == "$TM_LABEL_VALUE" ]] || die "$1 no pertenece a este proyecto."
}

diagnostics() {
  local name
  for name in "${TM_CONTAINERS[@]}"; do
    if docker container inspect "$name" >/dev/null 2>&1; then
      printf '\n--- %s ---\n' "$name" >&2
      docker logs --tail 40 "$name" >&2 || true
    fi
  done
}

# Estado Raft de un coordinador (consulta interna sin token), en una línea.
raft_status() {
  docker exec "$1" python -c 'import json, urllib.request
s = json.load(urllib.request.urlopen("http://127.0.0.1:8000/internal/raft/status", timeout=2))
print(" ".join(f"{k}={s[k]}" for k in ("node_id", "role", "term", "leader_id", "commit_index", "last_applied")))'
}

wait_for() {
  local description="$1"; shift
  local deadline=$((SECONDS + TM_START_TIMEOUT))
  while ((SECONDS < deadline)); do
    if timeout --kill-after=2 "${TM_TRY_TIMEOUT:-15}" "$@" >/dev/null 2>&1; then
      printf 'Disponible: %s\n' "$description"
      return 0
    fi
    sleep 2
  done
  printf 'Tiempo agotado: %s\n' "$description" >&2
  return 1
}

# Lista de coordinadores como la ven los workers: http://tm-coordinator-1:8000,...
coordinator_urls() {
  local urls="" i
  for ((i = 1; i <= TM_COORDINATOR_COUNT; i++)); do
    urls+="${urls:+,}http://tm-coordinator-$i:8000"
  done
  printf '%s' "$urls"
}

# Arranca un worker (sin base ni volumen). Usa TM_WORKER_TOKEN, ya fijado por quien llama.
run_worker() {  # número imagen
  docker run "${TM_RUN_BASE[@]}" --stop-timeout "$TM_WORKER_STOP_TIMEOUT" \
    --name "tm-worker-$1" --hostname "tm-worker-$1" \
    --cpus "$(cpu_limit "${TM_WORKER_CPUS:-1}")" --memory "$TM_WORKER_MEMORY" \
    --env "TM_WORKER_NAME=tm-worker-$1" --env "TM_WORKER_SLOTS=$TM_WORKER_SLOTS" \
    --env "TM_COORDINATORS=$(coordinator_urls)" --env "TM_WORKER_TOKEN=$TM_WORKER_TOKEN" \
    --env "TM_WORKER_DELAY_MS=$TM_WORKER_DELAY_MS" \
    "$2" worker
}

# Lee una variable del entorno de un contenedor en marcha (para los tokens generados).
container_env() {  # contenedor variable
  docker container inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" |
    sed -n "s/^$2=//p" | head -1
}
