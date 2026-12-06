"""PostgreSQL real aislado: esquema por prueba y, si hace falta, servidor temporal.

TM_TEST_DATABASE_URL debe apuntar a una BD de pruebas con permiso CREATE SCHEMA.
Sin esa variable se busca una instalación local; nunca se usa TM_DATABASE_URL
ni se modifican los datos de desarrollo. El clúster temporal solo admite un
socket Unix privado, sin puerto TCP ni credenciales de producción.
"""

import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from tournament_management.database.connection import migrate


@pytest.fixture(scope="session")
def postgres_server():
    configured = os.environ.get("TM_TEST_DATABASE_URL")
    if configured:
        yield configured
        return
    executable = shutil.which("pg_config")
    if executable:
        bindir = Path(subprocess.check_output([executable, "--bindir"], text=True).strip())
    else:
        candidates = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
        if not candidates:
            pytest.skip("Instalar PostgreSQL o definir TM_TEST_DATABASE_URL")
        bindir = candidates[-1].parent
    if os.geteuid() == 0:
        pytest.skip("initdb requiere usuario sin privilegios; definir TM_TEST_DATABASE_URL")
    with tempfile.TemporaryDirectory(prefix="tm-pg-") as directory:
        root = Path(directory)
        subprocess.run(
            [
                str(bindir / "initdb"),
                "-D",
                str(root / "data"),
                "-A",
                "trust",
                "-U",
                "tm_test",
                "--no-locale",
                "--encoding=UTF8",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                str(bindir / "pg_ctl"),
                "-D",
                str(root / "data"),
                "-l",
                str(root / "server.log"),
                "-o",
                f"-c listen_addresses='' -c unix_socket_directories='{root}'"
                " -c fsync=on -c synchronous_commit=on",
                "-w",
                "start",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            yield make_conninfo(dbname="postgres", user="tm_test", host=str(root))
        finally:
            subprocess.run(
                [str(bindir / "pg_ctl"), "-D", str(root / "data"), "-m", "fast", "-w", "stop"],
                check=True,
                capture_output=True,
                text=True,
            )


@contextmanager
def schema(postgres_server):
    """Un esquema nuevo y vacío; se borra al salir."""
    name = "test_" + uuid4().hex
    with psycopg.connect(postgres_server, autocommit=True) as connection:
        connection.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(name)))
    try:
        yield make_conninfo(postgres_server, options=f"-c search_path={name}")
    finally:
        with psycopg.connect(postgres_server, autocommit=True) as connection:
            connection.execute(
                psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(psycopg.sql.Identifier(name))
            )


@pytest.fixture
def empty_database(postgres_server):
    with schema(postgres_server) as conninfo:
        yield conninfo


@pytest.fixture
def database(empty_database):
    migrate(empty_database)
    return empty_database


@pytest.fixture
def other_database(postgres_server):
    """Segunda base migrada: otro nodo que aplica el mismo log."""
    with schema(postgres_server) as conninfo:
        migrate(conninfo)
        yield conninfo


# Lo que es del nodo y no del estado replicado: no se compara.
NODE_TABLES = {"schema_migrations", "raft_state", "raft_applied", "raft_log"}


def dump_tables(conninfo: str) -> dict[str, list]:
    """Cada tabla del dominio con sus filas en un orden fijo (decisión 4a)."""
    with psycopg.connect(conninfo) as connection:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema() ORDER BY table_name"
            )
            if row[0] not in NODE_TABLES
        ]
        return {
            table: sorted(
                connection.execute(
                    psycopg.sql.SQL("SELECT * FROM {}").format(psycopg.sql.Identifier(table))
                ).fetchall(),
                key=repr,
            )
            for table in tables
        }


@pytest.fixture
def dump():
    return dump_tables
