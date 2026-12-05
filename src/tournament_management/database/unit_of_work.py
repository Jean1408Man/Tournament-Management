"""Unidad de trabajo PostgreSQL y punto de entrada de persistencia."""

from __future__ import annotations

import itertools
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from tournament_management.competitors.repository import _PostgresRegistry
from tournament_management.database.connection import (
    check_connection as check_connection,
)
from tournament_management.database.connection import driver
from tournament_management.database.connection import migrate as migrate
from tournament_management.database.idempotency import _PostgresIdempotency
from tournament_management.events.repository import _PostgresEvents
from tournament_management.tournaments.persistence.matches import _PostgresMatches
from tournament_management.tournaments.persistence.tournaments import _PostgresTournaments


class PostgresUnitOfWork:
    """Unidad de trabajo explícita; cerrar sin ``commit`` siempre revierte."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._connection: Any | None = None
        self._committed = False

    def __enter__(self) -> PostgresUnitOfWork:
        if self._connection is not None:
            raise RuntimeError("La unidad de trabajo ya está abierta")
        self._committed = False
        psycopg, dict_row = driver()
        try:
            self._connection = psycopg.connect(
                self._database_url, row_factory=dict_row, connect_timeout=5
            )
        except psycopg.Error as exc:
            raise OSError("PostgreSQL no disponible") from exc
        _attach(self, self._connection)
        return self

    def commit(self) -> None:
        if self._connection is None:
            raise RuntimeError("La unidad de trabajo no está abierta")
        self._connection.commit()
        self._committed = True

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._connection is None:
            return
        try:
            if exc_type is not None or not self._committed:
                self._connection.rollback()
        finally:
            self._connection.close()
            self._connection = None


class Stamp:
    """Lo que una orden replicada fija para todos los nodos: su hora y la
    identidad de cada evento que produce, en el orden en que los produce."""

    def __init__(self, order_id: str, at: str) -> None:
        self.order_id = order_id
        self.at = at
        self._events = itertools.count(1)

    def next_event(self) -> tuple[str, str]:
        number = next(self._events)
        return str(uuid5(NAMESPACE_URL, f"tm:event:{self.order_id}:{number}")), self.at


class ReplicatedUnitOfWork:
    """Aplica una orden sobre la transacción que abrió Raft, dentro de un SAVEPOINT.

    Cerrar sin ``commit`` vuelve al savepoint: un rechazo de negocio no deja
    nada, pero la entrada sigue marcándose aplicada en la misma transacción.
    Confirmar en disco lo hace Raft, no esta unidad.
    """

    def __init__(self, connection: Any, stamp: Stamp) -> None:
        self._connection = connection
        self.stamp = stamp
        self._committed = False

    def __enter__(self) -> ReplicatedUnitOfWork:
        _, dict_row = driver()
        # La conexión de Raft devuelve tuplas; los repositorios esperan diccionarios.
        self._connection.row_factory = dict_row
        self._connection.execute("SELECT set_config('tm.now', %s, true)", (self.stamp.at,))
        self._connection.execute("SAVEPOINT tm_order")
        self._committed = False
        _attach(self, self._connection)
        return self

    def commit(self) -> None:
        self._connection.execute("RELEASE SAVEPOINT tm_order")
        self._committed = True

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if not self._committed:
            self._connection.execute("ROLLBACK TO SAVEPOINT tm_order")


def _attach(work: Any, connection: Any) -> None:
    work.matches = _PostgresMatches(connection)
    work.tournaments = _PostgresTournaments(connection)
    work.events = _PostgresEvents(connection)
    work.registry = _PostgresRegistry(connection)
    work.idempotency = _PostgresIdempotency(connection)
