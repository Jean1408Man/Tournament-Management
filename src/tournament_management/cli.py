"""Comandos del proyecto; diagnóstico y servidor mínimo."""

import argparse
import os
from dataclasses import fields

from tournament_management import __version__
from tournament_management import commands as command_handlers
from tournament_management.config import Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tm", description="Plataforma distribuida para ejecutar torneos computacionales."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    for name, description in {
        "doctor": "Comprueba configuración, versiones y escritura en el directorio de datos.",
        "serve": "Inicia la API v1 y el coordinador de ejecución configurado.",
        "migrate": "Aplica el esquema pendiente de PostgreSQL.",
        "register-bot": "Registra un nuevo archivo Python y sus metadatos durables.",
        "inspect-bot": "Consulta un bot registrado y comprueba sus bytes.",
        "verify-artifact": "Verifica por hash un artefacto local o descargado (TM_ARTIFACT_URL).",
    }.items():
        command = commands.add_parser(name, help=description, description=description)
        for field in fields(Settings):
            command.add_argument(
                "--" + field.name.replace("_", "-"),
                default=None,
                help=f"Variable TM_{field.name.upper()}",
            )
        if name == "register-bot":
            command.add_argument("--file", required=True)
            command.add_argument("--name", required=True)
            command.add_argument("--competitor-id")
            command.add_argument("--idempotency-key", required=True)
            command.add_argument("--protocol", default="nim-jsonl")
            command.add_argument("--protocol-version", type=int, default=1)
            command.add_argument("--runtime", default="python3.12")
        elif name == "inspect-bot":
            command.add_argument("--competitor-id", required=True)
        elif name == "verify-artifact":
            command.add_argument("--artifact-hash", required=True)
    match = commands.add_parser("match", help="Ejecuta una partida local desde una especificación.")
    match.add_argument("--spec", required=True)
    simulate = commands.add_parser("simulate", help="Simula un torneo local.")
    simulate.add_argument("--spec", required=True)
    verify = commands.add_parser(
        "verify", help="Comprueba los invariantes sobre una carpeta de evidencia."
    )
    verify.add_argument("--evidence", required=True, help="Carpeta guardada por dump()")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return
    if args.command == "verify":
        # Solo lee archivos: no necesita configuración del servidor.
        command_handlers.verify(args, parser)
        return
    try:
        settings = Settings.load(vars(args), os.environ)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command in {"register-bot", "inspect-bot", "verify-artifact"}:
        command_handlers.registry(settings, args, parser)
        return
    if args.command == "doctor":
        command_handlers.doctor(settings)
        return
    if args.command == "migrate":
        command_handlers.migrate(settings, parser)
        return
    if args.command == "match":
        command_handlers.match(settings, args, parser)
        return
    if args.command == "simulate":
        command_handlers.simulate(settings, args)
        return
    command_handlers.serve(settings, parser)
