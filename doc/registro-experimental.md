# Registro experimental de la Fase 3

Una ficha por experimento con los diez campos de la orientación. Los campos 1 a
6 (escenario, carga, afirmación, predicción, configuración y fallo provocado) se
escribieron **antes de ejecutar**. El campo 7 dice qué evidencia se recoge; la
carpeta de cada ejecución se añade con la campaña, igual que los campos 8 a 10.
Si un resultado contradice la predicción, la predicción no se cambia: se explica
en la conclusión.

Las afirmaciones salen de [semantics.md](semantics.md) y de los invariantes que
comprueba `tm verify` sobre la evidencia de cada torneo:

- **I1:** un único resultado aceptado por partida;
- **I2:** el torneo avanza de forma coherente con su formato;
- **I3:** solo se acepta el resultado del intento vigente;
- **I4:** nada se acepta ni se emite tras cancelar;
- **I5:** ningún bot pierde por un fallo de infraestructura;
- **I6:** lo que vio el cliente sigue en el historial (con `client.jsonl`).

Cómo ejecutar cada escenario y la campaña completa:
[experiments/scenarios/README.md](../experiments/scenarios/README.md).

## Configuración común

Salvo que la ficha diga otra cosa:

- clúster Docker con 3 coordinadores (5 en las fichas que lo indican), cada uno
  con su PostgreSQL local, y 3 workers con un hueco cada uno;
- Raft: latido de 250 ms y plazo de elección de 1,5 a 3 s;
- workers: sospechoso a los 3 s sin señal y perdido a los 10 s;
- hasta 1 + 3 intentos por partida; 16 torneos en curso como máximo;
- bots lentos (`bots/slow.py`, partidas de unos 7,5 s con montones `[5,5,5]`)
  para tener partidas en curso al provocar el fallo; bots óptimos para medir
  partidas cortas;
- cada ejecución termina con `tm verify` y, con coordinadores, con
  `raft_check.py` (un líder por término, mismo término por entrada aplicada y
  ninguna entrada aplicada sustituida);
- la máquina (CPU, memoria, versión de Docker) y la revisión quedan en
  `meta.json` de cada ejecución.

Evidencia común de cada ejecución (campo 7): `resumen.txt`, `meta.json`,
`<torneo>.tournament.json`, `.matches.json` y `.events.json`, `client.jsonl`,
`verify.json`, `logs/` de cada nodo, `raft-status-final.txt` y, si hubo un fallo
provocado, `faults.txt` y `recovery.json` (segundos desde el fallo hasta el
siguiente evento, el siguiente resultado aceptado y el siguiente 202 que recibe
el cliente).

## Comportamiento normal y carga

### Carga lenta y carga Nim (F0, concurrencia)

1. **Escenario:** `load.sh carga-lenta` y `load.sh carga-nim`, sin fallos.
2. **Carga:**
   - lenta: round-robin de 6 y eliminaciones de 4 (dos) y de 2, a la vez, con
     bots lentos;
   - Nim: round-robin de 16 y dos eliminaciones de 8, a la vez, con bots
     óptimos (134 partidas cortas).
3. **Afirmación:** con varios torneos a la vez, todos terminan `completed`, el
   trabajo se reparte entre los workers e I1–I6 se cumplen.
4. **Predicción:**
   - carga lenta: la limita el número de huecos (3); casi siempre hay 3
     intentos en curso;
   - carga Nim: la limita el líder, porque cada resultado es una escritura
     confirmada por la mayoría; el número de partidas por segundo queda por
     debajo de la Fase 1, que escribía en un único PostgreSQL sin ronda de
     consenso;
   - el p99 del servicio (de emitida a aceptada) supera al p50 en menos de
     1 s en Nim;
   - ninguna repetición del cliente (sin 503).
5. **Configuración:** la común. El cliente habla con el líder (lista de
   direcciones con el líder primero).
6. **Fallo provocado:** ninguno.
7. **Evidencia:** la común, más `metrics.json` (duración, partidas/s, intentos
   simultáneos, reparto por worker, latencias p50/p95/p99 de creación, espera y
   servicio, CPU y memoria por contenedor), `workers.jsonl`,
   `docker_stats.log` y `pg_connections.log`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Sobrecarga sostenida (F16)

1. **Escenario:** `load.sh saturacion`.
2. **Carga:** seis eliminaciones de 4 bots lentos a la vez.
3. **Afirmación:** con el límite de torneos en curso alcanzado, crear otro da
   429 con `Retry-After: 5` y no guarda nada; el cliente que repite acaba
   admitido y todos los torneos terminan.
4. **Predicción:** los tres primeros torneos se admiten; los otros tres reciben
   429 una o varias veces y entran a medida que terminan los anteriores. Ningún
   torneo se pierde ni se duplica.
5. **Configuración:** la común con `TM_MAX_ACTIVE_TOURNAMENTS=3`.
6. **Fallo provocado:** ninguno; la sobrecarga la crea la propia carga.
7. **Evidencia:** la de la carga, con el número de 429 en `metrics.json` y los
   rechazos en `client.jsonl`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Falsos sospechosos bajo carga

1. **Escenario:** `suspect-load.sh`.
2. **Carga:** pesada de bots lentos (o de partidas cortas con
   `TM_SUSPECT_LOAD=nim`).
3. **Afirmación:** con los workers sanos, ninguno pasa a sospechoso ni a
   perdido, y ninguna partida se repite por `worker_lost`.
4. **Predicción:** ningún falso positivo: la espera de trabajo de cada worker
   llega mucho antes de los 3 s aunque el líder esté ocupado.
5. **Configuración:** la común con 5 coordinadores.
6. **Fallo provocado:** ninguno.
7. **Evidencia:** la común, con el estado de cada worker cada 0,5 s.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Traza de un torneo creado por un seguidor

1. **Escenario:** `trace.sh`.
2. **Carga:** una eliminación de dos bots.
3. **Afirmación:** una petición a un seguidor sigue el camino del diseño:
   reenvío al líder, confirmación en la mayoría, asignación a un worker,
   resultado confirmado y eventos en orden.
4. **Predicción:** cada paso de la traza aparece en los eventos y en los
   registros en el orden previsto, sin pasos de más.
5. **Configuración:** la común con 5 coordinadores.
6. **Fallo provocado:** ninguno.
7. **Evidencia:** la común, más `traza.md` (paso del diseño frente a lo
   observado).
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Arranque

1. **Escenario:** `experiments/tools/startup.sh` con el clúster parado (lo
   lanzan la campaña y `compare.sh`).
2. **Carga:** registrar dos bots óptimos y una eliminación de dos.
3. **Afirmación:** el sistema arranca sin pasos manuales y sirve la primera
   partida.
4. **Predicción:** `/ready` llega pocos segundos después de que termine el
   script de arranque (la primera elección de Raft tarda de 1,5 a 3 s); el
   primer resultado llega unos segundos después. Debería ser más rápido que la
   Fase 1, que esperaba al head y a los nodos de Ray.
5. **Configuración:** la común.
6. **Fallo provocado:** ninguno.
7. **Evidencia:** `startup.json` (segundos hasta que termina el script, hasta
   `/ready` y hasta el primer resultado) y `arranque.log`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

## Caída, reinicio y partición de coordinadores

### Reinicio del líder (F1, F2, F15)

1. **Escenario:** `coordinator-restart.sh`.
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** lo aceptado antes de la caída sigue aceptado; lo que estaba
   en curso queda `attempt.lost` (`leader_changed`) y se repite con otra
   generación; el cliente reanuda los eventos en otra dirección sin huecos
   (I6).
4. **Predicción:** elección en menos de 5 s; el siguiente evento llega al
   cliente en unos 5 s y el siguiente resultado aceptado en menos de 15 s
   (elección más una partida lenta); el líder reiniciado vuelve como seguidor y
   se pone al día.
5. **Configuración:** la común.
6. **Fallo provocado:** congelar y matar con SIGKILL al líder con intentos en
   curso; arrancarlo de nuevo a los 10 s.
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Caída del líder con carga

1. **Escenario:** `raft-etapa2.sh`, paso 1.
2. **Carga:** round-robin de 4 y dos eliminaciones de 4 con bots lentos.
3. **Afirmación:** el generador de carga termina sin intervención aunque el
   líder muera a mitad; ningún torneo se pierde ni se duplica.
4. **Predicción:** unos segundos de 503 que el cliente repite en otra
   dirección; todos los torneos terminan `completed`.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker kill` del líder a los 15 s y arranque a los
   10 s.
7. **Evidencia:** la común, con `carga-caida.json`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Minoría aislada, líder desconectado y seguidor desconectado (F5, F6)

1. **Escenario:** `raft-etapa2.sh`, pasos 2 y 3.
2. **Carga:** lecturas y registros de bots.
3. **Afirmación:** un líder sin mayoría no responde con datos (503); el lado
   con mayoría elige y sigue escribiendo; un seguidor que vuelve se pone al
   día.
4. **Predicción:** el líder en minoría responde 503 en unos segundos (plazo
   de confirmación) en vez de datos posiblemente viejos; los tres coordinadores
   acaban con el mismo `last_applied`.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker network disconnect` de los dos seguidores, del
   líder y de un seguidor, por turnos.
7. **Evidencia:** la común, con `minoria.json`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Partición 2|3 con el líder en minoría y entradas divergentes (F5, F6, F7)

1. **Escenario:** `coordinators.sh minority-leader`.
2. **Carga:** round-robin de cuatro bots lentos y un registro de bot enviado al
   líder aislado.
3. **Afirmación:** solo el lado con mayoría confirma; una entrada que el líder
   aislado escribió sin mayoría nunca se confirma y desaparece al reparar
   (reconciliación de Raft); repetir la petición con la misma clave la aplica
   una sola vez.
4. **Predicción:**
   - el líder aislado responde 503 al registro, pero lo deja en su log;
   - el lado de tres elige líder en menos de 5 s y el torneo sigue, con los
     intentos del líder viejo dados por perdidos (`leader_changed`);
   - al reparar, el líder viejo registra «Sustituidas las entradas…» y la
     entrada desaparece de su log; el bot no existe (404) hasta que el cliente
     repite (201);
   - `raft_check.py`: ninguna entrada aplicada se sustituye.
5. **Configuración:** la común con 5 coordinadores.
6. **Fallo provocado:** `docker network disconnect` del líder y de un seguidor
   durante 10 s.
7. **Evidencia:** la común, con `minoria.json` y la línea de sustitución en el
   registro del antiguo líder.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Dos coordinadores caídos a la vez

1. **Escenario:** `coordinators.sh leader-and-follower` y
   `coordinators.sh two-followers`.
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** con 5 coordinadores, el sistema sigue con dos caídos.
4. **Predicción:** con el líder entre los caídos hay elección y
   `leader_changed`; con dos seguidores, el líder sigue y no se pierde ninguna
   partida. Los dos vuelven y se ponen al día.
5. **Configuración:** la común con 5 coordinadores.
6. **Fallo provocado:** `docker kill` de los dos a la vez.
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Pares de fallos simultáneos

1. **Escenario:** `pairs.sh` con sus cinco casos (seguidor y worker, dos
   workers, servicio y PostgreSQL del líder, servicio del líder y PostgreSQL
   de un seguidor, agente de un worker y otro worker).
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** cualquier par de fallos de la matriz del diseño deja el
   sistema correcto y en marcha.
4. **Predicción:** todos los torneos terminan `completed`; las partidas
   afectadas se repiten con generación mayor; los nodos convergen y los workers
   vuelven a estar disponibles.
5. **Configuración:** la común con 5 coordinadores.
6. **Fallo provocado:** dos SIGKILL a la vez, según el caso.
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

## Workers

### Pérdida, pausa y partición de un worker

1. **Escenario:** `workers.sh loss`, `pause` y `partition`.
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** el torneo continúa si un worker desaparece, se congela o
   queda sin red; la partida se repite sin derrota y su resultado tardío, si
   llega, se descarta (I3, I5).
4. **Predicción:**
   - el worker pasa a sospechoso a los 3 s y a perdido a los 10 s; su intento
     queda `worker_lost`;
   - el siguiente resultado aceptado llega a unos 10 s más una partida (unos
     18 s) tras el fallo, más que en la Fase 1, donde Ray avisaba de la caída
     enseguida;
   - con pausa o partición, al volver se presenta con una encarnación nueva.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker kill`, `docker pause` 14 s o `docker network
   disconnect` 14 s del worker que juega.
7. **Evidencia:** la común, con `workers.log` (estado de los workers antes,
   durante y después).
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Retirada ordenada de un worker

1. **Escenario:** `workers.sh drain`.
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** un worker que recibe SIGTERM termina su partida, la entrega
   y se va sin gastar ningún reintento.
4. **Predicción:** sale con código 0 y todos los intentos quedan aceptados.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker stop` del worker que juega.
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Caída del líder y del worker que juega

1. **Escenario:** `workers.sh leader-and-worker`.
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** el nuevo líder da por perdidos los intentos en curso y los
   repite; el torneo termina.
4. **Predicción:** `leader_changed` en los intentos en curso y partidas
   repetidas con generación mayor.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker kill` del líder y del worker a la vez.
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Bot defectuoso frente a worker que falla

1. **Escenario:** `faulty-bot.sh`.
2. **Carga:** un torneo por cada bot defectuoso de `bots/faulty/` contra el
   óptimo.
3. **Afirmación:** un fallo del bot es un resultado deportivo, no un fallo de
   infraestructura.
4. **Predicción:** cada partida termina en un único intento con `bot_failure` y
   victoria del rival; ningún reintento; los workers siguen disponibles.
5. **Configuración:** la común.
6. **Fallo provocado:** el del propio bot (jugada ilegal, salida inválida,
   plazo vencido, memoria, salida excesiva, salida prematura).
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

## Duplicados, reintentos y mensajes viejos

### Respuesta perdida tras el efecto y petición duplicada (F8, F9)

1. **Escenario:** `client-retry.sh`.
2. **Carga:** dos eliminaciones de dos bots óptimos.
3. **Afirmación:** repetir una creación con la misma `Idempotency-Key`, en
   cualquier coordinador y aunque haya cambiado el líder, devuelve el mismo
   torneo; dos envíos simultáneos crean uno solo; la misma clave con otro
   contenido da 409.
4. **Predicción:**
   - F8: el torneo existe aunque el cliente no leyó la respuesta; tras matar
     al líder, la repetición da 202 en unos segundos y hay un único
     `tournament.created`;
   - F9: los dos envíos simultáneos dan 202 con respuestas idénticas y un
     único `tournament.created`; la clave con otra semilla da 409.
5. **Configuración:** la común.
6. **Fallo provocado:** el cliente cierra la conexión sin leer la respuesta;
   `docker kill` del líder antes de repetir.
7. **Evidencia:** la común, con `twice-0.json` y `twice-1.json`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Resultado tardío y reenvío autenticado (F9 del worker, F20, F21)

1. **Escenario:** `late-result.sh`.
2. **Carga:** una eliminación de dos bots lentos.
3. **Afirmación:** solo cuenta el resultado del intento vigente; un resultado
   viejo, o uno repetido, enviado con el token válido y la identidad correcta
   del worker no cambia nada; un token inválido se rechaza.
4. **Predicción:**
   - el resultado del intento viejo queda `result.discarded`
     (`stale_attempt`);
   - la entrega repetida del resultado aceptado queda `result.discarded`
     (`duplicate`);
   - el token inválido recibe 401;
   - un único resultado aceptado, el del reintento.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker kill` del worker que juega; después, tres
   envíos directos al líder por la ruta interna de los workers.
7. **Evidencia:** la común, con las respuestas a los tres envíos en
   `resumen.txt`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Torneo cancelado con partidas en curso

1. **Escenario:** `cancelled-tournament.sh`.
2. **Carga:** round-robin de tres bots lentos.
3. **Afirmación:** tras cancelar no se emiten intentos nuevos y cualquier
   resultado posterior se descarta (I4).
4. **Predicción:** el torneo y sus partidas quedan `cancelled`; el número de
   intentos no cambia en los 20 s siguientes; el resultado enviado queda
   `result.discarded` (`tournament_not_running`); ningún resultado aceptado.
5. **Configuración:** la común.
6. **Fallo provocado:** cancelación con partidas en curso y un resultado
   enviado después con el token y la identidad del worker.
7. **Evidencia:** la común.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Descubrimiento antiguo (F10)

1. **Escenario:** `stale-discovery.sh`.
2. **Carga:** round-robin de cuatro bots lentos.
3. **Afirmación:** una lista de coordinadores desactualizada no impide usar el
   sistema, y un antiguo líder no reparte trabajo ni acepta resultados.
4. **Predicción:**
   - el cliente cuya lista empieza por un coordinador caído obtiene 202 en
     pocos segundos;
   - el worker reiniciado con esa misma lista vuelve a estar disponible en
     pocos segundos;
   - el antiguo líder responde `not_leader` con la dirección del líder actual
     a una espera de trabajo y a una entrega.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker kill` de tm-coordinator-1, `docker restart` de
   un worker y, si hace falta, `docker kill` y arranque del líder.
7. **Evidencia:** la común, con las respuestas del antiguo líder en
   `resumen.txt`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

### Clientes que repiten durante una elección (F17)

1. **Escenario:** `retry-storm.sh`.
2. **Carga:** veinte clientes que leen un bot cada 0,2 s durante 40 s, y una
   eliminación de dos bots óptimos.
3. **Afirmación:** las repeticiones de los clientes no multiplican la carga
   durante una elección: el cliente espera 1 s tras una vuelta entera sin
   éxito, como pide `Retry-After: 1`.
4. **Predicción:** durante los 15 s tras la caída, cada operación hace varias
   peticiones (amplificación mayor que 1), pero las peticiones por segundo
   quedan por debajo de las de antes del fallo; todas las lecturas acaban en
   200; la más lenta tarda lo que la elección más un segundo.
5. **Configuración:** la común.
6. **Fallo provocado:** `docker kill` del líder a los 10 s.
7. **Evidencia:** la común, con `storm.jsonl` (cada operación con su inicio,
   fin, código y repeticiones) y `storm.json`.
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.

## Red degradada

### Nodo lento y pérdida de paquetes (F3, F4)

1. **Escenario:** `network.sh` con los casos `slow-follower`, `slow-leader`,
   `lossy-leader`, `slow-worker` y `very-slow-worker`.
2. **Carga:** round-robin de cuatro bots lentos y 10 escrituras de prueba
   (registros de bots, una tras otra, contra el líder) antes y durante la
   degradación.
3. **Afirmación:** un nodo lento o una red que pierde paquetes no rompe ninguna
   garantía: un único resultado por partida, ninguna derrota por la red e
   I1–I6. Un nodo lento no se confunde con uno caído mientras su retraso quede
   por debajo de los plazos (latido de Raft, sospecha de los workers).
4. **Predicción:**
   - `slow-follower` (300 ms): ninguna elección; las escrituras tardan lo mismo
     que antes, porque confirma la mayoría sin el lento;
   - `slow-leader` (300 ms): ninguna elección (los latidos llegan tarde, pero
     siguen llegando cada 250 ms); cada escritura tarda al menos 300 ms más;
   - `lossy-leader` (30 %): TCP repite lo perdido, así que los mensajes llegan
     tarde en vez de perderse; las escrituras tardan más y con más variación;
     puede haber alguna elección y algún 503 pasajero; ninguna violación;
   - `slow-worker` (300 ms): el worker no pasa a sospechoso y su partida se
     acepta sin repetirse;
   - `very-slow-worker` (4 s): el worker pasa a sospechoso sin estar caído y no
     recibe trabajo nuevo; si llega a perdido, su partida se repite y su
     resultado tardío se descarta; ninguna derrota.
5. **Configuración:** la común con 5 coordinadores. `tc netem` sobre la red de
   salida del contenedor elegido durante 30 s; las imágenes llevan `iproute2`
   y los contenedores, `--cap-add NET_ADMIN`.
6. **Fallo provocado:** `tc qdisc replace dev eth0 root netem delay 300ms 50ms`
   (4 s en `very-slow-worker`) o `loss 30%`, y después `tc qdisc del`.
7. **Evidencia:** la común, más `probes.txt` (código y duración de cada
   escritura de prueba), `network.json` (elecciones, resumen de las escrituras
   y motivos de los intentos fallidos) y `workers.log` (estado de los workers
   antes, durante y después).
8. **Resultado observado:** pendiente de ejecución.
9. **Conclusión:** pendiente de ejecución.
10. **Incertidumbre restante:** pendiente de ejecución.
