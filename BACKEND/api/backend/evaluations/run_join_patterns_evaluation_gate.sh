#!/usr/bin/env bash
# End-to-end Maven join evaluation: stream (oracle clarifications) → table score → join score → P1/P3 KB trace.
set -euo pipefail

: "${NLSQL_EVAL_CSV:?Set NLSQL_EVAL_CSV to the golden CSV path}"
: "${NLSQL_EVAL_CONNECTION_ID:?Set NLSQL_EVAL_CONNECTION_ID}"
: "${NLSQL_EVAL_TOKEN:?Set NLSQL_EVAL_TOKEN for the evaluation user}"
: "${NLSQL_EVAL_KB_RUN_ID:?Set NLSQL_EVAL_KB_RUN_ID to the published KB pipeline run_id}"

NLSQL_BASE_URL="${NLSQL_BASE_URL:-http://127.0.0.1:8002}"
NLSQL_EVAL_MODE="${NLSQL_EVAL_MODE:-oracle}"
NLSQL_EVAL_RESULTS_DIR="${NLSQL_EVAL_RESULTS_DIR:-../evaluation_evidence/nlsql_runs}"
RUN_ID="${NLSQL_EVAL_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
JSONL_PATH="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}.jsonl"
TABLE_REPORT="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}.json"
JOIN_JSON="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}_joins.json"
JOIN_TEXT="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}_joins_eval.txt"
P1P3_DIR="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}_p1p3"

mkdir -p "${NLSQL_EVAL_RESULTS_DIR}"

PYTHONPATH=backend python backend/evaluations/join_patterns_e2e_eval.py \
  --csv "${NLSQL_EVAL_CSV}" \
  --run-id "${NLSQL_EVAL_KB_RUN_ID}" \
  --connection-id "${NLSQL_EVAL_CONNECTION_ID}" \
  --base-url "${NLSQL_BASE_URL}" \
  --mode "${NLSQL_EVAL_MODE}" \
  --output-dir "${NLSQL_EVAL_RESULTS_DIR}" \
  --run-stamp "${RUN_ID}"

printf 'Stream JSONL:     %s\n' "${JSONL_PATH}"
printf 'Table report:     %s\n' "${TABLE_REPORT}"
printf 'Join JSON:        %s\n' "${JOIN_JSON}"
printf 'Join text report: %s\n' "${JOIN_TEXT}"
printf 'P1/P3 trace:      %s/summary.md\n' "${P1P3_DIR}"
