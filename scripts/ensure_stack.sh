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
# (e.g. ollama) must not stop the others.

set -u

# --- Environment ------------------------------------------------------------
# A LaunchDaemon gives us almost no environment, so set it explicitly.
# colima/limactl/ollama all live in /opt/homebrew/bin.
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

# --- 3. LM serving via ollama ----------------------------------------------
# ollama is the LLM provider for smriti + cos, from the OFFICIAL macOS build
# (/Applications/Ollama.app), not Homebrew's (which can ship without the
# llama-server GGUF runner and silently break embeddings).
#
# When com.ollama.server is a system LaunchDaemon, launchd starts it at boot
# and keeps it alive, so there is nothing to do here. Starting a second copy
# would only race it for the port.
#
# Legacy path, while it is still a login-gated LaunchAgent: start it headless
# on a no-login boot. The port to probe comes from OLLAMA_HOST in the plist.
# llm-meter owns :11434 and sits in front of Ollama (127.0.0.1:11437), so
# probing :11434 here mistook "meter down" for "ollama down" and spawned
# `ollama serve` every 5 minutes after a headless boot.
OLLAMA_BIN="/Applications/Ollama.app/Contents/Resources/ollama"
OLLAMA_DAEMON="/Library/LaunchDaemons/com.ollama.server.plist"
OLLAMA_PLIST="$HOME/Library/LaunchAgents/com.ollama.server.plist"
if [[ -f "$OLLAMA_DAEMON" ]]; then
    log "ollama: managed by $OLLAMA_DAEMON; skipping"
else
    # The serving environment is READ FROM the plist rather than duplicated
    # here: OLLAMA_NUM_PARALLEL alone decides whether the GGUF chunker gets 4
    # slots or 1 (~5x wall clock), and a second hardcoded copy drifts.
    OLLAMA_ENV=()
    while IFS= read -r kv; do
        [[ -n "$kv" ]] && OLLAMA_ENV+=("$kv")
    done < <(/usr/bin/python3 - "$OLLAMA_PLIST" 2>/dev/null <<'PLIST_ENV'
import plistlib, sys
try:
    d = plistlib.load(open(sys.argv[1], 'rb'))
    for k, v in sorted((d.get('EnvironmentVariables') or {}).items()):
        if k.startswith('OLLAMA_') and ' ' not in str(v):
            print(f'{k}={v}')
except Exception:
    pass
PLIST_ENV
    )
    if [[ ${#OLLAMA_ENV[@]} -eq 0 ]]; then
        log "ollama: WARN - could not read env from $OLLAMA_PLIST; using fallback literals (keep in sync with the plist)"
        OLLAMA_ENV=(OLLAMA_HOST=127.0.0.1:11437 OLLAMA_FLASH_ATTENTION=1
                    OLLAMA_KV_CACHE_TYPE=q8_0 OLLAMA_CONTEXT_LENGTH=16384
                    OLLAMA_NUM_PARALLEL=4 OLLAMA_KEEP_ALIVE=30m
                    OLLAMA_MAX_LOADED_MODELS=6)
    fi
    OLLAMA_ADDR=127.0.0.1:11434
    for kv in "${OLLAMA_ENV[@]}"; do
        [[ "$kv" == OLLAMA_HOST=* ]] && OLLAMA_ADDR="${kv#OLLAMA_HOST=}"
    done
    OLLAMA_PORT="${OLLAMA_ADDR##*:}"

    if curl -sf -o /dev/null "http://127.0.0.1:$OLLAMA_PORT/api/version" 2>/dev/null; then
        log "ollama: already serving :$OLLAMA_PORT"
    elif [[ ! -x "$OLLAMA_BIN" ]]; then
        log "ollama: WARN — official binary not found at $OLLAMA_BIN (install from ollama.com/download); NOT falling back to brew (it may lack llama-server)"
    else
        log "ollama: not serving :$OLLAMA_PORT, starting headless from official build"
        log "ollama: env ${OLLAMA_ENV[*]}"
        # OLLAMA_ORIGINS is not in the plist (the Aqua agent does not need it)
        # but was always set on this path; kept as it was.
        env "${OLLAMA_ENV[@]}" OLLAMA_ORIGINS='*' \
            nohup "$OLLAMA_BIN" serve >>"$LOG" 2>&1 &
        for i in $(seq 1 15); do
            curl -sf -o /dev/null "http://127.0.0.1:$OLLAMA_PORT/api/version" 2>/dev/null \
                && { log "ollama: up on :$OLLAMA_PORT"; break; }
            sleep 1
        done
    fi
fi

log "=== ensure_stack done ==="
