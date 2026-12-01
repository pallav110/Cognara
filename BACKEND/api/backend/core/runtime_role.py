import os


VALID_APP_RUNTIME_ROLES = {"all", "api", "scheduler"}
APP_RUNTIME_ROLE_ALIASES = {
    "background": "scheduler",
    "worker": "scheduler",
    "web": "api",
}


def normalize_app_runtime_role(value: str | None = None) -> str:
    raw_value = value if value is not None else os.getenv("APP_RUNTIME_ROLE", "all")
    normalized = (raw_value or "all").strip().lower()
    normalized = APP_RUNTIME_ROLE_ALIASES.get(normalized, normalized)
    if normalized not in VALID_APP_RUNTIME_ROLES:
        raise ValueError(
            "Unsupported APP_RUNTIME_ROLE "
            f"'{raw_value}'. Expected one of: {sorted(VALID_APP_RUNTIME_ROLES)}"
        )
    return normalized


def get_app_runtime_role() -> str:
    return normalize_app_runtime_role()


def is_api_runtime_role(value: str | None = None) -> bool:
    return normalize_app_runtime_role(value) in {"all", "api"}


def is_background_runtime_role(value: str | None = None) -> bool:
    return normalize_app_runtime_role(value) in {"all", "scheduler"}
