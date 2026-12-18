# Mapa de dependencias del middleware

Para cada requisito distribuido: qué lo proporciona en la Fase 1 y qué pregunta
debe responder el rediseño nativo. Las cifras se midieron en la campaña
([resultados](campaign-fase1/resultados.md)); no se suponen. Las respuestas de
la Fase 2 están en [decisiones.md](decisiones.md).

| Requisito | Mecanismo en Fase 1 | Pregunta para el rediseño nativo |
| --- | --- | --- |
| ejecución remota | Ray task: `play_attempt` con `ray.remote(max_retries=0)`, lanzada desde el coordinador por Ray Client (`ray://tm-head:10001`) | ¿Qué protocolo explícito de worker hace falta? |
| worker con estado | No se usa Ray actor: los workers no guardan estado | ¿Qué proceso posee el estado y cómo se recupera? |
| scheduling | El coordinador elige el worker; Ray solo lo respeta con afinidad estricta (`NodeAffinitySchedulingStrategy(soft=False)`) | ¿Hace falta scheduling dinámico? |
| resultado remoto | ObjectRef: el coordinador lo guarda en memoria y lo recoge con `ray.wait` y `ray.get` sin bloquear | ¿Basta job ID + result store? |
| membresía | runtime Ray: los workers se registran con `ray start --address=tm-head:6379` y el coordinador lee `ray.nodes()` | ¿Bootstrap estático, registro, gossip, DHT, coordinador? |
| reintento | Política propia: Ray tiene `max_retries=0`; la plataforma reintenta con nueva generación (3 reintentos, 1 s de espera) | ¿Cuál es la semántica real de reintento? |
| recursos | Recursos lógicos de Ray: `tm_worker: 1` por worker y `num_cpus=1` por tarea | ¿Qué restricciones importan realmente? |
| observabilidad | runtime Ray, con su panel desactivado (`--include-dashboard=false`); se usan logs JSON propios, eventos de dominio y `/workers` | ¿Qué evidencia debe exponer la versión nativa? |

## Lo que la Fase 1 añadió sobre Ray

Ray no cubrió estos casos, así que los resuelve la plataforma:

- **Worker congelado:** Ray no lo detecta. Lo cubren el plazo del intento
  (90 s) y el árbitro (`referee_stalled`).
- **Worker aislado:** Ray no lo detectó en 60 s. Actúa el plazo del intento y la
  generación descarta lo tardío.
- **Worker reiniciado:** Ray lista el nodo viejo y el nuevo durante 15–30 s. La
  sospecha solo castiga a la identidad que falló.
- **Pérdida del head:** se para toda la ejecución y la recuperación es manual.
