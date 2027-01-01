"""Command line entry point: ``verimend serve`` / ``migrate`` / ``patrol``.

``patrol`` writes into the database, so it takes the run lock of
``settings.db_path`` (``verimend.ops.runlock``) itself, inside
``verimend.patrol.loop.patrol_main``.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from verimend.db import migrate as run_migrations
from verimend.settings import get_settings


EXIT_LOCKED = 3


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verimend", description="Verimend service")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the HTTP service (default)")
    sub.add_parser("migrate", help="apply pending SQLite migrations and exit")
    sub.add_parser(
        "patrol",
        help=(
            "run the resident patrol (verimend.patrol.loop); while its switches are off it takes the run lock,"
            " reads the targets, prints the startup line and exits 0 (3 if the run lock is busy)"
        ),
    )
    args = parser.parse_args(argv)

    settings = get_settings()

    if args.command == "patrol":
        from verimend.patrol.loop import patrol_main  # takes the run lock itself

        return patrol_main(settings)

    if args.command == "migrate":
        applied = run_migrations(settings.db_path)
        print(f"{settings.db_path}: applied {len(applied)} migration(s): {', '.join(applied) or 'none'}")
        return 0

    import uvicorn  # imported lazily so `verimend migrate` does not need the server stack

    uvicorn.run("verimend.app:app", host=settings.host, port=settings.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
