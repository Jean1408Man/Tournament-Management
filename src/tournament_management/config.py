"""Configuración validada: argumentos > entorno > valores predeterminados."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path

# Margen del plazo del intento sobre partida + descargas (D3.4).
ATTEMPT_MARGIN_MS = 10_000
# Tope de la espera de laboratorio del worker antes de cada partida.
MAX_WORKER_DELAY_MS = 60_000
# Un flujo de eventos sin novedades envía un comentario cada tanto.
SSE_KEEPALIVE_MS = 15_000


@dataclass(frozen=True)
class Settings:
    role: str = "coordinator"
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    data_dir: str = "./data"
    database_url: str = ""
    log_level: str = "INFO"
    turn_timeout_ms: int = 1000
    match_timeout_ms: int = 60000
    attempt_timeout_ms: int = 90000
    memory_limit_bytes: int = 268435456
    output_limit_bytes: int = 1048576
    artifact_max_bytes: int = 1048576
    max_retries: int = 3
    retry_delay_ms: int = 1000
    capacity_wait_ms: int = 300000
    max_running_attempts: int = 64
    max_active_tournaments: int = 16
    artifact_url: str = ""
    # Token de workers: espera de trabajo, entrega de resultados y descarga de bots.
    # En un coordinador vacío desactiva esas rutas; no es el token de coordinadores.
    worker_token: str = ""
    artifact_download_timeout_ms: int = 10000
    worker_delay_ms: int = 0
    # Quién juega las partidas: "workers" (producción) o "local" (el líder las juega
    # en su proceso, una a una; solo para pruebas y desarrollo).
    execution_backend: str = "workers"
    # Membresía de workers, en el líder: sin señal => sospechoso => perdido.
    worker_suspect_ms: int = 3000
    worker_lost_ms: int = 10000
    # Espera máxima del líder a contestar una espera de trabajo.
    worker_poll_wait_ms: int = 1000
    # Rol worker: nombre, huecos y direcciones de los coordinadores (url,url,...).
    worker_name: str = ""
    worker_slots: int = 1
    coordinators: str = ""
    # Raft siempre: sin lista de miembros, el coordinador es un grupo de uno.
    node_id: str = "c1"
    raft_members: str = ""
    coordinator_token: str = ""
    election_timeout_min_ms: int = 1500
    election_timeout_max_ms: int = 3000
    heartbeat_ms: int = 250
    raft_batch_bytes: int = 4194304
    raft_rpc_timeout_ms: int = 1000
    propose_timeout_ms: int = 10000
    # Espera de un seguidor por cada lectura de la respuesta del líder al reenviar.
    forward_timeout_ms: int = 20000

    def __post_init__(self) -> None:
        if self.role not in {"coordinator", "worker"}:
            raise ValueError("TM_ROLE debe ser coordinator o worker")
        if self.execution_backend not in {"workers", "local"}:
            raise ValueError("TM_EXECUTION_BACKEND debe ser workers o local")
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("TM_LOG_LEVEL inválido")
        for name in ("http_host", "data_dir"):
            if not getattr(self, name).strip():
                raise ValueError(f"TM_{name.upper()} no puede estar vacío")
        if self.database_url and not self.database_url.startswith(("postgresql://", "postgres://")):
            raise ValueError("TM_DATABASE_URL debe usar PostgreSQL")
        if self.artifact_url and not self.artifact_url.startswith(("http://", "https://")):
            raise ValueError("TM_ARTIFACT_URL debe ser http(s)://host:puerto del coordinador")
        if not 1 <= self.http_port <= 65535:
            raise ValueError("TM_HTTP_PORT debe estar entre 1 y 65535")
        for name in (
            "turn_timeout_ms",
            "match_timeout_ms",
            "attempt_timeout_ms",
            "memory_limit_bytes",
            "output_limit_bytes",
            "artifact_max_bytes",
            "capacity_wait_ms",
            "max_running_attempts",
            "max_active_tournaments",
            "artifact_download_timeout_ms",
            "election_timeout_min_ms",
            "election_timeout_max_ms",
            "heartbeat_ms",
            "raft_batch_bytes",
            "raft_rpc_timeout_ms",
            "propose_timeout_ms",
            "forward_timeout_ms",
            "worker_suspect_ms",
            "worker_lost_ms",
            "worker_poll_wait_ms",
            "worker_slots",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"TM_{name.upper()} debe ser positivo")
        if not 3 * self.heartbeat_ms <= self.election_timeout_min_ms < self.election_timeout_max_ms:
            raise ValueError("Se requiere 3 x latido <= elección mínima < elección máxima")
        if self.forward_timeout_ms <= max(self.propose_timeout_ms, SSE_KEEPALIVE_MS):
            raise ValueError(
                "TM_FORWARD_TIMEOUT_MS debe superar TM_PROPOSE_TIMEOUT_MS y el keepalive "
                f"de los flujos ({SSE_KEEPALIVE_MS} ms)"
            )
        if not self.worker_suspect_ms < self.worker_lost_ms:
            raise ValueError("Se requiere TM_WORKER_SUSPECT_MS < TM_WORKER_LOST_MS")
        if self.worker_poll_wait_ms >= self.worker_suspect_ms:
            raise ValueError("TM_WORKER_POLL_WAIT_MS debe ser menor que TM_WORKER_SUSPECT_MS")
        if self.worker_token and len(self.worker_token) < 16:
            raise ValueError("TM_WORKER_TOKEN debe tener al menos 16 caracteres")
        if self.role == "worker":
            if not self.worker_token:
                raise ValueError("TM_WORKER_TOKEN es obligatorio en un worker")
            if not self.coordinator_urls:
                raise ValueError("TM_COORDINATORS debe listar http://host:puerto,... en un worker")
            return
        if not self.node_id.strip():
            raise ValueError("TM_NODE_ID no puede estar vacío")
        if self.raft_members:
            members = self.members
            if len(members) == 2:
                raise ValueError("TM_RAFT_MEMBERS necesita 1 o al menos 3 coordinadores")
            if self.node_id not in members:
                raise ValueError("TM_NODE_ID debe ser uno de los miembros de TM_RAFT_MEMBERS")
            if len(members) > 1 and len(self.coordinator_token) < 16:
                raise ValueError("TM_COORDINATOR_TOKEN debe tener al menos 16 caracteres")
            if not self.database_url:
                raise ValueError("Raft requiere TM_DATABASE_URL")
        if not 0 <= self.worker_delay_ms <= MAX_WORKER_DELAY_MS:
            raise ValueError(f"TM_WORKER_DELAY_MS debe estar entre 0 y {MAX_WORKER_DELAY_MS}")
        if self.max_retries < 0 or self.retry_delay_ms < 0:
            raise ValueError("Reintentos y espera no pueden ser negativos")
        if not self.turn_timeout_ms <= self.match_timeout_ms < self.attempt_timeout_ms:
            raise ValueError("Se requiere turno <= partida < plazo del intento")

    def timing_warnings(self) -> list[str]:
        """Avisos (no errores) de plazos incoherentes; D3.4 decide no impedir el arranque.

        Un intento legítimo puede tardar lo que su partida más dos descargas de
        bots; el margen cubre el arranque de la tarea (medido: 0,2–2,3 s en Docker).
        """
        needed = self.match_timeout_ms + 2 * self.artifact_download_timeout_ms + ATTEMPT_MARGIN_MS
        if self.attempt_timeout_ms >= needed:
            return []
        return [
            f"TM_ATTEMPT_TIMEOUT_MS={self.attempt_timeout_ms} es menor que partida + "
            f"2 x descarga + margen = {needed} ms: un intento legítimo largo podría "
            "cortarse como fallo de infraestructura"
        ]

    @classmethod
    def load(cls, arguments: Mapping[str, object], environ: Mapping[str, str]) -> "Settings":
        defaults = asdict(cls())
        resolved = {}
        for field in fields(cls):
            name = field.name
            value = arguments.get(name)
            if value is None:
                value = environ.get(f"TM_{name.upper()}", defaults[name])
            if isinstance(defaults[name], int):
                try:
                    value = int(str(value))
                except ValueError as exc:
                    raise ValueError(f"TM_{name.upper()} debe ser un entero") from exc
            resolved[name] = value
        return cls(**resolved)

    @property
    def coordinator_urls(self) -> tuple[str, ...]:
        """TM_COORDINATORS: direcciones http(s)://host:puerto de los coordinadores."""
        urls = tuple(
            part.strip().rstrip("/") for part in self.coordinators.split(",") if part.strip()
        )
        if any(not url.startswith(("http://", "https://")) for url in urls):
            raise ValueError("TM_COORDINATORS debe ser http://host:puerto,... ")
        return urls

    @property
    def members(self) -> dict[str, str]:
        """TM_RAFT_MEMBERS: id=http://host:puerto,... con todos, incluido este nodo.

        Sin lista, el grupo es solo este nodo.
        """
        if not self.raft_members.strip():
            return {self.node_id: f"http://{self.http_host}:{self.http_port}"}
        members: dict[str, str] = {}
        for item in filter(None, (part.strip() for part in self.raft_members.split(","))):
            name, _, url = (text.strip() for text in item.partition("="))
            if not name or name in members or not url.startswith("http://"):
                raise ValueError("TM_RAFT_MEMBERS debe ser id=http://host:puerto,... sin repetir")
            members[name] = url.rstrip("/")
        return members

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser().resolve()
