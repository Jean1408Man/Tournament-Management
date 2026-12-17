# Operación del clúster de laboratorio

Guía de diagnóstico y recuperación. Para el primer arranque, sigue
[ARRANQUE.md](ARRANQUE.md). El diseño y sus razones están en
[doc/arquitectura.md](../doc/arquitectura.md).

## Qué corre y con qué límites

Dos imágenes sobre Debian 13 con Python 3.12.13, uv 0.12.2, el paquete y las
dependencias de `uv.lock`. `worker` no lleva PostgreSQL; `coordinator` añade
PostgreSQL 17 y se etiqueta como `TM_IMAGE` con el sufijo `-coordinator` (el worker,
`-worker`). Ambas registran la misma revisión Git. Los contenedores se crean con el
ID inmutable de su imagen, aunque la etiqueta cambie después.

| Contenedor | Rol | Límite Docker |
|---|---|---|
| tm-coordinator-1 … 3 (o 5) | API, Raft y su PostgreSQL local | 2 CPU, 2 GiB (compartidos con la base) |
| tm-worker-1 … N | Juega partidas (`TM_WORKER_SLOTS` a la vez) | 1 CPU, `TM_WORKER_MEMORY` (1 GiB) |

Los límites de CPU se recortan a las que ve Docker (`TM_COORDINATOR_CPUS` y
`TM_WORKER_CPUS` los cambian). Son topes, no reservas: mide con `docker stats`.

Cada coordinador guarda su estado local en `tm-state-N` y su base en
`tm-postgres-data-N` (volúmenes distintos: cada nodo tiene su copia del estado
replicado). PostgreSQL
corre dentro del contenedor del coordinador con `listen_addresses=''`: solo atiende
por socket, sin puerto ni contraseña. Ante `docker stop` el coordinador para primero
`tm serve` y luego PostgreSQL, dentro de 20 s; el worker tiene 90 s (`TM_WORKER_STOP_TIMEOUT`)
para terminar lo que juega y entregarlo.

La red `tm-net` es local al host. Solo se publica `127.0.0.1:(BASE+N)` hacia el 8000 de
cada coordinador. Los workers hablan con los coordinadores por la red, nunca con la base.

## Tokens

`start-cluster.sh` genera en cada arranque `TM_COORDINATOR_TOKEN` (entre coordinadores)
y `TM_WORKER_TOKEN` (workers ↔ coordinadores y descarga de bots), salvo que ya estén
exportados. Mínimo 16 caracteres. Sin token válido, las rutas `/internal/...`
responden 401. `worker.sh add` lee el token del clúster en marcha.

## Qué pasa cuando algo cae

| Falla | Efecto | Recuperación |
|---|---|---|
| Un worker (`docker kill`) | Sospechoso a los 3 s, perdido a los 10 s; sus intentos (`worker_lost`) se repiten en otro | `worker.sh start N` (encarnación nueva) |
| Un worker congelado o aislado | Igual; cuando vuelve, el líder le ordena descartar lo viejo y su resultado tardío se ignora | Se recupera solo |
| Retirada ordenada (`worker.sh remove N`, SIGTERM) | Acaba lo que juega, entrega y sale; no gasta reintentos | — |
| Un coordinador seguidor | El clúster no lo nota | `coordinator.sh start N`: se pone al día |
| El líder | Elección en unos segundos; el nuevo líder marca los intentos en curso como perdidos (`leader_changed`) y los repite con otra generación | `coordinator.sh start N` |
| Dos de cinco coordinadores | Sigue habiendo mayoría; con el líder entre ellos, una elección | Arrancarlos |
| Mayoría de coordinadores caída | Sin líder: la API responde 503 con `Retry-After`; no se acepta nada | Arrancar los necesarios |

Todo queda en el historial de eventos del torneo. Escenarios reproducibles:
`experiments/scenarios/` (`workers.sh`, `coordinators.sh`, `coordinator-restart.sh`).

## Persistencia y paradas

`stop-cluster.sh` retira los contenedores (workers primero) y conserva volúmenes
y red; el siguiente `start-cluster.sh` continúa donde estaba. Se pierden los
logs locales de Docker al eliminar los contenedores: guarda la evidencia antes.
`--volumes` borra los volúmenes de los coordinadores (los datos y torneos se
pierden); es la forma de cambiar el tamaño del grupo.

Si el volumen de una base tiene una versión mayor de PostgreSQL distinta de la de la
imagen, el entrypoint se niega a arrancar y no borra nada: respáldalo
(`docker run --rm -v tm-postgres-data-N:/d -v "$PWD":/b debian tar czf /b/pg.tgz /d`)
y elimina el volumen a mano antes de continuar.

## Diagnóstico

- `bash deploy/docker/cluster-status.sh`: imágenes, base de cada coordinador, rol y
  término de Raft, y workers según el líder.
- `docker logs --tail 100 tm-coordinator-N` / `tm-worker-N`.
- `curl http://127.0.0.1:800N/internal/raft/status`: rol, término, commit e índice
  aplicado de ese coordinador (sin token; no forma parte del contrato).
- `curl http://127.0.0.1:800N/api/v1/workers`: workers y su estado
  (`available`, `suspected`, `lost`) tal como los ve el líder.
- `tm verify --evidence DIR` comprueba las reglas I1–I6 sobre la evidencia de una ejecución.

La imagen es de laboratorio; no ofrece aislamiento seguro para código hostil. Los
bots se lanzan con un entorno mínimo (sin variables del worker, tokens incluidos).

## Modo sin Docker

Arranque en [ARRANQUE.md](ARRANQUE.md). `deploy/local/local-cluster.sh` lanza cada
coordinador con una instancia propia de PostgreSQL (`TM_LOCAL_HOME/postgres-N`,
solo socket Unix en `TM_LOCAL_HOME/run/pg-N`) y cada worker como un proceso; `kill`,
`pause`, `resume` y `restore` actúan sobre el proceso y sus descendientes. Los
tokens se guardan en `TM_LOCAL_HOME/run` (permisos 600). Lo que solo da Docker:
límites de CPU/memoria y aislamiento de archivos entre roles.
