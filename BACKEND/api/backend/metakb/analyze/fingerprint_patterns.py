"""Text pattern detectors for fingerprinting (Metabase parity)."""

from __future__ import annotations

import re

_EMAIL_RE = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?",
    re.IGNORECASE,
)

_URL_HOST_RE = re.compile(
    r"^[\w\d_\-]+(?:\.[\w\d_\-]+)*(?::\d*)?$",
    re.UNICODE,
)

_US_STATES = frozenset(
    {
        "alabama",
        "alaska",
        "arizona",
        "arkansas",
        "california",
        "colorado",
        "connecticut",
        "delaware",
        "florida",
        "georgia",
        "hawaii",
        "idaho",
        "illinois",
        "indiana",
        "iowa",
        "kansas",
        "kentucky",
        "louisiana",
        "maine",
        "maryland",
        "massachusetts",
        "michigan",
        "minnesota",
        "mississippi",
        "missouri",
        "montana",
        "nebraska",
        "nevada",
        "new hampshire",
        "new jersey",
        "new mexico",
        "new york",
        "north carolina",
        "north dakota",
        "ohio",
        "oklahoma",
        "oregon",
        "pennsylvania",
        "rhode island",
        "south carolina",
        "south dakota",
        "tennessee",
        "texas",
        "utah",
        "vermont",
        "virginia",
        "washington",
        "west virginia",
        "wisconsin",
        "wyoming",
        "ak",
        "al",
        "ar",
        "az",
        "ca",
        "co",
        "ct",
        "de",
        "fl",
        "ga",
        "hi",
        "ia",
        "id",
        "il",
        "in",
        "ks",
        "ky",
        "la",
        "ma",
        "md",
        "me",
        "mi",
        "mn",
        "mo",
        "ms",
        "mt",
        "nc",
        "nd",
        "ne",
        "nh",
        "nj",
        "nm",
        "nv",
        "ny",
        "oh",
        "ok",
        "or",
        "pa",
        "ri",
        "sc",
        "sd",
        "tn",
        "tx",
        "ut",
        "va",
        "vt",
        "wa",
        "wi",
        "wv",
        "wy",
    }
)


def is_email(value: object) -> bool:
    if not isinstance(value, str) or "@" not in value:
        return False
    return bool(_EMAIL_RE.fullmatch(value))


def is_url(value: object) -> bool:
    if not isinstance(value, str) or "://" not in value:
        return False
    try:
        from urllib.parse import urlparse

        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"}:
            return False
        host = parsed.netloc.split("@")[-1].split(":")[0]
        return bool(_URL_HOST_RE.match(host))
    except Exception:
        return False


def is_state(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().lower() in _US_STATES


def is_blank_text(value: object) -> bool:
    if value is None:
        return False
    return not str(value).strip()


def is_valid_serialized_json(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    first = value[0]
    if first == "{":
        return True
    if first == "[":
        if re.match(r"^\[\s*(?:true|false)", value, re.IGNORECASE):
            return True
        if re.match(r"^\[\s*[a-zA-Z]", value):
            return False
        return True
    return False
