# Tournament Management: diseño del sistema

Este documento describe la arquitectura del sistema sin Ray: sus nodos, procesos,
comunicación, garantías y comportamiento ante fallos. Sigue la plantilla del
informe de arquitectura de la asignatura. Los nombres técnicos en inglés
(*log*, *term*, *leader*, *quorum*) se mantienen cuando son el término habitual.

---

## 0. Resumen

**Problema.** Un torneo de bots de Nim tiene muchas partidas casi
independientes. Hay que repartirlas entre varias máquinas, sin perder ni
duplicar resultados aunque las máquinas fallen, y mostrar el progreso en vivo.

**Solución.** El sistema tiene tres roles:

- **Clientes**: usan la API HTTP para registrar bots, crear y cancelar torneos
  y seguir sus eventos.
- **Coordinadores** (5 nodos): guardan el estado completo del sistema y deciden
  qué partida se juega y en qué worker. Solo uno, el **líder**, decide en cada
  momento; los demás (**seguidores**) copian sus decisiones.
- **Workers** (N nodos, recomendados 3 o más): juegan las partidas. No guardan nada.

El sistema tolera la caída simultánea de **cualquier par de componentes**:
dos procesos, dos nodos, o un proceso y un nodo distinto. Lo que se confirmó al
cliente sobrevive; la partida que se estaba jugando se repite en otro worker.

![Contexto](#diagrama-de-contexto)

<a id="diagrama-de-contexto"></a>

```mermaid
flowchart LR
    CL["Clientes<br/>(HTTP)"]
    subgraph GR["Coordinadores (5)"]
        L["Líder"]
        S["4 seguidores"]
        L <-- "replican el log" --> S
    end
    subgraph WK["Workers (N ≥ 3 recomendado)"]
        W["Agentes"]
    end
    CL -- "a cualquier coordinador;<br/>el seguidor reenvía al líder" --> GR
    W -- "piden trabajo, entregan resultados" --> L
```

---

## 1. Servicio y garantías

### 1.1 Clientes

- **Autores de bots**: suben el código de un bot.
- **Organizadores**: crean torneos con bots registrados y los cancelan.
- **Observadores**: consultan torneos y partidas, y reciben sus eventos en vivo.
- **Operador**: despliega el sistema, consulta el estado de los workers y añade
  o retira workers.

Todos usan la misma API HTTP (contrato 1.2.0). Un cliente puede hablar con
cualquier coordinador (ver 2.3).

### 1.2 Operaciones

| Operación | Efecto |
| --- | --- |
| Registrar un bot | Guarda su código (hasta 1 MiB) bajo una clave de idempotencia. Se puede consultar después. |
| Crear un torneo | Torneo de eliminación o de todos contra todos, con clave de idempotencia. |
| Consultar un torneo | Estado, partidas, clasificación o cuadro. |
| Cancelar un torneo | Detiene lo pendiente. Un torneo ya terminado conserva su resultado. |
| Seguir los eventos | Historial y eventos en vivo, reanudables desde un punto. |
| Consultar workers | Estado de cada worker y su capacidad. |
| Consultar salud | Si un nodo está vivo y puede atender. |

### 1.3 Garantías observables

| Garantía | Qué observa el cliente | Sección que la sostiene |
| --- | --- | --- |
| Lo confirmado es durable | Una respuesta 201, 202 o 200 significa que la operación está en disco de al menos 3 de los 5 coordinadores. Sobrevive a la caída de dos componentes cualesquiera. | 3.4, 3.5 |
| Repetir es seguro | Repetir un registro o una creación con la misma clave devuelve el mismo recurso, aunque haya cambiado el líder. La misma clave con otro contenido da 409. | 3.5 |
| Un resultado por partida | Cada partida tiene a lo sumo un resultado aceptado, y solo del intento vigente. Un resultado de un intento anterior queda descartado y registrado. | 3.5, 3.9 |
| El fallo de infraestructura no es derrota | Si un worker cae, se aísla, se congela o vence un plazo, la partida se repite. Ningún bot pierde por ello. | 3.8, 3.9 |
| El torneo avanza con resultados aceptados | El cuadro o la clasificación se calculan solo con resultados aceptados, según el formato. | 3.5 |
| Cancelar es definitivo | Tras cancelar, no se emite ni se acepta nada de ese torneo. | 3.5, 3.7 |
| Los eventos no se pierden | Cada torneo tiene eventos numerados sin huecos. Se entregan al menos una vez; lo recibido por el cliente sigue en el historial. | 3.2, 3.5 |
| Lecturas actualizadas | Una lectura devuelve al menos todas las escrituras confirmadas antes de empezar (ver 1.4). | 3.1, 3.2 |

### 1.4 Modelo de consistencia

- **Escrituras:** linealizables. Una escritura es visible en todos los
  coordinadores en el orden del log; la respuesta llega solo cuando la orden
  está confirmada y aplicada en el líder.
- **Lecturas:** linealizables. El líder confirma con una mayoría que sigue
  siendo líder, espera a aplicar todo lo confirmado hasta ese momento y solo
  entonces lee. Un seguidor no responde lecturas; reenvía.
- **Eventos:** orden total por torneo (número `sequence`, sin huecos) y entrega
  *al menos una vez*. Al reconectar, el cliente da su último evento y recibe lo
  posterior; puede llegar repetido el último, y lo descarta por su identificador.
- **Partidas:** un resultado aceptado por partida. No se garantiza una única
  ejecución física del bot: una partida puede jugarse más de una vez, pero solo
  un resultado cuenta.

### 1.5 Límites declarados

- **Disponibilidad:** tras la caída del líder hay un intervalo de segundos en el
  que escrituras y lecturas responden 503 con indicación de reintentar.
- **Capacidad:** con 16 torneos en curso, crear otro responde 429 y no guarda
  nada.
- **Bloqueo:** un torneo queda bloqueado si una partida agota sus intentos (1 +
  3) o si no hay capacidad durante un tiempo largo (anexo A).
- **Fuera de alcance:**
  - rendimiento medido;
  - aislamiento frente a bots maliciosos: los límites son de recursos, no un entorno cerrado;
  - pérdida permanente del disco de un coordinador: ese nodo no vuelve al grupo.

---

## 2. Arquitectura sin Ray

La primera versión del proyecto usó Ray como middleware. Ray llevaba cada
partida a un worker, avisaba de la caída de un worker, guardaba la lista de
nodos y era el único punto central, su *head*. Este diseño sustituye cada una
de esas funciones por un mecanismo propio y explícito.

### 2.1 Nodos y procesos

```mermaid
flowchart LR
    CL[Clientes] -- "HTTP" --> API
    subgraph CO["Nodo coordinador (×5)"]
        API["Puerta de entrada"] --- RAFT["Nodo de consenso (Raft)"]
        PLAN["Planificador<br/>(solo en el líder)"] --- RAFT
        RAFT --- APPLY["Aplicación del log"]
        RAFT -- "SQL, socket Unix" --> PG[("PostgreSQL local")]
        APPLY -- "SQL, socket Unix" --> PG
    end
    RAFT <-- "votos, entradas del log,<br/>peticiones reenviadas" --> OT["Los otros 4 coordinadores"]
    subgraph WK["Nodo worker (×N)"]
        AG["Agente"] --> REF["Árbitro"]
        REF -- "stdin / stdout" --> B1["Bot 1"]
        REF -- "stdin / stdout" --> B2["Bot 2"]
    end
    AG -- "espera de trabajo (también latido),<br/>resultados, descarga de bots" --> RAFT
```

- **Nodo coordinador** (5). Aloja dos procesos:
  - el **servicio del coordinador**, un proceso Python con hilos: puerta de
    entrada, nodo de consenso (un hilo por cada otro coordinador, un hilo de
    temporizadores y un hilo que aplica el log) y el planificador, que solo
    trabaja en el líder;
  - **PostgreSQL**, en el mismo nodo, solo por socket Unix y sin puerto de red.
    Guarda el log de consenso y el estado del sistema.

  Si uno de los dos procesos termina, el nodo entero se detiene. No queda un
  coordinador a medias.
- **Nodo worker** (N ≥ 3 recomendado). Aloja un proceso, el agente, con un hilo de árbitro
  por cada hueco. Cada partida lanza dos procesos de bot con límites. No tiene
  base de datos ni volumen.

### 2.2 Canales

| Canal | Contenido | Protección |
| --- | --- | --- |
| Cliente → coordinador | API HTTP pública | Ninguna (ver 2.6) |
| Coordinador ↔ coordinador | Votos, entradas del log, peticiones reenviadas | Token de coordinadores |
| Worker → líder | Espera de trabajo, entrega de resultados, descarga de bots | Token de workers |
| Servicio → PostgreSQL | SQL por socket Unix | Solo accesible dentro del nodo |
| Árbitro ↔ bot | Entrada y salida estándar, protocolo de bots | Límites de procesos |

Todos los canales de red usan HTTP con JSON sobre el puerto del coordinador,
salvo el de árbitro-bot.

### 2.3 Descubrimiento y arranque

- **Coordinadores.** Cada coordinador conoce la lista fija de los otros cuatro
  en su configuración. El grupo es fijo; no cambia en marcha.
- **Clientes.** Reciben una lista de direcciones de coordinadores de quien
  despliega el sistema (en la implementación, la variable `TM_API` con
  direcciones separadas por comas). Prueban en orden hasta que uno responde.
  Si uno responde 503, prueban el siguiente y repiten la petición con la misma
  clave de idempotencia.
- **Un coordinador que no es líder** reenvía la petición completa al líder y
  devuelve su respuesta. Si no conoce líder, responde 503. La petición reenviada
  va marcada para que no vuelva a reenviarse.
- **Workers.** Reciben la misma lista por configuración. Cada worker se presenta
  al líder en su primera espera de trabajo; si el coordinador que le responde no
  es el líder, le indica quién lo es.

### 2.4 Qué hacía Ray y quién lo asume ahora

| Función | Antes (Ray) | Ahora |
| --- | --- | --- |
| Formar el clúster y saber quién está | Ray (GCS) | Lista fija de coordinadores; los workers se presentan al líder |
| Llevar la partida al worker | Tarea de Ray | El agente pide trabajo al líder por HTTP |
| Elegir el worker | Afinidad de Ray | El planificador del líder, con los huecos que declara cada worker |
| Limitar partidas por worker | Recurso lógico de Ray | Cada worker declara sus huecos |
| Devolver el resultado | `ObjectRef` | El worker lo entrega al líder; el acuse llega cuando está confirmado |
| Detectar un worker caído | Aviso de Ray (lento) | Latidos en la espera de trabajo; sospecha y pérdida por tiempo |
| Reintentar | Política de Ray | Planificador, con nueva generación |
| Cancelar un intento | Cancelación de tarea | La orden viaja en la respuesta a la espera de trabajo |
| Sobrevivir a la caída del nodo central | No cubierto (head de Ray) | Cinco coordinadores con consenso |

### 2.5 Decisiones de diseño

| Requisito | Alternativas consideradas | Diseño elegido | Razón y compromiso |
| --- | --- | --- | --- |
| Estado replicado | Replicación de PostgreSQL (primary/standby); actor de Ray; consenso propio sobre log | Consenso propio (Raft) sobre una base local por coordinador | El log replicado es el mecanismo central y debe poder inspeccionarse. Coste: una ronda con la mayoría por escritura |
| Consistencia de lecturas | Lecturas locales de seguidores; lecturas del líder sin comprobar liderazgo | Lectura del líder tras confirmar liderazgo con la mayoría | Evita leer estado viejo tras una partición. Coste: latencia de una ronda |
| Descubrimiento | Registro dinámico; gossip; DHT | Lista fija en configuración | El grupo es pequeño y fijo; no hace falta descubrimiento dinámico |
| Detección de fallos | Detector por fases; aviso del runtime | Latidos con sospecha y pérdida por tiempo | Detección propia y más rápida; cubre workers congelados |
| Planificación | Scheduler general; colas de trabajo | Un planificador en el líder | Sin carreras entre comprobar un hueco y ocuparlo. Coste: el líder es el cuello de botella |
| Reintentos | Sin reintentos; reintento del runtime | Reintento del planificador con generación mayor | Se garantiza un resultado aceptado por partida, no una ejecución física |
| Identidad de intentos | Contador global; identificador aleatorio | Partida + generación + encarnación del worker | Permite descartar resultados tardíos sin ambigüedad |
| Código de bots | Servicio de artefactos aparte; sistema de ficheros compartido | Bytes dentro del log, guardados en la base de cada coordinador | Todos tienen los bytes sin almacén adicional. Coste: el log es más grande |
| Límite de carga | Sin límite; cola sin fin | 16 torneos en curso (429); 64 intentos simultáneos | Backpressure explícito: nada se acepta sin capacidad |

### 2.6 Modelo de confianza y seguridad

- **Clientes.** No se autentican en este diseño. Cualquiera con acceso a la red
  puede registrar bots y crear torneos. Los límites son de tamaño (1 MiB por
  bot), de cantidad (16 torneos en curso) y de tiempo de ejecución. **Limitación
  declarada:** un cliente malicioso puede llenar el sistema hasta el límite de
  torneos.
- **Coordinadores.** Confían entre sí. El token de coordinadores autentica sus
  mensajes internos y rechaza peticiones de fuera del grupo.
- **Workers.** Tienen un token de workers para hablar con el líder. Un worker
  con token válido puede declarar resultados; el líder comprueba que el resultado
  viene del worker asignado al intento.
- **Bots.** Son código de los usuarios, ejecutado como procesos aparte con
  límites de memoria, salida y tiempo, sin heredar el entorno del worker. No
  están aislados en un contenedor ni protegidos frente a código malicioso.
- **Disco.** Cada coordinador confía en su disco. La base solo acepta conexiones
  por socket Unix dentro del nodo.

### 2.7 Política ante particiones

El sistema prioriza **consistencia** sobre **disponibilidad**. Solo el lado que
tiene mayoría (3 de 5 coordinadores) puede confirmar escrituras y elegir líder.
Un coordinador aislado en minoría deja de ser líder si lo era, no confirma nada
y responde 503. Cuando se repara la red, adopta el término mayor y reemplaza sus
entradas no confirmadas. Un worker aislado de su líder deja de recibir trabajo
nuevo; si el intento que jugaba vence su plazo, se repite en otro worker.

El coste es el 503 durante la elección y la pérdida de disponibilidad de una
partida en la parte aislada.

---

## 3. Fichas por componente

Cada ficha sigue la misma plantilla: responsabilidad, ubicación, entradas y
salidas, estado, dependencias, protocolo, cómo decide, por qué y ante fallos.

### 3.1 Puerta de entrada

- **Responsabilidad:** atender a los clientes desde cualquier coordinador.
- **Ubicación:** el servicio de cada coordinador.
- **Entradas y salidas:** peticiones de la API; respuestas y flujos de eventos.
- **Estado:** ninguno durable. En memoria, las peticiones que esperan confirmación.
- **Dependencias:** nodo de consenso (quién es el líder, proponer órdenes,
  confirmar lecturas) y estado replicado.
- **Protocolo:** HTTP y eventos en vivo (SSE). El reenvío al líder también es HTTP
  con el token de coordinadores y va marcado.
- **Cómo decide:**
  - **En un seguidor:** reenvía la petición al líder y devuelve su respuesta. Sin
    líder conocido, responde 503.
  - **Escritura en el líder:** valida la petición contra el estado (409, 413, 415,
    422 sin tocar el log), la convierte en una orden, la propone y responde al
    confirmarse y aplicarse.
  - **Lectura en el líder:** confirma el liderazgo con la mayoría, espera a
    aplicar lo confirmado y lee su base.
  - **Eventos:** el líder envía el historial a partir del último evento que
    tiene el cliente y después cada evento en cuanto se aplica.
- **Por qué:** el cliente no necesita conocer al líder, y el contrato no depende
  de la topología.
- **Ante fallos:**
  - Escritura no confirmada a tiempo (líder caído o sin mayoría): 503; el cliente
    reintenta con su clave.
  - Flujo de eventos con el líder caído: el flujo termina con un evento de error
    y el cliente reconecta a cualquier coordinador desde su último evento.

### 3.2 Nodo de consenso (Raft)

- **Responsabilidad:** que los cinco coordinadores acuerden la misma secuencia de
  órdenes y que haya como mucho un líder por *term*.
- **Ubicación:** hilos del servicio de cada coordinador. Un único cerrojo protege
  su estado; nunca se mantiene mientras se espera a la red o al disco.
- **Entradas y salidas:**
  - recibe propuestas de la puerta de entrada y del planificador;
  - intercambia votos y entradas con los otros cuatro;
  - entrega las entradas confirmadas a la aplicación del log, en orden.
- **Estado:**
  - en su PostgreSQL local: el *term* actual, el voto de ese *term* y el log
    (cada entrada con su índice, su *term* y su orden);
  - en memoria: su rol, el líder conocido y el índice confirmado. El líder
    conoce además hasta dónde ha llegado cada seguidor.
- **Dependencias:** su PostgreSQL local y la red hacia los otros cuatro.
- **Protocolo:** todos los mensajes llevan el token de coordinadores.
  - *RequestVote*: el candidato envía su *term* y el índice y *term* de su última
    entrada; la respuesta indica si vota.
  - *AppendEntries*: el líder envía su *term*, el índice y *term* de la entrada
    previa, las entradas nuevas (lotes de hasta 4 MiB) y el índice confirmado.
    Sin entradas, es el latido.
- **Cómo decide:**
  - **Elección:** un seguidor que no recibe latidos durante un tiempo aleatorio
    entre 1,5 y 3 s pasa a candidato, sube su *term*, se vota y pide votos. Gana
    con 3 de 5.
  - **Voto:** cada nodo vota una vez por *term*, y solo por un candidato cuyo log
    esté al menos tan actualizado como el suyo (compara el *term* de la última
    entrada y, si son iguales, la longitud).
  - **Copia:** un seguidor acepta entradas solo si coincide la entrada previa. Si
    hay conflicto, borra desde ahí. Nunca borra una entrada confirmada.
  - **Confirmación:** una entrada se confirma cuando está en 3 nodos y es del
    *term* actual del líder. Al ser elegido, el líder añade una entrada vacía para
    confirmar lo heredado.
  - **Términos:** quien recibe un *term* mayor adopta ese *term*; un líder que lo
    recibe deja de serlo.
  - **Mayoría perdida:** un líder que no alcanza a la mayoría durante un plazo de
    elección se retira.
  - **Persistencia:** *term*, voto y entradas se escriben en disco antes de
    responder. PostgreSQL se configura con `fsync` y `synchronous_commit`
    activados; el nodo no arranca si no lo están.
- **Por qué:**
  - Con cinco nodos, cualquier par puede caer y quedan tres, que son mayoría.
  - Un voto por *term* impide dos líderes en el mismo *term*.
  - Lo confirmado está en tres discos, y la regla de voto garantiza que el
    nuevo líder lo tiene.
  - El grupo es fijo. Son cinco por tolerancia, no por carga: todas las
    escrituras pasan por el líder, así que añadir coordinadores no añade
    capacidad.
  - Es implementación propia porque es el mecanismo central del sistema, y
    debe poder inspeccionarse.
- **Ante fallos:**
  - *Cae un seguidor:* el líder sigue con mayoría. Al volver, recibe las entradas
    que le faltan.
  - *Cae el líder:* un seguidor es elegido en segundos.
  - *Líder aislado:* no confirma nada y se retira (2.7).
  - *Nodo sin datos:* solo se une si el grupo se está creando. Un nodo que haya
    perdido su voto podría votar dos veces, así que se niega a arrancar.

### 3.3 Aplicación del log y estado replicado

- **Responsabilidad:** convertir cada orden confirmada en cambios de las tablas,
  igual en los cinco coordinadores.
- **Ubicación:** un hilo del servicio de cada coordinador; escribe en su
  PostgreSQL local.
- **Entradas y salidas:** entradas confirmadas en orden; produce tablas
  actualizadas y eventos, y avisa a quien esperaba la orden.
- **Estado (replicado):**
  - bots, con sus bytes y su SHA-256;
  - torneos y partidas;
  - intentos, con su generación; el worker asignado queda en el evento «intento
    entregado». Quién tiene asignado cada intento, con su encarnación, lo sabe el
    líder en su memoria, que es quien comprueba los resultados;
  - resultados, historial de eventos y claves de idempotencia;
  - índice de la última entrada aplicada.
- **Dependencias:** nodo de consenso y su PostgreSQL local.
- **Protocolo:** órdenes en JSON dentro del log:
  - registrar bot (con sus bytes);
  - crear torneo;
  - emitir intento;
  - intento entregado al worker;
  - informar resultado;
  - intento fallido o perdido;
  - cancelar o bloquear torneo;
  - entrada vacía de un líder nuevo.
- **Cómo decide:**
  - **Una transacción por entrada.** La aplicación de una entrada y el avance de
    su índice se confirman juntos. Tras una caída no se repite ni se salta
    ninguna entrada.
  - **Determinismo.** El líder fija dentro de cada orden los identificadores y la
    hora. Aplicar no consulta el reloj ni usa aleatoriedad, así que los cinco
    coordinadores llegan al mismo estado.
  - **Las comprobaciones que deciden se hacen al aplicar:**
    - *Idempotencia:* una petición repetida devuelve el mismo recurso.
    - *Límite de torneos:* si se supera, la orden no cambia nada y la respuesta es 429.
    - *Resultado:* se acepta solo si es del intento vigente de una partida en
      curso de un torneo en curso. Lo demás se registra como descartado, con su motivo.
  - **Avance del torneo:** se recalcula a partir de los resultados aceptados.
- **Por qué:** el log guarda órdenes, no filas. Es compacto, se lee como la
  historia del sistema y su replay da el mismo estado. A cambio, aplicar debe ser
  determinista. Solo se replica lo durable; el estado que cambia cada segundo
  (latidos) vive en la memoria del líder.
- **Ante fallos:** un coordinador que vuelve continúa desde su última entrada
  aplicada.

### 3.4 PostgreSQL local

- **Responsabilidad:** guardar en disco el log de consenso, el *term*, el voto y
  las tablas del estado. Da transacciones y durabilidad dentro de un nodo.
- **Ubicación:** cada nodo coordinador, con su propio volumen de datos.
  Escucha solo por socket Unix y sin contraseña: ningún otro nodo puede
  conectarse.
- **Replicación: no hay.** Cada coordinador tiene una base independiente. No
  hay réplicas de streaming, standby ni replicación lógica de PostgreSQL. Las
  cinco bases se mantienen iguales porque cada una aplica las mismas entradas
  del log de consenso, no porque PostgreSQL las copie.
- **Entradas y salidas:** SQL del servicio del coordinador.
- **Estado:** todo lo durable del nodo.
- **Dependencias:** el disco del nodo.
- **Cómo decide:** no decide nada. Cada confirmación espera a que el dato esté
  en disco; esa espera no se desactiva.
- **Por qué:** una base transaccional local ofrece atomicidad y durabilidad sin
  que el sistema tenga que implementarlas. La replicación no se delega a la base
  porque el consenso propio es el que garantiza el orden y la mayoría.
- **Ante fallos:** si cae el proceso, cae el nodo. Al volver, la base rehace su
  registro de cambios (WAL) y el nodo se reincorpora desde su último estado
  confirmado. Si el disco se pierde, el nodo no vuelve al grupo.

### 3.5 Almacén de bots

- **Responsabilidad:** guardar el código de cada bot y entregarlo a los workers.
- **Ubicación:** una tabla en la base de cada coordinador. Las descargas las
  sirve el líder.
- **Entradas y salidas:** los bytes llegan dentro de la orden de registro; salen
  en la descarga de bots, con el token de workers.
- **Estado:** bytes de cada bot, identificados por su SHA-256.
- **Dependencias:** aplicación del log.
- **Protocolo:** HTTP; el cuerpo son los bytes del bot sin transformar.
- **Cómo decide:** al aplicar el registro, verifica el hash y guarda los bytes en
  la misma transacción que el resto del bot.
- **Por qué:** los bytes viajan en el log, así que todos los coordinadores los
  tienen sin almacén adicional, y el registro es todo o nada.
- **Ante fallos:** si el líder cae durante una descarga, el worker la reintenta
  con el nuevo líder hasta un plazo. Si no lo consigue, el intento falla por
  infraestructura y se repite.

### 3.6 Planificador

- **Responsabilidad:** decidir qué partida se juega y en qué worker, vigilar los
  plazos, repetir lo que falla y dar por perdidas las partidas en curso al cambiar el líder.
- **Ubicación:** un bucle del servicio de cada coordinador. Solo trabaja en el líder.
- **Entradas y salidas:**
  - lee el estado replicado, el registro de workers y los resultados que llegan;
  - propone órdenes al log;
  - entrega trabajo y cancelaciones a los workers, en la respuesta a su espera.
- **Estado:** en memoria, reconstruido al ser elegido: intentos en vuelo con su
  plazo, turnos entre torneos y esperas entre reintentos.
- **Dependencias:** nodo de consenso, estado replicado y registro de workers.
- **Protocolo:** propone órdenes al log y entrega el trabajo en la respuesta a la
  espera de cada worker.
- **Cómo decide:**
  - **Vuelta del bucle** (unos 20 ms): revisa resultados recibidos, plazos vencidos
    y huecos libres.
  - **Reparto:** asigna huecos libres de workers disponibles entre los torneos con
    partidas listas, por turnos. Hay un máximo global de intentos simultáneos.
  - **Una orden a la vez:** propone cada orden y espera su confirmación antes de
    la siguiente.
  - **Emitir antes de entregar:** el intento se confirma en el log antes de
    asignarse a un worker y entregarse.
  - **Fallo de infraestructura:** se emite un intento nuevo con generación mayor
    tras una espera breve, hasta 1 + 3 intentos por partida. Si se agotan, el
    torneo queda bloqueado. También se bloquea si pasa demasiado tiempo sin
    capacidad.
  - **Plazo del intento:** se mide con el reloj del propio líder.
  - **Al ser elegido:**
    1. espera a que su entrada vacía esté confirmada y aplicada;
    2. reconstruye su memoria desde el estado replicado;
    3. marca como perdido (`attempt.lost`, motivo `leader_changed`) todo intento
       que figure en curso, y lo repite con una generación nueva;
    4. si un worker declara en su espera una partida que ya no es vigente, le
       ordena cancelarla; su resultado tardío se descarta por su generación.

    No se adoptan las partidas en curso: el nuevo líder no sabe si el worker que
    las jugaba sigue vivo ni si su resultado llegará, y repetir es más simple y
    siempre correcto, porque solo cuenta un resultado aceptado por partida. El
    coste es repetir partidas que quizá iban a terminar. Una pérdida por cambio de
    líder gasta uno de los intentos de la partida, como cualquier otro fallo de
    infraestructura; la retirada ordenada de un worker no gasta ninguno.
  - **Al dejar de ser líder:** se detiene en el acto.
- **Por qué:**
  - Con un único decisor no hay carreras entre comprobar un hueco y ocuparlo.
  - Esperar cada confirmación mantiene el razonamiento simple, a costa de una
    ronda con la mayoría por escritura. Ese es el límite de rendimiento del diseño.
- **Ante fallos:**
  - Si cae el líder, el nuevo planificador retoma desde el estado replicado.
  - Lo emitido que nunca llegó a un worker se pierde y se repite.
  - Un líder antiguo que vuelve no puede confirmar nada, y los workers rechazan
    sus órdenes por tener un *term* menor (*fencing*).

### 3.7 Registro de workers

- **Responsabilidad:** saber qué workers hay, cuántos huecos tiene cada uno y si
  están vivos.
- **Ubicación:** la memoria del líder. No se replica.
- **Entradas y salidas:** recibe cada espera de trabajo; entrega el estado de
  cada worker al planificador y a la consulta de workers.
- **Estado:** por worker, nombre, encarnación, huecos, partidas que declara,
  última señal, estado (disponible, sospechoso o perdido) y si se retira.
- **Dependencias:** los agentes de los workers.
- **Protocolo:** la espera de trabajo es también el latido.
- **Cómo decide:**
  - **Sin señal durante un intervalo corto:** pasa a *sospechoso* y deja de recibir trabajo.
  - **Sin señal durante un intervalo mayor:** pasa a *perdido*. Sus intentos se
    marcan como fallidos por infraestructura y se repiten.
  - **Intento no declarado:** si un worker deja de declarar un intento asignado,
    ese intento se marca como fallido.
  - **Encarnación perdida:** si un worker vuelve con una encarnación ya dada por
    perdida, se le ordena abandonar sus partidas y presentarse con una nueva.
  - **Retirada:** un worker que se retira no recibe trabajo nuevo y sale de la
    lista al irse.
- **Por qué:** los latidos cambian constantemente; replicarlos costaría una ronda
  con la mayoría por cada uno. Tras un cambio de líder, la lista se reconstruye
  con las primeras esperas de trabajo.
- **Ante fallos:** justo después de un cambio de líder, la consulta de workers
  puede estar incompleta durante unos segundos.

### 3.8 Agente del worker

- **Responsabilidad:** pedir trabajo, jugar las partidas y entregar resultados.
- **Ubicación:** el proceso principal de cada worker.
- **Entradas y salidas:** recibe trabajo y cancelaciones del líder y los bots que
  descarga; entrega resultados.
- **Estado:** solo en memoria:
  - nombre y encarnación, nueva en cada arranque;
  - huecos y partidas en curso;
  - resultados pendientes de acuse;
  - líder conocido y mayor *term* visto.
- **Dependencias:** la lista de coordinadores, por configuración, y el líder.
- **Protocolo:** todos los mensajes llevan el token de workers.
  - *Espera de trabajo:* una sola petición abierta a la vez. El worker envía su
    nombre, encarnación, huecos, partidas en curso y si se retira. La respuesta
    lleva el *term* y el líder, el trabajo nuevo, las cancelaciones y, si toca, la
    orden de presentarse de nuevo. El líder responde en cuanto tiene algo, o tras
    un intervalo máximo. En el líder, cada espera no ocupa un hilo.
  - *Entrega de resultado:* envía intento, generación, nombre, encarnación y
    resultado. El acuse llega cuando el resultado está confirmado. El líder
    comprueba que lo envía el worker asignado.
  - *Descarga de bots:* por SHA-256.
- **Cómo decide:**
  - **Fencing:** rechaza trabajo y cancelaciones de un *term* menor que el mayor visto.
  - **Búsqueda del líder:** si un coordinador no responde o no es líder, prueba
    con el que le indiquen o con el siguiente de la lista.
  - **Entregas:** repite la entrega de cada resultado hasta recibir el acuse.
  - **Retirada:** al recibir la señal de parada deja de aceptar trabajo, termina
    la partida en curso, entrega sus resultados y sale.
  - **Presentarse de nuevo:** mata sus partidas, entrega lo que tenga (quedará
    descartado) y vuelve con una encarnación nueva.
- **Por qué:** el worker solo conoce a los coordinadores; un cambio de líder le
  cuesta como mucho una petición fallida. Sin estado durable, se puede añadir o
  quitar en cualquier momento.
- **Ante fallos:**
  - Si cae el agente, cae el nodo; el líder lo detecta por la falta de latidos.
  - Si no hay líder, el worker sigue jugando y guarda el resultado hasta poder
    entregarlo.

### 3.9 Árbitro y procesos de bot

- **Responsabilidad:** jugar una partida entre dos bots y decidir el resultado,
  separando la culpa de un bot del fallo de infraestructura.
- **Ubicación:** un hilo del agente por cada hueco. Cada bot es un proceso hijo.
- **Entradas y salidas:** recibe la especificación de la partida y el código de
  ambos bots; devuelve el ganador con sus jugadas, o un fallo de infraestructura.
- **Estado:** la partida en curso.
- **Dependencias:** descarga de bots.
- **Protocolo:** entrada y salida estándar con el protocolo de bots (mensajes JSON por línea).
- **Cómo decide:**
  - **Pierde el bot culpable:** jugada ilegal, salida inválida, plazo de turno o
    de partida vencido, o terminar antes de tiempo. Es un resultado deportivo y
    no se repite.
  - **Fallo de infraestructura:** descarga fallida, hash incorrecto o árbitro
    congelado. Se repite.
- **Por qué:** cada bot corre con límites del sistema operativo (memoria, salida,
  tiempo) y sin heredar el entorno. Basta para código de laboratorio; no es un
  aislamiento frente a código malicioso.
- **Ante fallos:** un bot que falla produce un resultado. Si cae el worker, la
  partida se repite en otro.

---

## 4. Operación de extremo a extremo

**Petición.** Crear un torneo de eliminación entre los bots A y B, ya
registrados, y seguirlo hasta el resultado aceptado.

**Leyenda.** C1 a C5: coordinadores. W1 a W3: workers. K: clave de idempotencia
del cliente. T: torneo. X: intento. Los números 120, 121… son índices del log.

**Punto de partida.** El líder es C3, en el *term* 7. W1, W2 y W3 tienen una
espera de trabajo abierta en C3. El cliente usa C1.

```mermaid
sequenceDiagram
    participant Cl as Cliente
    participant C1 as C1 (seguidor)
    participant C3 as C3 (líder)
    participant Ot as C2, C4, C5
    participant W2 as W2 (worker)
    Cl->>C1: crear torneo (K, A, B)
    C1->>C3: reenvía
    C3->>Ot: entrada 120
    Ot-->>C3: en disco
    Note over C3,Ot: confirmada (3 de 5) y aplicada en los 5
    C3-->>C1: 202
    C1-->>Cl: 202
    C3->>Ot: emitir intento X (121)
    C3-->>W2: trabajo X (term 7)
    W2->>C3: descarga A y B
    W2->>C3: resultado de X
    C3->>Ot: informar resultado (123)
    C3-->>W2: acuse
```

### Crear el torneo

1. **Cliente → C1.** Envía la creación con la clave K y los participantes A y B.
2. **C1 → C3.** C1 es seguidor. Conoce al líder por sus latidos y reenvía la
   petición sin cambios.
3. **C3 crea la orden.** Comprueba que A y B existen, que el formato es válido y
   que hay capacidad. Genera la orden «crear torneo» con K, un identificador T
   nuevo y la hora. La añade a su log en el índice 120, en el *term* 7, la
   escribe en disco y la envía a los demás.
4. **Confirmación.** C1, C2, C4 y C5 la escriben en disco y responden. Con tres
   copias, C3 la confirma (índice 120) y lo anuncia en su siguiente latido.
5. **Aplicación en los cinco.** Cada coordinador, en una transacción, crea T, la
   partida A contra B lista para jugarse, la clave K y el evento «torneo creado»
   (número 1), y registra el 120 como última entrada aplicada.
6. **Respuesta.** C3 responde 202 con T; C1 lo transmite al cliente. Repetir la
   petición con K devuelve el mismo T.

### Seguir el torneo

7. **El cliente abre el flujo de eventos** de T en C1, que lo reenvía a C3.
8. **C3 lo sirve.** Confirma su liderazgo con la mayoría, envía el historial (evento
   1) y deja el flujo abierto.

### Jugar la partida

9. **C3 emite el intento.** El planificador ve la partida lista y un hueco libre
   en W2. Propone «emitir intento X» (generación 1). La orden se confirma en el
   índice 121 y se aplica en los cinco, con el evento «intento emitido».
10. **C3 asigna y entrega el trabajo.** Anota en su memoria que X es de W2 (con su
    encarnación) y propone «intento entregado» (índice 122, con el worker en el
    evento). Responde a la espera abierta de W2 con X, el *term* 7 y los hashes de
    A y B.
11. **W2 acepta.** Comprueba que el *term* 7 no es menor que el mayor visto (*fencing*).
12. **W2 descarga los bots.** Los pide a C3 y verifica su SHA-256.
13. **W2 confirma.** Su siguiente espera declara X en curso. Si no lo declarase en
    unos segundos, C3 daría X por fallido y lo repetiría.
14. **Se juega.** El árbitro ejecuta A y B como procesos con límites. Gana A.

### Aceptar el resultado

15. **W2 entrega el resultado** a C3: X, generación 1, su nombre y encarnación, y
    el ganador A.
16. **C3 lo propone.** Comprueba que lo envía el worker asignado y propone «informar
    resultado» (índice 123).
17. **Aplicación.** X es el intento vigente, y la partida y el torneo están en
    curso. Se acepta: se emite «resultado aceptado», la partida queda completada y,
    al ser la última de un torneo de dos participantes, el torneo queda completado
    con A como ganador.
18. **Acuse.** C3 responde a W2 tras confirmar y aplicar. W2 libera el hueco.
19. **Cliente.** El flujo le entrega el evento «resultado aceptado» y se cierra,
    porque el torneo terminó y no quedan eventos.
20. **Consulta.** El cliente pide el torneo a C1, que reenvía a C3. C3 confirma su
    liderazgo, lee su base y responde «completado», con ganador A.

---

## 5. Dos fallos y recuperación

### 5.1 Modelo de fallo

- **Componentes:**
  - *Procesos:* en cada coordinador, el servicio y PostgreSQL; en cada worker, el agente.
  - *Nodos:* cada coordinador y cada worker. Si un nodo cae, caen todos sus procesos.
- **Procesos de bot.** No son componentes de la plataforma. Su fallo produce un
  resultado deportivo.
- **Congelado y aislado.** Un componente congelado o aislado de la red se trata
  como caído mientras dura el problema. Al volver, se reincorpora como se indica
  en la sección 3.
- **Equivalencia.** Dos procesos del mismo coordinador son un nodo caído. Un
  proceso de un nodo y el nodo entero de otro son dos fallos distintos.

### 5.2 Matriz de pares

Tipos de componente: C-SVC (servicio de un coordinador), C-DB (PostgreSQL de un
coordinador), C-NODE (nodo coordinador entero), W-AG (agente de un worker), W-NODE
(nodo worker entero).

| Par de fallos | Qué queda | Respuesta del diseño |
| --- | --- | --- |
| **Dos coordinadores (cualesquiera)** | 3 de 5 coordinadores | Mayoría intacta. Lo confirmado está en al menos un superviviente. Si uno era líder, hay elección. |
| **Un coordinador y un worker** | 4 coordinadores; N−1 workers | Combina ambos casos: el coordinador no líder no afecta; el líder implica elección. Si el worker jugaba, la partida se repite. |
| **Dos workers** | 5 coordinadores; N−2 workers | Sus partidas se repiten en otros workers con generación mayor. Para seguir con workers tras dos fallos hace falta N ≥ 3 (no se fuerza). |
| **Dos procesos del mismo coordinador** | Como un nodo caído | Se trata como un coordinador caído. |
| **Proceso de un coordinador + proceso de otro** | Dos nodos afectados | Como dos coordinadores caídos. |
| **Proceso de un worker + nodo de otro worker** | Dos workers afectados | Como dos workers caídos. |

Cada categoría está cubierta porque su tratamiento depende solo de cuántos
coordinadores o workers quedan:

- Para coordinadores, la regla es que queden 3 de 5. Dos fallos dejan siempre 3.
- Para workers, la regla es que quede al menos uno. Con N ≥ 3, dos fallos dejan
  al menos uno.
- Lo confirmado está en disco de 3 coordinadores, y cualquier mayoría de 3
  incluye al menos uno de ellos.

En todos los casos:

- el cliente encuentra en cualquier coordinador superviviente lo que necesita;
- repetir una escritura con la misma clave no crea duplicados;
- un resultado tardío se descarta por su generación;
- los workers rechazan órdenes de un líder antiguo.

### 5.3 Caso representativo: el líder y el worker que juega caen a la vez

Es la misma petición de la sección 4. El fallo ocurre en el paso 14: W2 juega X
y el cliente tiene abierto el flujo de eventos a través de C1.

1. **Fallo.** C3 (líder) y W2 caen a la vez.
2. **Cliente.** C1 pierde la conexión con C3 y cierra el flujo con un evento de
   error. El cliente reconecta desde su último evento (número 3) y recibe 503
   mientras no hay líder.
3. **Elección.** C1, C2, C4 y C5 dejan de recibir latidos. Un seguidor espera su
   tiempo aleatorio y se presenta con *term* 8. Su log está al día; recibe votos
   de la mayoría y gana.
4. **El nuevo líder retoma.** Añade su entrada vacía, la confirma y aplica todo lo
   confirmado. Reconstruye su memoria: X figura en curso.
5. **X se da por perdido.** El nuevo líder no averigua dónde estaba X: lo marca
   como perdido («intento perdido», motivo `leader_changed`) en cuanto arranca su
   planificador.
6. **X se repite.** W1 y W3 no consiguen hablar con C3, prueban otros
   coordinadores, saben que el líder es C4 y le abren su espera. W2 no aparece.
   C4 emite X' con generación 2 en W1 («intento emitido»). Si W1 o W3 hubieran
   estado jugando X, C4 les habría ordenado cancelarlo.
7. **El cliente se pone al día.** Reintenta; C1 reenvía a C4 y el cliente recibe
   los eventos desde el número 4, sin huecos. Puede repetirse el último evento;
   lo descarta por su identificador.
8. **X' se juega y se acepta.** W1 juega X' y entrega a C4; el resultado se acepta («resultado aceptado»). El torneo queda
   completado y el flujo se cierra.
9. **C3 vuelve.** Lee de su base su *term* 7, su voto y su log. Recibe el latido de
   C4 con *term* 8 y pasa a seguidor. Sus entradas no confirmadas se reemplazan
   por las de C4, y recibe lo que le falta.
10. **W2 vuelve.** Arranca con una encarnación nueva y se presenta a C4. Si solo
    hubiera estado aislado y volviera con su encarnación antigua, C4 le ordenaría
    presentarse de nuevo; su resultado tardío de X quedaría descartado, porque X ya
    no es el intento vigente.

**Lo que observa el cliente:** un corte del flujo y unos segundos de 503; después,
los eventos «intento perdido», «intento emitido», «intento entregado» y «resultado
aceptado»; un único ganador, sin derrotas por el fallo y sin eventos perdidos.

### 5.4 Cómo se comprueba

- **Provocar los fallos:** matar a la vez los dos componentes del par (procesos o
  nodos) durante la petición, para un ejemplo de cada categoría de la matriz.
- **Guardar la evidencia:** lo que recibió el cliente, el estado final de las
  bases, las partidas y el historial de eventos.
- **Verificar la evidencia** con un comprobador independiente que revisa:
  - un único resultado aceptado por partida;
  - un avance del torneo coherente con su formato;
  - que solo se aceptó el intento vigente;
  - que nada se acepta después de cancelar;
  - que ninguna derrota viene de un fallo de infraestructura;
  - que todo lo que vio el cliente sigue en el historial.
- **Revisar los registros de consenso** de cada coordinador: cambios de *term*,
  elecciones ganadas y entradas aplicadas, con índice y *term*. Debe verse un
  solo líder por *term* y la misma secuencia de entradas aplicadas en todos los
  nodos.

---

## Anexo A. Parámetros

Todos son configurables. Los valores son los de diseño por defecto.

| Parámetro | Valor | Componente |
| --- | --- | --- |
| Latido del líder | 250 ms | Nodo de consenso |
| Tiempo de elección | aleatorio entre 1,5 y 3 s | Nodo de consenso |
| Tamaño de lote de copia del log | 4 MiB | Nodo de consenso |
| Plazo de confirmación de una escritura | 10 s | Puerta de entrada |
| Vuelta del planificador | ~20 ms | Planificador |
| Intentos simultáneos máximos | 64 | Planificador |
| Torneos en curso máximos | 16 (429 si se supera) | Aplicación del log |
| Intentos por partida | 1 + 3 | Planificador |
| Espera antes de reintentar | 1 s | Planificador |
| Plazo de un intento | 90 s | Planificador |
| Tiempo sin capacidad para bloquear un torneo | 5 min | Planificador |
| Worker sospechoso sin señal | 3 s | Registro de workers |
| Worker perdido sin señal | 10 s | Registro de workers |
| Espera máxima de trabajo | 1 s | Agente |
| Plazo de descarga de un bot | 10 s | Almacén de bots |
| Tamaño máximo de un bot | 1 MiB | Almacén de bots |
| Plazo por turno / por partida | 1 s / 60 s | Árbitro |
| Memoria por bot | 256 MiB | Árbitro |
| Salida acumulada por bot | 1 MiB | Árbitro |

---

## Anexo B. Glosario

- **Cliente:** quien usa la API HTTP.
- **Coordinador:** nodo que guarda una copia del estado y atiende la API. Hay cinco.
- **Líder / seguidor:** el coordinador que decide en cada *term*, y los demás, que copian.
- **Term (término):** número de mandato. Sube en cada elección.
- **Log:** lista ordenada de órdenes que los cinco coordinadores acuerdan.
- **Entrada / índice:** una orden del log y su posición.
- **Confirmada / aplicada:** confirmada = en disco de 3 nodos; aplicada = ya cambió las tablas.
- **Quórum / mayoría:** 3 de 5 coordinadores.
- **Worker:** nodo que juega partidas. No guarda estado.
- **Agente:** proceso del worker que pide trabajo y entrega resultados.
- **Árbitro:** código del agente que juega una partida y decide el resultado.
- **Bot:** programa de un usuario que juega al Nim.
- **Partida / intento:** la partida es el enfrentamiento; el intento es una ejecución de esa partida.
- **Generación:** número de orden de los intentos de una partida.
- **Hueco:** una partida simultánea que un worker puede jugar.
- **Encarnación:** identificador nuevo en cada arranque de un worker.
- **Fencing:** rechazar órdenes de un *term* menor.
- **Idempotencia:** repetir una petición con la misma clave no la duplica.
- **SSE:** eventos en vivo sobre HTTP.
- **Consenso (Raft):** protocolo que mantiene el log replicado y un líder por *term*.
- **Backpressure:** rechazar trabajo cuando no hay capacidad, en lugar de aceptarlo sin límite.
