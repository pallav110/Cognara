#!/usr/bin/env python3
"""
Bootstrap or refresh a Tres proxy-backed connection for a configured user.

This is intended for environments where we do not let the frontend create a
direct DB connection for Tres users. Instead we seed the checked-in schema
dump into our own DB/Redis metadata and let the ongoing AI query endpoint
execute SQL through the remote proxy API.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


from config.database import db_manager  # noqa: E402
from services.tres_proxy_bootstrap import (  # noqa: E402
    DEFAULT_CONNECTION_NAME,
    DEFAULT_SCHEMA_FILE,
    bootstrap_tres_proxy_connection_for_user,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create or refresh a Tres proxy connection from a checked-in schema file.",
    )
    parser.add_argument("--user-id", type=int, required=True, help="Owner user id for the Tres proxy connection.")
    parser.add_argument(
        "--schema-file",
        type=Path,
        default=DEFAULT_SCHEMA_FILE,
        help=f"Path to the SQL schema dump. Defaults to {DEFAULT_SCHEMA_FILE}.",
    )
    parser.add_argument(
        "--connection-name",
        default=DEFAULT_CONNECTION_NAME,
        help=f"Connection name to create/update. Defaults to {DEFAULT_CONNECTION_NAME!r}.",
    )
    parser.add_argument(
        "--database",
        default=None,
        help="Optional database override. If omitted, the value is resolved from the SQL dump or runtime settings.",
    )
    parser.add_argument(
        "--skip-recommendations",
        action="store_true",
        help="Skip recommendation generation after metadata is stored.",
    )
    parser.add_argument(
        "--force-select-all",
        action="store_true",
        help="After refreshing preferences, mark all available tables as selected for this proxy connection.",
    )
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    try:
        result = await bootstrap_tres_proxy_connection_for_user(
            user_id=args.user_id,
            schema_file=args.schema_file,
            connection_name=args.connection_name,
            database_name=args.database,
            skip_recommendations=args.skip_recommendations,
            force_select_all=args.force_select_all,
        )
        print(
            "[TRES_PROXY] bootstrap complete "
            f"action={result['action']} user_id={result['user_id']} connection_id={result['connection_id']} "
            f"connection_name={result['connection_name']!r} database={result['database']!r} "
            f"tables={result['table_count']} "
            f"recommendations={result['recommendation_count'] if result['recommendation_count'] is not None else 'skipped'} "
            f"schema_file={result['schema_file']}"
        )
        return 0
    finally:
        if db_manager.engine is not None:
            await db_manager.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
