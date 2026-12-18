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
addresses=""
for ((i = 1; i <= ${#TM_CONTAINERS[@]}; i++)); do
  name="${TM_CONTAINERS[i - 1]}"
  address="http://127.0.0.1:$((TM_API_BASE_PORT + i))"
  addresses+="${addresses:+,}$address"
  printf '  %s %s: %s\n' "$name" "$address" "$(raft_status "$name")"
done
printf 'Workers:\n'
docker exec tm-coordinator-1 python -c 'import json, urllib.request
for w in json.load(urllib.request.urlopen("http://127.0.0.1:8000/api/v1/workers", timeout=4)):
    print("  {worker_id}: {status} capacidad={capacity} en_curso={running_attempts}".format(**w))' ||
  printf '  (sin respuesta: aún no hay líder con su planificador en marcha)\n'
printf 'Infraestructura comprobada. Cualquier dirección atiende la API y reenvía al líder; las partidas las juegan los workers.\n'
printf 'Para los clientes (lib.sh, load.py): export TM_API=%s\n' "$addresses"
