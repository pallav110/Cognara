from __future__ import annotations

import secrets
import string
import re
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, List, Optional

import aiosmtplib

from services.runtime_settings import get_smtp_runtime_config
from services.workspace_service import build_workspace_login_url, resolve_workspace_domain_for_environment


DUMMY_SUBSCRIPTION_TIERS: Dict[str, Dict[str, object]] = {
    "starter": {
        "key": "starter",
        "label": "Starter",
        "description": "Good for early teams validating one primary workflow.",
        "monthly_price": 49,
        "features": [
            "Up to 5 members",
            "Basic proactive table recommendations",
            "Single organization onboarding workspace",
        ],
    },
    "growth": {
        "key": "growth",
        "label": "Growth",
        "description": "Best for multi-role teams that want stronger automation defaults.",
        "monthly_price": 199,
        "features": [
            "Up to 25 members",
            "Role-aware proactive recommendations",
            "Department persona support",
            "Priority onboarding assistance",
        ],
    },
    "enterprise": {
        "key": "enterprise",
        "label": "Enterprise",
        "description": "For larger orgs with governance, approvals, and broader rollout needs.",
        "monthly_price": 599,
        "features": [
            "Unlimited members",
            "Advanced governance controls",
            "Custom onboarding support",
            "Expanded proactive workflow coverage",
        ],
    },
}

_SUBDOMAIN_INVALID_CHARS_RE = re.compile(r"[^a-z0-9-]+")
_SUBDOMAIN_HYPHEN_RE = re.compile(r"-+")
_SUBDOMAIN_MAX_LENGTH = 63


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def list_dummy_subscription_tiers() -> List[Dict[str, object]]:
    return [DUMMY_SUBSCRIPTION_TIERS[key] for key in ("starter", "growth", "enterprise")]


def get_dummy_subscription_tier(tier_key: str | None) -> Dict[str, object]:
    normalized = (tier_key or "starter").strip().lower()
    return DUMMY_SUBSCRIPTION_TIERS.get(normalized, DUMMY_SUBSCRIPTION_TIERS["starter"])


def normalize_company_subdomain(value: str | None) -> Optional[str]:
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


def default_company_subdomain(
    *,
    company_code: str | None,
    company_name: str | None = None,
) -> Optional[str]:
    preferred_name = normalize_company_subdomain(company_name)
    if preferred_name:
        return preferred_name
    preferred = normalize_company_subdomain(company_code)
    if preferred:
        return preferred
    return None


def generate_temporary_password(length: int = 14) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def smtp_configured() -> bool:
    config = get_smtp_runtime_config()
    return bool(
        config["hostname"]
        and config["port"]
        and config["sender_email"]
        and config["username"]
        and config["password"]
    )


async def send_onboarding_credentials_email(
    *,
    recipient_email: str,
    recipient_name: str | None,
    company_name: str,
    company_code: str,
    subdomain: str | None = None,
    staging_workspace_domain: str | None = None,
    production_workspace_domain: str | None = None,
    temporary_password: str,
) -> Dict[str, object]:
    if not smtp_configured():
        return {
            "success": False,
            "status": "skipped",
            "error": "SMTP is not fully configured",
        }

    display_name = recipient_name or recipient_email
    login_email = recipient_email
    smtp_config = get_smtp_runtime_config()
    workspace_domain = resolve_workspace_domain_for_environment(
        subdomain=subdomain,
        staging_workspace_domain=staging_workspace_domain,
        production_workspace_domain=production_workspace_domain,
    )
    workspace_login_url = build_workspace_login_url(domain=workspace_domain)

    message = MIMEMultipart("alternative")
    message["From"] = smtp_config["sender_email"]
    message["To"] = recipient_email
    message["Subject"] = f"Your {company_name} workspace credentials"

    html_body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #1f2937;">
        <div style="max-width: 640px; margin: 0 auto; padding: 24px;">
          <h2 style="margin-bottom: 12px;">Workspace access is ready</h2>
          <p>Hi {display_name},</p>
          <p>Your organization workspace for <strong>{company_name}</strong> has been onboarded successfully.</p>
          <p>You can now sign in with the credentials below:</p>
          <div style="background: #f3f4f6; border-radius: 8px; padding: 16px; margin: 16px 0;">
            <p style="margin: 0 0 8px 0;"><strong>Company code:</strong> {company_code}</p>
            {f'<p style="margin: 0 0 8px 0;"><strong>Subdomain:</strong> {subdomain}</p>' if subdomain else ''}
            {f'<p style="margin: 0 0 8px 0;"><strong>Workspace domain:</strong> {workspace_domain}</p>' if workspace_domain else ''}
            <p style="margin: 0 0 8px 0;"><strong>Login email:</strong> {login_email}</p>
            <p style="margin: 0;"><strong>Temporary password:</strong> {temporary_password}</p>
          </div>
          {f'<p><strong>Login URL:</strong> <a href="{workspace_login_url}">{workspace_login_url}</a></p>' if workspace_login_url else ''}
          <p>Please sign in and update your password after your first login.</p>
          <p>Regards,<br/>BI Analytics Platform</p>
        </div>
      </body>
    </html>
    """

    message.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        await aiosmtplib.send(
            message,
            hostname=smtp_config["hostname"],
            port=smtp_config["port"],
            username=smtp_config["username"],
            password=smtp_config["password"],
            start_tls=True,
            use_tls=False,
            timeout=30,
        )
        return {
            "success": True,
            "status": "sent",
            "error": None,
        }
    except Exception as exc:
        return {
            "success": False,
            "status": "failed",
            "error": str(exc),
        }
