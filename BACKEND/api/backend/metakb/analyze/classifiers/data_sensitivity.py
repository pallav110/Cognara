"""Infer ``data_sensitivity`` categories from field and table metadata.

Port of ``metabase.analyze.classifiers.data-sensitivity``. Pure: no DB access.
Returns the highest-precedence matching category, or ``None`` when no rule
matches. Never returns ``PUBLIC``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

from metakb.analyze.classifiers._type_checks import base_type_matches
from metakb.analyze.type_hierarchy import expand_types_with_descendants, is_type_descendant
from metakb.sensitivity.policy import DATA_SENSITIVITY_CATEGORIES

DATA_SENSITIVITY_CLASSIFIER_VERSION = 1
ENTITY_USER_TABLE = "entity/UserTable"
_FINGERPRINT_EMAIL_THRESHOLD = 0.95

_TEXT_TYPE = expand_types_with_descendants(("type/Text",))
_TEXT_OR_STRUCTURED_TYPE = expand_types_with_descendants(("type/Text", "type/Structured"))
_TELEMETRY_TEXT_TYPE = expand_types_with_descendants(
    ("type/Text", "type/IPAddress", "type/Structured")
)
_INT_OR_TEXT_TYPE = expand_types_with_descendants(("type/Integer", "type/Text"))
_TEXT_OR_BOOL_TYPE = expand_types_with_descendants(("type/Text", "type/Boolean"))
_TEMPORAL_OR_TEXT_TYPE = expand_types_with_descendants(("type/Temporal", "type/Text"))
_TEMPORAL_INT_OR_TEXT_TYPE = expand_types_with_descendants(
    ("type/Temporal", "type/Integer", "type/Text")
)
_NUMBER_TYPE = expand_types_with_descendants(("type/Number",))
_ANY_TYPE = expand_types_with_descendants(("type/*",))

_TOKEN_RULES: tuple[tuple[frozenset[str], frozenset[str], str], ...] = (
    (
        frozenset(
            {
                "password",
                "passwd",
                "pwd",
                "passphrase",
                "password_hash",
                "pwd_hash",
                "salt",
                "pin",
                "pin_code",
                "secret",
                "secrets",
                "client_secret",
                "api_secret",
                "mfa_secret",
                "totp_secret",
                "webhook_secret",
                "signing_secret",
                "api_key",
                "apikey",
                "access_key",
                "secret_key",
                "private_key",
                "ssh_key",
                "pgp_key",
                "gpg_key",
                "signing_key",
                "encryption_key",
                "master_key",
                "license_key",
                "api_token",
                "access_token",
                "auth_token",
                "refresh_token",
                "session_token",
                "bearer_token",
                "csrf_token",
                "oauth_token",
                "id_token",
                "reset_token",
                "verification_token",
                "device_token",
                "bearer",
                "jwt",
                "otp",
                "totp",
                "credential",
                "credentials",
                "security_answer",
                "recovery_code",
                "recovery_codes",
                "backup_codes",
                "connection_string",
            }
        ),
        _TEXT_OR_STRUCTURED_TYPE,
        "SEC_KEY",
    ),
    (
        frozenset(
            {
                "ip",
                "ip_address",
                "ip_addr",
                "ipaddress",
                "ipv4",
                "ipv6",
                "client_ip",
                "remote_ip",
                "remote_addr",
                "source_ip",
                "src_ip",
                "dest_ip",
                "dst_ip",
                "server_ip",
                "host_ip",
                "mac_address",
                "mac_addr",
                "macaddress",
                "hostname",
                "host_name",
                "user_agent",
                "useragent",
                "device_fingerprint",
                "browser_fingerprint",
            }
        ),
        _TELEMETRY_TEXT_TYPE,
        "SYS_TELEMETRY",
    ),
    (
        frozenset(
            {
                "device_id",
                "imei",
                "imsi",
                "iccid",
                "serial_number",
                "session_id",
                "trace_id",
                "span_id",
                "request_id",
                "correlation_id",
            }
        ),
        _INT_OR_TEXT_TYPE,
        "SYS_TELEMETRY",
    ),
    (
        frozenset(
            {
                "diagnosis",
                "diagnoses",
                "diagnosis_code",
                "icd",
                "icd9",
                "icd10",
                "icd_code",
                "cpt",
                "cpt_code",
                "medication",
                "medications",
                "prescription",
                "prescriptions",
                "allergy",
                "allergies",
                "symptom",
                "symptoms",
                "immunization",
                "vaccination",
                "vaccine",
                "blood_type",
                "medical_history",
                "medical_condition",
                "health_condition",
                "mental_health",
                "therapy",
                "dosage",
                "lab_result",
                "lab_results",
                "treatment_plan",
                "clinical_notes",
                "chief_complaint",
                "hiv",
                "hiv_status",
                "patient",
                "medical_record",
            }
        ),
        _TEXT_OR_STRUCTURED_TYPE,
        "PHI",
    ),
    (
        frozenset(
            {
                "patient_id",
                "mrn",
                "npi",
                "insurance_id",
                "insurance_number",
                "rx_number",
                "rx_id",
            }
        ),
        _INT_OR_TEXT_TYPE,
        "PHI",
    ),
    (
        frozenset(
            {
                "bmi",
                "blood_pressure",
                "heart_rate",
                "glucose",
                "cholesterol",
            }
        ),
        _ANY_TYPE,
        "PHI",
    ),
    (
        frozenset(
            {
                "fingerprint",
                "fingerprints",
                "retina",
                "iris",
                "face_id",
                "faceprint",
                "voiceprint",
                "face_encoding",
                "face_embedding",
                "facial_recognition",
                "dna",
                "genome",
                "genotype",
                "genetic",
                "biometric",
                "biometrics",
            }
        ),
        _ANY_TYPE,
        "BIO_GEN",
    ),
    (
        frozenset(
            {
                "card_number",
                "cardnumber",
                "card_num",
                "card_no",
                "cc_number",
                "cc_num",
                "ccnum",
                "ccn",
                "credit_card",
                "creditcard",
                "debit_card",
                "debitcard",
                "pan",
                "cvv",
                "cvc",
                "cvv2",
                "cvc2",
                "card_expiry",
                "card_expiration",
                "card_last4",
                "cardholder",
                "cardholder_name",
                "iban",
                "bic",
                "swift_code",
                "swift_bic",
                "routing_number",
                "routing_no",
                "aba_number",
                "sort_code",
                "account_number",
                "account_no",
                "acct_number",
                "acct_no",
                "bank_account",
            }
        ),
        _INT_OR_TEXT_TYPE,
        "PCI_FIN",
    ),
    (
        frozenset(
            {
                "race",
                "ethnicity",
                "ethnic_origin",
                "religion",
                "religious_affiliation",
                "political_affiliation",
                "political_party",
                "political_views",
                "union_member",
                "union_membership",
                "trade_union",
                "sexual_orientation",
                "sexuality",
                "gender",
                "gender_identity",
                "sex",
                "disability",
                "disabilities",
                "pregnancy",
                "pregnant",
                "veteran_status",
                "criminal_record",
                "criminal_history",
                "conviction",
                "convictions",
            }
        ),
        _TEXT_OR_BOOL_TYPE,
        "SENS_PERS",
    ),
    (
        frozenset(
            {
                "ssn",
                "social_security",
                "national_id",
                "national_identifier",
                "nin",
                "nino",
                "passport",
                "passport_number",
                "passport_no",
                "driver_license",
                "drivers_license",
                "driving_license",
                "driver_licence",
                "drivers_licence",
                "dl_number",
                "license_plate",
                "licence_plate",
                "plate_number",
                "vin",
                "tax_id",
                "taxpayer_id",
                "tin",
                "itin",
                "ein",
                "sin_number",
                "aadhaar",
                "aadhar",
            }
        ),
        _ANY_TYPE,
        "PII",
    ),
    (
        frozenset(
            {
                "of_birth",
                "birth_date",
                "birthdate",
                "birthday",
                "birth_day",
                "birth_place",
                "birth_city",
                "birth_country",
            }
        ),
        _TEMPORAL_OR_TEXT_TYPE,
        "PII",
    ),
    (
        frozenset({"dob", "birth_year"}),
        _TEMPORAL_INT_OR_TEXT_TYPE,
        "PII",
    ),
    (
        frozenset(
            {
                "first_name",
                "firstname",
                "last_name",
                "lastname",
                "full_name",
                "fullname",
                "surname",
                "given_name",
                "middle_name",
                "maiden_name",
                "family_name",
                "forename",
                "username",
                "user_name",
                "customer_name",
                "employee_name",
                "contact_name",
                "person_name",
                "recipient_name",
                "sender_name",
                "email",
                "emails",
                "email_address",
                "e_mail",
                "personal_email",
                "work_email",
                "contact_email",
                "home_address",
                "mailing_address",
                "street_address",
                "postal_address",
                "billing_address",
                "shipping_address",
                "residential_address",
                "address_line",
                "address_line1",
                "address_line2",
                "address1",
                "address2",
                "addr1",
                "addr2",
            }
        ),
        _TEXT_TYPE,
        "PII",
    ),
    (
        frozenset(
            {
                "phone",
                "telephone",
                "mobile_phone",
                "cell_phone",
                "cellphone",
                "home_phone",
                "work_phone",
                "contact_phone",
                "fax",
            }
        ),
        _TEXT_TYPE,
        "PII",
    ),
    (
        frozenset(
            {
                "phone_number",
                "phone_no",
                "phone_num",
                "mobile_number",
                "mobile_no",
                "cell_number",
                "contact_number",
                "fax_number",
            }
        ),
        _INT_OR_TEXT_TYPE,
        "PII",
    ),
    (
        frozenset(
            {
                "source_code",
                "sourcecode",
                "code_snippet",
                "repo_url",
                "repository_url",
                "private_repo",
                "patent",
                "patent_number",
                "design_doc",
                "design_document",
                "algorithm",
                "model_weights",
                "proprietary",
                "schematic",
                "schematics",
                "blueprint",
                "blueprints",
            }
        ),
        _TEXT_TYPE,
        "CORP_IP",
    ),
    (
        frozenset(
            {
                "salary",
                "salaries",
                "compensation",
                "wage",
                "wages",
                "bonus",
                "payroll",
                "pay_rate",
                "hourly_rate",
                "annual_income",
                "revenue",
                "profit",
                "margin",
                "gross_margin",
                "net_income",
                "operating_income",
                "ebitda",
                "cost_basis",
                "forecast",
                "budget",
                "contract_value",
                "deal_size",
                "deal_value",
            }
        ),
        _NUMBER_TYPE,
        "BIZ_CONF",
    ),
    (
        frozenset(
            {
                "salary_band",
                "salary_grade",
                "salary_range",
                "pay_band",
                "pay_grade",
                "pay_scale",
                "compensation_band",
                "compensation_tier",
                "compensation_grade",
                "wage_band",
            }
        ),
        _INT_OR_TEXT_TYPE,
        "BIZ_CONF",
    ),
)

_STEM_RULES: tuple[tuple[re.Pattern[str], frozenset[str], str], ...] = (
    (re.compile(r"passw"), _TEXT_TYPE, "SEC_KEY"),
    (re.compile(r"secret(?!ar)"), _TEXT_TYPE, "SEC_KEY"),
    (re.compile(r"cv[vc]"), _INT_OR_TEXT_TYPE, "PCI_FIN"),
    (re.compile(r"iban"), _INT_OR_TEXT_TYPE, "PCI_FIN"),
    (re.compile(r"(?<![a-z])ssn"), _ANY_TYPE, "PII"),
    (re.compile(r"passport"), _ANY_TYPE, "PII"),
    (re.compile(r"birthda"), _TEMPORAL_OR_TEXT_TYPE, "PII"),
    (re.compile(r"email"), _TEXT_TYPE, "PII"),
)

_SEMANTIC_TYPE_TO_CATEGORY: dict[str, str] = {
    "type/Email": "PII",
    "type/Birthdate": "PII",
    "type/IPAddress": "SYS_TELEMETRY",
}

_USER_TABLE_SEMANTIC_TYPE_TO_CATEGORY: dict[str, str] = {
    "type/Name": "PII",
    "type/Address": "PII",
    "type/City": "PII",
    "type/State": "PII",
    "type/Country": "PII",
    "type/ZipCode": "PII",
    "type/Coordinate": "PII",
    "type/User": "PII",
    "type/Author": "PII",
    "type/Latitude": "PII",
    "type/Longitude": "PII",
}

_TABLE_BOOSTERS: tuple[tuple[frozenset[str], frozenset[str], str], ...] = (
    (
        frozenset({"token", "tokens", "key", "keys", "hash", "secret"}),
        frozenset(
            {
                "session",
                "sessions",
                "auth",
                "oauth",
                "credential",
                "credentials",
                "token",
                "tokens",
                "key",
                "keys",
                "secret",
                "secrets",
            }
        ),
        "SEC_KEY",
    ),
    (
        frozenset(
            {
                "notes",
                "comments",
                "remarks",
                "condition",
                "conditions",
                "treatment",
                "treatments",
                "procedure",
                "procedures",
                "result",
                "results",
                "history",
                "record",
                "records",
            }
        ),
        frozenset(
            {
                "patient",
                "patients",
                "medical",
                "clinical",
                "health",
                "hospital",
                "encounter",
                "encounters",
                "diagnosis",
                "prescription",
                "prescriptions",
            }
        ),
        "PHI",
    ),
    (
        frozenset(
            {
                "template",
                "templates",
                "sample",
                "samples",
                "scan",
                "scans",
                "data",
                "vector",
                "embedding",
            }
        ),
        frozenset(
            {
                "biometric",
                "biometrics",
                "fingerprint",
                "fingerprints",
                "facial",
                "voice",
                "iris",
                "retina",
                "dna",
                "genetic",
                "genomic",
                "genome",
            }
        ),
        "BIO_GEN",
    ),
    (
        frozenset({"number", "num", "no", "expiry", "expiration", "exp", "last4", "holder"}),
        frozenset({"card", "cards", "credit", "bank"}),
        "PCI_FIN",
    ),
    (
        frozenset(
            {
                "name",
                "address",
                "age",
                "street",
                "lat",
                "lon",
                "lng",
                "latitude",
                "longitude",
                "zipcode",
                "postcode",
            }
        ),
        frozenset(
            {
                "user",
                "users",
                "person",
                "people",
                "customer",
                "customers",
                "employee",
                "employees",
                "member",
                "members",
                "contact",
                "contacts",
                "patient",
                "patients",
                "profile",
                "profiles",
                "subscriber",
                "subscribers",
                "lead",
                "leads",
                "applicant",
                "applicants",
                "student",
                "students",
                "candidate",
                "candidates",
            }
        ),
        "PII",
    ),
    (
        frozenset({"amount", "value", "total"}),
        frozenset(
            {
                "salary",
                "salaries",
                "payroll",
                "compensation",
                "deal",
                "deals",
                "contract",
                "contracts",
                "forecast",
                "forecasts",
                "budget",
                "budgets",
            }
        ),
        "BIZ_CONF",
    ),
)

_PRECEDENCE = {category: index for index, category in enumerate(DATA_SENSITIVITY_CATEGORIES)}

_SEMANTIC_ROOT_TYPES = frozenset(
    set(_SEMANTIC_TYPE_TO_CATEGORY) | set(_USER_TABLE_SEMANTIC_TYPE_TO_CATEGORY)
)


@dataclass(frozen=True)
class NameTokens:
    tokens: frozenset[str]
    pairs: frozenset[str]


@dataclass(frozen=True)
class TableContext:
    name: str | None = None
    entity_type: str | None = None


def name_to_tokens(name: str) -> NameTokens:
    """Tokenize a physical column or table name for rule matching."""
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name or ""))
    normalized = normalized.lower()
    tokens = [token for token in re.split(r"[_\-.\s]+", normalized) if token]
    pairs = {f"{tokens[index]}_{tokens[index + 1]}" for index in range(len(tokens) - 1)}
    return NameTokens(tokens=frozenset(tokens), pairs=frozenset(pairs))


def _token_names(tokens: NameTokens) -> set[str]:
    return set(tokens.tokens) | set(tokens.pairs)


def _highest_precedence(categories: Iterable[str]) -> str | None:
    matches = [category for category in categories if category in _PRECEDENCE]
    if not matches:
        return None
    return min(matches, key=lambda category: _PRECEDENCE[category])


def _is_user_table(entity_type: str | None) -> bool:
    return str(entity_type or "").strip() == ENTITY_USER_TABLE


def _semantic_types(semantic_type: str | None, base_type: str) -> set[str]:
    types: set[str] = set()
    if semantic_type:
        types.add(str(semantic_type).strip())
    base_type = str(base_type or "").strip()
    if not base_type:
        return types
    for root in _SEMANTIC_ROOT_TYPES:
        if base_type == root or is_type_descendant(base_type, root):
            types.add(base_type)
            break
    return types


def _token_matches(tokens: NameTokens, base_type: str) -> list[str]:
    names = _token_names(tokens)
    matches: list[str] = []
    for rule_names, valid_base_types, category in _TOKEN_RULES:
        if names.intersection(rule_names) and base_type_matches(base_type, valid_base_types):
            matches.append(category)
    return matches


def _stem_matches(field_name: str, base_type: str) -> list[str]:
    lower_name = str(field_name or "").lower()
    matches: list[str] = []
    for pattern, valid_base_types, category in _STEM_RULES:
        if base_type_matches(base_type, valid_base_types) and pattern.search(lower_name):
            matches.append(category)
    return matches


def _semantic_matches(
    semantic_type: str | None,
    base_type: str,
    entity_type: str | None,
) -> list[str]:
    semantic_map = dict(_SEMANTIC_TYPE_TO_CATEGORY)
    if _is_user_table(entity_type):
        semantic_map.update(_USER_TABLE_SEMANTIC_TYPE_TO_CATEGORY)

    matches: list[str] = []
    for field_type in _semantic_types(semantic_type, base_type):
        for semantic_root, category in semantic_map.items():
            if field_type == semantic_root or is_type_descendant(field_type, semantic_root):
                matches.append(category)
    return matches


def _fingerprint_matches(fingerprint: dict[str, Any] | None, base_type: str) -> list[str]:
    if not fingerprint or not base_type_matches(base_type, _TEXT_TYPE):
        return []
    percent_email = (
        fingerprint.get("type", {})
        .get("type/Text", {})
        .get("percent-email")
    )
    if percent_email is not None and float(percent_email) >= _FINGERPRINT_EMAIL_THRESHOLD:
        return ["PII"]
    return []


def _booster_matches(tokens: NameTokens, table_name: str | None) -> list[str]:
    if not table_name:
        return []
    table_tokens = name_to_tokens(table_name).tokens
    matches: list[str] = []
    for field_tokens, rule_table_tokens, category in _TABLE_BOOSTERS:
        if tokens.tokens.intersection(field_tokens) and table_tokens.intersection(rule_table_tokens):
            matches.append(category)
    return matches


def _load_fingerprint(field: Any) -> dict[str, Any] | None:
    raw = getattr(field, "fingerprint_json", None)
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def infer_data_sensitivity(
    field: Any,
    *,
    table_context: TableContext | dict[str, Any] | None = None,
) -> str | None:
    """Infer the ``data_sensitivity`` category for a catalog field."""
    field_name = str(getattr(field, "name", "") or "")
    base_type = str(getattr(field, "base_type", "") or "")
    semantic_type = str(getattr(field, "semantic_type", None) or "").strip() or None
    fingerprint = _load_fingerprint(field)

    if isinstance(table_context, dict):
        context = TableContext(
            name=table_context.get("name"),
            entity_type=table_context.get("entity_type"),
        )
    elif isinstance(table_context, TableContext):
        context = table_context
    else:
        context = TableContext()

    tokens = name_to_tokens(field_name)
    categories = [
        *_token_matches(tokens, base_type),
        *_stem_matches(field_name, base_type),
        *_semantic_matches(semantic_type, base_type, context.entity_type),
        *_fingerprint_matches(fingerprint, base_type),
        *_booster_matches(tokens, context.name),
    ]
    return _highest_precedence(categories)
