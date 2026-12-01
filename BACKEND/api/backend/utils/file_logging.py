"""Guarded file-log handler creation.

Several modules attach a debug `logging.FileHandler` at import time. When the
log file cannot be opened — a read-only deploy directory, a file owned by
another user, a missing parent directory — `logging.FileHandler` raises
`OSError` at *import* time. That turns a debug-logging concern into a hard
import failure, which breaks test collection and any worker that imports the
module.

`safe_file_handler` never raises: it returns the handler when the file can be
opened, and `None` otherwise. Callers treat `None` as "skip file logging and
continue with console/root logging", exactly like the pattern already used in
`simple_nlsql/router.py`.

Usage:

    handler = safe_file_handler(path, logger_name="nlsql.router")
    if handler is not None:
        handler.setFormatter(...)
        logging.getLogger("nlsql.router").addHandler(handler)
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

DEFAULT_FORMAT = "[%(asctime)s] [%(name)s] %(levelname)s: %(message)s"
DEFAULT_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def safe_file_handler(
    log_path: str | os.PathLike[str],
    *,
    logger_name: str = "app",
    create_parents: bool = True,
    fmt: str = DEFAULT_FORMAT,
    datefmt: str = DEFAULT_DATE_FORMAT,
    level: int = logging.DEBUG,
) -> Optional[logging.Handler]:
    """Return a `FileHandler` for `log_path`, or `None` if it cannot be opened.

    Never raises. This keeps a logging preference from becoming an import-time
    crash, which previously made the whole backend test suite fail to collect.
    """
    try:
        path = Path(log_path)
        if create_parents:
            path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    except (OSError, ValueError):
        return None

    handler.setFormatter(logging.Formatter(fmt, datefmt=datefmt))
    handler.setLevel(level)
    return handler


def attach_file_handler(
    log_path: str | os.PathLike[str],
    logger_names: tuple[str, ...] | list[str],
    *,
    create_parents: bool = True,
    fmt: str = DEFAULT_FORMAT,
    datefmt: str = DEFAULT_DATE_FORMAT,
    level: int = logging.DEBUG,
) -> Optional[logging.Handler]:
    """Create a guarded file handler and attach it to each named logger.

    Returns the handler (so callers can reuse or close it) or `None` when the
    file could not be opened. Never raises.
    """
    handler = safe_file_handler(
        log_path,
        create_parents=create_parents,
        fmt=fmt,
        datefmt=datefmt,
        level=level,
    )
    if handler is None:
        return None

    base = getattr(handler, "baseFilename", "")
    for name in logger_names:
        log = logging.getLogger(name)
        log.setLevel(level)
        already = any(
            isinstance(h, logging.FileHandler) and h.baseFilename == base
            for h in log.handlers
        )
        if not already:
            log.addHandler(handler)
    return handler
