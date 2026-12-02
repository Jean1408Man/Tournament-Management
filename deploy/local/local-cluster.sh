#!/usr/bin/env bash
# Clúster sin Docker: PostgreSQL propio y el coordinador como procesos de
# Linux/WSL. Mismos parámetros que start-cluster.sh. Los datos persisten en
# TM_LOCAL_HOME (~/.local/share/tournament-management) entre stop y start; solo
# `reset` los borra. Guía: deploy/ARRANQUE.md.
#
# Uso: bash deploy/local/local-cluster.sh start|stop|status|reset|
#      kill coordinator|pause coordinator|resume coordinator|restore coordinator
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$PROJECT_DIR"
LOCAL_HOME="${TM_LOCAL_HOME:-$HOME/.local/share/tournament-management}"
RUN="$LOCAL_HOME/run" LOGS="$LOCAL_HOME/logs" PGDATA_DIR="$LOCAL_HOME/postgres"
# Donde instala uv sync: TM_VENV, o UV_PROJECT_ENVIRONMENT si uv lo usa, o .venv.
VENV="${TM_VENV:-${UV_PROJECT_ENVIRONMENT:-$PROJECT_DIR/.venv}}"
API_PORT="${TM_API_PORT:-8000}" PG_PORT="${TM_LOCAL_PG_PORT:-5433}"
DB_URL="postgresql:///tournament_management?host=$RUN&port=$PG_PORT&user=tm"
API="http://127.0.0.1:$API_PORT"

die() { printf '%s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

[[ "$(uname -s)" == Linux ]] || die "El modo sin Docker necesita Linux o WSL (el árbitro usa llamadas de Linux)."
[[ -x "$VENV/bin/tm" ]] || die "Falta el entorno: ejecuta 'uv sync --locked --extra dev' (o define TM_VENV)."
mkdir -p "$RUN" "$LOGS"

pg_bin() {
  local dir
  dir=$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)
  [[ -n "$dir" ]] || die "Instala PostgreSQL (sudo apt install postgresql); solo se usan sus binarios."
  printf '%s' "$dir"
}

alive() { [[ -f "$RUN/$1.pid" ]] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

tree() {  # pid → él y todos sus descendientes (el coordinador y sus bots)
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

postgres_start() {
  local bin
  bin=$(pg_bin)
  if [[ ! -f "$PGDATA_DIR/PG_VERSION" ]]; then
    "$bin/initdb" -D "$PGDATA_DIR" -U tm -A trust --encoding=UTF8 > "$LOGS/initdb.log"
  fi
  if ! "$bin/pg_ctl" -D "$PGDATA_DIR" status >/dev/null 2>&1; then
    # Solo socket Unix en RUN: no abre puertos TCP ni choca con otro PostgreSQL.
    # fsync y synchronous_commit explícitos, como en Docker: Raft confía en el disco.
    "$bin/pg_ctl" -D "$PGDATA_DIR" -l "$LOGS/postgres.log" -w \
      -o "-k $RUN -c listen_addresses='' -p $PG_PORT -c fsync=on -c synchronous_commit=on" \
      start > /dev/null
  fi
  if ! "$bin/psql" -h "$RUN" -p "$PG_PORT" -U tm -d postgres -Atc \
      "SELECT 1 FROM pg_database WHERE datname = 'tournament_management'" | grep -q 1; then
    "$bin/createdb" -h "$RUN" -p "$PG_PORT" -U tm tournament_management
  fi
  "$VENV/bin/tm" migrate --database-url "$DB_URL" > /dev/null
  say "Disponible: PostgreSQL (datos en $PGDATA_DIR)"
}

# Espera de laboratorio fijada al arrancar; restore reutiliza la misma.
worker_delay() { cat "$RUN/worker_delay_ms" 2>/dev/null || echo 0; }

coordinator_start() {
  TM_DATABASE_URL="$DB_URL" TM_DATA_DIR="$LOCAL_HOME/data" \
    TM_INTERNAL_TOKEN="$(cat "$RUN/token")" \
    TM_HTTP_HOST=127.0.0.1 TM_HTTP_PORT="$API_PORT" TM_WORKER_DELAY_MS="$(worker_delay)" \
    start_bg coordinator "$VENV/bin/tm" serve
  wait_for "API del coordinador en $API" 180 --watch coordinator curl -sf "$API/ready" ||
    die "El coordinador terminó al arrancar (ver $LOGS/coordinator.log)"
}

stop_one() {  # nombre: TERM al proceso y sus descendientes; KILL si no termina
  alive "$1" || { rm -f "$RUN/$1.pid"; return 0; }
  signal_tree CONT "$1"   # por si estaba pausado
  signal_tree TERM "$1"
  for _ in $(seq 1 15); do alive "$1" || break; sleep 1; done
  signal_tree KILL "$1"
  rm -f "$RUN/$1.pid"
}

stop_all() {
  stop_one coordinator
  local bin
  bin=$(pg_bin)
  "$bin/pg_ctl" -D "$PGDATA_DIR" status >/dev/null 2>&1 &&
    "$bin/pg_ctl" -D "$PGDATA_DIR" -m fast -w stop > /dev/null
  say "Detenido. Los datos se conservan en $LOCAL_HOME."
}

case "${1:-}" in
  start)
    curl -s "$API/health" >/dev/null 2>&1 &&
      die "Ya hay una API en $API (¿clúster Docker o local en marcha?). Detenlo antes."
    postgres_start
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$RUN/token"
    chmod 600 "$RUN/token"
    delay="${TM_WORKER_DELAY_MS:-0}"
    [[ "$delay" =~ ^[0-9]+$ ]] && ((10#$delay <= 60000)) ||
      die "TM_WORKER_DELAY_MS debe ser un entero entre 0 y 60000."
    printf '%s\n' "$((10#$delay))" > "$RUN/worker_delay_ms"
    coordinator_start
    "$0" status
    ;;
  stop) stop_all ;;
  status)
    printf '%-14s %s\n' coordinator "$(alive coordinator && echo "en marcha (pid $(cat "$RUN/coordinator.pid"))" || echo detenido)"
    printf '%-14s %s\n' ready "$(curl -s -o /dev/null -w '%{http_code}' "$API/ready" || true)"
    printf '%-14s %s\n' workers "$(curl -s "$API/api/v1/workers" || true)"
    ;;
  reset)
    if [[ "${2:-}" != --yes ]]; then
      read -r -p "Se borrarán bots, torneos y la base en $LOCAL_HOME. Escribe 'borrar': " answer
      [[ "$answer" == borrar ]] || die "Cancelado."
    fi
    stop_all
    rm -rf "$LOCAL_HOME"
    say "Datos locales borrados."
    ;;
  kill|pause|resume|restore)
    [[ "${2:-}" == coordinator ]] || die "Uso: $1 coordinator"
    case "$1" in
      kill) signal_tree KILL coordinator; rm -f "$RUN/coordinator.pid"; say "Matado coordinator" ;;
      pause) signal_tree STOP coordinator; say "Pausado coordinator" ;;
      resume) signal_tree CONT coordinator; say "Reanudado coordinator" ;;
      restore) alive coordinator || coordinator_start ;;
    esac
    ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
