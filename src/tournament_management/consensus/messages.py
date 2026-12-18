"""Mensajes de Raft y su forma JSON; los bytes opcionales viajan en base64."""

import base64
import json
from dataclasses import asdict, dataclass


def _fields(data: object, **types: type) -> dict:
    # type() y no isinstance(): un booleano no vale como entero.
    if not isinstance(data, dict) or any(
        type(data.get(name)) is not kind for name, kind in types.items()
    ):
        raise ValueError("Mensaje de Raft mal formado")
    return data


@dataclass(frozen=True)
class Entry:
    index: int
    term: int
    command: dict
    blob: bytes | None = None

    def to_dict(self) -> dict:
        blob = None if self.blob is None else base64.b64encode(self.blob).decode()
        return {"index": self.index, "term": self.term, "command": self.command, "blob": blob}

    @classmethod
    def from_dict(cls, data: object) -> "Entry":
        data = _fields(data, index=int, term=int, command=dict)
        blob = data.get("blob")
        if blob is not None and type(blob) is not str:
            raise ValueError("Mensaje de Raft mal formado")
        return cls(
            data["index"], data["term"], data["command"],
            None if blob is None else base64.b64decode(blob, validate=True),
        )

    def size(self) -> int:
        """Bytes que ocupa ya codificada: el lote de una copia se mide así."""
        return len(json.dumps(self.to_dict()))


@dataclass(frozen=True)
class VoteRequest:
    term: int
    candidate_id: str
    last_log_index: int
    last_log_term: int

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> "VoteRequest":
        data = _fields(data, term=int, candidate_id=str, last_log_index=int, last_log_term=int)
        return cls(
            data["term"], data["candidate_id"], data["last_log_index"], data["last_log_term"]
        )


@dataclass(frozen=True)
class VoteReply:
    term: int
    granted: bool

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> "VoteReply":
        data = _fields(data, term=int, granted=bool)
        return cls(data["term"], data["granted"])


@dataclass(frozen=True)
class AppendRequest:
    term: int
    leader_id: str
    prev_log_index: int
    prev_log_term: int
    entries: tuple[Entry, ...]
    leader_commit: int

    def to_dict(self) -> dict:
        return {
            "term": self.term,
            "leader_id": self.leader_id,
            "prev_log_index": self.prev_log_index,
            "prev_log_term": self.prev_log_term,
            "entries": [entry.to_dict() for entry in self.entries],
            "leader_commit": self.leader_commit,
        }

    @classmethod
    def from_dict(cls, data: object) -> "AppendRequest":
        data = _fields(
            data, term=int, leader_id=str, prev_log_index=int, prev_log_term=int,
            entries=list, leader_commit=int,
        )
        entries = tuple(Entry.from_dict(item) for item in data["entries"])
        expected = range(data["prev_log_index"] + 1, data["prev_log_index"] + 1 + len(entries))
        if [entry.index for entry in entries] != list(expected):
            raise ValueError("Las entradas de una copia deben ser consecutivas")
        return cls(
            data["term"], data["leader_id"], data["prev_log_index"], data["prev_log_term"],
            entries, data["leader_commit"],
        )


@dataclass(frozen=True)
class AppendReply:
    """index: con éxito, la última entrada que coincide; si no, el final del log del seguidor."""

    term: int
    success: bool
    index: int

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> "AppendReply":
        data = _fields(data, term=int, success=bool, index=int)
        return cls(data["term"], data["success"], data["index"])
