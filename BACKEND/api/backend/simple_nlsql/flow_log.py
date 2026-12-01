"""Append-only request tracing for POST /simple-nl-sql/stream."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FLOW_LOG_PATH = BACKEND_ROOT / "simple-nlsql-flow-log.txt"

FLOW_LOG_PATH = Path(
    os.getenv("SIMPLE_NLSQL_FLOW_LOG_PATH", str(DEFAULT_FLOW_LOG_PATH))
).expanduser()

def _flow_log_enabled_from_env() -> bool:
    return os.getenv("SIMPLE_NLSQL_FLOW_LOG", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


_FLOW_LOG_ENABLED = _flow_log_enabled_from_env()

_WRITE_LOCK = threading.Lock()

_GRAPH_NODES = frozenset(
    {
        "phase1_breakdown",
        "mini_explainer",
        "meta_agent",
        "explorer_pipeline",
        "snapshot_pin",
        "explorer",
        "bridge_sql",
        "sql_from_evidence",
        "validator",
        "executer",
        "reflector",
        "synthesiser",
        "explainer",
        "run_node",
    }
)

_STATE_LOG_KEYS = (
    "query",
    "structured_intent",
    "intent_classification",
    "intent_refresh_complete",
    "mini_explainer_pending_clarification",
    "mini_explainer_pending_intent_clarification",
    "follow_up_type",
    "snapshot_id",
    "explorer_outcome",
    "explorer_rerun",
    "schema_explorer_blocked",
    "schema_explorer_blocked_message",
    "grounded_tables",
    "generated_sql",
    "sql_pack",
    "sql_explanation",
    "sql_retry_count",
    "validation_passed",
    "validation_errors",
    "join_guardrail_blocked",
    "execution_error",
    "reflection_decision",
    "reflection_feedback",
    "response_mode",
    "response_type",
    "final_response",
    "chart_spec",
)


def flow_log_enabled() -> bool:
    return _FLOW_LOG_ENABLED


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _safe_json(obj: Any, *, max_chars: int = 16000) -> str:
    try:
        text = json.dumps(obj, indent=2, default=str, ensure_ascii=False)
    except Exception:
        text = repr(obj)
    if len(text) > max_chars:
        return text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars]"
    return text


def _write_block(lines: list[str]) -> None:
    if not _FLOW_LOG_ENABLED:
        return
    payload = "\n".join(lines)
    if not payload.endswith("\n"):
        payload += "\n"
    with _WRITE_LOCK:
        FLOW_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with FLOW_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(payload)


def _summarize_explorer_result(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"raw": str(payload)[:500]}
    stats = payload.get("stats") or {}
    catalog = payload.get("observed_catalog") or {}
    return {
        "outcome": payload.get("outcome"),
        "snapshot_id": payload.get("snapshot_id"),
        "observed_tables": sorted(catalog.keys()) if isinstance(catalog, dict) else [],
        "relationships": len(payload.get("relationships") or []),
        "rejected_paths": len(payload.get("rejected_paths") or []),
        "stats": stats,
        "clarification": payload.get("clarification"),
        "error_message": payload.get("error_message"),
    }


def _summarize_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {"raw": str(state)[:500]}
    summary: dict[str, Any] = {}
    for key in _STATE_LOG_KEYS:
        if key not in state:
            continue
        value = state[key]
        if key == "schema_explorer_result":
            summary[key] = _summarize_explorer_result(value)
        elif key == "query_result" and isinstance(value, list):
            summary["query_result_rows"] = len(value)
            summary["query_result_preview"] = value[:3]
        elif key == "sql_pack" and isinstance(value, str):
            summary["sql_pack_chars"] = len(value)
            summary["sql_pack_preview"] = value[:2500]
        elif key == "generated_sql" and isinstance(value, str):
            summary[key] = value
        elif key == "final_response" and isinstance(value, str):
            summary[key] = value[:4000]
        else:
            summary[key] = value
    return summary


class FlowLogRun:
    """One traced /simple-nl-sql/stream request."""

    def __init__(
        self,
        *,
        query: str,
        connection_id: str | int,
        session_id: int,
        thread_id: str,
        company_code: str = "",
        effective_tables: list[str] | None = None,
        is_resume: bool = False,
    ) -> None:
        self.run_id = uuid4().hex[:12]
        self.started_at = time.monotonic()
        self._logged_chain_starts: set[str] = set()
        self._llm_buffers: dict[str, list[str]] = {}
        self._reasoning_buffers: dict[str, list[str]] = {}

        tables = list(effective_tables or [])
        lines = [
            "",
            "=" * 88,
            f"[{_utc_now()}] RUN START run_id={self.run_id}",
            "-" * 88,
            f"thread_id={thread_id}",
            f"session_id={session_id}",
            f"connection_id={connection_id}",
            f"company_code={company_code or ''}",
            f"is_resume={is_resume}",
            f"effective_tables={len(tables)}",
            f"query={query!r}",
        ]
        if tables:
            preview = tables[:40]
            lines.append(f"effective_tables_preview={preview}")
            if len(tables) > len(preview):
                lines.append(f"... +{len(tables) - len(preview)} more tables")
        _write_block(lines)

    def _append_reasoning(self, node: str, content: str) -> None:
        if not content:
            return
        key = node or "unknown"
        self._reasoning_buffers.setdefault(key, []).append(content)

    def _flush_reasoning(self, node: str, *, label: str | None = None) -> None:
        key = node or "unknown"
        parts = self._reasoning_buffers.pop(key, [])
        if not parts:
            return
        text = "".join(parts).strip()
        if not text:
            return
        title = label or f"REASONING ({key})"
        _write_block(
            [
                f"[{_utc_now()}] {title}",
                text[:20000],
            ]
        )

    def _flush_all_reasoning(self) -> None:
        for key in list(self._reasoning_buffers):
            self._flush_reasoning(key)

    def log_custom_event(self, name: str, payload: dict[str, Any]) -> None:
        if name == "reasoning_token":
            self._append_reasoning(
                str(payload.get("node") or "unknown"),
                str(payload.get("content") or ""),
            )
            return

        lines = [
            f"[{_utc_now()}] CUSTOM EVENT: {name}",
            _safe_json(payload, max_chars=12000),
        ]
        _write_block(lines)

        if name == "phase1_complete":
            self._flush_reasoning("phase1")
        elif name in {"schema_explorer_completed", "schema_explorer_blocked"}:
            self._flush_reasoning("explorer")

    def log_token(self, content: str) -> None:
        if not content:
            return
        _write_block(
            [
                f"[{_utc_now()}] TOKEN",
                content,
            ]
        )

    def handle_langgraph_event(self, event: dict[str, Any]) -> None:
        if not _FLOW_LOG_ENABLED:
            return

        etype = str(event.get("event") or "")
        name = str(event.get("name") or "")
        run_id = str(event.get("run_id") or "")
        meta = event.get("metadata") or {}
        data = event.get("data") or {}
        node = str(meta.get("langgraph_node") or name or "")

        if etype == "on_custom_event":
            payload = data if isinstance(data, dict) else {"raw": data}
            if name == "token":
                self.log_token(str(payload.get("content") or ""))
            else:
                self.log_custom_event(name, payload)
            return

        if etype == "on_chain_start" and node in _GRAPH_NODES:
            if run_id in self._logged_chain_starts:
                return
            self._logged_chain_starts.add(run_id)
            summary = _summarize_state(data.get("input"))
            _write_block(
                [
                    f"[{_utc_now()}] NODE START: {node} run_id={run_id}",
                    _safe_json(summary, max_chars=12000),
                ]
            )
            return

        if etype == "on_chain_end" and node in _GRAPH_NODES:
            if run_id and run_id not in self._logged_chain_starts:
                return
            if node == "phase1_breakdown":
                self._flush_reasoning("phase1")
            summary = _summarize_state(data.get("output"))
            _write_block(
                [
                    f"[{_utc_now()}] NODE END: {node} run_id={run_id}",
                    _safe_json(summary, max_chars=20000),
                ]
            )
            return

        if etype == "on_tool_start":
            tool_input = data.get("input")
            _write_block(
                [
                    f"[{_utc_now()}] TOOL START: {name}",
                    _safe_json(tool_input, max_chars=4000),
                ]
            )
            return

        if etype == "on_tool_end":
            tool_output = data.get("output")
            if hasattr(tool_output, "content"):
                tool_output = getattr(tool_output, "content", tool_output)
            _write_block(
                [
                    f"[{_utc_now()}] TOOL END: {name}",
                    _safe_json(tool_output, max_chars=8000),
                ]
            )
            return

        if etype == "on_chat_model_start":
            self._llm_buffers[run_id] = []
            model = (data.get("serialized") or {}).get("name") or name
            _write_block(
                [
                    f"[{_utc_now()}] LLM START: {model} run_id={run_id} node={node}",
                ]
            )
            return

        if etype == "on_chat_model_stream":
            chunk = data.get("chunk")
            text = ""
            if chunk is not None:
                content = getattr(chunk, "content", None)
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    text = "".join(
                        part.get("text", "") if isinstance(part, dict) else str(part)
                        for part in content
                    )
            if text:
                self._llm_buffers.setdefault(run_id, []).append(text)
            return

        if etype == "on_chat_model_end":
            buffered = "".join(self._llm_buffers.pop(run_id, []))
            if not buffered:
                return
            if "encrypted_content" in buffered:
                _write_block(
                    [
                        f"[{_utc_now()}] REASONING ({node or name})",
                        "[Model returned encrypted reasoning blocks — plain-text chain-of-thought is not available from the API.]",
                    ]
                )
                return
            label = "LLM OUTPUT"
            stripped = buffered.lstrip()
            if node == "phase1_breakdown" and stripped.startswith("{"):
                label = "STRUCTURED INTENT (phase1)"
            elif node in {"model", "explorer"} and not stripped.startswith("{"):
                label = f"EXPLORER AGENT ({node})"
            elif node == "sql_from_evidence" and stripped.startswith("{"):
                label = "SQL GENERATION (structured)"
            elif node in {"explainer", "synthesiser"}:
                label = f"RESPONSE DRAFT ({node})"
            _write_block(
                [
                    f"[{_utc_now()}] {label} run_id={run_id} node={node}",
                    buffered[:20000],
                ]
            )
            return

        if etype == "on_chain_error":
            _write_block(
                [
                    f"[{_utc_now()}] CHAIN ERROR: {node or name} run_id={run_id}",
                    _safe_json(data, max_chars=8000),
                ]
            )

    def finish(
        self,
        *,
        final_state: dict[str, Any] | None = None,
        error: str | None = None,
        interrupt: dict[str, Any] | None = None,
        generated_sql: str = "",
        final_response: str = "",
        explorer_outcome: str | None = None,
        rows_count: int = 0,
    ) -> None:
        self._flush_all_reasoning()
        elapsed_ms = int((time.monotonic() - self.started_at) * 1000)
        lines = [
            "-" * 88,
            f"[{_utc_now()}] RUN END run_id={self.run_id} elapsed_ms={elapsed_ms}",
        ]
        if error:
            lines.append(f"error={error}")
        if interrupt:
            lines.append("interrupt:")
            lines.append(_safe_json(interrupt, max_chars=4000))
        if explorer_outcome:
            lines.append(f"explorer_outcome={explorer_outcome}")
        if generated_sql:
            lines.append("generated_sql:")
            lines.append(generated_sql)
        lines.append(f"rows_count={rows_count}")
        if final_response:
            lines.append("final_response:")
            lines.append(final_response[:6000])
        if final_state:
            lines.append("final_state_summary:")
            lines.append(_safe_json(_summarize_state(final_state), max_chars=20000))
        lines.append("=" * 88)
        _write_block(lines)


def start_flow_log(**kwargs: Any) -> FlowLogRun | None:
    if not _FLOW_LOG_ENABLED:
        return None
    return FlowLogRun(**kwargs)
