#!/usr/bin/env bash
# Comprobaciónnde la Fase 2 en Docker, con fallos reales:
#   1. carga de bots lentos mientras se mata al líder (docker kill) y se vuelve
#      a arrancar: el generador termina y tm verify pasa;
#   2. minoría aislada: con los dos seguidores fuera de la red, el líder
#      responde 503 a una lectura en vez de datos;
#   3. líder desconectado de la red (los otros dos eligen y siguen escribiendo)
#      y seguidor desconectado (se pone al día al volver);
#   4. techo de "una escritura confirmada cada vez": entradas confirmadas por
#      segundo con la carga de Nim y latencia de una creación, directa al líder
#      y reenviada por un seguidor.
# Al final guarda los registros de los tres, comprueba un líder por término y el
# mismo término para cada índice aplicado, y que las tres bases son iguales.
# Uso (clúster Docker en marcha): bash experiments/scenarios/raft-etapa2.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../tools/lib.sh"
[[ $MODE == docker ]] || { echo "raft-etapa2 necesita el clúster Docker" >&2; exit 2; }
scenario_start raft-etapa2
NAMES=(tm-coordinator-1 tm-coordinator-2 tm-coordinator-3)
BASE="${TM_API_BASE_PORT:-8000}"

port() { echo $((BASE + ${1##*-})); }  # tm-coordinator-N → puerto publicado
status_of() {  # contenedor campo → valor del estado de Raft (vacío si no responde)
  curl -s --max-time 3 "http://127.0.0.1:$(port "$1")/internal/raft/status" |
    "$PY" -c "import json,sys; print(json.load(sys.stdin)['$2'])" 2>/dev/null || true
}
others() { local n; for n in "${NAMES[@]}"; do [[ $n == "$1" ]] || echo "$n"; done; }
same_applied() {  # espera a que los tres hayan aplicado lo mismo
  local deadline=$((SECONDS + 60)) a b c
  while ((SECONDS < deadline)); do
    a=$(status_of tm-coordinator-1 last_applied); b=$(status_of tm-coordinator-2 last_applied)
    c=$(status_of tm-coordinator-3 last_applied)
    [[ -n $a && $a == "$b" && $b == "$c" ]] && return 0
    sleep 1
  done
  return 1
}
check() {  # descripción condición(0/1)
  if (($2)); then log "OK    $1"; else log "FALLO $1"; FAILURES=$((FAILURES + 1)); fi
}

for id in slow-1 slow-2 slow-3 slow-4; do register "$id" bots/slow.py; done
register opt-a bots/optimal.py
register opt-b bots/optimal.py

log "1. Carga de bots lentos mientras se mata al líder"
PYTHONPATH=src PYTHONIOENCODING=utf-8 "$PY" experiments/tools/load.py --api "$API" \
  --out "$RESULTS" --prefix "caida-$STAMP" --mix round_robin:4x1,elimination:4x2 \
  --bot slow --piles "[5,5,5]" > "$RESULTS/carga-caida.json" &
loader=$!
sleep 15
use_leader
log "Matado el líder $COORDINATOR (término $(status_of "$COORDINATOR" term))"
mark_fault "leader-kill $COORDINATOR"
coordinator_kill
sleep 10
log "Arrancado de nuevo $COORDINATOR: listo en $(coordinator_restore) s"
set +e; wait "$loader"; code=$?; set -e
check "el generador termina con los torneos del líder muerto ($(cat "$RESULTS/carga-caida.json"))" \
  $((code == 0))

log "2. Minoría aislada: los dos seguidores fuera de la red"
use_leader
leader=$COORDINATOR
mapfile -t rest < <(others "$leader")
for n in "${rest[@]}"; do docker network disconnect tm-net "$n"; done
sleep 4  # más que un plazo de elección: el líder ya no tiene mayoría
read -r code seconds < <(curl -s -o "$RESULTS/minoria.json" -w '%{http_code} %{time_total}\n' \
  --max-time 30 "http://127.0.0.1:$(port "$leader")/api/v1/competitors/opt-a")
check "$leader en minoría responde $code en ${seconds} s a una lectura ($(cat "$RESULTS/minoria.json"))" \
  $((code == 503))
for n in "${rest[@]}"; do docker network connect tm-net "$n"; done
use_leader
log "Red restablecida; líder $COORDINATOR en el término $(status_of "$COORDINATOR" term)"

log "3a. Líder desconectado de la red"
old=$COORDINATOR
docker network disconnect tm-net "$old"
mapfile -t rest < <(others "$old")
deadline=$((SECONDS + 30)) new=""
while ((SECONDS < deadline)) && [[ -z $new ]]; do
  for n in "${rest[@]}"; do [[ $(status_of "$n" role) == leader ]] && new=$n; done
  sleep 1
done
check "los otros dos eligen a ${new:-nadie} sin $old" $((${#new} > 0))
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 -X POST \
  -H 'Content-Type: application/json' -H "Idempotency-Key: aislado-$STAMP" \
  --data-binary "{\"tournament_id\":\"aislado-$STAMP\",\"format\":\"elimination\",\"competitor_ids\":[\"opt-a\",\"opt-b\"]}" \
  "http://127.0.0.1:$(port "${rest[0]}")/api/v1/tournaments")
check "se crea un torneo por ${rest[0]} con el líder viejo fuera (HTTP $code)" $((code == 202))
docker network connect tm-net "$old"
sleep 5
check "$old vuelve como seguidor ($(status_of "$old" role))" \
  "$([[ $(status_of "$old" role) == follower ]] && echo 1 || echo 0)"

log "3b. Seguidor desconectado de la red"
use_leader
mapfile -t rest < <(others "$COORDINATOR")
isolated=${rest[0]}
before=$(status_of "$isolated" last_applied)
docker network disconnect tm-net "$isolated"
for n in 1 2 3; do register "aislado-$n" bots/optimal.py; done
docker network connect tm-net "$isolated"
same_applied
check "$isolated se pone al día al volver (aplicadas: $before → $(status_of "$isolated" last_applied))" \
  $(( $(status_of "$isolated" last_applied) > before ))
wait_terminal "aislado-$STAMP" 60 >/dev/null
dump "aislado-$STAMP"

log "4. Techo: carga de Nim y latencia de una creación"
mkdir -p "$RESULTS/medida"
use_leader
first=$(status_of "$COORDINATOR" commit_index) start=$(date +%s.%N)
set +e
PYTHONPATH=src PYTHONIOENCODING=utf-8 "$PY" experiments/tools/load.py --api "$API" \
  --out "$RESULTS/medida" --prefix "nim-$STAMP" --mix round_robin:16x1,elimination:8x2 \
  --bot optimal > "$RESULTS/medida/carga-nim.json"
code=$?
set -e
use_leader
last=$(status_of "$COORDINATOR" commit_index) end=$(date +%s.%N)
check "la carga de Nim termina ($(cat "$RESULTS/medida/carga-nim.json"))" $((code == 0))
rate=$("$PY" -c "print(round(($last - $first) / ($end - $start), 1))")
log "INFO  entradas confirmadas: $((last - first)) en $("$PY" -c "print(round($end - $start, 1))") s = $rate por segundo"
via_leader=() via_follower=()
mapfile -t rest < <(others "$COORDINATOR")
for n in 1 2 3 4 5 6 7 8 9 10; do
  for target in leader follower; do
    address="http://127.0.0.1:$(port "$([[ $target == leader ]] && echo "$COORDINATOR" || echo "${rest[0]}")")"
    id="latencia-$target-$n-$STAMP"
    read -r code seconds < <(curl -s -o /dev/null -w '%{http_code} %{time_total}\n' --max-time 30 \
      -X POST -H 'Content-Type: application/json' -H "Idempotency-Key: $id" \
      --data-binary "{\"tournament_id\":\"$id\",\"format\":\"elimination\",\"competitor_ids\":[\"opt-a\",\"opt-b\"]}" \
      "$address/api/v1/tournaments")
    [[ $code == 202 ]] || log "Aviso: creación $id con HTTP $code"
    if [[ $target == leader ]]; then via_leader+=("$seconds"); else via_follower+=("$seconds"); fi
    curl -s -o /dev/null -X POST --max-time 30 "$address/api/v1/tournaments/$id/cancel"
  done
done
median() { printf '%s\n' "$@" | sort -n | awk '{v[NR] = $1} END {print v[int((NR + 1) / 2)]}'; }
log "INFO  latencia de una creación (mediana de 10): directa al líder $(median "${via_leader[@]}") s; reenviada por un seguidor $(median "${via_follower[@]}") s"
printf '{"entries_per_s": %s, "create_leader_s": [%s], "create_follower_s": [%s]}\n' "$rate" \
  "$(IFS=,; echo "${via_leader[*]}")" "$(IFS=,; echo "${via_follower[*]}")" > "$RESULTS/medida/techo.json"
set +e
PYTHONPATH=src PYTHONIOENCODING=utf-8 "$PY" -m tournament_management verify \
  --evidence "$RESULTS/medida" > "$RESULTS/medida/verify.json"
code=$?
set -e
check "tm verify de la carga de Nim (medida/verify.json)" $((code == 0))

log "5. Registros y bases de los tres"
same_applied || log "Aviso: los tres no aplicaron lo mismo en 60 s"
mkdir -p "$RESULTS/logs"
tables="competitors artifacts tournaments matches attempts results domain_events idempotency_keys"
for n in "${NAMES[@]}"; do
  docker logs "$n" > "$RESULTS/logs/$n.log" 2>&1
  COORDINATOR=$n
  for t in $tables; do
    printf '%s %s\n' "$t" "$(db_scalar "SELECT count(*) || ' ' || md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM $t x")"
  done > "$RESULTS/logs/$n.tables"
done
run_checks <<'EOF'
import json, re, sys
from pathlib import Path
logs = Path(sys.argv[1]) / "logs"
elected = re.compile(r"^Líder elegido en el término (\d+)$")
applied = re.compile(r"^Aplicada la entrada (\d+) del término (\d+)$")
leaders, terms, failures = {}, {}, 0
for path in sorted(logs.glob("*.log")):
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            message = json.loads(line)["message"]
        except (ValueError, KeyError, TypeError):
            continue
        if m := elected.match(message):
            leaders.setdefault(int(m[1]), set()).add(path.stem)
        elif m := applied.match(message):
            terms.setdefault(int(m[1]), set()).add(int(m[2]))
def check(text, ok):
    global failures
    print(("OK    " if ok else "FALLO ") + text)
    failures += not ok
check(f"un solo líder por término ({len(leaders)} términos con líder)",
      all(len(names) == 1 for names in leaders.values()))
check(f"cada índice aplicado tiene el mismo término en los tres ({len(terms)} índices)",
      all(len(t) == 1 for t in terms.values()))
tables = [p.read_text() for p in sorted(logs.glob("*.tables"))]
check("las tres bases tienen las mismas filas en cada tabla",
      len(tables) == 3 and tables[0] == tables[1] == tables[2])
sys.exit(failures)
EOF
finish
