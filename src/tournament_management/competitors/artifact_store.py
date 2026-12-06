"""Bytes de los bots por SHA-256, guardados en la base local de cada coordinador.

Llegan a cada base dentro de la orden replicada que registra el bot. Cada
lectura vuelve a comprobar tamaño y hash: un byte cambiado en disco nunca llega
a ejecutarse. Sin HTTP ni controlador de PostgreSQL.
"""

import hashlib
from collections.abc import Callable
from typing import Protocol

from tournament_management.competitors.model import validate_artifact_hash
from tournament_management.shared.unit_of_work import UnitOfWork


class ArtifactIntegrityError(OSError):
    """Objeto ausente, ilegible o cuyo contenido no coincide con su hash."""


class ArtifactReader(Protocol):
    """Base del coordinador; descarga por hash en los workers (4.2)."""

    def get(self, artifact_hash: str) -> bytes:
        """Lee y verifica integridad en cada acceso, también en los workers."""
        ...


def verify(content: bytes | None, artifact_hash: str, max_bytes: int) -> bytes:
    if (
        content is None
        or not 0 < len(content) <= max_bytes
        or hashlib.sha256(content).hexdigest() != artifact_hash
    ):
        raise ArtifactIntegrityError("El contenido no corresponde al hash esperado")
    return content


class StoredArtifacts:
    """Lector de bots de la base del nodo: backend local y descarga interna."""

    def __init__(self, work_factory: Callable[[], UnitOfWork], *, max_bytes: int) -> None:
        self.work_factory = work_factory
        self.max_bytes = max_bytes

    def get(self, artifact_hash: str) -> bytes:
        validate_artifact_hash(artifact_hash)
        with self.work_factory() as work:
            content = work.registry.content(artifact_hash)
        if content is None:
            # La causa distingue "no existe" (404) de "existe pero está corrupto".
            raise ArtifactIntegrityError("El artefacto no existe") from KeyError(artifact_hash)
        return verify(content, artifact_hash, self.max_bytes)
