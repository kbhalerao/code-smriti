#!/bin/bash
# Wrapper script for scheduled incremental ingestion
# Called by launchd (com.codesmriti.incremental)
#
# Every step runs under a hard wall-clock timeout. This is not belt-and-braces:
# launchd will not start a second instance of a StartCalendarInterval job while
# the previous one is still alive, so a single wedged run silently suppresses
# every subsequent day's run — and `launchctl list` keeps reporting the last
# *completed* exit code, so the job still looks healthy. On 2026-07-24 the
# ingestion python wedged inside interpreter startup and cost four days of runs
# before anyone noticed. Bounding each step guarantees the schedule recovers.

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Logging - append to log file
LOG_FILE="$SCRIPT_DIR/logs/launchd.out.log"
mkdir -p "$SCRIPT_DIR/logs"
echo "=== $(date) Starting incremental ingestion ===" >> "$LOG_FILE"

# Essential environment for launchd
export HOME="${HOME:-$(eval echo ~$(whoami))}"
export USER="${USER:-$(whoami)}"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export LANG="en_US.UTF-8"

# Load environment variables from .env
if [[ -f .env ]]; then
    set -a
    source .env
    set +a
fi

# After .env, which can set LOG_MAX_BYTES and LOG_KEEP.
source "$SCRIPT_DIR/_logrotate.sh"
rotate_log "$LOG_FILE"

# Python non-interactive mode
export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export PYTHONHOME=""
export PYTHONSTARTUP=""

# Disable MPS (Metal) to avoid GPU hangs in background processes
export PYTORCH_MPS_HIGH_WATERMARK_RATIO=0.0
export PYTORCH_ENABLE_MPS_FALLBACK=1
export CUDA_VISIBLE_DEVICES=""
export TOKENIZERS_PARALLELISM=false

# Step timeouts (seconds). Ingestion legitimately runs long — the slowest
# observed full pass was ~6h45m — so the cap only has to beat the 24h gap to the
# next scheduled run, not the typical runtime. Override in .env if needed.
INGEST_TIMEOUT_SECS="${INGEST_TIMEOUT_SECS:-36000}"   # 10h
KPI_TIMEOUT_SECS="${KPI_TIMEOUT_SECS:-900}"           # 15m
SIZE_TIMEOUT_SECS="${SIZE_TIMEOUT_SECS:-3600}"         # 1h; billing commit-size retry sweep
DIGEST_TIMEOUT_SECS="${DIGEST_TIMEOUT_SECS:-1800}"    # 30m
REPLAY_TIMEOUT_SECS="${REPLAY_TIMEOUT_SECS:-3600}"    # 1h; automatic dead-letter replay
ALERT_TIMEOUT_SECS="${ALERT_TIMEOUT_SECS:-120}"       # 2m, per attempt

# The alert path gets more than one shot, because it is used at the exact
# moment the box is least able to answer. See deliver_cos_alert below.
ALERT_ATTEMPTS="${ALERT_ATTEMPTS:-3}"
# Space-separated in the environment so .env can retune it like the rest;
# the last value repeats if ALERT_ATTEMPTS is raised beyond the list.
ALERT_BACKOFF_SECS=( ${ALERT_BACKOFF_SECS:-60 300} )   # before attempts 2 and 3
ALERT_SPOOL_MAX="${ALERT_SPOOL_MAX:-20}"

# Which stage to run. Set RUN_STAGE=report and this becomes the daily reporting
# job: KPI, digest and the dead-letter notice, with no ingestion. That is what
# com.codesmriti.daily calls, because under a five-minute tick those three are
# the only things left that are genuinely daily — the corpus is kept current by
# run_tick.sh now.
#
# An env var rather than an argument: "$@" is forwarded to incremental_v4.py, so
# a positional would be passed through to it.
RUN_STAGE="${RUN_STAGE:-full}"

# Exit code used to signal "killed by the watchdog", matching GNU timeout(1).
TIMEOUT_RC=124

# incremental_v4.py exits 2 when it cannot take the run lock because another
# ingestion is already live (v4/incremental/runner.py raises LockError). That is
# the lock doing its job, not a failure: a long manual run legitimately overlaps
# the schedule. Treated as a clean skip so it neither pages anyone nor refreshes
# the dashboard and digest off a run that never happened.
LOCK_BUSY_RC=2

# The cos CLI lives in ~/.local/bin, which is not on the minimal PATH launchd
# hands us, so it has to be added explicitly. Resolved once, up front, so a
# missing CLI is reported rather than discovered mid-failure.
export PATH="$PATH:$HOME/.local/bin"
COS_BIN="$(command -v cos || true)"
COS_DIGEST_PROJECT_ID="${COS_DIGEST_PROJECT_ID:-7e3aaaab-5b4c-43d9-ac52-2bcb88c8bd49}"

# Alerts that could not be delivered are written here for the next run to send.
ALERT_SPOOL_DIR="$SCRIPT_DIR/logs/alert-spool"

# One attempt at handing a note to cos, bounded by the watchdog like every other
# step: an alert that hangs would recreate exactly the failure it exists to
# report.
_cos_post() {
    local content=$1
    run_with_timeout "$ALERT_TIMEOUT_SECS" alert \
        "$COS_BIN" doc create "$content" \
            --type note \
            --status inbox \
            --priority high \
            --tag updates \
            --tag alert \
            --project "$COS_DIGEST_PROJECT_ID"
}

# Write an undelivered alert to the spool, oldest-first by filename.
spool_alert() {
    local content=$1
    mkdir -p "$ALERT_SPOOL_DIR"
    local path="$ALERT_SPOOL_DIR/alert-$(date '+%Y%m%d-%H%M%S')-$$.md"
    printf '%s\n' "$content" > "$path"
    echo "Spooled undelivered alert: $path" >> "$LOG_FILE"
    prune_alert_spool
}

# Bound the spool. If cos has been unreachable for weeks the oldest notices are
# redundant with the newest, and draining a hundred of them at the head of a run
# would be its own outage. Filenames are timestamped, so lexicographic order is
# chronological order.
prune_alert_spool() {
    local files=("$ALERT_SPOOL_DIR"/alert-*.md)
    [[ -e "${files[0]}" ]] || return 0
    local excess=$(( ${#files[@]} - ALERT_SPOOL_MAX ))
    (( excess > 0 )) || return 0
    echo "Pruning $excess alert(s) over the $ALERT_SPOOL_MAX spool cap." >> "$LOG_FILE"
    rm -f "${files[@]:0:excess}"
    return 0
}

# Deliver anything a previous run could not. Called before ingestion starts,
# which is the quietest the box gets and so the point at which cos is most
# likely to answer — the opposite of the conditions that caused the spooling.
drain_alert_spool() {
    [[ -d "$ALERT_SPOOL_DIR" && -n "$COS_BIN" ]] || return 0

    local path rc
    set +e
    for path in "$ALERT_SPOOL_DIR"/alert-*.md; do
        [[ -e "$path" ]] || continue
        echo "Delivering spooled alert $path..." >> "$LOG_FILE"
        _cos_post "$(printf '_Delayed delivery — this alert could not be posted when it fired._\n\n%s' "$(cat "$path")")"
        rc=$?
        if (( rc == 0 )); then
            rm -f "$path"
        else
            # Stop on the first failure: cos is still unreachable, the rest will
            # fail identically, and each one burns a full watchdog budget before
            # the run that actually matters has started.
            echo "Spooled alert still undeliverable (exit $rc); leaving it for the next run." >> "$LOG_FILE"
            break
        fi
    done
    set -e
    return 0
}

# Hand one alert body to cos, retrying and then spooling rather than dropping it.
#
# On 2026-08-21 a 10h ingestion timeout went completely unreported: the single
# attempt this used to make died on its own 120s watchdog. `cos doc create`
# embeds the note for vector search, and the alert fires immediately after the
# ingestion tree is SIGTERMed, while its abandoned chunker requests are still
# draining off the GPU. The identical call takes ~1s on an idle box. So the
# failure mode is contention at precisely the moment this path is used, and one
# attempt on a fixed budget cannot survive it — an alerter that only reports
# outages which left the machine healthy is not an alerter.
deliver_cos_alert() {
    local content=$1

    if [[ -z "$COS_BIN" ]]; then
        echo "cos CLI not found on PATH; spooling failure alert." >> "$LOG_FILE"
        spool_alert "$content"
        return 0
    fi

    local attempt rc=1 backoff
    set +e
    for (( attempt = 1; attempt <= ALERT_ATTEMPTS; attempt++ )); do
        if (( attempt > 1 )); then
            # Back off rather than retry straight away: what we are competing
            # with is the dying run's own GPU work, and that needs wall-clock to
            # clear, not another request on top of it.
            backoff=${ALERT_BACKOFF_SECS[$(( attempt - 2 ))]:-300}
            echo "Retrying cos alert in ${backoff}s (attempt $attempt/$ALERT_ATTEMPTS)..." >> "$LOG_FILE"
            sleep "$backoff"
        fi
        echo "Posting failure alert to cos (attempt $attempt/$ALERT_ATTEMPTS)..." >> "$LOG_FILE"
        _cos_post "$content"
        rc=$?
        (( rc == 0 )) && break
        echo "cos alert attempt $attempt failed (exit $rc)." >> "$LOG_FILE"
    done
    set -e

    if (( rc != 0 )); then
        echo "Failure alert did not post after $ALERT_ATTEMPTS attempts; spooling for the next run." >> "$LOG_FILE"
        spool_alert "$content"
    fi
    return 0
}

# Post a high-priority failure note to the Chief of Staff inbox via the cos CLI,
# which owns the endpoint, schema and its own credentials (~/.config/cos/env) —
# so this script never hand-rolls a payload or carries a second copy of the
# token. cos runs on its own uv tool interpreter, independent of this repo's
# venv, so a broken ingestion venv does not take the alert path down with it.
post_cos_alert() {
    local reason=$1 detail=$2

    local content
    content="# ⚠️ Ingestion run failed — $(date '+%Y-%m-%d %H:%M %Z')

**${reason}**

${detail}

Host: $(hostname -s)
Log: \`services/ingestion-worker/logs/launchd.out.log\`

_The schedule has been released — the next run will start on time._"

    deliver_cos_alert "$content"
}

# Run a command with a hard wall-clock timeout, appending its output to LOG_FILE.
# macOS ships no timeout(1) and coreutils is not a dependency here, so this is
# done with a watchdog subshell.
#
# Returns the command's exit code, or $TIMEOUT_RC if the watchdog had to kill it.
# Set RUN_OUTPUT_FILE before a call to capture that command's output instead of
# appending it to the run log. Used by the dead-letter check, which needs to read
# what the command printed rather than just log it.
run_with_timeout() {
    local limit=$1 label=$2
    shift 2
    local out="${RUN_OUTPUT_FILE:-$LOG_FILE}"

    # A capture is a fresh capture. The run log is cumulative and must be
    # appended to, but a caller reading back what a command printed wants only
    # THIS invocation — appending silently accumulated every previous run's
    # output, which made the dead-letter fingerprint change on every run and
    # re-alert nightly even when nothing had.
    if [[ -n "${RUN_OUTPUT_FILE:-}" ]]; then
        : > "$out"
    fi

    # The watchdog runs in a subshell and so cannot set a variable in this
    # scope; it reports "I fired" by writing to this file. Created up front via
    # mktemp (empty == did not fire) so the watchdog only ever writes to a file
    # that already exists and is known writable — if the marker write failed we
    # would misreport a timeout as an ordinary signal exit.
    local marker
    marker="$(mktemp "${TMPDIR:-/tmp}/codesmriti-timeout-${label}.XXXXXX")"

    # Monitor mode puts each background job in its own process group, so the
    # watchdog can signal the whole tree (python + any subprocesses) rather than
    # just the direct child. Orphaned grandchildren would otherwise re-parent to
    # launchd and keep the job looking alive — the exact trap we're escaping.
    set -m
    "$@" >> "$out" 2>&1 &
    local child=$!
    set +m

    (
        local waited=0
        while (( waited < limit )); do
            kill -0 "$child" 2>/dev/null || exit 0
            sleep 10
            waited=$(( waited + 10 ))
        done
        kill -0 "$child" 2>/dev/null || exit 0
        echo fired > "$marker"
        echo "=== TIMEOUT: $label exceeded ${limit}s; terminating pid $child ===" >> "$LOG_FILE"
        kill -TERM -"$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null
        sleep 30
        kill -KILL -"$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null
    ) &
    local watchdog=$!

    local rc=0
    wait "$child" || rc=$?

    kill -KILL "$watchdog" 2>/dev/null || true
    wait "$watchdog" 2>/dev/null || true

    if [[ -s "$marker" ]]; then
        rm -f "$marker"
        return $TIMEOUT_RC
    fi
    rm -f "$marker"
    return $rc
}

# --- Deferred alerts -------------------------------------------------------
# Anything a previous run could not deliver goes out now, before ingestion
# takes the GPU. This is what stops a failed alert from being a lost alert.
drain_alert_spool

PYTHON="$SCRIPT_DIR/.venv/bin/python"
echo "Using: $PYTHON" >> "$LOG_FILE"

# --- Ingestion -------------------------------------------------------------
EXIT_CODE=0
if [[ "$RUN_STAGE" == "report" ]]; then
    echo "Reporting stage only — ingestion is run by the tick." >> "$LOG_FILE"
else
    set +e
    run_with_timeout "$INGEST_TIMEOUT_SECS" ingest \
        "$PYTHON" -u "$SCRIPT_DIR/incremental_v4.py" "$@"
    EXIT_CODE=$?
    set -e
fi

if [[ $EXIT_CODE -eq $LOCK_BUSY_RC ]]; then
    echo "Another ingestion holds the run lock; skipping this scheduled run." >> "$LOG_FILE"
    echo "=== $(date) Skipped (lock held by a live run) ===" >> "$LOG_FILE"
    exit 0
elif [[ $EXIT_CODE -eq $TIMEOUT_RC ]]; then
    echo "Ingestion timed out after ${INGEST_TIMEOUT_SECS}s and was killed." >> "$LOG_FILE"
    post_cos_alert \
        "ingestion timed out after ${INGEST_TIMEOUT_SECS}s" \
        "The run was killed by the watchdog so it could not suppress tomorrow's scheduled run. No digest was posted for today because the ingestion never completed."
elif [[ $EXIT_CODE -ne 0 ]]; then
    echo "Ingestion failed (exit $EXIT_CODE)." >> "$LOG_FILE"
    post_cos_alert \
        "ingestion exited $EXIT_CODE" \
        "The ingestion step failed. No digest was posted for today because there is no fresh run to summarize."
fi

# --- Commit sizing retry sweep ----------------------------------------------
# The tick sizes commits as repos are ingested; this re-checks the lookback
# window of every allowlisted repo so a failed model call is retried even when
# the repo stays quiet. Report stage only, and fail-soft: it never moves
# EXIT_CODE, because a missed size is retried tomorrow.
if [[ "$RUN_STAGE" == "report" ]]; then
    echo "Sweeping unsized commits..." >> "$LOG_FILE"
    set +e
    run_with_timeout "$SIZE_TIMEOUT_SECS" size \
        "$PYTHON" -u "$SCRIPT_DIR/scripts/size_commits.py"
    SIZE_EXIT=$?
    set -e
    if [[ $SIZE_EXIT -ne 0 ]]; then
        echo "Commit sizing sweep exited $SIZE_EXIT; continuing." >> "$LOG_FILE"
    fi
fi

# --- Dead-letter replay ----------------------------------------------------
# Give every entry with attempts left another try before anything is reported.
# Most entries are not broken files: a plain re-run on 2026-11-09 recovered 13 of
# the first 19 replayed. Daily, so the attempts (DLQ_MAX_REPLAY_ATTEMPTS, default
# 3) are a day apart, and here rather than on the 5-minute drain because the
# replay is GPU work and the report stage is the quietest point of the day.
#
# Exit 2 means the drain held the ingestion lock: a clean skip, and tomorrow's
# run tries again. Nothing here alerts. The dead-letter check below reports
# whatever is still exhausted after the replay, which is what a person needs.
if [[ "$RUN_STAGE" == "report" ]]; then
    echo "Replaying dead-letter entries..." >> "$LOG_FILE"
    set +e
    run_with_timeout "$REPLAY_TIMEOUT_SECS" replay \
        "$PYTHON" -u "$SCRIPT_DIR/scripts/replay_dlq.py" --auto
    REPLAY_EXIT=$?
    set -e
    if [[ $REPLAY_EXIT -eq 2 ]]; then
        echo "Dead-letter replay skipped: an ingestion holds the lock." >> "$LOG_FILE"
    elif [[ $REPLAY_EXIT -ne 0 ]]; then
        echo "Dead-letter replay exited $REPLAY_EXIT; continuing." >> "$LOG_FILE"
    fi

    # One cos task per file whose replays are exhausted (usually too large to
    # index, so it has to be split), and drop entries whose file is gone. Filed
    # once per file; capped per run. See scripts/dlq_tasks.py.
    echo "Filing cos tasks for exhausted dead-letter entries..." >> "$LOG_FILE"
    set +e
    run_with_timeout 900 dlq-tasks \
        "$PYTHON" -u "$SCRIPT_DIR/scripts/dlq_tasks.py" --apply
    TASKS_EXIT=$?
    set -e
    if [[ $TASKS_EXIT -ne 0 ]]; then
        echo "Dead-letter task filing exited $TASKS_EXIT; continuing." >> "$LOG_FILE"
    fi
fi

# --- KPI dashboard ---------------------------------------------------------
# Only meaningful off a completed ingestion; regenerating after a failed run
# would refresh the page timestamp while the underlying data stayed stale.
if [[ $EXIT_CODE -eq 0 ]]; then
    echo "Regenerating KPI dashboard..." >> "$LOG_FILE"
    set +e
    run_with_timeout "$KPI_TIMEOUT_SECS" kpi \
        "$PYTHON" -u "$SCRIPT_DIR/scripts/generate_kpi.py"
    KPI_EXIT=$?
    set -e

    if [[ $KPI_EXIT -ne 0 ]]; then
        echo "KPI generation failed (exit $KPI_EXIT)" >> "$LOG_FILE"
        EXIT_CODE=$KPI_EXIT
        post_cos_alert \
            "KPI dashboard generation exited $KPI_EXIT" \
            "Ingestion succeeded but the KPI dashboard was not regenerated, so landing/kpi.html is stale."
    fi
else
    echo "Skipping KPI regeneration — ingestion did not succeed." >> "$LOG_FILE"
fi

# --- Daily digest ----------------------------------------------------------
# Also gated on a successful ingestion: the digest summarizes "the most recent
# ingestion_run doc", which after a failed run is yesterday's. Posting that
# would read as a fresh digest and mask the outage.
if [[ $EXIT_CODE -eq 0 ]]; then
    echo "Posting daily digest..." >> "$LOG_FILE"
    set +e
    run_with_timeout "$DIGEST_TIMEOUT_SECS" digest \
        "$PYTHON" -u "$SCRIPT_DIR/scripts/generate_daily_digest.py"
    DIGEST_EXIT=$?
    set -e
    if [[ $DIGEST_EXIT -ne 0 ]]; then
        # Fail-soft on the run's exit code, but say so out loud — a missing
        # digest is the symptom the user actually notices.
        echo "Daily digest step exited non-zero ($DIGEST_EXIT); continuing." >> "$LOG_FILE"
        post_cos_alert \
            "daily digest step exited $DIGEST_EXIT" \
            "Ingestion and KPI generation succeeded, but the digest could not be generated or posted."
    fi
else
    echo "Skipping daily digest — ingestion did not succeed." >> "$LOG_FILE"
fi

# --- Dead-letter queue -----------------------------------------------------
# Files that failed, did not recover from their in-task retry, and then failed
# every automatic replay above. `--dlq` exits 1 only for those exhausted
# entries; entries still being replayed are listed in its output on lines the
# fingerprint ignores, and never trigger the notice on their own.
#
# ONE aggregated note, never one per file: `cos doc create` embeds every note for
# vector search, and a hundred of them would be the same self-inflicted outage
# that cost the 2026-08-21 timeout its alert. The detail lives in the queue; the
# note just says to go and look.
#
# Only alerts when the set of entries CHANGES. A standing entry for a file that is
# genuinely broken should be reported once, not every night until someone fixes
# it — daily repetition is how an alert stops being read.
if [[ $EXIT_CODE -eq 0 ]]; then
    DLQ_OUT="$SCRIPT_DIR/logs/.dlq-latest.txt"
    DLQ_FINGERPRINT="$SCRIPT_DIR/logs/.dlq-fingerprint"

    set +e
    RUN_OUTPUT_FILE="$DLQ_OUT" run_with_timeout 120 dlq \
        "$PYTHON" -u "$SCRIPT_DIR/incremental_v4.py" --dlq
    DLQ_RC=$?
    set -e

    if [[ $DLQ_RC -eq 1 ]]; then
        # Exit 1 means "entries exist" (see incremental_v4.py --dlq).
        # Fingerprint the ENTRY IDENTITY lines only ("  [kind] repo file"),
        # sorted. Hashing the whole file would fold in timestamps and occurrence
        # counts, which move on every run, so a permanently broken file would
        # alert every night — the nagging this guard exists to prevent.
        NEW_PRINT="$(grep '^  \[' "$DLQ_OUT" | sort | shasum -a 256 | awk '{print $1}')"
        OLD_PRINT="$(cat "$DLQ_FINGERPRINT" 2>/dev/null || true)"
        if [[ "$NEW_PRINT" != "$OLD_PRINT" ]]; then
            echo "Dead-letter queue changed; posting notice." >> "$LOG_FILE"
            deliver_cos_alert "# ⚠️ Ingestion dead-letter queue — $(date '+%Y-%m-%d %H:%M %Z')

Files that failed and did **not** recover, including from their automatic
replays (one a day). They need a person.

\`\`\`
$(head -c 3000 "$DLQ_OUT")
\`\`\`

Inspect: \`cd services/ingestion-worker && ./.venv/bin/python incremental_v4.py --dlq\`

Host: $(hostname -s)"
            printf '%s' "$NEW_PRINT" > "$DLQ_FINGERPRINT"
        else
            echo "Dead-letter queue unchanged since the last notice; not re-alerting." >> "$LOG_FILE"
        fi
        cat "$DLQ_OUT" >> "$LOG_FILE"
    elif [[ $DLQ_RC -eq 0 ]]; then
        # Empty queue: forget the last fingerprint so a recurrence alerts again.
        rm -f "$DLQ_FINGERPRINT"
    else
        echo "Dead-letter check failed (exit $DLQ_RC); see $DLQ_OUT" >> "$LOG_FILE"
    fi
fi

echo "=== $(date) Finished with exit code $EXIT_CODE ===" >> "$LOG_FILE"
exit $EXIT_CODE
