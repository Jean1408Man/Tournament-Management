#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
owned_container tm-coordinator
[[ "$(docker container inspect --format '{{.State.Running}}' tm-coordinator)" == true ]] ||
  die "tm-coordinator no está ejecutándose."
docker container inspect --format \
  '{{.Name}} image={{.Image}} memory={{.HostConfig.Memory}} cpus={{.HostConfig.NanoCpus}}' \
  tm-coordinator
# La base es local al coordinador: responde por socket y no escucha en la red.
docker exec tm-coordinator pg_isready -h /run/postgresql -U tm -d tournament_management
listen="$(docker exec tm-coordinator psql -h /run/postgresql -U tm -d tournament_management \
  -Atc 'SHOW listen_addresses')"
[[ -z "$listen" ]] || die "PostgreSQL escucha en la red ($listen): debe atender solo por socket."
docker exec tm-coordinator tm migrate
docker exec tm-coordinator tm doctor --http-host 0.0.0.0
printf 'Infraestructura comprobada. /ready debe dar 200 con la base local del coordinador migrada; las partidas se juegan en el coordinador.\n'
