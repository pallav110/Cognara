#!/usr/bin/env bash
set -euo pipefail

: "${NLSQL_EVAL_CSV:?Set NLSQL_EVAL_CSV to the golden CSV path}"
: "${NLSQL_EVAL_CONNECTION_ID:?Set NLSQL_EVAL_CONNECTION_ID}"
: "${NLSQL_EVAL_TOKEN:?Set NLSQL_EVAL_TOKEN for the dedicated evaluation user}"

NLSQL_BASE_URL="${NLSQL_BASE_URL:-http://127.0.0.1:8002}"
NLSQL_EVAL_MODE="${NLSQL_EVAL_MODE:-autonomous}"
NLSQL_EVAL_RESULTS_DIR="${NLSQL_EVAL_RESULTS_DIR:-../evaluation_evidence/nlsql_runs}"
RUN_ID="${NLSQL_EVAL_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
JSONL_PATH="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}.jsonl"
REPORT_PATH="${NLSQL_EVAL_RESULTS_DIR}/${RUN_ID}.json"

mkdir -p "${NLSQL_EVAL_RESULTS_DIR}"

PYTHONPATH=backend python backend/evaluations/run_stream_evaluation.py \
  --csv "${NLSQL_EVAL_CSV}" \
  --output "${JSONL_PATH}" \
  --base-url "${NLSQL_BASE_URL}" \
  --connection-id "${NLSQL_EVAL_CONNECTION_ID}" \
  --mode "${NLSQL_EVAL_MODE}"

score_args=(
  "${JSONL_PATH}"
  --output "${REPORT_PATH}"
  --dialect "${NLSQL_EVAL_DIALECT:-mysql}"
)
if [[ -n "${NLSQL_EVAL_BASELINE:-}" ]]; then
  score_args+=(--baseline "${NLSQL_EVAL_BASELINE}")
fi

PYTHONPATH=backend python backend/evaluations/score_nlsql_evaluation.py "${score_args[@]}"

printf 'Evaluation JSONL: %s\nEvaluation report: %s\n' "${JSONL_PATH}" "${REPORT_PATH}"
