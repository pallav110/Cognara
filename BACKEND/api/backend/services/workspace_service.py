from __future__ import annotations

import re
from typing import Optional

from config.settings import (
    PLATFORM_WORKSPACE_AVATAR_URL,
    PLATFORM_WORKSPACE_DISPLAY_NAME,
    PLATFORM_WORKSPACE_LOGO_URL,
    WORKSPACE_BASE_DOMAIN,
    WORKSPACE_ENVIRONMENT,
    WORKSPACE_LOGIN_PATH,
    WORKSPACE_RESERVED_SUBDOMAINS,
    WORKSPACE_STAGING_SEGMENT,
)


_SUBDOMAIN_INVALID_CHARS_RE = re.compile(r"[^a-z0-9-]+")
_SUBDOMAIN_HYPHEN_RE = re.compile(r"-+")
_SUBDOMAIN_MAX_LENGTH = 63
_WORKSPACE_HOST_INVALID_CHARS_RE = re.compile(r"[^a-z0-9.-]+")


_LIVE_WORKSPACE_ENVIRONMENTS = {"staging", "production"}


def extract_email_domain(value: str | None) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    if "@" in normalized:
        normalized = normalized.split("@", 1)[1].strip()
    normalized = normalized.lstrip("@").strip().strip(".")
    if not normalized or "." not in normalized:
        return None
    return normalized


def _normalize_workspace_subdomain(value: str | None) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    normalized = normalized.replace("_", "-").replace(" ", "-").replace(".", "-")
    normalized = _SUBDOMAIN_INVALID_CHARS_RE.sub("-", normalized)
    normalized = _SUBDOMAIN_HYPHEN_RE.sub("-", normalized).strip("-")
    normalized = normalized[:_SUBDOMAIN_MAX_LENGTH].strip("-")
    if not normalized:
        return None
    if normalized[0].isdigit():
        normalized = f"org-{normalized}"
    normalized = normalized[:_SUBDOMAIN_MAX_LENGTH].strip("-")
    return normalized or None


def _default_workspace_subdomain(
    *,
    company_code: str | None,
    company_name: str | None,
) -> Optional[str]:
    preferred_name = _normalize_workspace_subdomain(company_name)
    if preferred_name:
        return preferred_name
    return _normalize_workspace_subdomain(company_code)


def normalize_workspace_domain_host(value: str | None) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    if "://" in normalized:
        normalized = normalized.split("://", 1)[1]
    normalized = normalized.split("/", 1)[0].strip()
    normalized = normalized.split(":", 1)[0].strip()
    normalized = normalized.strip(".")
    normalized = _WORKSPACE_HOST_INVALID_CHARS_RE.sub("", normalized)
    return normalized or None


def workspace_routing_enabled() -> bool:
    return WORKSPACE_ENVIRONMENT in _LIVE_WORKSPACE_ENVIRONMENTS


def resolve_company_workspace_subdomain(
    *,
    company_code: str | None,
    company_name: str | None,
    stored_subdomain: str | None,
) -> Optional[str]:
    return _normalize_workspace_subdomain(stored_subdomain) or _default_workspace_subdomain(
        company_code=company_code,
        company_name=company_name,
    )


def is_reserved_workspace_subdomain(subdomain: str | None) -> bool:
    normalized = _normalize_workspace_subdomain(subdomain)
    if not normalized:
        return False
    return normalized in set(WORKSPACE_RESERVED_SUBDOMAINS)


def build_workspace_domain(subdomain: str | None) -> Optional[str]:
    if not workspace_routing_enabled():
        return None
    normalized = _normalize_workspace_subdomain(subdomain)
    if not normalized:
        return None
    if WORKSPACE_ENVIRONMENT == "staging":
        return f"{normalized}.{WORKSPACE_STAGING_SEGMENT}.{WORKSPACE_BASE_DOMAIN}"
    return f"{normalized}.{WORKSPACE_BASE_DOMAIN}"


def resolve_workspace_domain_for_environment(
    *,
    subdomain: str | None,
    staging_workspace_domain: str | None = None,
    production_workspace_domain: str | None = None,
) -> Optional[str]:
    if not workspace_routing_enabled():
        return None
    explicit_domain = None
    if WORKSPACE_ENVIRONMENT == "staging":
        explicit_domain = normalize_workspace_domain_host(staging_workspace_domain)
    elif WORKSPACE_ENVIRONMENT == "production":
        explicit_domain = normalize_workspace_domain_host(production_workspace_domain)
    return explicit_domain or build_workspace_domain(subdomain)


def build_workspace_url(subdomain: str | None = None, *, domain: str | None = None) -> Optional[str]:
    domain = normalize_workspace_domain_host(domain) or build_workspace_domain(subdomain)
    if not domain:
        return None
    return f"https://{domain}"


def build_workspace_login_url(subdomain: str | None = None, *, domain: str | None = None) -> Optional[str]:
    workspace_url = build_workspace_url(subdomain, domain=domain)
    if not workspace_url:
        return None
    login_path = WORKSPACE_LOGIN_PATH if WORKSPACE_LOGIN_PATH.startswith("/") else f"/{WORKSPACE_LOGIN_PATH}"
    return f"{workspace_url.rstrip('/')}{login_path}"


def build_company_workspace_metadata(
    *,
    company_code: str | None,
    company_name: str | None,
    stored_subdomain: str | None,
    primary_admin_email: str | None,
    staging_workspace_domain: str | None = None,
    production_workspace_domain: str | None = None,
) -> dict[str, Optional[str]]:
    subdomain = resolve_company_workspace_subdomain(
        company_code=company_code,
        company_name=company_name,
        stored_subdomain=stored_subdomain,
    )
    workspace_domain = resolve_workspace_domain_for_environment(
        subdomain=subdomain,
        staging_workspace_domain=staging_workspace_domain,
        production_workspace_domain=production_workspace_domain,
    )
    return {
        "subdomain": subdomain,
        "email_domain": extract_email_domain(primary_admin_email),
        "workspace_domain": workspace_domain,
        "workspace_url": build_workspace_url(domain=workspace_domain),
        "login_url": build_workspace_login_url(domain=workspace_domain),
    }


def build_reserved_workspace_metadata(subdomain: str | None = None) -> dict[str, Optional[str] | bool]:
    normalized = _normalize_workspace_subdomain(subdomain) or next(iter(WORKSPACE_RESERVED_SUBDOMAINS), "demo")
    return {
        "company_code": None,
        "company_name": PLATFORM_WORKSPACE_DISPLAY_NAME,
        "subdomain": normalized,
        "email_domain": None,
        "workspace_domain": build_workspace_domain(normalized),
        "workspace_url": build_workspace_url(normalized),
        "login_url": build_workspace_login_url(normalized),
        "company_logo_url": PLATFORM_WORKSPACE_LOGO_URL,
        "company_avatar_url": PLATFORM_WORKSPACE_AVATAR_URL,
        "reserved": True,
    }
