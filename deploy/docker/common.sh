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
    if [[ "$line" =~ ^(TM_IMAGE|TM_API_BASE_PORT|TM_START_TIMEOUT|TM_ARTIFACT_MAX_BYTES|TM_MAX_RUNNING_ATTEMPTS|TM_MAX_ACTIVE_TOURNAMENTS|TM_WORKER_DELAY_MS)=(.*)$ ]]; then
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
# El coordinador usa la variante con su base local (L2); TM_IMAGE sin sufijo
# queda para el worker de la etapa 3.
TM_COORDINATOR_IMAGE="${TM_IMAGE}-coordinator"
TM_LABEL_KEY="org.tournament-management.project"
TM_LABEL_VALUE="tournament-management"
TM_CONTAINERS=(tm-coordinator-1 tm-coordinator-2 tm-coordinator-3)
# El coordinador N publica su API en 127.0.0.1:(TM_API_BASE_PORT + N): 8001 a 8003.
TM_API_BASE_PORT="${TM_API_BASE_PORT:-8000}"
TM_START_TIMEOUT="${TM_START_TIMEOUT:-180}"
TM_ARTIFACT_MAX_BYTES="${TM_ARTIFACT_MAX_BYTES:-1048576}"
# Espera de laboratorio antes de cada partida (0 = ninguna, máx. 60 s); sin
# workers, la aplica el backend local del coordinador.
TM_WORKER_DELAY_MS="${TM_WORKER_DELAY_MS:-0}"
if [[ ! "$TM_WORKER_DELAY_MS" =~ ^[0-9]+$ ]] || ((10#$TM_WORKER_DELAY_MS > 60000)); then
  printf 'TM_WORKER_DELAY_MS debe ser un entero entre 0 y 60000.\n' >&2
  exit 1
fi

TM_RUN_BASE=(--detach --pull never --init --network tm-net --label "$TM_LABEL_KEY=$TM_LABEL_VALUE"
             --stop-timeout 20 --log-opt max-size=10m --log-opt max-file=3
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
