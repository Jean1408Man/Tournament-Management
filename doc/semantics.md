# Semántica del contrato

Qué promete cada respuesta de la API, más allá de su forma.

## A qué coordinador llamar

A cualquiera. Un seguidor reenvía la petición al líder y devuelve su respuesta,
también los flujos de eventos. El cliente no necesita saber quién es el líder.

## Cuándo algo es durable

Una operación está confirmada cuando está escrita en disco en la mayoría de los
coordinadores (3 de 5, o 2 de 3). Sobrevive a la caída de cualquier minoría.

- **201 al registrar un bot:** el registro y sus bytes, con su SHA-256, ya están
  confirmados.
- **202 al crear un torneo:** el torneo y sus primeras partidas ya están
  confirmados. La ejecución empieza después; el 202 no espera a ninguna
  partida.
- **Un resultado aceptado** (`result.accepted`) está confirmado antes de que el
  líder acuse recibo al worker.
- **Una cancelación** (200) está confirmada antes de pedir que se paren los
  intentos; la parada física puede terminar después.

## Lecturas

Las consultas las responde el líder tras confirmar con la mayoría que sigue
siéndolo. Una lectura ve todas las escrituras confirmadas antes de empezar.

## Idempotencia

Registrar y crear exigen `Idempotency-Key`. Repetir la misma petición con la
misma clave devuelve el mismo recurso, aunque haya cambiado el líder o se haya
enviado a otro coordinador; la misma clave con otro contenido da 409. Cada
operación tiene su propio espacio de claves y no caducan. Un 429 o un 503 no
consumen la clave.

## Reintentos

- **Fallo deportivo** (jugada ilegal, plazo de turno vencido, salida inválida,
  bot que termina antes de tiempo…): es un resultado; el rival gana y no se
  reintenta.
- **Fallo de infraestructura:** no es culpa de ningún bot; se emite otro
  intento con mayor generación, hasta 1 + `TM_MAX_RETRIES` (3) por partida.
  Motivos (`outcome.reason`):
  - `worker_lost`: el worker dejó de dar señal o se reinició;
  - `attempt_not_declared`: el worker recibió el intento y no lo declaró;
  - `attempt_timeout`: venció el plazo del intento;
  - `worker_error`: el worker no pudo jugar la partida;
  - `artifact_or_runtime_unavailable`: no se pudo descargar o arrancar un bot.
- **Intento perdido** (`attempt.lost`): al cambiar de líder, el nuevo da por
  perdidos los intentos en curso (`leader_changed`) y los repite. Con un solo
  coordinador, el motivo es `coordinator_restart`. Gasta uno de los intentos de
  la partida.
- La retirada ordenada de un worker no gasta intentos: termina lo que juega
  antes de irse.
- Ningún cambio de líder ni reinicio repone el presupuesto de intentos.
- Un resultado de un intento ya sustituido se descarta (`result.discarded`).
  Agotar los reintentos, o una partida sin ganador, deja el torneo `blocked`.

## Cancelación

Es segura de repetir. Cancelar un torneo terminado conserva su resultado. Tras
cancelar no se emiten intentos nuevos y cualquier resultado posterior se
descarta (`tournament_not_running`).

## Eventos

- Cada torneo tiene un historial durable de eventos numerados por `sequence`,
  que sigue el orden del log sin huecos. El orden lo da siempre la `sequence`;
  `occurred_at` es la hora del líder que propuso la operación y es informativo.
- `GET …/events` entrega el historial y los cambios posteriores (SSE). Se
  reanuda con `Last-Event-ID: torneo:secuencia` o `?after=N`, en cualquier
  coordinador.
- Entrega **al menos una vez**: tras reconectar puede repetirse el último
  evento; el cliente deduplica por `event_id`. Lo que el cliente ya recibió no
  desaparece del historial.
- El flujo se cierra cuando el torneo es terminal y no quedan eventos. Llega
  `stream.error` y el cliente reconecta desde su cursor si:
  - falla el almacenamiento a mitad;
  - el coordinador que servía el flujo deja de ser líder o cae
    (`{"code":"leader_changed"}`).

## Sobrecarga y disponibilidad

- Con `TM_MAX_ACTIVE_TOURNAMENTS` (16) torneos en curso, crear otro da **429**
  `overloaded` con `Retry-After: 5`. No se guarda nada; repetir la clave de un
  torneo ya admitido sigue dando 202.
- Sin líder (durante una elección o sin mayoría) o sin confirmar a tiempo,
  cualquier coordinador responde **503** con `Retry-After: 1`. El cliente
  repite con la misma clave, en ese coordinador o en otro.

## Errores

Siempre `{"error":{"code":"…","message":"…"}}`, sin SQL, credenciales ni
cuerpos subidos.

- 400: cursor mal formado o subida interrumpida.
- 404: recurso inexistente.
- 409: conflicto de idempotencia o de identidad, o cursor futuro.
- 413: bot demasiado grande (1 MiB por defecto).
- 415: tipo de contenido distinto de `application/octet-stream` al registrar.
- 422: campos, tipos o código del bot inválidos.
- 429: sobrecarga (ver arriba).
- 503: sin líder, sin mayoría, o almacenamiento o ejecución no disponibles;
  siempre con `Retry-After`.
