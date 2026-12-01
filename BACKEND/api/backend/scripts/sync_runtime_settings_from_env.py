#!/usr/bin/env python3
"""
Sync supported runtime settings from process env or a dotenv file into
global_runtime_settings.

This is intended for deployment/bootstrap workflows where an environment still
has provider keys in env and we want to seed the encrypted DB-backed runtime
settings store before removing those env values.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Set

from dotenv import dotenv_values


APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


from config.database import db_manager  # noqa: E402
from services.runtime_settings import (  # noqa: E402
    build_runtime_setting_updates_from_mapping,
    get_tres_proxy_user_ids,
    mask_runtime_setting_value,
    refresh_runtime_settings_cache,
    upsert_runtime_settings,
)
from services.tres_proxy_bootstrap import bootstrap_new_tres_proxy_users  # noqa: E402


def _parse_key_list(raw_value: Optional[str]) -> Optional[Set[str]]:
    if not raw_value:
        return None
    return {
        item.strip()
        for item in raw_value.split(",")
        if item.strip()
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed encrypted runtime settings from env or a dotenv file.",
    )
    parser.add_argument(
        "--dotenv-file",
        type=Path,
        default=None,
        help="Optional dotenv file to read and overlay on top of the current process environment.",
    )
    parser.add_argument(
        "--keys",
        default=None,
        help="Optional comma-separated list of runtime setting keys to sync. Defaults to all supported keys found in env.",
    )
    parser.add_argument(
        "--clear-missing",
        action="store_true",
        help="Clear selected keys from DB when they are absent from the source env/file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned DB updates without writing anything.",
    )
    parser.add_argument(
        "--updated-by",
        type=int,
        default=None,
        help="Optional user ID to record in global_runtime_settings.updated_by.",
    )
    return parser.parse_args()


def _load_source_values(dotenv_file: Optional[Path]) -> Dict[str, Any]:
    source_values: Dict[str, Any] = dict(os.environ)
    if dotenv_file is None:
        return source_values

    resolved = dotenv_file.expanduser().resolve()
    if not resolved.exists():
        raise RuntimeError(f"Dotenv file not found: {resolved}")

    file_values = dotenv_values(resolved)
    for key, value in file_values.items():
        if value is not None:
            source_values[key] = value
    return source_values


def _render_update_preview(update: Dict[str, Any]) -> Dict[str, Any]:
    key = update["key"]
    if update.get("clear"):
        return {
            "key": key,
            "action": "clear",
            "value": None,
        }
    return {
        "key": key,
        "action": "upsert",
        "value": mask_runtime_setting_value(key, update.get("value")),
    }


async def main() -> int:
    args = parse_args()
    selected_keys = _parse_key_list(args.keys)
    source_values = _load_source_values(args.dotenv_file)
    updates = build_runtime_setting_updates_from_mapping(
        source_values,
        keys=selected_keys,
        clear_missing=args.clear_missing,
    )

    if not updates:
        print("[RUNTIME_SETTINGS_SYNC] No matching runtime settings found in the provided source.")
        return 0

    preview = [_render_update_preview(update) for update in updates]
    print(
        "[RUNTIME_SETTINGS_SYNC] Planned updates",
        {
            "count": len(updates),
            "dry_run": bool(args.dry_run),
            "updates": preview,
        },
    )

    if args.dry_run:
        return 0

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    await refresh_runtime_settings_cache()
    previous_tres_proxy_user_ids = get_tres_proxy_user_ids()

    async with db_manager.SessionLocal() as db:
        await upsert_runtime_settings(
            db,
            updates=updates,
            updated_by=args.updated_by,
        )
        await db.commit()
        await refresh_runtime_settings_cache(db)

    bootstrap_result = None
    if any(update["key"] == "TRES_PROXY_USER_IDS" for update in updates):
        bootstrap_result = await bootstrap_new_tres_proxy_users(
            previous_user_ids=previous_tres_proxy_user_ids,
        )

    print(
        "[RUNTIME_SETTINGS_SYNC] Sync complete",
        {
            "updated_keys": [update["key"] for update in updates],
            "bootstrap_result": bootstrap_result,
        },
    )

    if db_manager.engine is not None:
        await db_manager.engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
