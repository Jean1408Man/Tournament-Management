#!/usr/bin/env bash
# Clúster sin Docker: N coordinadores (cada uno con su PostgreSQL y su disco) y
# workers, todo como procesos de Linux/WSL. Mismos parámetros que start-cluster.sh
# (TM_COORDINATOR_COUNT 1, 3 o 5; TM_WORKERS; TM_WORKER_SLOTS; TM_API_BASE_PORT).
# Los datos persisten en TM_LOCAL_HOME (~/.local/share/tournament-management)
# entre stop y start; solo `reset` los borra. Guía: deploy/ARRANQUE.md.
#
# Uso: bash deploy/local/local-cluster.sh start|stop|status|reset|leader
#      kill|pause|resume|restore NOMBRE     (coordinator-N o tm-worker-N)
#      add-worker N | remove-worker N       (retirada ordenada)
# El coordinador N sirve en 127.0.0.1:(TM_API_BASE_PORT + N), como en Docker.
# `kill coordinator-N` mata el servicio; su PostgreSQL sigue en marcha (en Docker
# caería el nodo entero).
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$PROJECT_DIR"
LOCAL_HOME="${TM_LOCAL_HOME:-$HOME/.local/share/tournament-management}"
RUN="$LOCAL_HOME/run" LOGS="$LOCAL_HOME/logs"
# Donde instala uv sync: TM_VENV, o UV_PROJECT_ENVIRONMENT si uv lo usa, o .venv.
VENV="${TM_VENV:-${UV_PROJECT_ENVIRONMENT:-$PROJECT_DIR/.venv}}"
BASE_PORT="${TM_API_BASE_PORT:-8000}" PG_PORT="${TM_LOCAL_PG_PORT:-5433}"
COUNT="${TM_COORDINATOR_COUNT:-3}" WORKERS="${TM_WORKERS:-3}" SLOTS="${TM_WORKER_SLOTS:-1}"

die() { printf '%s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

[[ "$(uname -s)" == Linux ]] || die "El modo sin Docker necesita Linux o WSL (el árbitro usa llamadas de Linux)."
[[ -x "$VENV/bin/tm" ]] || die "Falta el entorno: ejecuta 'uv sync --locked --extra dev' (o define TM_VENV)."
[[ "$COUNT" =~ ^(1|3|5)$ ]] || die "TM_COORDINATOR_COUNT debe ser 1, 3 o 5."
[[ "$WORKERS" =~ ^[0-9]+$ && "$SLOTS" =~ ^[1-9][0-9]*$ ]] || die "TM_WORKERS y TM_WORKER_SLOTS deben ser enteros."
mkdir -p "$RUN" "$LOGS"

port() { echo $((BASE_PORT + $1)); }
pg_data() { echo "$LOCAL_HOME/postgres-$1"; }
pg_sock() { echo "$RUN/pg-$1"; }
db_url() { echo "postgresql:///tournament_management?host=$(pg_sock "$1")&port=$PG_PORT&user=tm"; }
members() {
  local list="" i
  for ((i = 1; i <= COUNT; i++)); do list+="${list:+,}c$i=http://127.0.0.1:$(port "$i")"; done
  printf '%s' "$list"
}
urls() {
  local list="" i
  for ((i = 1; i <= COUNT; i++)); do list+="${list:+,}http://127.0.0.1:$(port "$i")"; done
  printf '%s' "$list"
}

pg_bin() {
  local dir
  dir=$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)
  [[ -n "$dir" ]] || die "Instala PostgreSQL (sudo apt install postgresql); solo se usan sus binarios."
  printf '%s' "$dir"
}

alive() { [[ -f "$RUN/$1.pid" ]] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

tree() {  # pid → él y todos sus descendientes (el servicio y sus bots)
  local pids=("$1") i=0 child
  while ((i < ${#pids[@]})); do
    for child in $(ps -eo pid=,ppid= | awk -v p="${pids[$i]}" '$2 == p {print $1}'); do
      pids+=("$child")
    done
    i=$((i + 1))
  done
  printf '%s\n' "${pids[@]}"
}

signal_tree() {  # señal nombre
  alive "$2" || return 0
  # shellcheck disable=SC2046
  kill "-$1" $(tree "$(cat "$RUN/$2.pid")") 2>/dev/null || true
}

start_bg() {  # nombre comando... → proceso en su propia sesión, con log y pid
  local name="$1"; shift
  setsid nohup "$@" >> "$LOGS/$name.log" 2>&1 < /dev/null &
  echo $! > "$RUN/$name.pid"
}

wait_for() {  # descripción segundos [proceso-vigilado] comando...
  local what="$1" seconds="$2" watched="" deadline; shift 2
  if [[ "${1:-}" == --watch ]]; then watched="$2"; shift 2; fi
  deadline=$((SECONDS + seconds))
  until "$@" >/dev/null 2>&1; do
    ((SECONDS < deadline)) || die "Tiempo agotado: $what (ver $LOGS)"
    # Si el proceso que debía quedar listo ya murió, no tiene sentido esperar.
    if [[ -n "$watched" ]] && ! alive "$watched"; then return 1; fi
    sleep 1
  done
  say "Disponible: $what"
}

token() {  # nombre → token persistente (se crea la primera vez)
  [[ -f "$RUN/$1" ]] || {
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$RUN/$1"
    chmod 600 "$RUN/$1"
  }
  cat "$RUN/$1"
}

postgres_start() {  # N
  local bin data sock
  bin=$(pg_bin) data=$(pg_data "$1") sock=$(pg_sock "$1")
  mkdir -p "$sock"
  if [[ ! -f "$data/PG_VERSION" ]]; then
    "$bin/initdb" -D "$data" -U tm -A trust --encoding=UTF8 > "$LOGS/initdb-$1.log"
  fi
  if ! "$bin/pg_ctl" -D "$data" status >/dev/null 2>&1; then
    # Solo socket Unix en su carpeta: sin puertos TCP ni choques con otro PostgreSQL.
    # fsync y synchronous_commit explícitos, como en Docker: Raft confía en el disco.
    "$bin/pg_ctl" -D "$data" -l "$LOGS/postgres-$1.log" -w \
      -o "-k $sock -c listen_addresses='' -p $PG_PORT -c fsync=on -c synchronous_commit=on" \
      start > /dev/null
  fi
  if ! "$bin/psql" -h "$sock" -p "$PG_PORT" -U tm -d postgres -Atc \
      "SELECT 1 FROM pg_database WHERE datname = 'tournament_management'" | grep -q 1; then
    "$bin/createdb" -h "$sock" -p "$PG_PORT" -U tm tournament_management
  fi
  "$VENV/bin/tm" migrate --database-url "$(db_url "$1")" > /dev/null
}

# Espera de laboratorio fijada al arrancar; restore reutiliza la misma.
worker_delay() { cat "$RUN/worker_delay_ms" 2>/dev/null || echo 0; }

coordinator_start() {  # N (sin esperar)
  TM_DATABASE_URL="$(db_url "$1")" TM_DATA_DIR="$LOCAL_HOME/data-$1" \
    TM_NODE_ID="c$1" TM_RAFT_MEMBERS="$(members)" \
    TM_COORDINATOR_TOKEN="$(token coordinator-token)" TM_WORKER_TOKEN="$(token worker-token)" \
    TM_HTTP_HOST=127.0.0.1 TM_HTTP_PORT="$(port "$1")" \
    start_bg "coordinator-$1" "$VENV/bin/tm" serve
}

worker_start() {  # N
  TM_ROLE=worker TM_WORKER_NAME="tm-worker-$1" TM_COORDINATORS="$(urls)" \
    TM_WORKER_TOKEN="$(token worker-token)" TM_WORKER_SLOTS="$SLOTS" \
    TM_WORKER_DELAY_MS="$(worker_delay)" \
    start_bg "tm-worker-$1" "$VENV/bin/tm" worker
}

raft_role() {  # N → líder/seguidor/candidato (vacío si no responde)
  curl -s --max-time 2 "http://127.0.0.1:$(port "$1")/internal/raft/status" |
    "$VENV/bin/python" -c 'import json, sys; print(json.load(sys.stdin)["role"])' 2>/dev/null || true
}

leader_number() {
  local i
  for ((i = 1; i <= COUNT; i++)); do
    [[ "$(raft_role "$i")" == leader ]] && { echo "$i"; return 0; }
  done
  return 1
}

stop_one() {  # nombre [segundos]: TERM al proceso y sus descendientes; KILL si no termina
  alive "$1" || { rm -f "$RUN/$1.pid"; return 0; }
  signal_tree CONT "$1"   # por si estaba pausado
  signal_tree TERM "$1"
  for _ in $(seq 1 "${2:-15}"); do alive "$1" || break; sleep 1; done
  signal_tree KILL "$1"
  rm -f "$RUN/$1.pid"
}

known_nodes() {  # nombres con pid guardado, aunque ya no vivan
  ls "$RUN" 2>/dev/null | sed -n 's/\.pid$//p' | grep -E '^(coordinator-[0-9]+|tm-worker-[0-9]+)$' || true
}

stop_all() {
  local name bin
  # Primero los workers (entregan lo que juegan), luego los coordinadores y sus bases.
  for name in $(known_nodes | grep '^tm-worker' | sort -V); do stop_one "$name" 30; done
  for name in $(known_nodes | grep '^coordinator' | sort -V); do stop_one "$name"; done
  bin=$(pg_bin)
  for data in "$LOCAL_HOME"/postgres-*; do
    [[ -d "$data" ]] || continue
    "$bin/pg_ctl" -D "$data" status >/dev/null 2>&1 &&
      "$bin/pg_ctl" -D "$data" -m fast -w stop > /dev/null
  done
  say "Detenido. Los datos se conservan en $LOCAL_HOME."
}

node_number() { echo "${1##*-}"; }

case "${1:-}" in
  start)
    for ((i = 1; i <= COUNT; i++)); do
      curl -s "http://127.0.0.1:$(port "$i")/health" >/dev/null 2>&1 &&
        die "Ya hay una API en el puerto $(port "$i") (¿clúster Docker o local en marcha?). Detenlo antes."
    done
    delay="${TM_WORKER_DELAY_MS:-0}"
    [[ "$delay" =~ ^[0-9]+$ ]] && ((10#$delay <= 60000)) ||
      die "TM_WORKER_DELAY_MS debe ser un entero entre 0 y 60000."
    printf '%s\n' "$((10#$delay))" > "$RUN/worker_delay_ms"
    token coordinator-token >/dev/null; token worker-token >/dev/null
    for ((i = 1; i <= COUNT; i++)); do postgres_start "$i"; done
    say "Disponibles: $COUNT PostgreSQL (datos en $LOCAL_HOME/postgres-N)"
    # Se lanzan seguidos: un miembro vacío que llega después de la primera elección se
    # niega a unirse (protección de arranque de Raft).
    for ((i = 1; i <= COUNT; i++)); do coordinator_start "$i"; done
    for ((i = 1; i <= COUNT; i++)); do
      wait_for "API del coordinador $i en :$(port "$i")" 180 --watch "coordinator-$i" \
        curl -sf "http://127.0.0.1:$(port "$i")/health" ||
        die "El coordinador $i terminó al arrancar (ver $LOGS/coordinator-$i.log)"
    done
    wait_for "líder de Raft" 60 leader_number
    for ((i = 1; i <= WORKERS; i++)); do worker_start "$i"; done
    "$0" status
    ;;
  stop) stop_all ;;
  status)
    for ((i = 1; i <= COUNT; i++)); do
      printf '%-14s %-26s %s\n' "coordinator-$i" \
        "$(alive "coordinator-$i" && echo "en marcha (pid $(cat "$RUN/coordinator-$i.pid"))" || echo detenido)" \
        "$(raft_role "$i") :$(port "$i")"
    done
    for name in $(known_nodes | grep '^tm-worker' | sort -V); do
      printf '%-14s %s\n' "$name" "$(alive "$name" && echo "en marcha (pid $(cat "$RUN/$name.pid"))" || echo detenido)"
    done
    leader=$(leader_number || true)
    printf '%-14s %s\n' líder "${leader:+coordinator-$leader}"
    printf '%-14s %s\n' workers "$(curl -s --max-time 4 "http://127.0.0.1:$(port "${leader:-1}")/api/v1/workers" || true)"
    printf 'Para los clientes: export TM_API=%s\n' "$(urls)"
    ;;
  leader)
    leader=$(leader_number) || die "No hay líder."
    echo "coordinator-$leader" ;;
  reset)
    if [[ "${2:-}" != --yes ]]; then
      read -r -p "Se borrarán bots, torneos y las bases en $LOCAL_HOME. Escribe 'borrar': " answer
      [[ "$answer" == borrar ]] || die "Cancelado."
    fi
    stop_all
    rm -rf "$LOCAL_HOME"
    say "Datos locales borrados."
    ;;
  kill|pause|resume|restore)
    name="${2:-}"
    [[ "$name" =~ ^(coordinator|tm-worker)-[0-9]+$ ]] || die "Uso: $1 coordinator-N | tm-worker-N"
    case "$1" in
      kill) signal_tree KILL "$name"; rm -f "$RUN/$name.pid"; say "Matado $name" ;;
      pause) signal_tree STOP "$name"; say "Pausado $name" ;;
      resume) signal_tree CONT "$name"; say "Reanudado $name" ;;
      restore)
        if ! alive "$name"; then
          n=$(node_number "$name")
          if [[ "$name" == coordinator-* ]]; then postgres_start "$n"; coordinator_start "$n"
          else worker_start "$n"; fi
        fi ;;
    esac
    ;;
  add-worker)
    n="${2:-}"; [[ "$n" =~ ^[1-9][0-9]*$ ]] || die "Uso: add-worker N"
    alive "tm-worker-$n" && die "tm-worker-$n ya está en marcha."
    worker_start "$n"; say "Arrancado tm-worker-$n" ;;
  remove-worker)
    n="${2:-}"; [[ "$n" =~ ^[1-9][0-9]*$ ]] || die "Uso: remove-worker N"
    stop_one "tm-worker-$n" 90; say "Retirado tm-worker-$n" ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
