#!/bin/bash
# ensure_stack.sh — bring the code-smriti host stack to a live state, idempotently.
#
# Consumers:
#   1. com.codesmriti.ensure-stack  (system LaunchDaemon, RunAtLoad) — recovers the
#      stack at every boot with no GUI login required (headless Mac).
#   2. run_incremental.sh — preflight before the daily ingestion, so the job
#      self-heals even if boot-time recovery ever fails.
#
# Every step is a no-op when already satisfied, so this is safe to run repeatedly
# and from a periodic watchdog. It does NOT use `set -e`: a failure in one step
# (e.g. one LLM service) must not stop the others.

set -u

# --- Environment ------------------------------------------------------------
# A LaunchDaemon gives us almost no environment, so set it explicitly.
# colima and limactl live in /opt/homebrew/bin.
export HOME="/Users/kaustubh"
export USER="kaustubh"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

LOG="$HOME/code/code-smriti/logs/ensure_stack.log"
LIMA_DIR="$HOME/.colima/_lima/colima"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') | $1" >> "$LOG"; }

log "=== ensure_stack start ==="

# --- 1. Colima / Docker -----------------------------------------------------
if colima status >/dev/null 2>&1; then
    log "colima: already running"
else
    log "colima: not running, starting"
    if ! colima start >>"$LOG" 2>&1; then
        # Most common cause is a stale VM after an unclean (OOM) shutdown. Force a
        # clean stop, drop pidfiles whose PID is provably dead, then retry once.
        log "colima: start failed, clearing stale state and retrying"
        colima stop --force >>"$LOG" 2>&1 || true
        for pidfile in "$LIMA_DIR/ha.pid" "$LIMA_DIR/vz.pid"; do
            if [[ -f "$pidfile" ]]; then
                pid="$(cat "$pidfile" 2>/dev/null)"
                if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then
                    log "colima: removing stale $pidfile (pid $pid is dead)"
                    rm -f "$pidfile"
                fi
            fi
        done
        if colima start >>"$LOG" 2>&1; then
            log "colima: started after retry"
        else
            log "colima: ERROR — start failed after retry (needs a human)"
        fi
    fi
    colima status >/dev/null 2>&1 && log "colima: running"
fi

# --- 2. Wait for Couchbase to answer ----------------------------------------
# Containers are `unless-stopped`, so they follow colima up — but the daily
# ingestion connects via the SDK and will fail if the node isn't accepting
# requests yet. Block (bounded) until the node responds.
log "couchbase: waiting for :8091"
couchbase_up=0
for i in $(seq 1 30); do
    # /pools answers 401 (auth required) when the node is healthy; only a
    # connection refusal returns "000". Any real HTTP status means it's up.
    code="$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:8091/pools" 2>/dev/null)"
    if [[ -n "$code" && "$code" != "000" ]]; then
        couchbase_up=1
        log "couchbase: healthy after $((i * 2))s (HTTP $code)"
        break
    fi
    sleep 2
done
[[ "$couchbase_up" -eq 0 ]] && log "couchbase: WARN — not healthy after 60s"

# --- 3. LLM stack health (oMLX behind llm-meter) ------------------------------
# Every model runs on oMLX (:11441) behind llm-meter (:11434). These, speech and
# the reranker are system LaunchDaemons with KeepAlive, run as kaustubh, so
# launchd starts them at boot and restarts them when they exit. This script also
# runs as kaustubh and cannot kickstart system jobs, so the only repair is to
# kill an unhealthy job's process and let launchd restart it. Never start a
# server here and never use `brew services`: either makes a rival copy.
#
# A probe can miss while a server is busy or a model is loading, and killing the
# meter or oMLX mid-request sends in-flight drain chunker calls to the DLQ (they
# are not retried). So a job is killed only when it fails in two consecutive
# runs (5 min apart via StartInterval); one failure is only logged.
STATE_DIR="$HOME/code/code-smriti/logs/ensure_stack.state"
mkdir -p "$STATE_DIR"

http_code() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$1" 2>/dev/null; }

# check NAME LABEL URL: 200 is healthy. Kill the job's process (and children:
# the meter runs under `uv run`) only on the second failure in a row.
check() {
    local name="$1" label="$2" url="$3" code pid
    code="$(http_code "$url")"
    if [[ "$code" == 200 ]]; then
        [[ -f "$STATE_DIR/$label.fail" ]] && log "$name: recovered"
        rm -f "$STATE_DIR/$label.fail"
        log "$name: ok"
        return 0
    fi
    if [[ ! -f "$STATE_DIR/$label.fail" ]]; then
        touch "$STATE_DIR/$label.fail"
        log "$name: WARN - $url answered '$code'; will restart if the next run fails too"
        return 1
    fi
    pid="$(launchctl print "system/$label" 2>/dev/null | awk '/^\tpid = /{print $3}')"
    if [[ -z "$pid" ]]; then
        log "$name: ERROR - failed twice and $label has no running process (needs a human: sudo launchctl kickstart -k system/$label)"
        return 1
    fi
    log "$name: failed twice ('$code'); killing pid $pid so launchd restarts $label"
    pkill -P "$pid" 2>/dev/null
    kill "$pid" 2>/dev/null
    rm -f "$STATE_DIR/$label.fail"
    return 1
}

check meter  com.llm.meter     "http://127.0.0.1:11434/v1/capabilities"   # answered by the meter itself
check speech com.smriti.speech "http://127.0.0.1:11438/health"
if check omlx com.agsci.omlx   "http://127.0.0.1:11441/health"; then
    # Pinned models loaded? Log only: killing cannot fix a missing model, and a
    # reload takes about a minute. The API key is read from the file inside
    # python, never put on a command line or in the log.
    /usr/bin/python3 - >>"$LOG" 2>&1 <<'OMLX_MODELS'
import json, os, time, urllib.request
want = {"Qwen4-35B-A3B-oQ4e-mtp", "embeddinggemma-2-ollama-nvfp4"}
stamp = time.strftime("%Y-%m-%d %H:%M:%S")
try:
    key = json.load(open(os.path.expanduser("~/.omlx/settings.json")))["auth"]["api_key"]
    req = urllib.request.Request("http://127.0.0.1:11441/v1/models/status",
                                 headers={"Authorization": "Bearer " + key})
    models = json.load(urllib.request.urlopen(req, timeout=10))["models"]
    loaded = {m["id"] for m in models if m.get("loaded")}
    missing = sorted(want - loaded)
    print(f"{stamp} | omlx: " + (f"WARN - pinned models not loaded: {', '.join(missing)}" if missing else "pinned models loaded"))
except Exception as e:
    print(f"{stamp} | omlx: WARN - model status check failed: {type(e).__name__}")
OMLX_MODELS
fi
# The old llama-server reranker, until com.smriti.reranker is retired.
[[ -f /Library/LaunchDaemons/com.smriti.reranker.plist ]] &&
    check reranker com.smriti.reranker "http://127.0.0.1:11435/health"

# Ollama (com.ollama.server, :11437) now only serves the occasional GGUF: log
# its state, never start or restart it.
code="$(http_code http://127.0.0.1:11437/api/version)"
[[ "$code" == 200 ]] && log "ollama: ok (:11437)" || log "ollama: not answering on :11437 ('$code'); not managed here"

log "=== ensure_stack done ==="
