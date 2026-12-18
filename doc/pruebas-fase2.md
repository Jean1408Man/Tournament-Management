# Pruebas de la Fase 2: verificación del diseño

Este documento recoge **qué se probó, cómo se ejecuta y qué se observó** al verificar el
diseño ([arquitectura.md](arquitectura.md)) sobre el clúster real: 5 coordinadores con su PostgreSQL local y
4 workers, en contenedores Docker de un mismo equipo.

Las ejecuciones son del 16-12-2026. La evidencia de cada una queda en
`experiments/results/<escenario>-<fecha>/`.

## 1. Cómo reproducirlo

```bash
bash deploy/docker/build-image.sh
bash deploy/docker/stop-cluster.sh --volumes          # solo si el clúster actual no es de 5
TM_COORDINATOR_COUNT=5 TM_WORKERS=4 bash deploy/docker/start-cluster.sh

bash experiments/scenarios/pairs.sh follower-and-worker      # y los demás casos, ver §3
bash experiments/scenarios/trace.sh
bash experiments/scenarios/suspect-load.sh
bash experiments/campaign.sh                                  # todo, si el clúster es de 5
```

Cada escenario crea su propio torneo con bots lentos (`bots/slow.py`, 0,5 s por jugada),
provoca el fallo con intentos en curso, espera a que el torneo termine, restaura lo caído y
comprueba el resultado. Termina con código 0 solo si todas las comprobaciones salen `OK`.

## 2. Comprobaciones comunes a todos los escenarios

| Comprobación | Qué garantiza | Dónde |
|---|---|---|
| El torneo termina `completed` | El sistema avanza aunque fallen dos componentes | cada escenario |
| Un único `result.accepted` por partida completada, y ningún intento aceptado de más | Sin resultados duplicados | `checks.py` |
| Ningún bot pierde por fallo de infraestructura | Un fallo de la plataforma no es una derrota deportiva | cada escenario |
| `tm verify` sin violaciones (reglas I1–I6) | Comprobador independiente sobre la evidencia guardada | `finish()` de `lib.sh` |
| Un solo líder elegido por término | Seguridad de Raft (elección) | `tools/raft_check.py` |
| La misma entrada del log se aplicó con el mismo término en todos los nodos | Seguridad de Raft (replicación) | `tools/raft_check.py` |
| Todos los coordinadores terminan con el mismo `last_applied` | Convergencia tras restaurar los nodos | `pairs.sh` |
| Los workers vuelven a estar `available` | Reincorporación con encarnación nueva | `pairs.sh`, `workers.sh` |

Antes de que ningún contenedor se borre, los escenarios guardan en `logs/` los registros de
cada nodo (sin las líneas de acceso HTTP, que son ~80 % de ruido) y, en
`raft-status-final.txt`, el estado de Raft de cada coordinador. `raft_check.py` se prueba por
sí mismo en `tests/unit/test_raft_check.py` (historia correcta, dos líderes en un término,
misma entrada con términos distintos, y logs ausentes).

## 3. Matriz de pares de fallos (sección 5.2 del diseño)

El diseño define seis categorías de par. Cada una tiene un caso ejecutable; todos pasaron
**dos veces** (dos pasadas completas del mismo día).

| Par del diseño | Escenario / caso | Qué se mata (a la vez) | Resultado esperado y observado |
|---|---|---|---|
| Dos coordinadores (con líder) | `coordinators.sh leader-and-follower` | El líder y un seguidor | Elección; el nuevo líder marca los intentos en curso como perdidos (`leader_changed`) y los repite. Torneo `completed`. ✔ |
| Dos coordinadores (sin líder) | `coordinators.sh two-followers` | Dos seguidores | El líder no cambia; ninguna partida se pierde. ✔ |
| Coordinador + worker | `pairs.sh follower-and-worker` | Un seguidor y un worker que juega | El intento del worker queda `worker_lost` y se repite; no hay `leader_changed`. ✔ |
| Coordinador + worker (líder) | `workers.sh leader-and-worker` | El líder y un worker que juega (caso 5.3) | Elección; intentos en curso → `leader_changed` y se repiten con generación 2. ✔ |
| Dos workers | `pairs.sh two-workers` | Dos workers que juegan | Dos intentos `worker_lost` (los de esos workers); se repiten en los otros dos. ✔ |
| Dos procesos del mismo coordinador | `pairs.sh same-coordinator-processes` | Servicio y PostgreSQL del líder | Se trata como un nodo caído: elección, `leader_changed`, termina. ✔ |
| Proceso de un coordinador + proceso de otro | `pairs.sh coordinator-processes-two-nodes` | Servicio del líder y PostgreSQL de un seguidor | Dos nodos afectados; sigue la mayoría (3 de 5); `leader_changed`. ✔ |
| Proceso de un worker + nodo de otro worker | `pairs.sh worker-agent-and-node` | El agente de un worker y otro worker entero | Dos `worker_lost`; sin cambio de líder. ✔ |

**Qué se hace tras el fallo:** se restauran los componentes (`docker start`), se espera a que
cada coordinador vuelva a responder `/ready`, y se exige convergencia (`last_applied` igual en
los cinco) y 4 workers `available`.

**Observaciones del comportamiento real:**

- Con dos de cinco coordinadores caídos, `/ready` responde 200 en cualquier dirección
  superviviente y el torneo termina. Durante la elección puede haber respuestas 503 con
  `Retry-After`; el cliente de los escenarios las repite contra otra dirección.
- Matar solo PostgreSQL (o solo el servicio) dentro de un contenedor coordinador hace caer
  el contenedor entero: el `entrypoint` vigila ambos procesos y para el otro. Es la
  equivalencia del diseño («dos procesos del mismo coordinador = un nodo caído»).
  En la práctica, un proceso del coordinador equivale a un nodo caído en este despliegue.
- En los workers, el agente es el proceso principal del contenedor (PID 1), así que «agente»
  y «nodo» se matan igual (`docker kill`). Las dos categorías del diseño coinciden aquí.
- Tras cada caso, los términos de Raft crecen (p. ej. de 1 a 10 tras una pasada) y siempre
  hay un único líder por término; todos los nodos aplican la misma secuencia.
- Dos workers perdidos dejan 2 de 4: las 6 partidas terminan igualmente, más despacio.

## 4. Trazas manuales

### 4.1 Sección 4 del diseño: crear y seguir un torneo (`trace.sh`)

Torneo de eliminación entre dos bots, creado **por un seguidor**, con el flujo de eventos
abierto también por el seguidor. Resultado de la última ejecución (14 comprobaciones, todas
`OK`; la tabla completa se guarda en `traza.md` de la carpeta de resultados):

| Paso del diseño | Observado |
|---|---|
| Punto de partida: un líder, el resto seguidores | 5 coordinadores; líder c5 (término 10); cliente en c1 (seguidor) |
| 1-2. Crear con clave K por un seguidor; este reenvía al líder | `POST` a c1 → HTTP 202 con el torneo |
| 4. Confirmación por mayoría y aplicación en los cinco | `last_applied` idéntico en c1…c5 |
| 5. Cada coordinador creó T y el evento «torneo creado» en su propia base | 1 fila de torneo y 1 evento `tournament.created` en cada una de las 5 bases |
| 6. Repetir la petición con K devuelve el mismo T | HTTP 202, mismo torneo |
| 7-8. El seguidor sirve el flujo desde el evento 1 | primer evento `sequence` 1, `tournament.created` |
| 9. Se emite el intento X (generación 1) | evento 2, `attempt.issued` |
| 10. El líder asigna X a un worker y lo anota en el evento | evento 3, `attempt.dispatched`, detalle `worker=tm-worker-4` |
| 15-17. Se entrega y se acepta el resultado | evento 4, `result.accepted` |
| Orden y ausencia de huecos | `sequence` = [1, 2, 3, 4] |
| 19. Al terminar, el flujo se cierra solo | el flujo se cerró |
| 20. Consulta final por el seguidor | HTTP 200, `completed`, campeón del torneo |
| Mismo estado en los cinco | mismo `last_applied` y 4 eventos del torneo en cada base |

### 4.2 Sección 5.3: el líder y el worker que juega caen a la vez (`workers.sh leader-and-worker`)

Secuencia observada con 4 partidas en curso en 4 workers (resumen de la última ejecución):

1. Se matan a la vez el líder (c4) y un worker (`docker kill`).
2. Se elige otro líder (el término sube); los workers lo encuentran por la lista de
   coordinadores.
3. El nuevo líder emite 4 eventos `attempt.lost` con detalle `leader_changed` (todos los
   intentos en curso).
4. Se emiten y entregan 4 intentos nuevos con generación 2; el resultado de las 6 partidas
   se acepta una sola vez. Generaciones finales: seis de generación 1 y cuatro de 2.
5. El cliente reconecta y recibe todos los eventos sin huecos; el worker caído vuelve con
   una encarnación nueva y el antiguo coordinador vuelve como seguidor.
6. `tm verify`: sin violaciones; un solo líder por término (9 términos con líder en esa
   ejecución); misma secuencia aplicada en todos los nodos.

## 5. Contrato OpenAPI

Se regeneró el contrato con `contracts/export-openapi.py` y se comparó con
`contracts/openapi-v1.json`: **idéntico** (versión 1.2.0, 10 rutas). Las rutas internas
de workers y de consenso (`/internal/...`) no aparecen en el contrato público. El nuevo
test `test_internal_routes_never_reach_the_public_contract` lo vigila, además del existente
que exige que el contrato versionado coincida con la aplicación.

## 6. Falsos «sospechoso» bajo carga (`suspect-load.sh`)

Sin inyectar fallos, se lanza una carga pesada y se muestrea cada 0,5 s el estado de cada
worker; cualquier salida de `available` o intento `worker_lost` sería un falso positivo.

| Carga | Duración | Resultados aceptados | Pico a la vez | Muestras | Falsos positivos |
|---|---|---|---|---|---|
| Lenta: 6+4×2+2 bots, bot `slow`, montones `[5,5,5]` | 48 s | 22 | 4 intentos | 92 (4 workers) | **0** |
| Rápida (`nim`): 16 bots round-robin + 2 eliminaciones de 8, bot `optimal` | 107 s | 134 | 4 intentos | 175 | **0** |

Con los tiempos por defecto (sospechoso a 3 s, perdido a 10 s) y 5 coordinadores + 4
workers en un mismo equipo, no hubo falsos positivos. No se ajustó ningún tiempo.

## 7. Diferencias y hallazgos respecto al diseño

Lo observado coincide con el diseño en lo esencial. Estas son las diferencias de detalle,
útiles para que la documentación entregable describa lo implementado:

1. **Nombre del evento de asignación.** El diseño lo llama «intento entregado»; en la
   implementación es `attempt.dispatched`, con `worker=NOMBRE` en el detalle. Se emite
   al asignar, no cuando el worker declara el intento.
2. **El identificador del torneo lo aporta el cliente.** La petición de creación lleva
   `tournament_id`; el diseño dice que el líder genera uno nuevo.
3. **Repetir con la misma clave ocupa una entrada del log.** La segunda petición con K
   se propone igualmente por Raft (aparece un segundo `tournament.create`), pero se aplica
   sin efecto y devuelve el mismo torneo. No crea duplicados.
4. **Entradas del log por torneo de dos bots.** Las 4 del diseño (crear, emitir, entregar,
   informar) más la repetición idempotente y, en la medición, el registro de un bot
   (`competitor.register`) que se aplicó dentro de la ventana medida.
5. **Reparto desigual con partidas muy cortas.** En la carga rápida los 134 intentos se
   repartieron 3/11/50/70 entre los cuatro workers: el líder asigna al worker con más
   huecos libres y, **a igualdad, gana el de nombre mayor** (`tm-worker-4`), de modo
   que con partidas que acaban antes de la siguiente asignación casi siempre se elige
   el mismo. Con partidas largas el reparto es
   uniforme (5/5/6/6).
6. **Duración de la carga rápida.** 107 s (1,25 resultados/s). La documentación de fases
   anteriores citaba 20–90 s: la plataforma con 5 coordinadores y consenso por escritura es
   más lenta que la de un solo coordinador.
