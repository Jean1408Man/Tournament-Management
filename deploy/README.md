# Despliegue

Todo lo necesario para levantar el sistema, con Docker o sin él. Guías:
[ARRANQUE.md](ARRANQUE.md) (puesta en marcha) y [OPERATIONS.md](OPERATIONS.md)
(operación y recuperación).

## `docker/` — clúster de contenedores

Se ejecutan con bash desde cualquier carpeta.

- `Dockerfile`: dos imágenes con el mismo paquete y sus dependencias
  bloqueadas: `worker` (sin PostgreSQL) y `coordinator` (con PostgreSQL 17 y su
  base local).
- `entrypoint.sh`: elige el rol del contenedor (`coordinator` o `worker`). En el
  coordinador arranca antes PostgreSQL, solo por socket, y vigila los dos
  procesos: si uno termina, para el otro y el contenedor sale con error.
- `build-image.sh`: construye las dos imágenes; es el único script que descarga.
- `start-cluster.sh`: red, volúmenes, 3 o 5 coordinadores (`TM_COORDINATOR_COUNT`)
  y los workers (`TM_WORKERS`), con tokens generados, esperas (líder elegido,
  workers disponibles) y diagnóstico si algo falla.
- `cluster-status.sh`: imágenes, base de cada coordinador, rol de Raft de cada uno
  y workers según el líder.
- `coordinator.sh stop|kill|start N` y `leader|follower`: un coordinador concreto.
- `worker.sh add [N]|remove N|kill N|start N`: workers con el clúster en marcha
  (`remove` es la retirada ordenada con SIGTERM).
- `stop-cluster.sh [--volumes]`: retira los contenedores (workers primero, con
  hasta 90 s para entregar lo que juegan). Conserva volúmenes y red salvo con
  `--volumes`, que borra los de los coordinadores (necesario para cambiar de 3 a 5).
- `common.sh`: funciones compartidas y valores por defecto (no se ejecuta solo).
  Los límites de CPU se recortan a las que ve Docker.

Cada coordinador monta sus volúmenes `tm-state-N` y `tm-postgres-data-N`; los
workers no tienen PostgreSQL ni acceso a ninguna base. Un worker baja los bots
del coordinador líder con su token.

## `local/` — sin Docker (Linux o WSL)

- `local-cluster.sh`: N coordinadores, cada uno con su PostgreSQL, y los workers
  como procesos (`start`, `stop`, `status`, `leader`, `kill|pause|resume|restore
  NOMBRE`, `add-worker N`, `remove-worker N`, `reset`). NOMBRE es
  `coordinator-N` o `tm-worker-N`.

El contrato OpenAPI se regenera con `contracts/export-openapi.py`.
