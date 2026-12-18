#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
# Validar todos los objetivos antes de detener cualquiera. tm-coordinator,
# tm-head, los workers y tm-postgres solo pueden quedar de versiones anteriores.
# --volumes borra también los volúmenes de los coordinadores: es la única forma de
# empezar con nodos vacíos (cambio de 3 a 5 coordinadores, o clúster nuevo). Los
# datos y los torneos se pierden.
remove_volumes=0
[[ "${1:-}" == --volumes ]] && remove_volumes=1
targets=()
mapfile -t workers < <(docker ps -a --filter "label=$TM_LABEL_KEY=$TM_LABEL_VALUE" \
  --format '{{.Names}}' | grep -E '^tm-worker-[0-9]+$' | sort -t- -k3,3nr || true)
# Los workers primero: así entregan lo que juegan antes de que caigan los coordinadores.
for name in "${workers[@]}" "${TM_CONTAINERS[@]}" tm-coordinator tm-head tm-postgres; do
  if docker container inspect "$name" >/dev/null 2>&1; then
    owned_container "$name"
    targets+=("$name")
  fi
done
for name in "${targets[@]}"; do
  timeout_s=20
  [[ "$name" == tm-worker-* ]] && timeout_s="$TM_WORKER_STOP_TIMEOUT"
  docker stop --timeout "$timeout_s" "$name"
  docker container rm "$name"
done
if ((remove_volumes)); then
  mapfile -t volumes < <(docker volume ls --filter "label=$TM_LABEL_KEY=$TM_LABEL_VALUE" \
    --format '{{.Name}}' | grep -E '^tm-(state|postgres-data)-[0-9]+$' || true)
  for volume in "${volumes[@]}"; do
    owned volume "$volume"
    docker volume rm "$volume" >/dev/null
    printf 'Volumen %s borrado.\n' "$volume"
  done
fi
((remove_volumes)) || printf 'Los volúmenes de cada coordinador (tm-state-N, tm-postgres-data-N) y tm-net se conservan para el próximo arranque.\n'
printf 'Contenedores retirados.\n'
