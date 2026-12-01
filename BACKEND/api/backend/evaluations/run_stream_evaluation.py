#!/usr/bin/env python3
"""Run a golden dataset through the production NLSQL SSE endpoint."""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import requests


def load_connection_map(path: Path) -> dict[str, int]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Connection map must be a JSON object: {path}")
    return {str(key): int(value) for key, value in payload.items()}


def load_golden(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        rows: list[dict[str, str]] = []
        for index, raw in enumerate(csv.DictReader(handle), start=1):
            normalized = {_key(key): value for key, value in raw.items()}
            query = _first(normalized, "query", "user_query")
            if not query:
                continue
            correct_sql = _first(normalized, "correct_sql", "golden_sql") or "--"
            row = {
                "number": _first(normalized, "number", "num", "instance_id") or str(index),
                "query": query,
                "correct_sql": correct_sql,
            }
            db_name = _first(normalized, "db", "database", "db_id")
            if db_name:
                row["db"] = db_name
            instance_id = _first(normalized, "instance_id")
            if instance_id:
                row["instance_id"] = instance_id
            rows.append(row)
        return rows


def create_session(base_url: str, token: str, connection_id: int, name: str) -> int:
    response = requests.post(
        f"{base_url}/chat-sessions",
        headers=_headers(token, json_content=True),
        json={"session_name": name, "connection_id": connection_id},
        timeout=30,
    )
    response.raise_for_status()
    return int(response.json()["id"])


def _first_sql(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    for key in ("generated_sql", "sql_query", "sql", "sql_preview"):
        candidate = value.get(key)
        if candidate is not None and str(candidate).strip():
            return str(candidate).strip()
    return ""


def _decode_jsonish(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def join_conditions_from_artifact(artifact: dict[str, Any]) -> list[dict[str, str]]:
    """Normalize join paths from persisted turn artifacts for joins_eval scoring."""
    direct = artifact.get("join_conditions")
    if isinstance(direct, list) and direct:
        return [_normalize_join_edge(j) for j in direct if _normalize_join_edge(j)]

    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()

    def _add(lt: str, lc: str, rt: str, rc: str) -> None:
        edge = _normalize_join_edge({
            "from_table": lt, "from_col": lc, "to_table": rt, "to_col": rc,
        })
        if not edge:
            return
        key = (edge["from_table"], edge["from_col"], edge["to_table"], edge["to_col"])
        if key in seen:
            return
        seen.add(key)
        out.append(edge)

    kb_joins = (artifact.get("kb_used") or {}).get("joins") or []
    for join in kb_joins:
        if not isinstance(join, dict):
            continue
        lt = join.get("from_table") or join.get("left_table") or ""
        lc = join.get("from_col") or join.get("left_column") or ""
        rt = join.get("to_table") or join.get("right_table") or ""
        rc = join.get("to_col") or join.get("right_column") or ""
        if lt and lc and rt and rc:
            _add(str(lt), str(lc), str(rt), str(rc))
            continue
        join_sql = str(join.get("join_sql") or join.get("joinsql") or "")
        m = re.search(
            r"([`\"]?[\w]+[`\"]?)\.([`\"]?[\w]+[`\"]?)\s*=\s*([`\"]?[\w]+[`\"]?)\.([`\"]?[\w]+[`\"]?)",
            join_sql,
            re.I,
        )
        if m:
            _add(*[re.sub(r"[`\"]", "", g) for g in m.groups()])

    p2 = (artifact.get("assembled_context") or {}).get("p2_grounded") or {}
    for path in p2.get("join_paths") or []:
        if not isinstance(path, dict):
            continue
        lt = path.get("from_table") or path.get("left_table") or ""
        rt = path.get("to_table") or path.get("right_table") or ""
        lcols = path.get("from_cols") or path.get("left_columns") or []
        rcols = path.get("to_cols") or path.get("right_columns") or []
        if not lcols and path.get("from_col"):
            lcols = [path["from_col"]]
        if not rcols and path.get("to_col"):
            rcols = [path["to_col"]]
        if lt and rt and lcols and rcols:
            _add(str(lt), str(lcols[0]), str(rt), str(rcols[0]))
    return out


def _normalize_join_edge(raw: dict[str, Any]) -> dict[str, str]:
    lt = str(raw.get("from_table") or raw.get("left_table") or "").strip().lower()
    lc = str(raw.get("from_col") or raw.get("left_column") or "").strip().lower()
    rt = str(raw.get("to_table") or raw.get("right_table") or "").strip().lower()
    rc = str(raw.get("to_col") or raw.get("right_column") or "").strip().lower()
    if lt and lc and rt and rc:
        return {"from_table": lt, "from_col": lc, "to_table": rt, "to_col": rc}
    return {}


def _artifact_from_message(message: dict[str, Any]) -> dict[str, Any]:
    thought_process = _decode_jsonish(message.get("thought_process"))
    chart_data = _decode_jsonish(message.get("chart_data"))
    artifact: dict[str, Any] = {}
    if isinstance(thought_process, dict):
        artifact.update(thought_process)
    if isinstance(chart_data, dict):
        for key in ("generated_sql", "sql_query", "sql"):
            if chart_data.get(key) and not artifact.get(key):
                artifact[key] = chart_data[key]
    sql = _first_sql(artifact)
    if sql:
        artifact["generated_sql"] = sql
    artifact["join_conditions"] = join_conditions_from_artifact(artifact)
    return artifact


def fetch_session_artifact(base_url: str, token: str, session_id: int) -> dict[str, Any]:
    """Fallback when terminal SSE events omit SQL but chat history persisted it."""
    try:
        response = requests.get(
            f"{base_url}/chat-sessions/{session_id}/messages",
            headers=_headers(token),
            params={"page": 1, "limit": 30},
            timeout=30,
        )
        response.raise_for_status()
        messages = (response.json() or {}).get("messages") or []
    except Exception:
        return {}

    for message in reversed(messages):
        if message.get("message_type") != "assistant":
            continue
        artifact = _artifact_from_message(message)
        if artifact:
            return artifact
    return {}


def stream_turn(base_url: str, token: str, body: dict[str, Any], timeout: int) -> dict[str, Any]:
    started = time.monotonic()
    response = requests.post(
        f"{base_url}/new-nl-sql/stream",
        headers=_headers(token, json_content=True, sse=True),
        json=body,
        stream=True,
        timeout=timeout,
    )
    response.raise_for_status()
    result: dict[str, Any] = {
        "grounded_tables": [],
        "ranked_grounded_tables": [],
        "generated_sql": "",
        "join_conditions": [],
        "interrupt": None,
        "error": "",
        "complete": False,
        "first_event_s": None,
        "event_timings": [],
    }
    buffer = b""
    for chunk in response.iter_content(chunk_size=4096):
        if not chunk:
            continue
        buffer += chunk
        while b"\n\n" in buffer:
            block, buffer = buffer.split(b"\n\n", 1)
            data = "\n".join(
                line[5:].lstrip()
                for line in block.decode("utf-8", errors="replace").splitlines()
                if line.startswith("data:")
            )
            if not data:
                continue
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                continue
            elapsed = round(time.monotonic() - started, 3)
            if result["first_event_s"] is None:
                result["first_event_s"] = elapsed
            result["event_timings"].append({"type": event.get("type"), "elapsed_s": elapsed})
            _collect(event, result)
    return result


def run_question(
    base_url: str,
    token: str,
    connection_id: int,
    row: dict[str, str],
    mode: str,
    timeout: int,
    max_resumes: int,
    sql_only: bool = False,
) -> dict[str, Any]:
    session_id = create_session(
        base_url,
        token,
        connection_id,
        f"automated-eval-q{row['number']}-{int(time.time())}",
    )
    body: dict[str, Any] = {
        "query": row["query"],
        "connection_id": str(connection_id),
        "session_id": str(session_id),
    }
    if sql_only:
        body["sql_only"] = True
    started = time.monotonic()
    aggregate: dict[str, Any] = {
        "grounded_tables": [],
        "ranked_grounded_tables": [],
        "generated_sql": "",
        "join_conditions": [],
        "event_timings": [],
        "first_event_s": None,
        "error": "",
        "status": "unknown",
        "clarifications": [],
    }

    for _ in range(max_resumes + 1):
        turn = stream_turn(base_url, token, body, timeout)
        _merge_turn(aggregate, turn)
        interrupt = turn.get("interrupt")
        if interrupt:
            if mode == "autonomous":
                aggregate["status"] = "clarification_required"
                break
            answer = _oracle_answer(interrupt, row["correct_sql"])
            aggregate["clarifications"].append({
                "type": _interrupt_type(interrupt),
                "answer": answer,
            })
            body = {
                "query": row["query"],
                "connection_id": str(connection_id),
                "session_id": str(session_id),
                "resume_answer": answer,
            }
            continue
        if turn.get("complete"):
            aggregate["status"] = "complete"
        elif turn.get("error"):
            aggregate["status"] = "error"
        else:
            aggregate["status"] = "no_final_event"
        break
    else:
        aggregate["status"] = "max_resumes"

    time.sleep(0.5)
    artifact = fetch_session_artifact(base_url, token, session_id)
    if artifact.get("grounded_tables") and not aggregate["grounded_tables"]:
        aggregate["grounded_tables"] = artifact["grounded_tables"]
    ranked = artifact.get("ranked_grounded_tables") or artifact.get("committed_tables")
    if ranked and not aggregate["ranked_grounded_tables"]:
        aggregate["ranked_grounded_tables"] = ranked
    if not aggregate["generated_sql"]:
        aggregate["generated_sql"] = _first_sql(artifact)
    if artifact.get("kb_used") and not aggregate.get("kb_used"):
        aggregate["kb_used"] = artifact["kb_used"]
    if artifact.get("final_response_summary"):
        aggregate["final_response_summary"] = artifact["final_response_summary"]
    jc = join_conditions_from_artifact({**artifact, "join_conditions": aggregate.get("join_conditions")})
    if jc:
        aggregate["join_conditions"] = jc

    result = {
        "number": row["number"],
        "query": row["query"],
        "correct_sql": row["correct_sql"],
        "session_id": session_id,
        "connection_id": connection_id,
        "evaluation_mode": mode,
        "elapsed_s": round(time.monotonic() - started, 3),
        **aggregate,
    }
    if row.get("db"):
        result["db"] = row["db"]
    if row.get("instance_id"):
        result["instance_id"] = row["instance_id"]
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--base-url", default=os.environ.get("NLSQL_BASE_URL", "http://127.0.0.1:8002"))
    parser.add_argument("--connection-id", type=int, default=0)
    parser.add_argument(
        "--connection-map",
        type=Path,
        help="JSON map of db name -> ProactiveAI connection_id (for multi-DB benchmarks).",
    )
    parser.add_argument(
        "--connection-column",
        default="db",
        help="CSV column used with --connection-map (default: db).",
    )
    parser.add_argument("--token-env", default="NLSQL_EVAL_TOKEN")
    parser.add_argument("--mode", choices=("autonomous", "oracle"), default="autonomous")
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-resumes", type=int, default=8)
    parser.add_argument(
        "--sql-only",
        action="store_true",
        help="Request SQL generation without execution (better for benchmark scoring).",
    )
    args = parser.parse_args()

    token = os.environ.get(args.token_env, "")
    if not token:
        print(f"Environment variable {args.token_env} is required", file=sys.stderr)
        return 2
    if not args.connection_id and not args.connection_map:
        print("Provide --connection-id or --connection-map", file=sys.stderr)
        return 2

    connection_map: dict[str, int] = {}
    if args.connection_map:
        connection_map = load_connection_map(args.connection_map)

    rows = load_golden(args.csv)
    end = args.end or len(rows)
    selected = rows[args.start - 1:end]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    completed_numbers = _completed_numbers(args.output)

    with args.output.open("a", encoding="utf-8") as output:
        for index, row in enumerate(selected, start=1):
            if row["number"] in completed_numbers:
                continue
            connection_id = args.connection_id
            if connection_map:
                lookup_key = row.get(args.connection_column) or row.get("db") or ""
                if lookup_key not in connection_map:
                    result = {
                        **row,
                        "evaluation_mode": args.mode,
                        "status": "runner_error",
                        "error": f"No connection_id for db '{lookup_key}' in {args.connection_map}",
                        "grounded_tables": [],
                        "ranked_grounded_tables": [],
                        "generated_sql": "",
                        "elapsed_s": None,
                        "first_event_s": None,
                    }
                    output.write(json.dumps(result, ensure_ascii=False) + "\n")
                    output.flush()
                    continue
                connection_id = connection_map[lookup_key]

            print(
                f"[{index}/{len(selected)}] Q{row['number']} "
                f"(conn={connection_id}): {row['query'][:80]}",
                flush=True,
            )
            try:
                result = run_question(
                    args.base_url,
                    token,
                    connection_id,
                    row,
                    args.mode,
                    args.timeout,
                    args.max_resumes,
                    sql_only=args.sql_only,
                )
            except Exception as exc:
                result = {
                    **row,
                    "evaluation_mode": args.mode,
                    "status": "runner_error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "grounded_tables": [],
                    "ranked_grounded_tables": [],
                    "generated_sql": "",
                    "elapsed_s": None,
                    "first_event_s": None,
                }
            output.write(json.dumps(result, ensure_ascii=False) + "\n")
            output.flush()
    return 0


def _collect(value: Any, result: dict[str, Any]) -> None:
    if isinstance(value, dict):
        if value.get("grounded_tables") and not result["grounded_tables"]:
            result["grounded_tables"] = value["grounded_tables"]
        ranked = value.get("ranked_grounded_tables") or value.get("committed_tables")
        if ranked and not result["ranked_grounded_tables"]:
            result["ranked_grounded_tables"] = ranked
        sql = value.get("generated_sql") or value.get("sql_query")
        if sql and not result["generated_sql"]:
            result["generated_sql"] = sql
        if value.get("join_conditions") and not result.get("join_conditions"):
            result["join_conditions"] = value["join_conditions"]
        event_type = value.get("type")
        if event_type == "interrupt_request":
            result["interrupt"] = value
        elif event_type == "error":
            result["error"] = value.get("message") or json.dumps(value)
        elif event_type in {"complete", "final_answer"}:
            result["complete"] = True
        for nested in value.values():
            _collect(nested, result)
    elif isinstance(value, list):
        for nested in value:
            _collect(nested, result)


def _merge_turn(aggregate: dict[str, Any], turn: dict[str, Any]) -> None:
    for key in ("grounded_tables", "ranked_grounded_tables", "generated_sql", "join_conditions", "error"):
        if turn.get(key):
            aggregate[key] = turn[key]
    if aggregate["first_event_s"] is None and turn.get("first_event_s") is not None:
        aggregate["first_event_s"] = turn["first_event_s"]
    aggregate["event_timings"].extend(turn.get("event_timings") or [])


def _oracle_answer(interrupt: dict[str, Any], correct_sql: str) -> Any:
    interrupt_type = _interrupt_type(interrupt)
    payload = interrupt.get("payload") or {}
    if interrupt_type in {"plan_preview", "plan_approval"}:
        return {"approved": True}
    options = payload.get("options") or interrupt.get("options") or []
    expected_tables = _table_names(correct_sql)
    for option in options:
        if str(option).lower() in expected_tables:
            return str(option)
    return f"For this oracle-assisted evaluation, follow the expected calculation: {correct_sql}"


def _interrupt_type(interrupt: dict[str, Any]) -> str:
    return str(
        interrupt.get("interrupt_type")
        or (interrupt.get("payload") or {}).get("type")
        or ""
    )


def _table_names(sql: str) -> set[str]:
    import re
    return {
        name.lower()
        for name in re.findall(r"\b(?:FROM|JOIN)\s+[`\"\[]?([A-Za-z0-9_]+)", sql, re.I)
    }


def _headers(token: str, *, json_content: bool = False, sse: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if json_content:
        headers["Content-Type"] = "application/json"
    if sse:
        headers["Accept"] = "text/event-stream"
        headers["Cache-Control"] = "no-cache"
    return headers


def _key(value: str | None) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", (value or "").lower()).strip("_")


def _first(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _completed_numbers(path: Path) -> set[str]:
    if not path.exists():
        return set()
    completed: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            completed.add(str(json.loads(line).get("number") or ""))
        except (json.JSONDecodeError, AttributeError):
            continue
    return completed


if __name__ == "__main__":
    raise SystemExit(main())
