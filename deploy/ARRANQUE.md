# Arranque: con Docker o sin Docker

Los dos modos ejecutan lo mismo: un grupo de 3 o 5 coordinadores (API + Raft, cada
uno con su PostgreSQL local, que solo atiende por socket) y los workers que juegan
las partidas. Cambia dónde vive cada pieza:

| | Con Docker | Sin Docker |
|---|---|---|
| Dónde corre | Contenedores `tm-coordinator-N` (con PostgreSQL dentro) y `tm-worker-N` | Procesos de Linux/WSL |
| Datos | Volúmenes `tm-state-N`, `tm-postgres-data-N` | `~/.local/share/tournament-management/` (`TM_LOCAL_HOME`) |
| Persisten al parar | Sí | Sí |
| Límites de CPU y memoria, aislamiento | Sí | No: todo comparte la máquina |

El coordinador N atiende en `127.0.0.1:(TM_API_BASE_PORT + N)`: 8001, 8002, ...
Cualquiera acepta peticiones y reenvía al líder. Usa **un modo a la vez**.

## Con Docker

Requisitos: Docker en marcha y bash. `.env` es opcional (copia de `.env.example`).

```bash
bash deploy/docker/build-image.sh
bash deploy/docker/start-cluster.sh                       # 3 coordinadores, 3 workers
TM_COORDINATOR_COUNT=5 TM_WORKERS=4 bash deploy/docker/start-cluster.sh
```

Al terminar imprime la línea `export TM_API=...` con todas las direcciones para los
clientes. Para pasar de 3 a 5 coordinadores (o al revés) hay que empezar con nodos
vacíos: `bash deploy/docker/stop-cluster.sh --volumes` borra los datos y permite
arrancar con el otro tamaño.

```bash
curl -i http://127.0.0.1:8001/ready
bash deploy/docker/cluster-status.sh
bash deploy/docker/coordinator.sh leader
bash deploy/docker/coordinator.sh kill 2 ; bash deploy/docker/coordinator.sh start 2
bash deploy/docker/worker.sh add ; bash deploy/docker/worker.sh remove 4
bash deploy/docker/stop-cluster.sh
```

## Sin Docker

Requisitos: Linux o WSL 2, `uv sync --locked --extra dev`, `curl` y los binarios de
PostgreSQL (`sudo apt install postgresql`). Mismos parámetros:

```bash
TM_COORDINATOR_COUNT=3 TM_WORKERS=3 bash deploy/local/local-cluster.sh start
bash deploy/local/local-cluster.sh status      # roles, líder y workers
bash deploy/local/local-cluster.sh kill coordinator-2
bash deploy/local/local-cluster.sh restore coordinator-2
bash deploy/local/local-cluster.sh add-worker 4
bash deploy/local/local-cluster.sh remove-worker 4
bash deploy/local/local-cluster.sh stop        # los datos se conservan
bash deploy/local/local-cluster.sh reset --yes # los borra
```

Aquí `kill coordinator-N` mata el servicio pero su PostgreSQL sigue en marcha; en
Docker cae el nodo entero. Para pruebas de nodo caído, usa Docker.
