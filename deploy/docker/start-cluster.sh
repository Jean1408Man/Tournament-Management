#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
command -v timeout >/dev/null || die "Se requiere timeout (GNU coreutils)."
[[ "$TM_ARTIFACT_MAX_BYTES" =~ ^[1-9][0-9]*$ ]] || die "TM_ARTIFACT_MAX_BYTES debe ser positivo."
[[ "$TM_START_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || die "TM_START_TIMEOUT debe ser positivo."
[[ "$TM_API_BASE_PORT" =~ ^[1-9][0-9]*$ ]] && ((TM_API_BASE_PORT + ${#TM_CONTAINERS[@]} <= 65535)) ||
  die "TM_API_BASE_PORT debe ser un puerto válido."
[[ "$TM_WORKERS" =~ ^[0-9]+$ && "$TM_WORKER_SLOTS" =~ ^[1-9][0-9]*$ ]] ||
  die "TM_WORKERS debe ser un entero y TM_WORKER_SLOTS positivo."
for key in TM_WORKER_TOKEN TM_COORDINATOR_TOKEN; do
  if [[ -z "${!key:-}" ]]; then
    printf -v "$key" '%s' "$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
  fi
  [[ "${!key}" =~ ^[A-Za-z0-9]{16,}$ ]] || die "$key debe tener al menos 16 letras o números."
done
coordinator_image_id="$(docker image inspect --format '{{.Id}}' "$TM_COORDINATOR_IMAGE")" ||
  die "Imagen del coordinador ausente. Ejecuta bash deploy/docker/build-image.sh."
worker_image_id="$(docker image inspect --format '{{.Id}}' "$TM_WORKER_IMAGE")" ||
  die "Imagen del worker ausente. Ejecuta bash deploy/docker/build-image.sh."
for name in "${TM_CONTAINERS[@]}"; do
  if docker container inspect "$name" >/dev/null 2>&1; then
    die "Ya existe $name. Revisa el clúster y usa stop-cluster.sh antes de recrearlo."
  fi
done
for ((i = 1; i <= TM_WORKERS; i++)); do
  if docker container inspect "tm-worker-$i" >/dev/null 2>&1; then
    die "Ya existe tm-worker-$i. Usa stop-cluster.sh antes de recrearlo."
  fi
done
for name in tm-coordinator tm-head tm-postgres; do
  if docker container inspect "$name" >/dev/null 2>&1; then
    die "Queda $name de una versión anterior. Retíralo con stop-cluster.sh."
  fi
done
if docker network inspect tm-net >/dev/null 2>&1; then
  owned network tm-net
  [[ "$(docker network inspect --format '{{.Driver}}' tm-net)" == bridge ]] ||
    die "tm-net debe ser bridge."
else
  docker network create --driver bridge --label "$TM_LABEL_KEY=$TM_LABEL_VALUE" tm-net
fi
for ((i = 1; i <= ${#TM_CONTAINERS[@]}; i++)); do
  for volume in "tm-state-$i" "tm-postgres-data-$i"; do
    if docker volume inspect "$volume" >/dev/null 2>&1; then
      owned volume "$volume"
    else
      docker volume create --label "$TM_LABEL_KEY=$TM_LABEL_VALUE" "$volume"
    fi
  done
done

trap 'status=$?; printf "Arranque falló (código %s), línea %s: %s\n" "$status" "$LINENO" "$BASH_COMMAND" >&2; diagnostics; exit "$status"' ERR

# Límites de carga: solo se pasan si se definen (si no, los de la aplicación).
limits=()
for key in TM_MAX_RUNNING_ATTEMPTS TM_MAX_ACTIVE_TOURNAMENTS; do
  if [[ -n "${!key:-}" ]]; then limits+=(--env "$key=${!key}"); fi
done
members=""
for ((i = 1; i <= ${#TM_CONTAINERS[@]}; i++)); do
  members+="${members:+,}c$i=http://tm-coordinator-$i:8000"
done
# Todos se lanzan seguidos: un miembro vacío que llega después de la primera
# elección se niega a unirse. PostgreSQL corre dentro de cada coordinador, solo
# por socket y sin puerto: la imagen fija TM_DATABASE_URL y la ruta de datos.
# 2 CPU (si Docker las ve) y 2 GiB porque la base comparte el contenedor con la API. Cada
# coordinador publica su puerto: cualquiera atiende y reenvía al líder. Los bots
# viven en la base replicada, así que no hay volumen de artefactos.
for ((i = 1; i <= ${#TM_CONTAINERS[@]}; i++)); do
  docker run "${TM_RUN_BASE[@]}" "${limits[@]}" \
    --publish "127.0.0.1:$((TM_API_BASE_PORT + i)):8000" \
    --stop-timeout 20 --name "tm-coordinator-$i" --hostname "tm-coordinator-$i" --cpus "$(cpu_limit "${TM_COORDINATOR_CPUS:-2}")" --memory 2g \
    --mount "source=tm-state-$i,target=/var/lib/tm" \
    --mount "source=tm-postgres-data-$i,target=/var/lib/postgresql/data" \
    --env TM_HTTP_HOST=0.0.0.0 --env "TM_NODE_ID=c$i" --env "TM_RAFT_MEMBERS=$members" \
    --env "TM_COORDINATOR_TOKEN=$TM_COORDINATOR_TOKEN" \
    --env "TM_WORKER_TOKEN=$TM_WORKER_TOKEN" \
    "$coordinator_image_id" coordinator
done
for name in "${TM_CONTAINERS[@]}"; do
  wait_for "API de $name" docker exec "$name" python -c \
    'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=2).read()'
done
wait_for "líder de Raft" docker exec tm-coordinator-1 python -c 'import json, sys, urllib.request
s = json.load(urllib.request.urlopen("http://127.0.0.1:8000/internal/raft/status", timeout=2))
sys.exit(0 if s["leader_id"] else 1)'
# Workers: sin base ni volumen. Piden partidas al líder por la lista de coordinadores
# y, con SIGTERM, se retiran terminando lo que juegan (de ahí el plazo largo de stop).
for ((i = 1; i <= TM_WORKERS; i++)); do
  run_worker "$i" "$worker_image_id"
done
if ((TM_WORKERS > 0)); then
  wait_for "workers disponibles" docker exec tm-coordinator-1 python -c 'import json, sys, urllib.request
w = json.load(urllib.request.urlopen("http://127.0.0.1:8000/api/v1/workers", timeout=4))
sys.exit(0 if len([x for x in w if x["status"] == "available"]) >= '"$TM_WORKERS"' else 1)'
fi
bash "$TM_SCRIPT_DIR/cluster-status.sh"
