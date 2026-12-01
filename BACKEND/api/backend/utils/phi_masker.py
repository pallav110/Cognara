"""
PHI Masking Utility — HIPAA Compliance Layer
=============================================
Second line of defense against PHI leakage in query results.
Applied to query result data before it is returned to the frontend.

This module is intentionally kept simple and deterministic so it can be
audited quickly. It does NOT rely on ML or AI to detect PHI — it uses an
explicit allowlist of known PHI column names from the tresmaster schema.

Usage:
    from utils.phi_masker import mask_phi_in_results
    masked_data = mask_phi_in_results(raw_data, active=USE_TRESMASTER_PROMPT)
"""

import re
from typing import Any

# ---------------------------------------------------------------------------
# PHI Column Definitions
# ---------------------------------------------------------------------------
# Exact column names that are always PHI regardless of context.
PHI_EXACT_COLUMNS: set[str] = {
    "ssn",
    "subscriber_ssn",
    "first_name",
    "middle_name",
    "last_name",
    "full_name",
    "name",           # broad, but safe to redact in a healthcare context
    "date_of_birth",
    "dob",
    "email",
    "old_email",
    "cell_phone",
    "home_phone",
    "work_phone",
    "main_phone",
    "mobile_phone",
    "phone_number",
    "address1",
    "address2",
    "street_address",
    "routing_number",
    "account_number",
    "mfa_secret",
    "device_token",
    "profile_pic_url",
    "bk_private",
    "ui_private",
}

# Substring patterns — if a column name *contains* any of these substrings
# (case-insensitive) it is treated as PHI.
PHI_SUBSTRING_PATTERNS: list[str] = [
    "_ssn",
    "ssn_",
    "date_of_birth",
    "_phone",
    "phone_",
    "_email",
    "email_",
    "_address",
    "address_",
    "private_key",
    "secret",
]

# Regex pattern for detecting SSN-like values (999-99-9999 or 999999999)
_SSN_PATTERN = re.compile(r"^\d{3}-?\d{2}-?\d{4}$")


def _is_phi_column(col: str) -> bool:
    """Return True if the column name indicates it contains PHI."""
    col_lower = col.lower()
    if col_lower in PHI_EXACT_COLUMNS:
        return True
    for pattern in PHI_SUBSTRING_PATTERNS:
        if pattern in col_lower:
            return True
    return False


def _mask_value(col: str, value: Any) -> Any:
    """
    Return a masked/redacted representation of a PHI value.
    Preserves None/NULL so aggregation queries still show correct nulls.
    """
    if value is None:
        return None

    col_lower = col.lower()

    # SSN — preserve last 4 digits for traceability in support scenarios
    if "ssn" in col_lower:
        str_val = str(value).strip()
        digits_only = re.sub(r"\D", "", str_val)
        if len(digits_only) >= 4:
            return f"***-**-{digits_only[-4:]}"
        return "***-**-XXXX"

    # Date of birth — redact entirely
    if "date_of_birth" in col_lower or col_lower == "dob":
        return "[DOB REDACTED]"

    # Email addresses
    if "email" in col_lower:
        return "[EMAIL REDACTED]"

    # Phone numbers
    if "phone" in col_lower:
        return "[PHONE REDACTED]"

    # Addresses
    if "address" in col_lower or "street" in col_lower:
        return "[ADDRESS REDACTED]"

    # Cryptographic / private key material
    if "private" in col_lower or "secret" in col_lower or "token" in col_lower:
        return "[REDACTED]"

    # Names and all other PHI
    return "[REDACTED]"


def mask_phi_in_results(data: list[dict], active: bool = True) -> list[dict]:
    """
    Scan query result rows and redact PHI column values.

    Args:
        data:   List of row dicts from the database query.
        active: If False, returns data unchanged (pass-through mode).
                Set to False when USE_TRESMASTER_PROMPT is False.

    Returns:
        A new list of dicts with PHI values replaced by masked equivalents.
        Non-PHI columns (counts, sums, dates, status codes, etc.) are untouched.
    """
    if not active or not data:
        return data

    # Determine which columns in this result set are PHI — compute once per call.
    columns = list(data[0].keys())
    phi_cols: set[str] = {col for col in columns if _is_phi_column(col)}

    if not phi_cols:
        # Fast path: no PHI columns detected, return as-is
        return data

    masked_rows = []
    for row in data:
        masked_row = {}
        for col, val in row.items():
            if col in phi_cols:
                masked_row[col] = _mask_value(col, val)
            else:
                masked_row[col] = val
        masked_rows.append(masked_row)

    return masked_rows


def get_phi_audit_summary(data: list[dict]) -> dict:
    """
    Utility for logging — returns which columns were detected as PHI and
    how many values were masked. Does NOT expose the values themselves.

    Args:
        data: Original (pre-masking) result set.

    Returns:
        Dict with 'phi_columns_detected' list and 'rows_affected' count.
    """
    if not data:
        return {"phi_columns_detected": [], "rows_affected": 0}

    columns = list(data[0].keys())
    phi_cols = [col for col in columns if _is_phi_column(col)]

    return {
        "phi_columns_detected": phi_cols,
        "rows_affected": len(data) if phi_cols else 0,
    }
