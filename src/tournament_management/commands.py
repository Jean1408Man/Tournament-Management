"""Implementaciones de los comandos, separadas del análisis de argumentos."""

import argparse
import json
import sys
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from platform import python_version

from tournament_management import __version__
from tournament_management.config import Settings


def verify(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from tournament_management.verification.evidence import load, load_client
    from tournament_management.verification.invariants import report

    folder = Path(args.evidence)
    try:
        evidence = load(folder)
        client = load_client(folder)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(f"Evidencia ilegible en {folder}: {exc}")
    if not evidence:
        parser.error(f"{folder} no contiene ningún <torneo>.tournament.json")
    result = report(folder, evidence, client)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    sys.exit(0 if result["ok"] else 1)


def match(settings: Settings, args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from tournament_management.game.referee import run_match
    from tournament_management.shared.messages import AttemptSpec, MatchSpec

    try:
        with open(args.spec, encoding="utf-8") as stream:
            data = json.load(stream)
        match_data = data["match"]
        commands = tuple(tuple(command) for command in data["commands"])
        if len(commands) != 2 or any(not command for command in commands):
            raise ValueError("commands debe contener dos listas no vacías")
        match_spec = MatchSpec.from_dict({"schema_version": 1, **match_data})
        attempt_data = data.get("attempt", {})
        attempt = AttemptSpec(
            attempt_id=attempt_data.get("attempt_id", "a1"),
            generation=attempt_data.get("generation", 1),
            match=match_spec,
            turn_timeout_ms=attempt_data.get("turn_timeout_ms", settings.turn_timeout_ms),
            match_timeout_ms=attempt_data.get("match_timeout_ms", settings.match_timeout_ms),
            memory_limit_bytes=attempt_data.get("memory_limit_bytes", settings.memory_limit_bytes),
            output_limit_bytes=attempt_data.get("output_limit_bytes", settings.output_limit_bytes),
        )
        outcome = run_match(attempt, commands)
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "error", "kind": "invalid_spec", "error": str(exc)}))
        raise SystemExit(2) from exc
    print(outcome.to_json())
    if outcome.kind.value != "completed":
        raise SystemExit(1)


def doctor(settings: Settings) -> None:
    from tournament_management.app import check_storage

    configuration = asdict(settings)
    for secret in ("database_url", "worker_token", "coordinator_token"):
        if configuration[secret]:
            configuration[secret] = "[oculta]"
    report = {
        "configuration": configuration,
        "versions": {
            "python": python_version(),
            "application": __version__,
            **{name: version(name) for name in ("fastapi", "uvicorn", "psycopg")},
        },
        "scope": "configuration_and_storage",
        "cluster_checked": False,
        "warnings": settings.timing_warnings(),
    }
    try:
        check_storage(settings, create=True)
        report["status"] = "ok"
    except OSError as exc:
        report.update(status="error", error=str(exc))
    print(json.dumps(report, ensure_ascii=False))
    if report["status"] == "error":
        raise SystemExit(1)


def migrate(settings: Settings, parser: argparse.ArgumentParser) -> None:
    if not settings.database_url:
        parser.error("migrate requiere --database-url o TM_DATABASE_URL")
    from tournament_management.database.unit_of_work import migrate as apply_migrations

    try:
        apply_migrations(settings.database_url)
    except OSError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1) from exc
    print(json.dumps({"status": "ok", "database": "postgresql"}, ensure_ascii=False))


def serve(settings: Settings, parser: argparse.ArgumentParser) -> None:
    if settings.role != "coordinator":
        parser.error("tm serve requiere el rol coordinator")
    from tournament_management.app import create_app
    from tournament_management.shared.logging import configure_logging

    configure_logging(settings.log_level)
    import uvicorn

    uvicorn.run(
        create_app(settings), host=settings.http_host, port=settings.http_port, log_config=None,
        timeout_graceful_shutdown=5,
    )


def worker(settings: Settings, parser: argparse.ArgumentParser) -> None:
    import signal

    from tournament_management.shared.logging import configure_logging
    from tournament_management.worker.agent import WorkerAgent

    if settings.role != "worker":
        parser.error("tm worker requiere TM_ROLE=worker")
    configure_logging(settings.log_level)
    agent = WorkerAgent.from_settings(settings)
    # SIGTERM/SIGINT: retirada ordenada. Una segunda señal para en seco.
    stops = []

    def stop(*_: object) -> None:
        if stops:
            agent.abort()
        stops.append(1)
        agent.request_stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    agent.run()


def registry(settings: Settings, args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Consultas del registro. Registrar va por la API: escribir aquí en la base
    de un coordinador saltaría el log replicado."""
    from tournament_management.competitors.artifact_store import StoredArtifacts
    from tournament_management.competitors.service import CompetitorService
    from tournament_management.database.unit_of_work import PostgresUnitOfWork

    if not settings.artifact_url and not settings.database_url:
        parser.error("Este comando requiere --database-url o TM_DATABASE_URL")

    def work_factory():
        return PostgresUnitOfWork(settings.database_url)

    try:
        if args.command == "verify-artifact":
            if settings.artifact_url:
                # En un worker (4.2): descarga del coordinador, sin base propia.
                from tournament_management.competitors.remote_store import RemoteArtifactStore

                reader = RemoteArtifactStore(
                    settings.artifact_url, settings.worker_token,
                    max_bytes=settings.artifact_max_bytes,
                    timeout_ms=settings.artifact_download_timeout_ms,
                )
            else:
                reader = StoredArtifacts(work_factory, max_bytes=settings.artifact_max_bytes)
            content = reader.get(args.artifact_hash)
            report = {
                "artifact_hash": args.artifact_hash,
                "size_bytes": len(content),
                "source": "download" if settings.artifact_url else "local",
            }
        else:
            service = CompetitorService(work_factory, max_bytes=settings.artifact_max_bytes)
            report = json.loads(service.get(args.competitor_id).to_json())
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1) from exc
    print(json.dumps({"status": "ok", **report}, ensure_ascii=False))
