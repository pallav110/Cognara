from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from models import GlobalRuntimeSetting
from utils.encryption import decrypt_value, encrypt_value


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeSettingDefinition:
    key: str
    label: str
    category: str
    value_type: str
    is_secret: bool = True
    description: Optional[str] = None
    default: Any = None


RUNTIME_SETTING_DEFINITIONS: Dict[str, RuntimeSettingDefinition] = {
    "OPENAI_API_KEY": RuntimeSettingDefinition(
        key="OPENAI_API_KEY",
        label="OpenAI API Key",
        category="llm",
        value_type="string",
        is_secret=True,
        description="Used by the main OpenAI chat and SQL generation flows.",
    ),
    "GEMINI_API_KEY": RuntimeSettingDefinition(
        key="GEMINI_API_KEY",
        label="Gemini API Key",
        category="llm",
        value_type="string",
        is_secret=True,
        description="Used for embeddings and Gemini-based utility tasks.",
    ),
    "ANTHROPIC_API_KEY": RuntimeSettingDefinition(
        key="ANTHROPIC_API_KEY",
        label="Anthropic API Key",
        category="llm",
        value_type="string",
        is_secret=True,
        description="Used by Anthropic-backed assistant flows.",
    ),
    "JEV_API_KEY": RuntimeSettingDefinition(
        key="JEV_API_KEY",
        label="TypeSafe Jev API Key",
        category="llm",
        value_type="string",
        is_secret=True,
        description="Used by the Jev schema classifier in the fallback NL→SQL pipeline.",
    ),
    "SMTP_HOSTNAME": RuntimeSettingDefinition(
        key="SMTP_HOSTNAME",
        label="SMTP Hostname",
        category="email",
        value_type="string",
        is_secret=False,
        description="SMTP hostname for outbound onboarding and share emails.",
    ),
    "SMTP_PORT": RuntimeSettingDefinition(
        key="SMTP_PORT",
        label="SMTP Port",
        category="email",
        value_type="int",
        is_secret=False,
        description="SMTP port for outbound email.",
        default=587,
    ),
    "SMTP_USERNAME": RuntimeSettingDefinition(
        key="SMTP_USERNAME",
        label="SMTP Username",
        category="email",
        value_type="string",
        is_secret=True,
        description="SMTP username for outbound email.",
    ),
    "SMTP_PASSWORD": RuntimeSettingDefinition(
        key="SMTP_PASSWORD",
        label="SMTP Password",
        category="email",
        value_type="string",
        is_secret=True,
        description="SMTP password for outbound email.",
    ),
    "SMTP_SENDER_EMAIL": RuntimeSettingDefinition(
        key="SMTP_SENDER_EMAIL",
        label="SMTP Sender Email",
        category="email",
        value_type="string",
        is_secret=False,
        description="Default From email for outbound messages.",
    ),
    "AWS_BUCKET_NAME": RuntimeSettingDefinition(
        key="AWS_BUCKET_NAME",
        label="AWS Bucket Name",
        category="storage",
        value_type="string",
        is_secret=False,
        description="Public asset bucket for company images and docs.",
    ),
    "AWS_REGION": RuntimeSettingDefinition(
        key="AWS_REGION",
        label="AWS Region",
        category="storage",
        value_type="string",
        is_secret=False,
        description="AWS region for the public asset bucket.",
    ),
    "AWS_ACCESS_KEY_ID": RuntimeSettingDefinition(
        key="AWS_ACCESS_KEY_ID",
        label="AWS Access Key ID",
        category="storage",
        value_type="string",
        is_secret=True,
        description="Optional explicit AWS access key for S3 access.",
    ),
    "AWS_SECRET_ACCESS_KEY": RuntimeSettingDefinition(
        key="AWS_SECRET_ACCESS_KEY",
        label="AWS Secret Access Key",
        category="storage",
        value_type="string",
        is_secret=True,
        description="Optional explicit AWS secret key for S3 access.",
    ),
    "AWS_ASSETS_PREFIX": RuntimeSettingDefinition(
        key="AWS_ASSETS_PREFIX",
        label="AWS Assets Prefix",
        category="storage",
        value_type="string",
        is_secret=False,
        description="Optional S3 key prefix for uploaded assets.",
        default="",
    ),
    "SHOPIFY_API_KEY": RuntimeSettingDefinition(
        key="SHOPIFY_API_KEY",
        label="Shopify API Key",
        category="shopify",
        value_type="string",
        is_secret=True,
        description="Client ID used for Shopify OAuth.",
    ),
    "SHOPIFY_API_SECRET": RuntimeSettingDefinition(
        key="SHOPIFY_API_SECRET",
        label="Shopify API Secret",
        category="shopify",
        value_type="string",
        is_secret=True,
        description="Secret used to validate Shopify OAuth callbacks.",
    ),
    "SHOPIFY_SCOPES": RuntimeSettingDefinition(
        key="SHOPIFY_SCOPES",
        label="Shopify Scopes",
        category="shopify",
        value_type="string",
        is_secret=False,
        description="Comma-separated Shopify OAuth scopes.",
        default="read_products,read_orders",
    ),
    "ENABLE_AIRBYTE_SHOPIFY": RuntimeSettingDefinition(
        key="ENABLE_AIRBYTE_SHOPIFY",
        label="Enable Airbyte Shopify",
        category="airbyte",
        value_type="bool",
        is_secret=False,
        description="Toggle Airbyte-backed Shopify ingestion.",
        default=False,
    ),
    "AIRBYTE_URL": RuntimeSettingDefinition(
        key="AIRBYTE_URL",
        label="Airbyte Base URL",
        category="airbyte",
        value_type="string",
        is_secret=False,
        description="Base URL for the Airbyte deployment.",
    ),
    "AIRBYTE_API_URL": RuntimeSettingDefinition(
        key="AIRBYTE_API_URL",
        label="Airbyte API URL",
        category="airbyte",
        value_type="string",
        is_secret=False,
        description="Explicit API URL for Airbyte token and public API calls.",
    ),
    "AIRBYTE_WORKSPACE_ID": RuntimeSettingDefinition(
        key="AIRBYTE_WORKSPACE_ID",
        label="Airbyte Workspace ID",
        category="airbyte",
        value_type="string",
        is_secret=False,
        description="Workspace ID for Airbyte operations.",
    ),
    "AIRBYTE_API_STYLE": RuntimeSettingDefinition(
        key="AIRBYTE_API_STYLE",
        label="Airbyte API Style",
        category="airbyte",
        value_type="string",
        is_secret=False,
        description="Airbyte deployment style: cloud or oss.",
        default="cloud",
    ),
    "AIRBYTE_API_KEY": RuntimeSettingDefinition(
        key="AIRBYTE_API_KEY",
        label="Airbyte API Key",
        category="airbyte",
        value_type="string",
        is_secret=True,
        description="Bearer token for Airbyte API access.",
    ),
    "AIRBYTE_USERNAME": RuntimeSettingDefinition(
        key="AIRBYTE_USERNAME",
        label="Airbyte Username",
        category="airbyte",
        value_type="string",
        is_secret=True,
        description="Basic auth username for Airbyte OSS/API access.",
    ),
    "AIRBYTE_PASSWORD": RuntimeSettingDefinition(
        key="AIRBYTE_PASSWORD",
        label="Airbyte Password",
        category="airbyte",
        value_type="string",
        is_secret=True,
        description="Basic auth password for Airbyte OSS/API access.",
    ),
    "AIRBYTE_CLIENT_ID": RuntimeSettingDefinition(
        key="AIRBYTE_CLIENT_ID",
        label="Airbyte Client ID",
        category="airbyte",
        value_type="string",
        is_secret=True,
        description="Client ID for Airbyte token exchange.",
    ),
    "AIRBYTE_CLIENT_SECRET": RuntimeSettingDefinition(
        key="AIRBYTE_CLIENT_SECRET",
        label="Airbyte Client Secret",
        category="airbyte",
        value_type="string",
        is_secret=True,
        description="Client secret for Airbyte token exchange.",
    ),
    "AIRBYTE_PG_DESTINATION_ID": RuntimeSettingDefinition(
        key="AIRBYTE_PG_DESTINATION_ID",
        label="Airbyte PG Destination ID",
        category="airbyte",
        value_type="string",
        is_secret=False,
        description="Destination ID for the shared analytics Postgres target.",
    ),
    "DBT_RUN_URL": RuntimeSettingDefinition(
        key="DBT_RUN_URL",
        label="DBT Run URL",
        category="dbt",
        value_type="string",
        is_secret=False,
        description="Endpoint used to trigger DBT runs.",
    ),
    "LANGSMITH_TRACING": RuntimeSettingDefinition(
        key="LANGSMITH_TRACING",
        label="LangSmith Tracing Enabled",
        category="langsmith",
        value_type="bool",
        is_secret=False,
        description="Enable or disable LangSmith tracing for LangChain runs.",
        default=False,
    ),
    "LANGSMITH_ENDPOINT": RuntimeSettingDefinition(
        key="LANGSMITH_ENDPOINT",
        label="LangSmith Endpoint",
        category="langsmith",
        value_type="string",
        is_secret=False,
        description="LangSmith API endpoint for trace upload.",
        default="https://api.smith.langchain.com",
    ),
    "LANGSMITH_API_KEY": RuntimeSettingDefinition(
        key="LANGSMITH_API_KEY",
        label="LangSmith API Key",
        category="langsmith",
        value_type="string",
        is_secret=True,
        description="API key used to publish LangSmith traces.",
    ),
    "LANGSMITH_PROJECT": RuntimeSettingDefinition(
        key="LANGSMITH_PROJECT",
        label="LangSmith Project",
        category="langsmith",
        value_type="string",
        is_secret=False,
        description="LangSmith project name used for trace grouping.",
    ),
    "TRES_PROXY_API_URL": RuntimeSettingDefinition(
        key="TRES_PROXY_API_URL",
        label="TRES Proxy API URL",
        category="tres",
        value_type="string",
        is_secret=False,
        description="HTTP endpoint for the TRES SQL proxy.",
    ),
    "TRES_PROXY_BEARER_TOKEN": RuntimeSettingDefinition(
        key="TRES_PROXY_BEARER_TOKEN",
        label="TRES Proxy Bearer Token",
        category="tres",
        value_type="string",
        is_secret=True,
        description="Bearer token used to call the TRES proxy.",
    ),
    "TRES_PROXY_DEFAULT_DATABASE": RuntimeSettingDefinition(
        key="TRES_PROXY_DEFAULT_DATABASE",
        label="TRES Proxy Default Database",
        category="tres",
        value_type="string",
        is_secret=False,
        description="Default database name used for TRES proxy-backed connections.",
        default="tresmaster",
    ),
    "TRES_PROXY_USER_IDS": RuntimeSettingDefinition(
        key="TRES_PROXY_USER_IDS",
        label="TRES Proxy User IDs",
        category="tres",
        value_type="int_list",
        is_secret=False,
        description="Comma-separated or array list of user IDs allowed to auto-resolve TRES proxy connections.",
        default=[],
    ),
}


_runtime_settings_cache: Dict[str, Any] = {}
_runtime_settings_cache_loaded = False

_RUNTIME_ENV_MAPPINGS = {
    "LANGSMITH_TRACING": "LANGSMITH_TRACING",
    "LANGSMITH_ENDPOINT": "LANGSMITH_ENDPOINT",
    "LANGSMITH_API_KEY": "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT": "LANGSMITH_PROJECT",
}


def _definition_or_404(key: str) -> RuntimeSettingDefinition:
    try:
        return RUNTIME_SETTING_DEFINITIONS[key]
    except KeyError as exc:
        raise KeyError(f"Unsupported runtime setting: {key}") from exc


def _coerce_runtime_value(definition: RuntimeSettingDefinition, value: Any) -> Any:
    if value is None:
        return None

    if definition.value_type == "string":
        text = str(value).strip()
        return text or None

    if definition.value_type == "int":
        if isinstance(value, bool):
            raise ValueError(f"{definition.key} must be an integer.")
        return int(value)

    if definition.value_type == "bool":
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        raise ValueError(f"{definition.key} must be a boolean.")

    if definition.value_type == "int_list":
        if isinstance(value, list):
            return [int(item) for item in value]
        if isinstance(value, str):
            if not value.strip():
                return []
            return [int(item.strip()) for item in value.split(",") if item.strip()]
        raise ValueError(f"{definition.key} must be a list of integers.")

    raise ValueError(f"Unsupported runtime setting type: {definition.value_type}")


def get_runtime_setting(key: str, default: Any = None) -> Any:
    definition = _definition_or_404(key)
    val = _runtime_settings_cache.get(key)
    if val is not None and val != "":
        return val
    env_val = os.environ.get(key)
    if env_val:
        return env_val
    if default is not None:
        return default
    return definition.default


def require_runtime_setting(key: str) -> Any:
    value = get_runtime_setting(key)
    if value is None or value == "":
        raise RuntimeError(
            f"{key} is not configured in superadmin runtime settings."
        )
    return value


def mask_runtime_setting_value(key: str, value: Any) -> Optional[str]:
    definition = _definition_or_404(key)
    if value is None:
        return None
    if not definition.is_secret:
        return str(value)
    rendered = str(value)
    if len(rendered) <= 4:
        return "*" * len(rendered)
    return f"{'*' * max(len(rendered) - 4, 4)}{rendered[-4:]}"


def build_runtime_settings_response_payload() -> List[Dict[str, Any]]:
    payload: List[Dict[str, Any]] = []
    for definition in sorted(
        RUNTIME_SETTING_DEFINITIONS.values(),
        key=lambda item: (item.category, item.label),
    ):
        value = get_runtime_setting(definition.key)
        payload.append(
            {
                "key": definition.key,
                "label": definition.label,
                "category": definition.category,
                "value_type": definition.value_type,
                "is_secret": definition.is_secret,
                "configured": value is not None and value != "",
                "value": None if definition.is_secret else value,
                "masked_value": mask_runtime_setting_value(definition.key, value),
                "description": definition.description,
            }
        )
    return payload


def build_runtime_setting_updates_from_mapping(
    source_values: Dict[str, Any],
    *,
    keys: Optional[Set[str]] = None,
    clear_missing: bool = False,
) -> List[Dict[str, Any]]:
    selected_keys = set(keys or RUNTIME_SETTING_DEFINITIONS.keys())
    unsupported_keys = sorted(
        key for key in selected_keys if key not in RUNTIME_SETTING_DEFINITIONS
    )
    if unsupported_keys:
        raise KeyError(
            f"Unsupported runtime setting keys: {', '.join(unsupported_keys)}"
        )

    updates: List[Dict[str, Any]] = []
    for key in sorted(selected_keys):
        if key in source_values:
            updates.append(
                {
                    "key": key,
                    "value": source_values.get(key),
                }
            )
            continue
        if clear_missing:
            updates.append(
                {
                    "key": key,
                    "clear": True,
                }
            )
    return updates


def _render_runtime_env_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return json.dumps(value)
    return str(value)


def _apply_runtime_env_overrides(cache: Dict[str, Any]) -> None:
    for setting_key, env_name in _RUNTIME_ENV_MAPPINGS.items():
        rendered_value = _render_runtime_env_value(cache.get(setting_key))
        if rendered_value in (None, ""):
            os.environ.pop(env_name, None)
            continue
        os.environ[env_name] = rendered_value


async def refresh_runtime_settings_cache(db: Optional[AsyncSession] = None) -> Dict[str, Any]:
    global _runtime_settings_cache, _runtime_settings_cache_loaded

    should_close_session = False
    session = db
    if session is None:
        if db_manager.SessionLocal is None:
            return dict(_runtime_settings_cache)
        session = db_manager.SessionLocal()
        should_close_session = True

    try:
        result = await session.execute(select(GlobalRuntimeSetting))
        rows = result.scalars().all()
        next_cache: Dict[str, Any] = {}
        legacy_jev_api_key: Any = None
        for row in rows:
            if row.setting_key == "TYPESAFE_API_KEY":
                try:
                    legacy_jev_api_key = decrypt_value(row.encrypted_value)
                except Exception as exc:
                    logger.warning(
                        "Failed to load legacy TYPESAFE_API_KEY for migration: %s",
                        exc,
                    )
                continue
            try:
                definition = _definition_or_404(row.setting_key)
            except KeyError:
                continue
            try:
                next_cache[row.setting_key] = _coerce_runtime_value(
                    definition,
                    decrypt_value(row.encrypted_value),
                )
            except Exception as exc:
                logger.warning("Failed to load runtime setting %s: %s", row.setting_key, exc)
        if legacy_jev_api_key and not next_cache.get("JEV_API_KEY"):
            try:
                jev_definition = _definition_or_404("JEV_API_KEY")
                next_cache["JEV_API_KEY"] = _coerce_runtime_value(
                    jev_definition,
                    legacy_jev_api_key,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to migrate legacy TYPESAFE_API_KEY into JEV_API_KEY: %s",
                    exc,
                )
        _runtime_settings_cache = next_cache
        _runtime_settings_cache_loaded = True
        _apply_runtime_env_overrides(_runtime_settings_cache)
        return dict(_runtime_settings_cache)
    except SQLAlchemyError as exc:
        logger.warning("Runtime settings cache refresh skipped: %s", exc)
        return dict(_runtime_settings_cache)
    finally:
        if should_close_session and session is not None:
            await session.close()


async def ensure_runtime_settings_cache_loaded() -> Dict[str, Any]:
    if _runtime_settings_cache_loaded:
        return dict(_runtime_settings_cache)
    return await refresh_runtime_settings_cache()


async def upsert_runtime_settings(
    db: AsyncSession,
    *,
    updates: List[Dict[str, Any]],
    updated_by: Optional[int],
) -> None:
    if not updates:
        return

    keys = [item["key"] for item in updates]
    existing_result = await db.execute(
        select(GlobalRuntimeSetting).where(GlobalRuntimeSetting.setting_key.in_(keys))
    )
    existing_rows = {
        row.setting_key: row
        for row in existing_result.scalars().all()
    }

    for item in updates:
        definition = _definition_or_404(item["key"])
        clear = bool(item.get("clear"))
        if clear:
            existing = existing_rows.get(definition.key)
            if existing is not None:
                await db.delete(existing)
            continue

        coerced_value = _coerce_runtime_value(definition, item.get("value"))
        if coerced_value is None:
            existing = existing_rows.get(definition.key)
            if existing is not None:
                await db.delete(existing)
            continue

        encrypted_value = encrypt_value(coerced_value)
        row = existing_rows.get(definition.key)
        if row is None:
            row = GlobalRuntimeSetting(
                setting_key=definition.key,
                encrypted_value=encrypted_value,
                updated_by=updated_by,
            )
            db.add(row)
            existing_rows[definition.key] = row
        else:
            row.encrypted_value = encrypted_value
            row.updated_by = updated_by

    await db.flush()


def get_openai_api_key() -> Optional[str]:
    return get_runtime_setting("OPENAI_API_KEY")


def get_gemini_api_key() -> Optional[str]:
    return get_runtime_setting("GEMINI_API_KEY")


def get_anthropic_api_key() -> Optional[str]:
    return get_runtime_setting("ANTHROPIC_API_KEY")


def get_jev_api_key() -> Optional[str]:
    return get_runtime_setting("JEV_API_KEY")


def get_smtp_runtime_config() -> Dict[str, Any]:
    return {
        "hostname": get_runtime_setting("SMTP_HOSTNAME"),
        "port": get_runtime_setting("SMTP_PORT"),
        "username": get_runtime_setting("SMTP_USERNAME"),
        "password": get_runtime_setting("SMTP_PASSWORD"),
        "sender_email": get_runtime_setting("SMTP_SENDER_EMAIL"),
    }


def get_s3_runtime_config() -> Dict[str, Any]:
    return {
        "bucket_name": get_runtime_setting("AWS_BUCKET_NAME"),
        "region": get_runtime_setting("AWS_REGION"),
        "access_key_id": get_runtime_setting("AWS_ACCESS_KEY_ID"),
        "secret_access_key": get_runtime_setting("AWS_SECRET_ACCESS_KEY"),
        "assets_prefix": get_runtime_setting("AWS_ASSETS_PREFIX", ""),
    }


def get_shopify_runtime_config() -> Dict[str, Any]:
    return {
        "api_key": get_runtime_setting("SHOPIFY_API_KEY"),
        "api_secret": get_runtime_setting("SHOPIFY_API_SECRET"),
        "scopes": get_runtime_setting("SHOPIFY_SCOPES", "read_products,read_orders"),
    }


def get_airbyte_runtime_config() -> Dict[str, Any]:
    base_url = get_runtime_setting("AIRBYTE_URL")
    api_url = get_runtime_setting("AIRBYTE_API_URL")
    return {
        "enabled_shopify": bool(get_runtime_setting("ENABLE_AIRBYTE_SHOPIFY", False)),
        "url": base_url,
        "api_url": api_url or (f"{str(base_url).rstrip('/')}/v1" if base_url else None),
        "workspace_id": get_runtime_setting("AIRBYTE_WORKSPACE_ID"),
        "api_style": get_runtime_setting("AIRBYTE_API_STYLE", "cloud"),
        "api_key": get_runtime_setting("AIRBYTE_API_KEY"),
        "username": get_runtime_setting("AIRBYTE_USERNAME"),
        "password": get_runtime_setting("AIRBYTE_PASSWORD"),
        "client_id": get_runtime_setting("AIRBYTE_CLIENT_ID"),
        "client_secret": get_runtime_setting("AIRBYTE_CLIENT_SECRET"),
        "pg_destination_id": get_runtime_setting("AIRBYTE_PG_DESTINATION_ID"),
    }


def get_tres_runtime_config() -> Dict[str, Any]:
    return {
        "api_url": get_runtime_setting("TRES_PROXY_API_URL"),
        "bearer_token": get_runtime_setting("TRES_PROXY_BEARER_TOKEN"),
        "default_database": get_runtime_setting("TRES_PROXY_DEFAULT_DATABASE", "tresmaster"),
    }


def get_tres_proxy_user_ids() -> Set[int]:
    raw_value = get_runtime_setting("TRES_PROXY_USER_IDS", [])
    try:
        if isinstance(raw_value, str):
            raw_value = _coerce_runtime_value(
                _definition_or_404("TRES_PROXY_USER_IDS"),
                raw_value,
            )
        return {int(item) for item in (raw_value or [])}
    except (TypeError, ValueError):
        return set()


def get_langsmith_runtime_config() -> Dict[str, Any]:
    return {
        "tracing": bool(get_runtime_setting("LANGSMITH_TRACING", False)),
        "endpoint": get_runtime_setting("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com"),
        "api_key": get_runtime_setting("LANGSMITH_API_KEY"),
        "project": get_runtime_setting("LANGSMITH_PROJECT"),
    }


def get_dbt_run_url() -> Optional[str]:
    return get_runtime_setting("DBT_RUN_URL")
