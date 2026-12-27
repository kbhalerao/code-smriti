#!/bin/sh
# Caps /var/log/nginx/llm-bodies.log. Mounted into /docker-entrypoint.d, so the
# nginx image runs it at container start; it leaves a loop behind and returns.
#
# At MAX_MB the log is copied to llm-bodies.log.1 (replacing the last one) and
# emptied in place. nginx opens it in append mode, so it carries on from zero
# with no reload. Lines written during the copy can be lost. Both files together
# stay near 2 x MAX_MB.
#
# The image has no logrotate, and its crond is not running.
LOG=${LLM_LOG:-/var/log/nginx/llm-bodies.log}
MAX_MB=${LLM_LOG_MAX_MB:-500}
EVERY=${LLM_LOG_CHECK_SECS:-30}

(
    while sleep "$EVERY"; do
        size=$(stat -c %s "$LOG" 2>/dev/null) || continue
        [ "$size" -ge $((MAX_MB * 1024 * 1024)) ] || continue
        # Empty the log even if the copy fails: a full disk is the worse outcome.
        cp "$LOG" "$LOG.1" || echo "cap-llm-log: copy failed; emptying the log anyway" >&2
        : > "$LOG"
        echo "cap-llm-log: rotated llm-bodies.log at $((size / 1048576)) MB"
    done
) &
