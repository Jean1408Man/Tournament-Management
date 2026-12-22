# Tournament Management

Plataforma distribuida para ejecutar torneos de bots de Nim. Un grupo de 3 o 5
coordinadores replica el estado con Raft (cada uno con su PostgreSQL local) y
reparte las partidas entre workers propios. Si un worker o el líder cae, la
partida se repite en otro sin perder ni duplicar resultados. Diseño completo:
[doc/arquitectura.md](doc/arquitectura.md).

Este README es el camino completo para alguien nuevo: arrancar el clúster,
abrir el panel web y jugar un torneo.

## 1. Requisitos y preparación

- **Linux (primera opción):** Docker Engine en marcha, al menos 8 GB de memoria
  disponibles para Docker, Git, Bash, `curl`, Python 3 y GNU `timeout`.
- **macOS:** Docker Desktop con al menos 8 GB asignados, Git, Bash, `curl`,
  Python 3 y GNU `timeout` (por ejemplo,
  `brew install coreutils`; comprueba que `timeout` esté en el `PATH`).
- **Windows:** Docker Desktop con backend WSL 2 y al menos 8 GB asignados.
  Ejecuta los comandos de esta guía en una distribución Linux de WSL 2, con
  Git, Bash, `curl`, Python 3 y GNU `timeout` instalados. Git Bash
  también sirve si tiene esas herramientas en el `PATH`.
- **Sin Docker (alternativa):** Linux o WSL 2 con Python 3.12,
  [uv](https://docs.astral.sh/uv/), `curl` y binarios de PostgreSQL
  (en Debian/Ubuntu: `sudo apt install postgresql`). Esta ruta no funciona
  directamente en macOS ni en Windows sin WSL.

Abre una terminal en la **raíz del repositorio** (la carpeta que contiene este
README) y ejecuta todos los comandos desde allí. En Linux Debian/Ubuntu, si
faltan las herramientas básicas, instala `git`, `curl` y `python3` con el
gestor de paquetes. Comprueba antes que `docker info` funciona; en Linux,
inicia Docker si está detenido y usa una cuenta con permiso para ejecutarlo.

La configuración por defecto sirve tal cual. La base de datos no necesita
contraseña: vive dentro del coordinador y solo atiende por su socket, sin
puerto de red. Para cambiar alguna opción (por ejemplo `TM_WORKERS` o
`TM_COORDINATOR_COUNT`), copia la
plantilla y edítala con cualquier editor, por ejemplo `nano .env`; el script de
arranque lee este archivo:

```bash
cp .env.example .env
```

En la ruta sin Docker, el clúster local crea su propia base de datos.

## 2. Arrancar el sistema

Con Docker: 3 coordinadores (o 5 con `TM_COORDINATOR_COUNT=5`), cada uno con su
PostgreSQL local, y los workers (`TM_WORKERS`, 3 por defecto) como contenedores
aparte. La construcción crea dos imágenes: la del worker, sin PostgreSQL, y la
del coordinador, con PostgreSQL 17:

```bash
bash deploy/docker/build-image.sh
```

```bash
bash deploy/docker/start-cluster.sh
```

Sin Docker, en Linux o desde una copia del repositorio dentro de WSL (`~/…`),
con los mismos parámetros (`TM_COORDINATOR_COUNT`, `TM_WORKERS`):

```bash
uv sync --locked --extra dev
```

```bash
bash deploy/local/local-cluster.sh start
```

En los dos casos el coordinador N atiende en `http://127.0.0.1:800N`
(8001, 8002, …); cualquiera acepta peticiones y las reenvía al líder. Está
listo cuando esto responde 200:

```bash
curl -i http://127.0.0.1:8001/ready
```

Los clientes (`lib.sh`, `load.py`, el panel) aceptan la lista completa en
`TM_API=http://127.0.0.1:8001,http://127.0.0.1:8002,...`; el script de
arranque imprime la línea exacta. Para provocar fallos a mano:

```bash
bash deploy/docker/coordinator.sh leader        # quién es el líder
bash deploy/docker/coordinator.sh kill 2        # SIGKILL al coordinador 2
bash deploy/docker/coordinator.sh start 2       # vuelve y se pone al día
bash deploy/docker/worker.sh add                # worker nuevo
bash deploy/docker/worker.sh remove 4           # retirada ordenada
```

Si no responde, consulta `bash deploy/docker/cluster-status.sh` y
`docker logs tm-coordinator-1` en la ruta Docker; en la ruta local, consulta
`bash deploy/local/local-cluster.sh status` y los registros en
`~/.local/share/tournament-management/logs/`.

## 3. Abrir la interfaz web

Deja el clúster en marcha. En **otra terminal**, situada en la raíz del
repositorio, arranca el panel. Si usaste Docker (Linux, macOS o Windows):

```bash
TM_UI_MODE=docker python3 ui/server.py
```

En Windows con Git Bash, si `python3` no existe, usa `python ui/server.py`.
Si usaste el clúster local de Linux o WSL:

```bash
TM_UI_MODE=local python3 ui/server.py
```

La terminal imprime una dirección parecida a
`http://127.0.0.1:8765/?token=...`. **Abre la dirección completa que imprimió
tu terminal** en el navegador; el token cambia en cada arranque. En WSL puedes
abrirla en el navegador de Windows. Mantén esta segunda terminal abierta
mientras uses el panel. Allí verás los workers, torneos, eventos y registros.

Para la demostración, entra en **Ejecuciones → Torneo a medida**, elige
**round-robin**, 4 participantes y los bots `optimal` y `random_bot`, y pulsa
**Ejecutar**. El panel crea el torneo y lo sigue hasta terminar. Mira
**Torneos**, selecciona el torneo nuevo y observa sus eventos.

Si la página muestra una franja amarilla, comprueba que elegiste el mismo modo
(`docker` o `local`) que el clúster y que la API responde en `/ready`. Para
detalles de cada botón, consulta [ui/README.md](ui/README.md).

## 4. Cómo funciona la recuperación

1. El worker muere con la partida en marcha; el líder deja de oírlo (sospechoso a
   los 3 s, perdido a los 10 s) y el intento termina como **fallo de
   infraestructura**, no como derrota de ningún bot. Si cae el líder, el nuevo
   líder da por perdidos los intentos en curso y los repite.
2. El coordinador emite **otro intento** de la misma partida, con una generación
   mayor, en otro worker.
3. Solo se acepta el resultado del intento vigente: si el viejo llegara tarde,
   se descarta. Cada partida termina con **un único resultado**.
4. Todo esto queda en el historial de eventos del torneo, en PostgreSQL.

Qué promete cada respuesta: [doc/semantics.md](doc/semantics.md).

## 5. Parar

Si arrancaste con Docker (`--volumes` además borra los datos, necesario para
pasar de 3 a 5 coordinadores):

```bash
bash deploy/docker/stop-cluster.sh
```

Si arrancaste sin Docker:

```bash
bash deploy/local/local-cluster.sh stop
```

Los datos se conservan hasta el próximo arranque.

## Dónde seguir

- [doc/arquitectura.md](doc/arquitectura.md): diseño del sistema distribuido (servicio, arquitectura, componentes, operación de extremo a extremo y fallos).
- [doc/decisiones.md](doc/decisiones.md): decisiones de arquitectura de la Fase 2 y mecanismos omitidos.
- [doc/infraestructura.md](doc/infraestructura.md): infraestructura externa y librerías.
- [doc/pruebas-fase2.md](doc/pruebas-fase2.md): pruebas de la Fase 2.
- [doc/registro-experimental.md](doc/registro-experimental.md): registro experimental de la Fase 3 (escenario, afirmación, predicción, evidencia y resultado de cada experimento).
- [doc/comparacion.md](doc/comparacion.md): comparación de la Fase 1 (Ray) con la Fase 2.
- [doc/api-contract.md](doc/api-contract.md): contrato HTTP.
- [doc/decisiones-fase1.md](doc/decisiones-fase1.md), [doc/mapa-middleware.md](doc/mapa-middleware.md) y [doc/campaign-fase1/](doc/campaign-fase1/resultados.md): decisiones, mapa del middleware y campaña de fallos y carga de la Fase 1, con Ray.
- [deploy/README.md](deploy/README.md) y [deploy/OPERATIONS.md](deploy/OPERATIONS.md): despliegue y operación.
- [ui/README.md](ui/README.md): panel web para ver workers, torneos, partidas, eventos y logs, y lanzar escenarios.

## Desarrollo

Python 3.12, con las dependencias bloqueadas en `uv.lock`. La
configuración usa variables `TM_*` (argumentos > entorno > valores por
defecto; `.env.example` las documenta). Pruebas y estilo:

```bash
uv run pytest
```

```bash
uv run ruff check .
```

Las pruebas de integración necesitan PostgreSQL (`TM_TEST_DATABASE_URL`) y
Linux: [tests/integration/README.md](tests/integration/README.md).

## Uso de IA

```yaml
ai_use:
  used: true
  tools:
    - ChatGPT
    - Claude
  activities:
    - architecture discussion
    - implementation
    - debugging
    - test generation
  verification:
    - unit and integration tests with pytest
    - fault and workload campaign in Docker and WSL
    - independent verification of campaign evidence with tm verify
    - manual review of proposed changes
```