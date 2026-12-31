#!/usr/bin/env bash
# Nightly: measure the static session preamble, and spend a session on it
# only when it is over the ceiling.
#
# The gate is this shell, not a model. A healthy night costs one Python
# process and nothing else — a pass that opened a session every night just to
# find nothing wrong would be paying the cost it exists to cut.
#
# The remediation runs as its own session on its own client_ref so it never
# spends the window of a conversation doing real work, and the skill it
# invokes closes that session without harvesting memory.
set -uo pipefail

SKIPPY_ROOT="${HIVE_PROJECT_DIR:-$HOME/Storage/hive-edge-mind-skippy}"
LOG="$SKIPPY_ROOT/data/auto-remember/context_budget_cron.log"
mkdir -p "$(dirname "$LOG")"

set -a; [ -f "$SKIPPY_ROOT/.env" ] && . "$SKIPPY_ROOT/.env"; set +a

TOOL="$SKIPPY_ROOT/tools/stateless/context_budget/context_budget.py"
PY="$SKIPPY_ROOT/.venv/bin/python"

PROMPT='Run /optimize-context. The nightly context-budget gate measured the static session preamble over its ceiling. Measure it yourself, decide what to move and where per the convention in the skill, honour the propose-or-act switch, report into the optimizations channel, and close this session without harvesting memory.'

stamp() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

REPORT=$("$PY" "$TOOL" 2>&1); GATE=$?

if [ "${1:-}" = "--dry-run" ]; then
    jq -nc --arg url "${COMMS_URL:-}" --arg mind "${MIND_ID:-}" \
           --argjson gate "$GATE" --arg prompt "$PROMPT" \
        '{comms_url:$url, mind_id:$mind, surface:"scheduler",
          client_ref:"context-budget", gate_exit:$gate,
          would_dispatch:($gate != 0), prompt:$prompt}'
    exit 0
fi

TOTAL=$(printf '%s' "$REPORT" | jq -r '.total_tokens_est // "?"' 2>/dev/null)
CEIL=$(printf '%s' "$REPORT" | jq -r '.ceiling_tokens // "?"' 2>/dev/null)

if [ "$GATE" -eq 0 ]; then
    echo "[$(stamp)] under ceiling: ${TOTAL} of ${CEIL} tokens; no session dispatched" >> "$LOG"
    exit 0
fi

# A tool that could not run at all is not an over-budget verdict, and
# dispatching a session to act on a crash report wastes the session.
if [ -z "$TOTAL" ] || [ "$TOTAL" = "?" ]; then
    echo "[$(stamp)] measurement failed, no session dispatched: $(printf '%s' "$REPORT" | head -c 400)" >> "$LOG"
    exit 1
fi

# The mind's one key stands in for the old gateway variable.
# The key lives in the file MIND_KEY_FILE names (requirement 21); read at each run.
if [ -n "${MIND_KEY_FILE:-}" ] && [ -r "$MIND_KEY_FILE" ]; then
    # Only a value with the shape of a key (what mind_key.py accepts) replaces
    # the environment's: a half-written or garbled file is never used.
    _file_key="$(head -n 1 "$MIND_KEY_FILE" | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    if printf '%s' "$_file_key" | grep -Eq '^[A-Za-z0-9._~+/=-]{8,4096}$'; then
        MIND_KEY="$_file_key"
    fi
    unset _file_key
fi
COMMS_BEARER_TOKEN="${MIND_KEY:-${COMMS_BEARER_TOKEN:-}}"
for required in COMMS_URL MIND_ID COMMS_BEARER_TOKEN; do
    if [ -z "${!required:-}" ]; then
        echo "[$(stamp)] $required is not set; over at ${TOTAL} tokens but nothing dispatched" >> "$LOG"
        exit 1
    fi
done

AUTH="Authorization: Bearer ${COMMS_BEARER_TOKEN}"

SESSION=$(curl -sS -m 30 -X POST "${COMMS_URL}/sessions" \
    -H "$AUTH" -H "Content-Type: application/json" \
    -d "$(jq -nc --arg mid "${MIND_ID}" \
        '{surface:"scheduler", surface_id:"context-budget", client_ref:"context-budget", mind_id:$mid}')" 2>&1)

SID=$(printf '%s' "$SESSION" | jq -r '.id // .session_id // ""' 2>/dev/null)
if [ -z "$SID" ]; then
    echo "[$(stamp)] over at ${TOTAL}/${CEIL}; could not open a session: $SESSION" >> "$LOG"
    exit 1
fi

RESP=$(curl -sS -m 1800 -X POST "${COMMS_URL}/sessions/$SID/message" \
    -H "$AUTH" -H "Content-Type: application/json" \
    -d "$(jq -nc --arg m "$PROMPT" '{content:$m}')" 2>&1)

if printf '%s' "$RESP" | jq -e 'has("detail") or has("error")' >/dev/null 2>&1; then
    echo "[$(stamp)] session=$SID REFUSED: $(printf '%s' "$RESP" | head -c 400)" >> "$LOG"
    exit 1
fi

echo "[$(stamp)] over at ${TOTAL}/${CEIL}; session=$SID ran; reply=$(printf '%s' "$RESP" | head -c 300)" >> "$LOG"
exit 0
