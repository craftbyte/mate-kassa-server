"""The `till-server` command.

Each subcommand is a function taking the parsed arguments, registered in
`build_parser` with `set_defaults(run=...)`.

Only `serve` needs the full settings. The other commands work on the database
file alone, so they read `TILL_DB_PATH` and nothing else: a backup timer or an
operator's shell does not have to know the admin password.
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import uvicorn

from till_server import catalogue, ledger, projections
from till_server.app import create_app
from till_server.config import ConfigError, Settings
from till_server.db import BUSY_TIMEOUT_SECONDS, Database


class CommandError(Exception):
    """The command cannot do what was asked; the message is for the operator."""


def _db_path() -> Path:
    return Path(os.environ.get("TILL_DB_PATH") or Settings.db_path)


def _existing_database() -> Database:
    """The database at TILL_DB_PATH; refuses to create an empty one by accident."""
    path = _db_path()
    if not path.is_file():
        raise CommandError(f"no database at {path} (check TILL_DB_PATH)")
    return Database(path)


def serve(args: argparse.Namespace) -> None:
    """Run the server. One worker only: more would break ordered inserts (spec 5)."""
    settings = Settings.from_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # No uvicorn access log: the sync log line is the one line per request (spec 5).
    uvicorn.run(
        create_app(settings), host=settings.host, port=settings.port, workers=1, access_log=False
    )


def create_device(args: argparse.Namespace) -> None:
    """Register a till and print its token, which is not stored and cannot be shown again."""
    db = Database(_db_path())
    db.migrate()  # so a device can be registered before the server first starts
    try:
        with db.write() as conn:
            token = catalogue.create_device(conn, args.device_id, args.name, args.location_id)
    except catalogue.CatalogueError as exc:
        raise CommandError(exc.detail) from exc
    print(f"Device {args.device_id} created. Its token, shown only this once:", file=sys.stderr)
    print(token)


def rebuild_projections(args: argparse.Namespace) -> None:
    """Recompute accounts and voids from the events table, in one transaction."""
    db = _existing_database()
    with db.write() as conn:
        projections.rebuild_projections(conn)
        accounts = len(projections.list_accounts(conn))
    print(f"Projections rebuilt: {accounts} accounts.", file=sys.stderr)


def export_events(args: argparse.Namespace) -> None:
    """Write every event as one JSON object per line; pin_hash values are left out."""
    db = _existing_database()
    if args.output is None:
        _write_ndjson(db, sys.stdout)
    else:
        with open(args.output, "w", encoding="utf-8", newline="\n") as file:
            _write_ndjson(db, file)


def _write_ndjson(db: Database, file) -> None:
    # json.dumps escapes non-ASCII by default, so the output is safe to print
    # on any console encoding.
    for event in ledger.export_events(db):
        file.write(json.dumps(event, separators=(",", ":")) + "\n")


def backup(args: argparse.Namespace) -> None:
    """Copy the database with SQLite's online backup; safe while the server runs.

    The copy is written next to the target and renamed into place at the end,
    so a failed run never leaves a half-written file under the target name.
    """
    source_path = _existing_database().path
    target = Path(args.target)
    if target.resolve() == source_path.resolve():
        raise CommandError("the backup target is the database itself")
    partial = target.with_name(target.name + ".partial")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial.unlink(missing_ok=True)
    with (
        closing(sqlite3.connect(source_path, timeout=BUSY_TIMEOUT_SECONDS)) as source,
        closing(sqlite3.connect(partial)) as copy,
    ):
        source.backup(copy)
        (events,) = copy.execute("SELECT count(*) FROM events").fetchone()
    os.replace(partial, target)
    print(f"Backup written to {target}: {events} events.", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="till-server",
        description="Hackspace Till server. The database file is taken from TILL_DB_PATH.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("serve", help="run the HTTP server on TILL_BIND").set_defaults(run=serve)

    device = commands.add_parser("create-device", help="register a till and print its token once")
    device.add_argument("device_id", help="short slug, such as till-kitchen")
    device.add_argument("name", help="name shown in the admin UI")
    device.add_argument("location_id", help="id of an existing location")
    device.set_defaults(run=create_device)

    commands.add_parser(
        "rebuild-projections", help="recompute balances, names, PINs and voids from the events"
    ).set_defaults(run=rebuild_projections)

    export = commands.add_parser("export-events", help="write all events as NDJSON, without PIN hashes")
    export.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead of stdout")
    export.set_defaults(run=export_events)

    backup_command = commands.add_parser("backup", help="copy the database to TARGET, also while serving")
    backup_command.add_argument("target", metavar="TARGET", help="file to write; replaced if it exists")
    backup_command.set_defaults(run=backup)

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.run(args)
    except ConfigError as exc:
        sys.exit(f"configuration error: {exc}")
    except CommandError as exc:
        sys.exit(f"error: {exc}")
