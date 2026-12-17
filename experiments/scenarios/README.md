# Escenarios

Cada script provoca una situación concreta en el clúster real, comprueba lo que
debe pasar y termina con código 0 si todo se cumple (1 si algo falla). Sirven
igual con Docker (`deploy/docker/`) que sin él (`deploy/local/`): detectan el
modo solos (`TM_SCENARIO_MODE=docker|local` lo fuerza).

## Los escenarios

Los de la Fase 1 que mataban o aislaban workers de Ray se retiraron con Ray
(etapa 1 de la Fase 2); sus resultados siguen en la campaña guardada.

- **`coordinator-restart.sh` — caída del coordinador que juega.** Con partidas en
  curso mata al líder de Raft (en local, al único coordinador) y lo arranca de
  nuevo. Se espera: lo aceptado sigue aceptado, lo que estaba en curso queda
  `attempt.lost` (`leader_changed` con tres, `coordinator_restart` con uno) y se
  repite, y el cliente no pierde ningún evento (I6).
- **`raft-etapa2.sh` — fallos reales (solo Docker).** Carga
  mientras se mata al líder, minoría aislada que responde 503, líder y seguidor
  desconectados de la red, y medida del techo (entradas confirmadas por segundo
  y latencia de una creación). Guarda los registros de los tres y comprueba un
  líder por término, el mismo término para cada índice y las tres bases iguales.
- **`workers.sh CASO` — fallos de workers (solo Docker).** Con un worker jugando:
  `loss` (docker kill), `pause` (congelado), `partition` (sin red), `drain`
  (SIGTERM: retirada ordenada, sin reintento) y `leader-and-worker` (líder y worker
  a la vez). Se espera: partida repetida con generación mayor sin derrota
  (`worker_lost` o `leader_changed`), un resultado aceptado por partida, el worker
  vuelve disponible con otra encarnación, y `tm verify` en verde.
- **`coordinators.sh CASO` — dos coordinadores caídos (solo Docker, 5 coordinadores).**
  `leader-and-follower` y `two-followers`: con intentos en curso se matan dos
  coordinadores a la vez. Se espera: el torneo termina, sigue habiendo mayoría; si
  cae el líder, el nuevo da por perdidos los intentos (`leader_changed`) y los repite.
- **`pairs.sh CASO` — pares de fallos de la matriz del diseño (solo Docker, 5
  coordinadores y ≥3 workers).** `follower-and-worker`, `two-workers`,
  `same-coordinator-processes` (servicio + PostgreSQL del líder),
  `coordinator-processes-two-nodes` (servicio del líder + PostgreSQL de un seguidor) y
  `worker-agent-and-node`. Al terminar se restaura todo y se exige que los coordinadores
  converjan (mismo `last_applied`) y que los workers vuelvan disponibles.
- **`trace.sh` — traza manual de la sección 4 (solo Docker).** Crea un torneo de
  eliminación por un seguidor y contrasta cada paso del diseño con lo observado en
  `traza.md` (14 comprobaciones).
- **`suspect-load.sh` — falsos «sospechoso» bajo carga (solo Docker).** Sin inyectar
  fallos, muestrea el estado de los workers cada 0,5 s durante una carga pesada
  (`TM_SUSPECT_LOAD=nim` para la de partidas cortas). Se espera: ningún worker sano sale
  de `available` y ningún intento falla por `worker_lost`.

Todos los escenarios de Docker guardan los logs de cada nodo en `logs/` y comprueban el
consenso con `tools/raft_check.py` (un líder por término; la misma entrada, con el mismo
término, en todos los nodos).
- **`faulty-bot.sh` — bots defectuosos.** Seis casos seleccionados de
  `bots/faulty/` contra el óptimo; no incluye `memory_hog`. Se espera: el defectuoso pierde en un único
  intento (`bot_failure`) y los workers siguen sanos.
- **`load.sh` — carga concurrente y saturación.** Lanza una mezcla de torneos a la
  vez y mide. Uso: `bash experiments/scenarios/load.sh NOMBRE --mix
  round_robin:6x1,elimination:4x2 --bot slow`. Se espera: varios torneos
  avanzan a la vez sin pasar de los workers; con más torneos que el límite de
  admisión, el exceso recibe 429 y entra al reintentar.

## Ejecutar

Con el clúster en marcha (`bash deploy/docker/start-cluster.sh` o
`bash deploy/local/local-cluster.sh start`):

```bash
bash experiments/scenarios/coordinator-restart.sh
```

La campaña completa (repeticiones, arranque y parada del clúster):

```bash
bash experiments/campaign.sh docker
```

```bash
python experiments/tools/summarize.py experiments/results/campaign-docker-<fecha>.log
```

En Git Bash no se exporta `MSYS_NO_PATHCONV` para los escenarios: rompe
`curl -o /dev/null`.

## Qué deja cada ejecución

`experiments/results/<escenario>-<fecha>/` (fuera de Git):

- `resumen.txt`: los pasos con su hora y cada comprobación (`OK`/`FALLO`/`INFO`).
- `<torneo>.tournament.json`, `.matches.json`, `.events.json`: la evidencia final.
- `client.jsonl`: lo que el cliente creó y vio en vivo.
- `verify.json`: el informe de `tm verify`; una violación cuenta como fallo.
- `meta.json`: revisión, configuración (secretos enmascarados), hardware y comando.

## Configuración

- `TM_API`: direcciones de la API separadas por comas. En Docker,
  `http://127.0.0.1:8001,…:8002,…:8003` (`TM_API_BASE_PORT` mueve la base); en
  local, `http://127.0.0.1:8000`. Cada petición empieza por la última dirección
  que respondió y pasa a la siguiente si no hay conexión o recibe un 503,
  repitiendo la misma `Idempotency-Key`.
- `TM_CLIENT_RETRY_S` (30): tiempo máximo que una petición prueba direcciones.
- `TM_SCENARIO_PILES` (`[10,10,10]`): montones de las partidas lentas.
- `TM_DOWN_SECONDS` (10): tiempo que el coordinador pasa caído.
- La espera de laboratorio del clúster (`TM_WORKER_DELAY_MS`, 0) se fija al
  arrancarlo y queda en `meta.json`. Los escenarios y la campaña se validaron con 0.

## Utilidades (`experiments/tools/`)

`lib.sh` (API, esperas y acciones sobre el clúster), `checks.py` (comprobaciones
comunes), `load.py` (cliente: crea, escucha y guarda evidencia), `meta.py` y
`summarize.py`.

## Límites

Un solo equipo: no hay pérdida de máquina física ni red real entre nodos. La
partición solo existe en Docker (sin root no se aísla la red de un proceso).

## Relación con la orientación del curso

La orientacion
exige continuidad ante pérdida de worker, distinción entre fallo del bot y de
infraestructura, prevención de duplicados, estado durable y torneos concurrentes.
Los escenarios concretos son la forma elegida por el equipo de comprobarlo.

La corrección exige como máximo un resultado aceptado por partida y ninguna
derrota atribuida a infraestructura. La terminación requiere capacidad sana,
persistencia disponible y presupuesto de reintentos. Una partida puede quedar
bloqueada si esas condiciones no se cumplen.
Las duraciones y la cantidad de workers son parámetros de cada experimento,
no garantías del contrato. Los resultados observados están en
[la campaña](../../doc/campaign-fase1/resultados.md).
