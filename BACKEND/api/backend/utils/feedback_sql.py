import json
from typing import Any, Dict, List, Optional, Union

ProposedSQLEntry = Union[str, Dict[str, Any]]

CANDIDATE_KEYS = {"sql", "strategy", "rationale", "confidence", "scores", "exec_ok", "validator_ok", "exec_error"}


def _entry_to_dict(item: Any) -> Optional[Dict[str, Any]]:
    if item is None:
        return None
    if isinstance(item, dict):
        sql = str(item.get("sql") or "").strip()
        if not sql:
            return None
        out: Dict[str, Any] = {"sql": sql}
        for key in ("strategy", "rationale"):
            val = item.get(key)
            if val is not None:
                out[key] = str(val)
        if "confidence" in item and item["confidence"] is not None:
            try:
                out["confidence"] = float(item["confidence"])
            except (TypeError, ValueError):
                pass
        if "scores" in item and isinstance(item["scores"], dict):
            out["scores"] = {k: (float(v) if isinstance(v, (int, float)) else v) for k, v in item["scores"].items()}
        for key in ("exec_ok", "validator_ok"):
            if key in item and item[key] is not None:
                out[key] = bool(item[key])
        if "exec_error" in item and item["exec_error"]:
            out["exec_error"] = str(item["exec_error"])
        return out
    text = str(item).strip()
    if not text:
        return None
    return {"sql": text}


def normalize_proposed_sql_entries(value: Any) -> Optional[List[Dict[str, Any]]]:
    if value is None:
        return None

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith("[") or text.startswith("{"):
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                decoded = [text]
            value = decoded
        else:
            value = [text]

    if isinstance(value, dict):
        if "candidates" in value and isinstance(value["candidates"], list):
            value = value["candidates"]
        else:
            value = [value]

    if not isinstance(value, list):
        value = [value]

    cleaned: List[Dict[str, Any]] = []
    seen_sql: set[str] = set()
    for item in value:
        entry = _entry_to_dict(item)
        if not entry:
            continue
        sql_key = entry["sql"]
        if sql_key in seen_sql:
            continue
        cleaned.append(entry)
        seen_sql.add(sql_key)

    return cleaned or None


def serialize_proposed_sql_entries(value: Any) -> Optional[str]:
    normalized = normalize_proposed_sql_entries(value)
    if not normalized:
        return None
    return json.dumps(normalized)


def deserialize_proposed_sql_entries(value: Any) -> Optional[List[Dict[str, Any]]]:
    return normalize_proposed_sql_entries(value)


def proposed_sql_strings(value: Any) -> Optional[List[str]]:
    """Backwards-compatible accessor: returns SQL strings only, dropping metadata."""
    normalized = normalize_proposed_sql_entries(value)
    if not normalized:
        return None
    return [entry["sql"] for entry in normalized if entry.get("sql")]
