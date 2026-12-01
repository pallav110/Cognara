"""Deterministically verify user-visible numeric claims against SQL result cells."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

_NUMBER_RE = re.compile(
    r"(?<![\w])(?P<currency>[$€£])?\s*"
    r"(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<suffix>%|[kKmMbB])?(?![\w])"
)
_DATE_RE = re.compile(
    r"\b(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|"
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
    r"Dec(?:ember)?)\s+\d{1,2}(?:,\s+\d{4})?)\b",
    re.IGNORECASE,
)
_RANK_RE = re.compile(
    r"\b(top|highest|largest|best|lowest|smallest|worst|rank(?:ed)?\s*#?\s*1|"
    r"first\s+place|#1)\b",
    re.IGNORECASE,
)
_HYPOTHESIS_RE = re.compile(r"\b(may|might|could|likely|possibly|suggests?)\b", re.I)
_ESTIMATE_RE = re.compile(r"\b(about|around|approximately|roughly|estimated?)\b", re.I)


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    if not isinstance(value, str):
        return None
    match = _NUMBER_RE.fullmatch(value.strip())
    if not match:
        return None
    try:
        number = Decimal(match.group("number").replace(",", ""))
    except InvalidOperation:
        return None
    suffix = (match.group("suffix") or "").casefold()
    if suffix == "k":
        number *= 1_000
    elif suffix == "m":
        number *= 1_000_000
    elif suffix == "b":
        number *= 1_000_000_000
    return number


def _claim_number(match: re.Match[str]) -> Decimal | None:
    number = _decimal(
        f"{match.group('number')}{match.group('suffix') or ''}"
    )
    return number


def _label(sentence: str) -> str:
    if _HYPOTHESIS_RE.search(sentence):
        return "hypothesis"
    if _ESTIMATE_RE.search(sentence):
        return "estimate"
    return "fact"


def _numbers_match(claim: Decimal, evidence: Decimal, raw: str) -> bool:
    decimals = len(raw.rsplit(".", 1)[1]) if "." in raw else 0
    tolerance = Decimal("0.5") * (Decimal(10) ** -decimals)
    return abs(claim - evidence) <= max(tolerance, Decimal("0.000000001"))


def _format_replacement(match: re.Match[str], item: dict) -> str:
    number = item["number"]
    suffix = match.group("suffix") or ""
    if suffix == "%" and abs(number) <= 1:
        number *= 100
    decimals = len(match.group("number").rsplit(".", 1)[1]) if "." in match.group("number") else 0
    formatted = f"{number:,.{decimals}f}" if "," in match.group("number") else f"{number:.{decimals}f}"
    return f"{match.group('currency') or ''}{formatted}{suffix}"


def _contextual_candidates(sentence: str, rows: list[dict], items: list[dict]) -> list[dict]:
    lowered = sentence.casefold()
    mentioned_rows = {
        index
        for index, row in enumerate(rows)
        if any(
            _decimal(value) is None
            and len(str(value).strip()) > 1
            and _DATE_RE.fullmatch(str(value).strip()) is None
            and str(value).strip().casefold() in lowered
            for value in row.values()
        )
    }
    mentioned_columns = {
        item["column"]
        for item in items
        if item.get("column")
        and str(item["column"]).replace("_", " ").casefold() in lowered
    }
    if mentioned_rows:
        items = [item for item in items if item.get("row") in mentioned_rows]
    if mentioned_columns:
        items = [item for item in items if item.get("column") in mentioned_columns]
    return items


def _evidence(rows: list[dict[str, Any]]) -> tuple[list[dict], dict[str, list[dict]]]:
    items: list[dict] = []
    numeric_by_column: dict[str, list[dict]] = {}
    for row_index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        for column, value in row.items():
            item = {
                "id": f"cell:{row_index}:{column}",
                "kind": "cell",
                "row": row_index,
                "column": str(column),
                "value": value,
            }
            items.append(item)
            number = _decimal(value)
            if number is not None:
                numeric = {**item, "number": number}
                numeric_by_column.setdefault(str(column), []).append(numeric)
                if re.search(r"(?:percent|percentage|pct|rate)", str(column), re.I):
                    numeric_by_column[str(column)].append(
                        {**numeric, "id": f"{item['id']}:percent", "number": number * 100}
                    )
    items.append(
        {
            "id": "result:row_count",
            "kind": "row_count",
            "column": None,
            "row": None,
            "value": len(rows),
            "number": Decimal(len(rows)),
        }
    )
    return items, numeric_by_column


def _derived_matches(
    claim: Decimal,
    raw: str,
    sentence: str,
    numeric_by_column: dict[str, list[dict]],
) -> dict | None:
    lowered = sentence.casefold()
    for column, items in numeric_by_column.items():
        values = [item["number"] for item in items if not item["id"].endswith(":percent")]
        candidates: list[tuple[str, Decimal]] = []
        if values and re.search(r"\b(total|sum)\b", lowered):
            candidates.append(("sum", sum(values)))
        if values and re.search(r"\b(average|avg|mean)\b", lowered):
            candidates.append(("average", sum(values) / len(values)))
        if values and re.search(r"\b(highest|largest|maximum|max)\b", lowered):
            candidates.append(("maximum", max(values)))
        if values and re.search(r"\b(lowest|smallest|minimum|min)\b", lowered):
            candidates.append(("minimum", min(values)))
        if len(values) >= 2 and re.search(
            r"\b(difference|more|less|gap)\b", lowered
        ):
            candidates.append(("difference", abs(values[-1] - values[-2])))
        if len(values) >= 2 and "%" in raw and re.search(
            r"\b(change[ds]?|growth|increase[ds]?|decrease[ds]?|grew|fell)\b",
            lowered,
        ):
            previous, current = values[-2], values[-1]
            if previous:
                candidates.append(
                    ("percent_change", (current - previous) / abs(previous) * 100)
                )
        if values and "%" in raw and re.search(
            r"\b(share|contribution|of (?:the )?total)\b", lowered
        ):
            total = sum(values)
            if total:
                candidates.extend(
                    (f"contribution:{item['row']}", item["number"] / total * 100)
                    for item in items
                    if not item["id"].endswith(":percent")
                )
        for operation, value in candidates:
            if _numbers_match(claim, value, raw):
                return {
                    "id": f"derived:{operation}:{column}",
                    "kind": "calculation",
                    "operation": operation,
                    "column": column,
                    "value": float(value),
                    "source_ids": [item["id"] for item in items],
                }
    return None


def _date_key(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        for pattern in ("%B %d, %Y", "%b %d, %Y", "%B %d", "%b %d", "%m/%d/%Y", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(text, pattern)
                return parsed.strftime("%m-%d") if "%Y" not in pattern else parsed.date().isoformat()
            except ValueError:
                continue
        return text.casefold()


def _rank_evidence(sentence: str, rows: list[dict], numeric_by_column: dict) -> dict | None:
    top_count = re.search(r"\btop\s+(\d+)\b", sentence, re.I)
    if top_count and len(rows) >= int(top_count.group(1)):
        return {
            "id": "derived:result_rank",
            "kind": "rank",
            "value": int(top_count.group(1)),
            "source_ids": [f"row:{index}" for index in range(int(top_count.group(1)))],
        }
    high = not re.search(r"\b(lowest|smallest|worst)\b", sentence, re.I)
    sentence_key = sentence.casefold()
    for column, items in numeric_by_column.items():
        base_items = [item for item in items if not item["id"].endswith(":percent")]
        if not base_items:
            continue
        extreme = (max if high else min)(item["number"] for item in base_items)
        winners = [item for item in base_items if item["number"] == extreme]
        winner_value_mentioned = any(
            (number := _claim_number(match)) is not None
            and _numbers_match(number, extreme, match.group(0))
            for match in _NUMBER_RE.finditer(sentence)
        )
        for winner in winners:
            row = rows[winner["row"]]
            labels = [
                str(value).strip().casefold()
                for key, value in row.items()
                if key != column and _decimal(value) is None and str(value).strip()
            ]
            if any(label in sentence_key for label in labels) or (
                str(column).casefold() in sentence_key and winner_value_mentioned
            ):
                return {
                    "id": f"derived:{'max' if high else 'min'}:{column}",
                    "kind": "rank",
                    "column": column,
                    "row": winner["row"],
                    "value": winner["value"],
                    "source_ids": [item["id"] for item in base_items],
                }
    return None


def verify_claims(
    narrative: str,
    rows: list[dict[str, Any]] | None,
) -> tuple[str, dict[str, Any]]:
    """Repair scalar mistakes and remove unsupported numeric/date/rank sentences."""
    rows = rows or []
    if not narrative:
        return narrative, {"status": "not_applicable", "claims": []}

    evidence_items, numeric_by_column = _evidence(rows)
    direct_numeric_items = [
        item
        for items in numeric_by_column.values()
        for item in items
    ]
    numeric_items = [
        item
        for item in direct_numeric_items
        if not item["id"].endswith(":percent")
    ]
    date_items = [
        item
        for item in evidence_items
        if _DATE_RE.search(str(item["value"])) or isinstance(item["value"], (date, datetime))
    ]
    claims: list[dict] = []
    derived_items: list[dict] = []
    kept_parts: list[str] = []

    parts = re.split(r"((?<=[.!?])\s+|\n+)", narrative)
    for index in range(0, len(parts), 2):
        sentence = parts[index]
        separator = parts[index + 1] if index + 1 < len(parts) else ""
        if not sentence.strip():
            kept_parts.extend((sentence, separator))
            continue
        unsupported = False
        repaired = sentence
        date_spans = [match.span() for match in _DATE_RE.finditer(sentence)]
        numeric_matches = [
            match
            for match in _NUMBER_RE.finditer(sentence)
            if not any(start <= match.start() < end for start, end in date_spans)
        ]

        for match in numeric_matches:
            if re.match(r"^\s*(?:[-*]|\d+\.)\s*$", sentence[: match.end()]):
                continue
            claim_value = _claim_number(match)
            if claim_value is None:
                continue
            if match.group("suffix") == "%":
                direct_candidates = [
                    item
                    for item in direct_numeric_items
                    if item["id"].endswith(":percent")
                    or re.search(
                        r"(?:percent|percentage|pct|rate)", item["column"], re.I
                    )
                    or (
                        isinstance(item["value"], str)
                        and item["value"].strip().endswith("%")
                    )
                ]
            else:
                direct_candidates = list(direct_numeric_items)
            if re.search(r"\b(rows?|records?|results?|count)\b", sentence, re.I):
                direct_candidates.append(evidence_items[-1])
            direct_candidates = _contextual_candidates(
                sentence, rows, direct_candidates
            )
            direct = next(
                (
                    item
                    for item in direct_candidates
                    if _numbers_match(claim_value, item["number"], match.group(0))
                ),
                None,
            )
            if direct is None and _label(sentence) == "estimate":
                close = [
                    item
                    for item in direct_candidates
                    if item["number"]
                    and abs(claim_value - item["number"]) / abs(item["number"])
                    <= Decimal("0.02")
                ]
                direct = close[0] if len(close) == 1 else None
            matched = direct or _derived_matches(
                claim_value, match.group(0), sentence, numeric_by_column
            )
            if matched and matched.get("kind") in {"calculation", "rank"}:
                derived_items.append(matched)
            claim = {
                "text": match.group(0).strip(),
                "type": "numeric",
                "label": _label(sentence),
                "status": "verified" if matched else "unsupported",
                "evidence_id": matched.get("id") if matched else None,
            }
            can_repair_scalar = len(numeric_matches) == 1 and len(numeric_items) == 1 and (
                match.group("suffix") != "%"
                or re.search(
                    r"(?:percent|percentage|pct|rate)",
                    numeric_items[0]["column"],
                    re.I,
                )
            )
            if not matched and can_repair_scalar:
                replacement = _format_replacement(match, numeric_items[0])
                repaired = repaired.replace(match.group(0), replacement, 1)
                claim.update(
                    status="repaired",
                    evidence_id=numeric_items[0]["id"],
                    replacement=replacement,
                )
            elif not matched:
                unsupported = True
            claims.append(claim)

        for match in _DATE_RE.finditer(sentence):
            key = _date_key(match.group(0))
            matched = next(
                (
                    item
                    for item in _contextual_candidates(sentence, rows, date_items)
                    if _date_key(item["value"]) == key
                ),
                None,
            )
            claims.append(
                {
                    "text": match.group(0),
                    "type": "date",
                    "label": _label(sentence),
                    "status": "verified" if matched else "unsupported",
                    "evidence_id": matched.get("id") if matched else None,
                }
            )
            unsupported = unsupported or matched is None

        rank_match = _RANK_RE.search(sentence)
        if rank_match:
            matched = _rank_evidence(sentence, rows, numeric_by_column)
            if matched:
                derived_items.append(matched)
            claims.append(
                {
                    "text": rank_match.group(0),
                    "type": "rank",
                    "label": _label(sentence),
                    "status": "verified" if matched else "unsupported",
                    "evidence_id": matched.get("id") if matched else None,
                }
            )
            unsupported = unsupported or matched is None

        if not unsupported:
            kept_parts.extend((repaired, separator))

    verified = "".join(kept_parts).strip()
    if not verified:
        verified = (
            f"The query returned {len(rows)} row{'s' if len(rows) != 1 else ''}. "
            "See the result data for verified values."
        )
    removed = sum(claim["status"] == "unsupported" for claim in claims)
    repaired_count = sum(claim["status"] == "repaired" for claim in claims)
    verified_count = sum(claim["status"] == "verified" for claim in claims)
    evidence_by_id = {
        item["id"]: {key: value for key, value in item.items() if key != "number"}
        for item in evidence_items + derived_items
    }
    cited_ids = {claim["evidence_id"] for claim in claims if claim["evidence_id"]}
    if repaired_count or removed:
        status = "repaired"
    elif verified_count > 0:
        status = "verified"
    else:
        # No numbers/dates/ranks matched evidence — do not show a Verified badge.
        status = "not_applicable"
    return verified, {
        "status": status,
        "claims": claims,
        "evidence": [
            evidence_by_id[evidence_id]
            for evidence_id in sorted(cited_ids)
            if evidence_id in evidence_by_id
        ],
        "unsupported_removed": removed,
        "claims_repaired": repaired_count,
    }
