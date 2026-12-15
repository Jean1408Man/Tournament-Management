#!/usr/bin/env bash
# Parar, arrancar o matar un coordinador concreto del clúster Docker.
#   coordinator.sh stop N     parada ordenada (SIGTERM)
#   coordinator.sh kill N     SIGKILL, como una caída
#   coordinator.sh start N    lo vuelve a arrancar (conserva sus volúmenes)
#   coordinator.sh leader     imprime el contenedor que es líder ahora
#   coordinator.sh follower   imprime un seguidor cualquiera
# Un coordinador parado no pierde su sitio: al volver se pone al día con el líder.
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
usage() { die "Uso: coordinator.sh stop|kill|start N | leader | follower"; }
role_of() {  # contenedor -> rol de Raft (vacío si no responde)
  docker exec "$1" python -c 'import json, urllib.request
print(json.load(urllib.request.urlopen("http://127.0.0.1:8000/internal/raft/status", timeout=2))["role"])' 2>/dev/null || true
}
find_role() {  # rol
  local name
  for name in "${TM_CONTAINERS[@]}"; do
    [[ "$(docker container inspect --format '{{.State.Running}}' "$name" 2>/dev/null)" == true ]] || continue
    if [[ "$(role_of "$name")" == "$1" ]]; then printf '%s\n' "$name"; return 0; fi
  done
  return 1
}
action="${1:-}"
case "$action" in
  leader) find_role leader || die "No hay líder."; exit 0 ;;
  follower) find_role follower || die "No hay seguidor en marcha."; exit 0 ;;
  stop | kill | start) ;;
  *) usage ;;
esac
number="${2:-}"
[[ "$number" =~ ^[1-9][0-9]*$ ]] && ((number <= TM_COORDINATOR_COUNT)) ||
  die "N debe estar entre 1 y $TM_COORDINATOR_COUNT."
name="tm-coordinator-$number"
docker container inspect "$name" >/dev/null 2>&1 || die "$name no existe: arranca el clúster con start-cluster.sh."
owned_container "$name"
case "$action" in
  stop) docker stop --timeout 20 "$name" ;;
  kill) docker kill --signal KILL "$name" ;;
  start) docker start "$name" ;;
esac
