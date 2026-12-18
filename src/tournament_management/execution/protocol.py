"""Mensajes entre un worker y el líder (rutas /internal/workers/*).

Todos son JSON con los mismos mensajes inmutables del resto del sistema. El
líder contesta siempre con el término en curso: el worker rechaza respuestas de
un término menor que el mayor que ya vio (fencing).
"""

from dataclasses import dataclass
from enum import StrEnum

from tournament_management.shared.messages import AttemptOutcome, Message, require_id


class PollStatus(StrEnum):
    OK = "ok"
    # Este coordinador no es el líder; leader_url indica a quién preguntar.
    NOT_LEADER = "not_leader"
    # Es el líder pero su planificador aún no arrancó, o ya se paró.
    NOT_READY = "not_ready"
    # La encarnación del worker se dio por perdida: que abandone todo y se presente de nuevo.
    RESET = "reset"


@dataclass(frozen=True, kw_only=True)
class PollRequest(Message):
    """Espera de trabajo: también es el latido y la lista de partidas en curso."""

    worker_id: str
    incarnation: str
    slots: int
    running: tuple[str, ...]
    draining: bool
    # Último mensaje de un worker que se retira: sale de la lista.
    bye: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        require_id(self.worker_id)
        require_id(self.incarnation)
        if self.slots < 1:
            raise ValueError("Un worker necesita al menos un hueco")


@dataclass(frozen=True, kw_only=True)
class PollResponse(Message):
    status: PollStatus
    term: int
    leader_url: str
    # Cada elemento es un AttemptSpec en forma de diccionario (los mensajes anidados
    # en secuencias solo se construyen desde JSON).
    work: tuple[dict, ...]
    cancel: tuple[str, ...]


class ResultStatus(StrEnum):
    # El resultado está confirmado y aplicado (o ya lo estaba): el worker lo olvida.
    ACKED = "acked"
    # El líder no lo reconoce (intento ajeno, de otro mandato o ya cerrado): descartarlo.
    STALE = "stale"
    NOT_LEADER = "not_leader"
    # Aún no confirmado: repetir la entrega.
    RETRY = "retry"


@dataclass(frozen=True, kw_only=True)
class ResultRequest(Message):
    worker_id: str
    incarnation: str
    outcome: AttemptOutcome

    def __post_init__(self) -> None:
        super().__post_init__()
        require_id(self.worker_id)
        require_id(self.incarnation)


@dataclass(frozen=True, kw_only=True)
class ResultResponse(Message):
    status: ResultStatus
    term: int
    leader_url: str
