# Comparación de la Fase 1 (Ray) con la Fase 2 (nativa)

Qué cuesta y qué garantiza cada versión. No hace falta que gane la nativa: la
pregunta es qué compra cada una y a qué precio. Las decisiones de diseño están
en [decisiones.md](decisiones.md); qué cubría Ray y qué lo sustituye, en
[mapa-middleware.md](mapa-middleware.md).

- Versiones: la Fase 1 en la rama `fix/fase-1` y la Fase 2 en `feat/fase2`.

## 1. Complejidad de implementación

Líneas de Python de `src/` sin líneas vacías ni comentarios completos (los
docstrings cuentan), con `experiments/tools/complexity.sh`:

| Módulo | Fase 1 | Fase 2 |
| --- | --- | --- |
| api | 173 | 361 |
| cluster (conexión con Ray) | 168 | — |
| competitors | 527 | 487 |
| consensus (Raft) | — | 753 |
| database | 143 | 193 |
| events | 162 | 183 |
| execution | 914 | 1027 |
| game | 392 | 393 |
| replication | — | 159 |
| shared | 313 | 315 |
| simulation (en memoria, `tm simulate`) | 249 | — |
| tournaments | 1164 | 1199 |
| verification | 296 | 296 |
| worker | — | 273 |
| raíz del paquete | 593 | 728 |
| **total** | **5094** | **6367** |

Despliegue (scripts y Dockerfile de `deploy/`): 703 líneas en la Fase 1 y 694
en la Fase 2.

La simulación en memoria se retiró en la Fase 2 y no tiene que ver con Ray; sin
ella, la Fase 2 tiene unas 1520 líneas más (6367 frente a 4845). Casi todas son
lo que Ray hacía por dentro: el consenso, la réplica del estado, el agente de
los workers y su membresía. A cambio desaparece la conexión con Ray. Estas
cifras no cuentan el código de Ray, que la Fase 1 también ejecutaba.

## 2. Mecanismos explícitos

En la Fase 1, Ray daba el descubrimiento, la membresía, la detección de fallos
de nodos, la ejecución remota y el traspaso de resultados. En la Fase 2 cada
uno es código propio y visible:

- lista fija de coordinadores;
- Raft para la elección, la réplica y la reconciliación;
- registro de workers alimentado por su espera de trabajo;
- latidos con plazos (sospechoso a los 3 s, perdido a los 10 s);
- entrega del resultado con acuse tras confirmar en la mayoría.

Detalle por requisito en [decisiones.md](decisiones.md).

## 3. Dependencias

- Fase 1: FastAPI, psycopg, uvicorn y `ray[default]`.
  paquetes.
- Fase 2: FastAPI, psycopg y uvicorn. 

## 4. Arranque

Pendiente de ejecución (`startup.sh`): segundos hasta que termina el script de
arranque, hasta `/ready` 200 y hasta el primer resultado.

## 5. Throughput

Pendiente de ejecución: partidas por segundo en la carga lenta, la carga Nim y
la saturación.

## 6. Latencias p50, p95 y p99

Pendiente de ejecución:

- creación (hasta el 202): en la Fase 2 incluye una ronda de Raft;
- espera de una partida hasta que se emite;
- servicio, desde que se emite hasta que se acepta: en la Fase 2 incluye la
  confirmación del resultado en la mayoría.

## 7. Tiempo de recuperación

Pendiente de ejecución. Se mide igual en las dos versiones: segundos desde el
fallo hasta el siguiente evento y el siguiente resultado aceptado que recibe el
cliente (`recovery.json`).

## 8. Comportamiento ante fallos

Fase 1 según las ejecuciones del respaldo; Fase 2 según el diseño y las
pruebas, a confirmar con la campaña:

| Fallo | Fase 1 | Fase 2 |
| --- | --- | --- |
| Worker muerto | Ray avisa de la caída del nodo; la partida se repite en otro worker | Perdido a los 10 s sin señal (`worker_lost`); la partida se repite en otro worker |
| Worker congelado o sin red | Ray no lo detecta: se espera al plazo del intento (`attempt_timeout`); el resultado tardío se descarta | Sospechoso a los 3 s y perdido a los 10 s; al volver se presenta con encarnación nueva; el resultado tardío se descarta |
| Coordinador caído | Único coordinador: sin servicio hasta que vuelve (`/ready` sin respuesta); los intentos en curso se pierden (`coordinator_restart`) | Elección en segundos; los seguidores siguen atendiendo; los intentos en curso se repiten (`leader_changed`) |
| Head de Ray caído | Todo se para; recuperación manual (arrancar el head, los workers y reiniciar el coordinador) | No existe |
| Base de datos caída | PostgreSQL único: sin servicio | Cada coordinador tiene la suya; caer una equivale a caer ese coordinador |
| Dos componentes a la vez | No tolerado si uno es el coordinador, el head o PostgreSQL | Tolerado con 5 coordinadores (matriz de pares) |
| Resultado tardío o repetido | Descartado por la generación | Descartado por la generación o como duplicado |
| Cancelación con partidas en curso | Nada nuevo se acepta (`tournament_not_running`) | Igual |
| Bot defectuoso | Derrota deportiva, sin reintento | Igual |

## 9. Recursos

Pendiente de ejecución: CPU y memoria por contenedor durante la carga
(`docker stats`, resumidos en `metrics.json`).

## 10. Complejidad operativa y de depuración

- **Fase 1:**
  - hay que arrancar y mantener el head de Ray, sus nodos y el coordinador en
    orden;
  - si el head cae, la recuperación es manual;
  - el panel de Ray estaba desactivado, así que entender un fallo exigía
    cruzar los registros propios con el estado de Ray, que no se guarda;
  - un worker congelado no se distinguía de uno lento hasta el plazo del
    intento.
- **Fase 2:**
  - todos los procesos son iguales de arrancar y ninguno requiere
    intervención tras una caída;
  - cada decisión distribuida deja rastro en texto: elecciones, términos,
    entradas aplicadas, entradas sustituidas, encarnaciones de los workers;
  - `raft_check.py` y `tm verify` revisan esos registros y el historial de
    eventos sin ejecutar nada;
  - a cambio, el equipo mantiene un algoritmo de consenso propio: un error
    sutil en Raft es responsabilidad del proyecto, no de una librería probada.

## 11. Garantías que tiene una versión y no la otra

- **Solo la Fase 2:**
  - tolera la caída de una minoría de coordinadores (1 de 3, 2 de 5) sin
    perder nada confirmado;
  - no tiene ningún punto único de fallo en el estado;
  - detecta workers congelados o aislados en segundos.
- **Solo la Fase 1:**
  - cada escritura cuesta una transacción local, sin ronda de consenso;
  - Ray avisa enseguida de un nodo muerto, sin esperar a un plazo.
- **Las dos:**
  - un único resultado aceptado por partida;
  - idempotencia de las peticiones de los clientes;
  - descarte de resultados viejos por la generación;
  - un fallo de infraestructura nunca es una derrota.

## Conclusión

Pendiente 