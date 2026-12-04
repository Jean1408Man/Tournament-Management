#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
# Validar todos los objetivos antes de detener cualquiera. tm-coordinator,
# tm-head, los workers y tm-postgres solo pueden quedar de versiones anteriores.
targets=()
mapfile -t workers < <(docker ps -a --filter "label=$TM_LABEL_KEY=$TM_LABEL_VALUE" \
  --format '{{.Names}}' | grep -E '^tm-worker-[0-9]+$' | sort -t- -k3,3nr || true)
for name in "${TM_CONTAINERS[@]}" tm-coordinator "${workers[@]}" tm-head tm-postgres; do
  if docker container inspect "$name" >/dev/null 2>&1; then
    owned_container "$name"
    targets+=("$name")
  fi
done
for name in "${targets[@]}"; do
  docker stop --timeout 20 "$name"
  docker container rm "$name"
done
printf 'Contenedores retirados. Los volúmenes de cada coordinador (tm-state-N, tm-postgres-data-N, tm-artifacts-N) y tm-net se conservan para el próximo arranque.\n'
