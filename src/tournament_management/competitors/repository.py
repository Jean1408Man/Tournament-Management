"""Registro durable y disponibilidad: solo anunciar tras publicar los bytes."""

from typing import Any

from tournament_management.competitors.model import ArtifactSpec, RegisteredCompetitor
from tournament_management.shared.errors import ConflictError
from tournament_management.shared.messages import require_id


class _PostgresRegistry:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def add_artifact(
        self,
        artifact_hash: str,
        size_bytes: int,
        *,
        protocol: str = "nim-jsonl",
        protocol_version: int = 1,
        runtime: str = "python3.12",
        content: bytes | None = None,
    ) -> None:
        if (
            len(artifact_hash) != 64
            or any(c not in "0123456789abcdef" for c in artifact_hash)
            or type(size_bytes) is not int
            or size_bytes < 0
        ):
            raise ValueError("Hash o tamaño de artefacto inválido")
        if protocol != "nim-jsonl" or type(protocol_version) is not int or protocol_version != 1:
            raise ValueError("Protocolo no soportado")
        if runtime != "python3.12":
            raise ValueError("Runtime no permitido")
        with self.connection.cursor() as cursor:
            cursor.execute(
                # Un artefacto anterior a guardar bytes en la base los recibe aquí.
                """INSERT INTO artifacts
                   (artifact_hash, size_bytes, protocol, protocol_version, runtime, content)
                   VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (artifact_hash)
                   DO UPDATE SET content = COALESCE(artifacts.content, EXCLUDED.content)""",
                (artifact_hash, size_bytes, protocol, protocol_version, runtime, content),
            )
            cursor.execute("SELECT * FROM artifacts WHERE artifact_hash = %s", (artifact_hash,))
            row = cursor.fetchone()
            if (row["size_bytes"], row["protocol"], row["protocol_version"], row["runtime"]) != (
                size_bytes,
                protocol,
                protocol_version,
                runtime,
            ):
                raise ValueError("El hash ya tiene otros metadatos")

    def add_competitor(self, competitor_id: str, name: str, artifact_hash: str) -> None:
        require_id(competitor_id)
        require_id(name)
        with self.connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO competitors (competitor_id, name, artifact_hash)
                   VALUES (%s, %s, %s) ON CONFLICT (competitor_id) DO NOTHING""",
                (competitor_id, name, artifact_hash),
            )
            cursor.execute(
                "SELECT name, artifact_hash FROM competitors WHERE competitor_id = %s",
                (competitor_id,),
            )
            row = cursor.fetchone()
            if (row["name"], row["artifact_hash"]) != (name, artifact_hash):
                raise ConflictError("El identificador ya pertenece a otro bot")

    def mark_available(self, artifact_hash: str) -> None:
        """Solo invocar en la misma transacción que guarda los bytes."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """UPDATE artifacts SET available = TRUE,
                   published_at = COALESCE(published_at, tm_now())
                   WHERE artifact_hash = %s""",
                (artifact_hash,),
            )
            if cursor.rowcount != 1:
                raise KeyError(artifact_hash)

    def content(self, artifact_hash: str) -> bytes | None:
        """Bytes de un artefacto disponible; None si no existe o no los tiene."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT content FROM artifacts WHERE artifact_hash = %s AND available",
                (artifact_hash,),
            )
            row = cursor.fetchone()
        return None if row is None or row["content"] is None else bytes(row["content"])

    def find_competitor(self, competitor_id: str) -> RegisteredCompetitor | None:
        return self._read_competitor(competitor_id, require_available=False)

    def get_competitor(self, competitor_id: str) -> RegisteredCompetitor:
        registered = self._read_competitor(competitor_id, require_available=True)
        if registered is None:
            raise KeyError(competitor_id)
        return registered

    def _read_competitor(
        self,
        competitor_id: str,
        *,
        require_available: bool,
    ) -> RegisteredCompetitor | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """SELECT c.competitor_id, c.name, a.artifact_hash, a.size_bytes,
                          a.protocol, a.protocol_version, a.runtime
                   FROM competitors c JOIN artifacts a USING (artifact_hash)
                   WHERE c.competitor_id = %s AND (a.available OR NOT %s)""",
                (competitor_id, require_available),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return RegisteredCompetitor(
            competitor_id=row["competitor_id"],
            name=row["name"],
            artifact=ArtifactSpec(
                **{
                    key: row[key]
                    for key in (
                        "artifact_hash",
                        "size_bytes",
                        "protocol",
                        "protocol_version",
                        "runtime",
                    )
                }
            ),
        )
