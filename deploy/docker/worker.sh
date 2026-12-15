#!/usr/bin/env bash
# Añadir, retirar, matar o devolver workers del clúster Docker en marcha.
#   worker.sh add [N]      worker nuevo (N, o el primer número libre)
#   worker.sh remove N     retirada ordenada: termina su partida y se va; se borra
#   worker.sh kill N       SIGKILL, como una caída (el contenedor se conserva)
#   worker.sh start N      vuelve a arrancar uno parado (encarnación nueva)
# El token y la lista de coordinadores se toman del clúster en marcha.
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_docker
action="${1:-}"
usage() { die "Uso: worker.sh add [N] | remove N | kill N | start N"; }
exists() { docker container inspect "tm-worker-$1" >/dev/null 2>&1; }
number="${2:-}"
[[ -z "$number" || "$number" =~ ^[1-9][0-9]*$ ]] || usage
case "$action" in
  add)
    if [[ -z "$number" ]]; then
      number=1
      while exists "$number"; do number=$((number + 1)); done
    fi
    exists "$number" && die "tm-worker-$number ya existe."
    TM_WORKER_TOKEN="$(container_env tm-coordinator-1 TM_WORKER_TOKEN)"
    [[ -n "$TM_WORKER_TOKEN" ]] || die "No encuentro el token de workers: ¿está en marcha tm-coordinator-1?"
    worker_image_id="$(docker image inspect --format '{{.Id}}' "$TM_WORKER_IMAGE")" ||
      die "Imagen del worker ausente. Ejecuta bash deploy/docker/build-image.sh."
    run_worker "$number" "$worker_image_id" ;;
  remove)
    [[ -n "$number" ]] || usage
    exists "$number" || die "tm-worker-$number no existe."
    owned_container "tm-worker-$number"
    # SIGTERM = retirada ordenada: acaba lo que juega, entrega y sale.
    docker stop --timeout "$TM_WORKER_STOP_TIMEOUT" "tm-worker-$number"
    docker container rm "tm-worker-$number" ;;
  kill)
    [[ -n "$number" ]] || usage
    exists "$number" || die "tm-worker-$number no existe."
    owned_container "tm-worker-$number"
    docker kill --signal KILL "tm-worker-$number" ;;
  start)
    [[ -n "$number" ]] || usage
    exists "$number" || die "tm-worker-$number no existe: usa worker.sh add $number."
    owned_container "tm-worker-$number"
    docker start "tm-worker-$number" ;;
  *) usage ;;
esac
