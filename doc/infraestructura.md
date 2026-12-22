# Infraestructura externa y librerías

Qué usa el sistema además de su propio código y qué decisión distribuida **no**
toma cada pieza. Todas las operaciones distribuidas (elección de líder,
replicación, reenvío al líder, membresía, detección de fallos, reparto del
trabajo y reintentos) las hace el código del proyecto.

## Dependencias de ejecución

- **FastAPI (con Pydantic):** rutas HTTP y validación del JSON de cada petición.
  No elige réplica ni reenvía peticiones; el reenvío al líder es código propio.
- **uvicorn:** servidor HTTP de cada proceso. No balancea ni supervisa procesos.
- **psycopg:** driver hacia el PostgreSQL **local** de cada coordinador. No
  conoce a los demás nodos.

## Comunicación entre nodos

Con la biblioteca estándar de Python: `http.client` para Raft y el reenvío al
líder, y `urllib` en los workers. El código decide a quién llamar, con qué
plazos y cuándo reintentar.

## PostgreSQL

Almacenamiento transaccional de cada coordinador, con `fsync` y commit síncrono
encendidos y acceso solo por socket Unix dentro del nodo. Sin replicación,
réplicas de reserva ni conmutación por fallo: cada base guarda lo que su
coordinador aplica del log de Raft.

## Docker

Empaqueta cada coordinador y cada worker y los separa en contenedores. Sin
orquestador, sin política de reinicio y sin comprobaciones de salud que
reinicien contenedores: detectar caídas y elegir otro líder lo hacen Raft y el
registro de workers.

Las imágenes incluyen `iproute2` y los contenedores arrancan con la capacidad
`NET_ADMIN`, que solo permite cambiar la red del propio contenedor. Lo usan los
escenarios de red (`tc netem`) para retrasar o perder paquetes; el sistema no lo
necesita. Un bot también podría usarla dentro de su worker: los bots ya no están
aislados frente a código malicioso (límite declarado).

## Solo para desarrollo

- **pytest:** pruebas.
- **ruff:** estilo y errores comunes.

El panel web (`ui/`) usa solo la biblioteca estándar, la API pública y el estado
de Raft de cada coordinador; es una herramienta de observación, no parte del
sistema.
