#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
for name in "${TM_CONTAINERS[@]}"; do
  owned_container "$name"
  [[ "$(docker container inspect --format '{{.State.Running}}' "$name")" == true ]] ||
    die "$name no está ejecutándose."
  docker container inspect --format \
    '{{.Name}} image={{.Image}} memory={{.HostConfig.Memory}} cpus={{.HostConfig.NanoCpus}}' \
    "$name"
  # Cada base es local a su coordinador: responde por socket y no escucha en la red.
  docker exec "$name" pg_isready -h /run/postgresql -U tm -d tournament_management
  listen="$(docker exec "$name" psql -h /run/postgresql -U tm -d tournament_management \
    -Atc 'SHOW listen_addresses')"
  [[ -z "$listen" ]] || die "PostgreSQL de $name escucha en la red ($listen): debe atender solo por socket."
  docker exec "$name" tm migrate
done
docker exec tm-coordinator-1 tm doctor --http-host 0.0.0.0
printf 'Raft:\n'
for name in "${TM_CONTAINERS[@]}"; do
  printf '  %s: %s\n' "$name" "$(raft_status "$name")"
done
printf 'Infraestructura comprobada. La API publicada es la de tm-coordinator-1; las partidas se juegan en el coordinador que recibe el torneo.\n'
