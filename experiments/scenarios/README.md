# Escenarios

Cada script provoca una situación concreta en el clúster real, comprueba lo que
debe pasar y termina con código 0 si todo se cumple (1 si algo falla). Sirven
igual con Docker (`deploy/docker/`) que sin él (`deploy/local/`): detectan el
modo solos (`TM_SCENARIO_MODE=docker|local` lo fuerza).

## Los escenarios

Cada uno tiene su ficha (afirmación, predicción, configuración y fallo
provocado) en [doc/registro-experimental.md](../../doc/registro-experimental.md).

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
- **`coordinators.sh CASO` — dos coordinadores fuera (solo Docker, 5 coordinadores).**
  `leader-and-follower` y `two-followers`: con intentos en curso se matan dos
  coordinadores a la vez. Se espera: el torneo termina, sigue habiendo mayoría; si
  cae el líder, el nuevo da por perdidos los intentos (`leader_changed`) y los repite.
  `minority-leader`: partición 2|3 con el líder en el lado pequeño. El líder aislado
  escribe en su log un registro que no puede confirmar (503); al reparar la red lo
  sustituye por las entradas del líder nuevo (queda en su registro) y el bot no existe
  hasta que el cliente repite con la misma clave.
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
  admisión, el exceso recibe 429 y entra al reintentar. El cliente habla con el
  líder (lista de direcciones con el líder primero).
- **`late-result.sh` — resultado tardío y reenvío autenticado (solo Docker).** Se
  mata el worker que juega; con el reintento aceptado se envían al líder, con el token
  de workers válido, el resultado del intento viejo (`stale_attempt`), otra vez el
  aceptado (`duplicate`) y el viejo con un token inválido (401).
- **`cancelled-tournament.sh` — cancelación con partidas en curso (solo Docker).**
  Se cancela y se envía un resultado del intento en curso con la identidad de su
  worker. Se espera: sin intentos nuevos en 20 s, ningún resultado aceptado y el
  enviado descartado (`tournament_not_running`).
- **`client-retry.sh` — respuesta perdida y petición duplicada (solo Docker).** El
  cliente crea sin leer la respuesta, se mata al líder y repite con la misma clave en
  otro coordinador (202, el mismo torneo); dos envíos simultáneos a coordinadores
  distintos dan la misma respuesta y un solo torneo; otra semilla con la misma clave
  da 409.
- **`stale-discovery.sh` — listas de coordinadores desactualizadas (solo Docker).** Con
  el primer coordinador de todas las listas caído, un cliente crea un torneo y un
  worker reiniciado vuelve a estar disponible; un antiguo líder responde `not_leader`
  a una espera de trabajo y a una entrega.
- **`retry-storm.sh` — clientes que repiten durante una elección (solo Docker).** Veinte
  clientes leen sin parar mientras se mata al líder; mide peticiones por operación y
  por segundo antes y después del fallo (`storm.json`).

- **`network.sh CASO` — nodo lento y pérdida de paquetes con `tc netem` (solo Docker; en la
  campaña, con 5 coordinadores).** Degrada 30 s la red de salida de un contenedor con
  intentos en curso: `slow-follower` y `slow-leader` (300 ms), `lossy-leader` (30 % de
  pérdida), `slow-worker` (300 ms) y `very-slow-worker` (4 s, más que la sospecha). Mide
  10 escrituras antes y durante (`network.json`) y cuenta las elecciones. Las imágenes
  llevan `iproute2` y los contenedores `--cap-add NET_ADMIN`; tras cambiar el Dockerfile
  hay que reconstruir con `bash deploy/docker/build-image.sh`.

## Ejecutar

Con el clúster en marcha (`bash deploy/docker/start-cluster.sh` o
`bash deploy/local/local-cluster.sh start`):

```bash
bash experiments/scenarios/coordinator-restart.sh
```

La campaña completa (medida del arranque, repeticiones y parada del clúster):

```bash
bash experiments/campaign.sh docker
```

```bash
python experiments/tools/summarize.py experiments/results/campaign-docker-<fecha>.log
```

Una ronda de la comparación con la Fase 1 (arranque, cargas, pérdida de un worker
y saturación), alternando con la misma ronda en la rama de la Fase 1:

```bash
bash experiments/compare.sh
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
- `metrics.json` (cargas): partidas/s, intentos simultáneos, latencias p50/p95/p99
  de creación, espera y servicio, repeticiones del cliente y CPU y memoria por
  proceso (de `docker_stats.log` o `local_stats.log`).
- `faults.txt` y `recovery.json` (escenarios con fallo provocado): hora de cada
  fallo y segundos hasta el siguiente evento, resultado aceptado y 202 del cliente.
- `startup.json` (arranque) y `storm.json` (clientes que repiten).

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
comunes), `load.py` (cliente: crea, escucha, guarda evidencia y calcula métricas y
recuperación), `meta.py`, `summarize.py`, `raft_check.py`, `trace.py`,
`startup.sh` (tiempo de arranque), `storm.py` (clientes que repiten) y
`complexity.sh` (líneas de código y dependencias de una revisión, solo con git).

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
no garantías del contrato. Los resultados de la Fase 1 están en
[campaign-fase1](../../doc/campaign-fase1/resultados.md); los de la Fase 3, en
[registro-experimental.md](../../doc/registro-experimental.md).
