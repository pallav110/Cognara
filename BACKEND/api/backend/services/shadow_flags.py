"""Shadow-mode feature flags shared across Luna/Jev guardrails."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from config import settings
from config.settings import ShadowMode, read_shadow_mode

logger = logging.getLogger(__name__)


def column_validator_ast_veto_mode() -> ShadowMode:
    return read_shadow_mode(
        "COLUMN_VALIDATOR_AST_VETO",
        default=settings.COLUMN_VALIDATOR_AST_VETO_DEFAULT,
    )


def jev_join_defer_self_edges_mode() -> ShadowMode:
    return read_shadow_mode(
        "JEV_JOIN_DEFER_SELF_EDGES",
        default=settings.JEV_JOIN_DEFER_SELF_EDGES_DEFAULT,
    )


def jev_join_card_topology_mode() -> ShadowMode:
    return read_shadow_mode(
        "JEV_JOIN_CARD_TOPOLOGY",
        default=settings.JEV_JOIN_CARD_TOPOLOGY_DEFAULT,
    )


def jev_join_connectivity_repair_mode() -> ShadowMode:
    return read_shadow_mode(
        "JEV_JOIN_CONNECTIVITY_REPAIR",
        default=settings.JEV_JOIN_CONNECTIVITY_REPAIR_DEFAULT,
    )


def sql_hash(sql: str) -> str:
    return hashlib.sha256((sql or "").encode()).hexdigest()[:16]


def log_shadow_event(event: str, **payload: Any) -> None:
    logger.info("%s %s", event, json.dumps(payload, default=str, sort_keys=True))
