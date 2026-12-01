#!/bin/sh
# Redis cache effectiveness stats. POSIX-compliant — runs with sh / dash / bash.
#
# Usage:
#   ./redis-cache-stats.sh                      # read agent_logs.txt next to backend/ (works inside container)
#   ./redis-cache-stats.sh --file <path>        # read a specific log file
#   ./redis-cache-stats.sh --container <name>   # use `docker logs <name>` (requires docker host access)
#   ./redis-cache-stats.sh --container <name> --since 24h
#
# Counts grep-friendly tags emitted by:
#   services/query_memory_cache.py        ([qcache:*])
#   services/suggested_questions.py       ([suggest:*])
#   routers/ai_engine.py                  ([followup:served])

set -e

MODE="file"
FILE=""
CONTAINER=""
SINCE="24h"

while [ $# -gt 0 ]; do
  case "$1" in
    --file)       MODE="file";      FILE="$2";      shift 2 ;;
    --container)  MODE="container"; CONTAINER="$2"; shift 2 ;;
    --since)      SINCE="$2";       shift 2 ;;
    -h|--help)    sed -n '1,15p' "$0"; exit 0 ;;
    *)            echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

# Default file path: agent_logs.txt sits one level above this script (backend/).
if [ "$MODE" = "file" ] && [ -z "$FILE" ]; then
  SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
  FILE="$SCRIPT_DIR/../agent_logs.txt"
fi

if [ "$MODE" = "file" ]; then
  if [ ! -f "$FILE" ]; then
    echo "Log file not found: $FILE" >&2
    echo "Hint: pass --container <name> if running on the docker host instead." >&2
    exit 1
  fi
  LABEL="$FILE"
  LOGS=$(cat "$FILE")
else
  if ! command -v docker >/dev/null 2>&1; then
    echo "docker CLI not available — use --file <path> instead." >&2
    exit 1
  fi
  LABEL="$CONTAINER (last $SINCE)"
  LOGS=$(docker logs --since "$SINCE" "$CONTAINER" 2>&1)
fi

count() {
  printf '%s\n' "$LOGS" | grep -cE "$1" || true
}

# Sanity: did the cache function get entered at all?
qenter=$(count '\[qcache:enter\]')

# Playground cache (qcache)
qhit_l1=$(count '\[qcache:hit:L1\]')
qhit_l2=$(count '\[qcache:hit:L2\]')
qmiss=$(count   '\[qcache:miss\]')
qskip=$(count   '\[qcache:skip\]')
qstore=$(count  '\[qcache:store\]')
qevict=$(count  '\[qcache:evict\]')
qexec=$(count   '\[qcache:exec\]')
qexec_fail=$(count '\[qcache:exec:fail\]')
qserved=$(count '\[qcache:served\]')
qhit=$((qhit_l1 + qhit_l2))
qtotal=$((qhit + qmiss + qskip))

# Suggestions
shit_cache=$(count '\[suggest:hit:cache\]')
shit_rule=$(count  '\[suggest:hit:rule-engine\]')
smiss=$(count      '\[suggest:miss\]')
sskip=$(count      '\[suggest:skip\]')
shit=$((shit_cache + shit_rule))
stotal=$((shit + smiss + sskip))

# Follow-up wiring summary
fserved=$(count '\[followup:served\]')
fsrc_rule=$(printf '%s\n' "$LOGS" | grep -c "source=rule_engine" || true)
fsrc_llm=$(printf  '%s\n' "$LOGS" | grep -c "source=llm_fallback" || true)
fsrc_none=$(printf '%s\n' "$LOGS" | grep -c "source=none" || true)

pct() {
  awk -v a="$1" -v b="$2" 'BEGIN{ if(b<=0){print "  -"} else {printf "%5.1f%%", a*100/b}}'
}

echo "=== Cache stats — $LABEL ==="
echo
echo "Sanity"
echo "  qcache function entered   : $qenter   <- if 0, hook never ran"
echo
echo "Playground 'add to memory' cache (qcache)"
echo "  Total chat lookups        : $qtotal"
echo "  Hits                      : $qhit  (L1=$qhit_l1, L2=$qhit_l2)   $(pct $qhit $qtotal)"
echo "  Misses (fell through)     : $qmiss                              $(pct $qmiss $qtotal)"
echo "  Skips (no perm/no company): $qskip                              $(pct $qskip $qtotal)"
echo "  SQL re-executed on hit    : $qexec   (failures=$qexec_fail)"
echo "  Cached payloads streamed  : $qserved"
echo "  New entries warmed        : $qstore"
echo "  LRU evictions             : $qevict"
echo
echo "Suggested follow-ups (suggest)"
echo "  Total suggestion lookups  : $stotal"
echo "  Hits                      : $shit   (cache=$shit_cache, rules=$shit_rule)   $(pct $shit $stotal)"
echo "  Misses (rule engine)      : $smiss                              $(pct $smiss $stotal)"
echo "  Skips                     : $sskip"
echo
echo "Per-chat outcome ([followup:served])"
echo "  Total chats with chart    : $fserved"
echo "  Served by rule engine     : $fsrc_rule                          $(pct $fsrc_rule $fserved)"
echo "  Fell back to LLM          : $fsrc_llm                           $(pct $fsrc_llm $fserved)"
echo "  No suggestions emitted    : $fsrc_none                          $(pct $fsrc_none $fserved)"
