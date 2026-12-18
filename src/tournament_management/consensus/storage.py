"""SQL de Raft sobre la base local del nodo; cada escritura se confirma antes de devolver.

Recibe una función que abre conexiones (la da database/), como los repositorios:
este paquete no importa el controlador de PostgreSQL.
"""

import json
import threading
from collections.abc import Callable
from typing import Any

from tournament_management.consensus.messages import Entry


class RaftStorage:
    def __init__(self, connect: Callable[[], Any]) -> None:
        self._connect = connect
        # Una conexión para término, voto y log; otra solo para el hilo que aplica,
        # para que una aplicación larga no retrase las copias que llegan.
        self._lock = threading.Lock()
        self._connection = None
        self._applier = None

    def _run(self, work: Callable[[Any], Any]) -> Any:
        with self._lock:
            if self._connection is None:
                self._connection = self._connect()
            try:
                result = work(self._connection)
                self._connection.commit()
                return result
            except BaseException:
                # Conexión rota o transacción a medias: se descarta y la próxima es nueva.
                self._connection.close()
                self._connection = None
                raise

    def check_durable(self) -> None:
        """Raft promete que lo respondido está en disco; sin fsync sería mentira."""
        settings = self._run(
            lambda connection: [
                connection.execute(f"SHOW {name}").fetchone()[0]
                for name in ("fsync", "synchronous_commit")
            ]
        )
        if settings != ["on", "on"]:
            raise RuntimeError("Raft requiere fsync y synchronous_commit encendidos en PostgreSQL")

    def load(self) -> tuple[int, str | None, list[int], int]:
        """Término, voto, término de cada entrada del log y última entrada aplicada."""

        def read(connection: Any) -> tuple[int, str | None, list[int], int]:
            term, voted_for = connection.execute(
                "SELECT current_term, voted_for FROM raft_state"
            ).fetchone()
            terms = [
                row[0]
                for row in connection.execute("SELECT term FROM raft_log ORDER BY log_index")
            ]
            (applied,) = connection.execute("SELECT last_applied FROM raft_applied").fetchone()
            return term, voted_for, terms, applied

        return self._run(read)

    def save_term_vote(self, term: int, voted_for: str | None) -> None:
        self._run(
            lambda connection: connection.execute(
                "UPDATE raft_state SET current_term = %s, voted_for = %s", (term, voted_for)
            )
        )

    def append(self, first_index: int, entries: list[Entry]) -> None:
        """Borra desde first_index (conflicto o final) y escribe las entradas nuevas."""

        def write(connection: Any) -> None:
            connection.execute("DELETE FROM raft_log WHERE log_index >= %s", (first_index,))
            with connection.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO raft_log (log_index, term, command, blob) "
                    "VALUES (%s, %s, %s::jsonb, %s)",
                    [
                        (entry.index, entry.term, json.dumps(entry.command), entry.blob)
                        for entry in entries
                    ],
                )

        self._run(write)

    def read(self, first_index: int, last_index: int, max_bytes: int) -> list[Entry]:
        """Entradas desde first_index hasta last_index; al menos una, y hasta max_bytes."""

        def select(connection: Any) -> list[Entry]:
            entries: list[Entry] = []
            size = 0
            # Cursor del servidor: con bots de hasta 1 MiB no se trae todo el log.
            with connection.cursor(name="raft_read") as cursor:
                cursor.itersize = 8
                cursor.execute(
                    "SELECT log_index, term, command, blob FROM raft_log "
                    "WHERE log_index BETWEEN %s AND %s ORDER BY log_index",
                    (first_index, last_index),
                )
                for index, term, command, blob in cursor:
                    entry = Entry(index, term, command, None if blob is None else bytes(blob))
                    size += entry.size()
                    if entries and size > max_bytes:
                        break
                    entries.append(entry)
            return entries

        return self._run(select)

    def apply(self, entry: Entry, apply: Callable[[Any, Entry], Any]) -> Any:
        """La orden y la última entrada aplicada, en una misma transacción.

        Devuelve lo que devuelve la función de aplicación, ya confirmado en disco.
        """
        if self._applier is None:
            self._applier = self._connect()
        try:
            result = apply(self._applier, entry)
            self._applier.execute("UPDATE raft_applied SET last_applied = %s", (entry.index,))
            self._applier.commit()
            return result
        except BaseException:
            self._applier.close()
            self._applier = None
            raise

    def close(self) -> None:
        with self._lock:
            for connection in (self._connection, self._applier):
                if connection is not None:
                    connection.close()
            self._connection = self._applier = None
