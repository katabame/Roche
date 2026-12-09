#!/usr/bin/env bash
# Roche wake hook for Muse's hook runtime. Register it every 5 seconds,
# delivered to a dedicated worker chat (SETUP.md, step 5).
#
# Each run calls `roche hook-tick`, which (with no model and no tokens):
#   - gateway mode: restarts the daemon if it is gone (with a backoff);
#   - rest mode: polls Discord every rest_poll_interval seconds;
#   - hands out the open triggers no worker owns yet.
# It wakes the worker only when there is something to answer or an alert,
# and stays silent otherwise.
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"

PKG_DIR="${ROCHE_DIR:-$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)}"
ERR_DIR="${ROCHE_HOME:-$HOME/.roche}"
mkdir -p "$ERR_DIR"

args=(hook-tick)
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
    args+=(--dry)
fi

if ! out="$("$PKG_DIR/bin/roche" "${args[@]}" 2>"$ERR_DIR/hook.err")"; then
    err="$(tail -c 300 "$ERR_DIR/hook.err" | tr '\n"\\' '   ')"
    log "roche_hook_failed" "{\"error\": \"$err\"}"
    silent "roche hook-tick failed; staying silent this round" '{}'
fi

if [ -z "$out" ]; then
    silent "no new Discord triggers" '{}'
fi

# Split without a pipe: `printf | head` can die of SIGPIPE on a large
# payload, and pipefail would then fail the whole hook.
title="${out%%$'\n'*}"
payload=""
if [[ "$out" == *$'\n'* ]]; then
    payload="${out#*$'\n'}"
fi
wake "$title" "$payload"
