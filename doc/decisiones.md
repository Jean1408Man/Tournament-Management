# Decisiones de arquitectura de la Fase 2

Qué se eligió para reemplazar a Ray y por qué. Las decisiones de la Fase 1 están
en [decisiones-fase1.md](decisiones-fase1.md); el diseño completo, en
[arquitectura.md](arquitectura.md).

## Registro de decisiones

Lo que en la Fase 1 cubría Ray, o el código propio apoyado en Ray.

| Requisito | Fase 1 Ray | Alternativas nativas | Diseño elegido | Razón / compromiso |
| --- | --- | --- | --- | --- |
| discovery | runtime (`ray start --address`) | estático / registro / gossip / DHT | Lista fija de coordinadores en configuración. Los workers reciben la misma lista y se presentan al líder en su primera espera de trabajo | El grupo es pequeño y fijo. Cambiar de coordinadores exige reconfigurar y reiniciar |
| membresía | runtime (`ray.nodes()`) | registro con latidos / gossip / coordinador | Coordinadores: grupo fijo. Workers: registro en la memoria del líder, alimentado por su espera de trabajo | Un solo observador, sin acuerdo entre nodos. Tras un cambio de líder, el registro se rehace con las primeras esperas |
| detección de fallos | aviso del runtime (lento; no ve workers congelados) | latidos con plazo / detector por fases / plazo del intento | Workers: sospechoso a los 3 s sin señal y perdido a los 10 s, más el plazo del intento. Coordinadores: plazos de elección de Raft | Detecta antes y cubre congelados. Bajo carga puede sospechar de un worker vivo; un sospechoso solo deja de recibir trabajo |
| estado | PostgreSQL único en el coordinador (sin actor) | disco local / primary-standby / log replicado / CRDT | Log replicado con Raft propio; cada coordinador aplica el log en su PostgreSQL local | Sobrevive a la caída de una minoría y se puede inspeccionar. Coste: una ronda con la mayoría por escritura |
| failover | no cubierto (sin head, todo se para; recuperación manual) | restart / election / reroute | Elección de líder entre 3 o 5 coordinadores; los seguidores reenvían al líder; los workers buscan al nuevo líder | Unos segundos de 503 durante la elección. Las partidas en curso se dan por perdidas y se repiten |
| ejecución remota | tarea de Ray | el coordinador empuja (RPC) / el worker pide / cola externa | El worker pide trabajo al líder por HTTP con espera larga; la misma espera sirve de latido | Los workers no abren puertos ni necesitan descubrirse. Coste: una espera abierta por worker |
| scheduling | lo decide el coordinador; Ray lo respeta con afinidad estricta | planificador central / work stealing / cada worker toma lo que quiera | Planificador único en el líder: reparte los huecos libres entre torneos por turnos | Sin carreras entre comprobar un hueco y ocuparlo. El líder es el cuello de botella |
| resultado remoto | `ObjectRef` con `ray.wait` y `ray.get` | almacén de objetos / id del trabajo + almacén de resultados / entrega directa | El worker entrega el resultado al líder, que lo propone al log y acusa recibo cuando está confirmado. Identidad: intento + generación | Si no llega el acuse, el worker lo reentrega; el duplicado se descarta |
| reintento | política propia (`max_retries=0` en Ray, nueva generación) | idempotencia / dedup / sin reintento | Clientes: `Idempotency-Key`. Partidas: intento nuevo con generación mayor, hasta 1 + 3; solo cuenta el resultado del intento vigente | Puede haber ejecuciones físicas repetidas, pero un único resultado aceptado por partida |
| recursos | recursos lógicos de Ray (`tm_worker: 1`) | huecos declarados / cuotas / sin límite | Cada worker declara sus huecos; máximo global de intentos simultáneos | Se añaden workers a mano; no hay autoescalado |
| observabilidad | runtime Ray (panel desactivado) + logs y eventos propios | panel externo / métricas / eventos y logs | Historial de eventos por torneo, `/workers` con lo que ve el líder, estado de Raft de cada coordinador, logs con torneo, partida, intento y worker, y registros de Raft (elecciones, términos, entradas confirmadas) | Sin métricas agregadas ni trazas distribuidas |

## Resto de decisiones

- **Comunicación:** HTTP con JSON en todos los canales de red (cliente,
  coordinadores entre sí, workers). Entre árbitro y bot, entrada y salida
  estándar con mensajes JSON por línea.
- **Identidad:**
  - coordinadores: identificador fijo en la configuración;
  - workers: nombre más una encarnación nueva en cada arranque;
  - operaciones de cliente: `Idempotency-Key`;
  - intentos: partida más generación;
  - bots: SHA-256 de sus bytes;
  - eventos: torneo más secuencia.
- **Propiedad del estado:** el líder es el único que escribe, y solo a través
  del log. El registro de workers y los intentos en vuelo viven solo en su
  memoria y se rehacen al cambiar de líder.
- **Durabilidad:** una operación se confirma cuando está en disco en la mayoría
  de los coordinadores (`fsync` y commit síncrono). Solo entonces se responde.
- **Replicación:** se replica el log completo de órdenes, incluidos los bytes de
  los bots, a todos los coordinadores. Los latidos de los workers no se replican.
- **Consistencia:** escrituras linealizables; lecturas en el líder tras
  confirmar el liderazgo con la mayoría.
- **Partición:** solo el lado con mayoría elige líder y confirma. Un líder en
  minoría deja de serlo y responde 503.
- **Recuperación:**
  - un coordinador que vuelve continúa desde su última entrada aplicada y
    recibe del líder lo que le falta;
  - un coordinador con el disco vacío no se une a un grupo que ya tiene datos;
  - un worker que vuelve se presenta con una encarnación nueva.
- **Reconciliación:** la de Raft. Un seguidor sustituye sus entradas no
  confirmadas que no coinciden con las del líder.
- **Backpressure:**
  - 16 torneos en curso como máximo (429);
  - 64 intentos simultáneos y los huecos de cada worker;
  - 1 MiB por bot;
  - un torneo que pasa demasiado tiempo sin capacidad queda bloqueado.
- **Seguridad:**
  - token de coordinadores para los mensajes entre ellos;
  - token de workers para pedir trabajo, entregar resultados y descargar bots;
  - el líder solo acepta un resultado del worker al que asignó el intento;
  - los bots corren con límites del sistema operativo y sin heredar el entorno.

## Mecanismos omitidos y por qué no hacen falta

- **Cambio de miembros de Raft en marcha:** el grupo de coordinadores es fijo.
- **Compactación del log y snapshots:** el log de un uso de laboratorio es
  pequeño. Queda como límite conocido.
- **Pre-vote:** check-quorum ya retira al líder aislado. El coste es alguna
  elección de más cuando vuelve un nodo.
- **Gossip, DHT y descubrimiento dinámico:** con un grupo fijo y pequeño basta
  una lista.
- **Sharding, consistent hashing, varios grupos Raft, 2PC o sagas:** todo el
  estado cabe en un único log, así que no hay transacciones entre grupos.
- **CRDT o diseño sin líder:** cada partida necesita un único resultado
  aceptado, es decir, consistencia fuerte.
- **Lecturas en seguidores o con *leases*:** romperían la linealizabilidad o
  dependerían de relojes.
- **Relojes sincronizados:** los plazos los mide el reloj del líder y las horas
  las fija el líder dentro de cada orden.
- **Replicación de PostgreSQL:** la replicación la hace Raft; cada PostgreSQL es
  local a su coordinador.
- **Almacén de objetos o reconstrucción por linaje:** los resultados son
  pequeños y van en el log.
- **Estado durable en los workers y adopción de partidas en curso:** se repite
  la partida, que es más simple y siempre correcto.
- **Replicar el registro de workers:** se rehace con las primeras esperas tras
  un cambio de líder.
- **Autoescalado y planificador general de recursos:** los workers se añaden a
  mano, cada uno con sus huecos.
- **Tolerancia bizantina:** los coordinadores y los workers son de confianza.
- **Autenticación de clientes y TLS:** fuera del alcance del laboratorio; queda
  como límite declarado.
- **Aislamiento de bots frente a código malicioso:** los límites del sistema
  operativo bastan para código de laboratorio; queda como límite declarado.
- **Recuperación tras perder el disco de un coordinador:** ese nodo no vuelve al
  grupo con el disco vacío.
