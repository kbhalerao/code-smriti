#!/bin/bash
# deploy.sh — deploy code-smriti on the Mac Studio from the live checkout.
#
#   ~/code/code-smriti/scripts/deploy.sh                # deploy origin/main, then verify
#   ~/code/code-smriti/scripts/deploy.sh --verify-only  # run the behaviour checks only
#
# Rules: ~/code/mac-studio-ops/OPERATIONS.md.
#  1. deploy-guard first: main checkout, default branch, clean, equal to origin, no worktrees.
#  2. Rebuild only what changed since the commit recorded as live:
#       api-server  services/api-server/, lib/code-fetcher/, docker-compose.yml -> compose rebuild
#       gateway     services/api-gateway/nginx.conf -> config test, then container RESTART
#                   (a reload reads a deleted file: the single-file bind mount trap, OPERATIONS §7)
#       launchd reads ingestion and ensure_stack straight from this tree: nothing to restart.
#  3. Verify behaviour, not container health (OPERATIONS §6). Any failure exits non-zero and
#     the commit is NOT recorded as live.
#  4. deploy-guard --done.
#
# The checks authenticate with a cos PAT read from a file (default ~/.config/agkit/ops-pat,
# mode 600), never from argv. Nothing here prints compose config or the environment: .env
# holds secrets.
set -uo pipefail
export PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin
export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"   # never the builder VM

REPO=$(cd "$(dirname "$0")/.." && pwd)
GUARD="$HOME/code/mac-studio-ops/bin/deploy-guard"
LIVE="$HOME/Library/Logs/mac-studio-ops/live/code-smriti"
BUILDLOG="$HOME/Library/Logs/mac-studio-ops/code-smriti-build.log"
TOKEN_FILE="${SMRITI_DEPLOY_TOKEN_FILE:-$HOME/.config/agkit/ops-pat}"
GW=http://127.0.0.1
LAN=(-H 'X-Forwarded-For: 192.168.11.50')   # real_ip trusts the Docker bridge's XFF
OFF=(-H 'X-Forwarded-For: 8.8.8.8')

say() { echo "deploy: $*" >&2; }
die() { echo "deploy: FAILED - $*" >&2; exit 1; }
to() { if command -v timeout >/dev/null; then timeout "$@"; else shift; "$@"; fi; }

# ---------------------------------------------------------------- checks
fails=0
check() {  # check NAME EXPECTED_CODES CURL_ARGS... ; pass when the status is in EXPECTED (space-separated)
  local name="$1" want="$2"; shift 2
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' -m 30 "$@")
  if [[ " $want " == *" $code "* ]]; then echo "  PASS  $name ($code)" >&2
  else echo "  FAIL  $name (got $code, want $want)" >&2; fails=$((fails + 1)); fi
}
authed() {  # authed METHOD URL HOST BODY -> response body on stdout; the token goes via stdin, not argv
  printf 'Authorization: Bearer %s\n' "$TOKEN" |
    curl -s -m 60 -X "$1" -H @- -H "Host: $3" "${LAN[@]}" -H 'Content-Type: application/json' \
      ${4:+--data "$4"} -w '\n%{http_code}' "$GW$2"
}
json_check() {  # json_check NAME RESPONSE PYTHON_EXPR_ON_d
  local name="$1" resp="$2" expr="$3" code body
  code=$(printf '%s' "$resp" | tail -n1); body=$(printf '%s' "$resp" | sed '$d')
  if [ "$code" = 200 ] && printf '%s' "$body" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if ($expr) else 1)" 2>/dev/null
  then echo "  PASS  $name" >&2
  else echo "  FAIL  $name (status $code)" >&2; fails=$((fails + 1)); fi
}
verify() {  # verify ROUTES(0|1)
  say "verifying behaviour"
  check "smriti /health" "200" -H 'Host: smriti.agsci.com' "${LAN[@]}" "$GW/health"
  json_check "POST /api/rag/search returns results" \
    "$(authed POST /api/rag/search smriti.agsci.com '{"query":"authentication","limit":3}')" 'd.get("total",0) > 0'
  json_check "POST /api/rag/graph/likely-cochange returns candidates" \
    "$(authed POST /api/rag/graph/likely-cochange smriti.agsci.com '{"repo_id":"kbhalerao/labcore","changed_files":["labcore/base.py"]}')" \
    'len(d.get("candidates") or []) > 0'
  [ "$1" = 1 ] || return 0
  local B='{"query":"reset password","documents":["forgot password link resets it","sunny weather"]}'
  local P; P="Authorization: Bearer $TOKEN"
  check "/llm/ LAN, no key"            "200" -H 'Host: smriti.agsci.com' "${LAN[@]}" "$GW/llm/api/tags"
  check "/llm/ off-LAN, no key"        "401" -H 'Host: smriti.agsci.com' "${OFF[@]}" "$GW/llm/api/tags"
  check "/llm/ off-LAN, PAT"           "200" -H 'Host: smriti.agsci.com' "${OFF[@]}" -H @<(echo "$P") "$GW/llm/v1/models"
  check "/llm/rerank LAN"              "200" -H 'Host: smriti.agsci.com' "${LAN[@]}" -X POST -H 'Content-Type: application/json' -d "$B" "$GW/llm/rerank"
  check "/llm/speech/health PAT"       "200" -H 'Host: smriti.agsci.com' "${OFF[@]}" -H @<(echo "$P") "$GW/llm/speech/health"
  check "/tutor/ off-LAN, no key"      "401" -H 'Host: smriti.agsci.com' "${OFF[@]}" "$GW/tutor/"
  check "/tutor/ off-LAN, PAT"         "200" -H 'Host: smriti.agsci.com' "${OFF[@]}" -H @<(echo "$P") "$GW/tutor/"
  check "cos web /"                    "200" -H 'Host: cos.agsci.com' "${LAN[@]}" "$GW/"
  check "/api/build/health"            "200" -H 'Host: cos.agsci.com' "${LAN[@]}" "$GW/api/build/health"
  check "/api/build/builds off-LAN, no key" "401" -H 'Host: cos.agsci.com' "${OFF[@]}" "$GW/api/build/builds"
  check "/api/build/builds off-LAN, PAT"    "200" -H 'Host: cos.agsci.com' "${OFF[@]}" -H @<(echo "$P") "$GW/api/build/builds"
  check "fields.agkit.io (fieldsnap's own login)" "200 302 401" -H 'Host: fields.agkit.io' "${LAN[@]}" "$GW/"
}

[ -r "$TOKEN_FILE" ] || die "no cos PAT at $TOKEN_FILE. Create one in cos web, then save it without echoing:
    (umask 077; read -rs -p 'PAT: ' t && printf '%s\n' \"\$t\" > $TOKEN_FILE); echo"
IFS= read -r TOKEN < "$TOKEN_FILE"
[[ "$TOKEN" == cos_pat_* ]] || die "$TOKEN_FILE does not hold a cos PAT (cos_pat_...)"

if [ "${1:-}" = "--verify-only" ]; then
  verify 1; [ "$fails" = 0 ] || die "$fails check(s) failed"; say "all checks passed"; exit 0
fi

# ---------------------------------------------------------------- 1. guard
[ -x "$GUARD" ] || die "missing $GUARD"
cd "$REPO" || exit 1
prev=$(awk '{print $1}' "$LIVE" 2>/dev/null || true)
"$GUARD" >/dev/null || exit 1
head=$(git rev-parse HEAD)

# ---------------------------------------------------------------- 2. what changed
if [ -n "$prev" ] && git cat-file -e "$prev^{commit}" 2>/dev/null; then
  changed=$(git diff --name-only "$prev" "$head")
  say "changes since live $(git rev-parse --short "$prev"): $(echo "$changed" | grep -c . | tr -d ' ') file(s)"
else
  changed=ALL; say "no live record yet: treating everything as changed"
fi
has() { [ "$changed" = ALL ] || echo "$changed" | grep -qE "$1"; }
api=0; gw=0; gw_done=
has '^(services/api-server/|lib/code-fetcher/|docker-compose\.yml$)' && api=1
has '^services/api-gateway/nginx\.conf$' && gw=1
has '^(scripts/|services/ingestion-worker/)' && say "ingestion / ensure_stack changes: launchd reads this tree on its next run; nothing to restart"
if [ "$changed" != ALL ] && echo "$changed" | grep -q '^docker-compose\.yml$'; then
  say "NOTE: docker-compose.yml changed. Only api-server is rebuilt here; recreate any other service it affects by hand."
fi

# Restarts wait for the ingestion drain to finish its run (OPERATIONS §5).
if [ "$api$gw" != 00 ]; then
  for i in $(seq 1 120); do
    launchctl print system/com.codesmriti.drain 2>/dev/null | grep -q 'state = running' || break
    [ "$i" = 1 ] && say "waiting for com.codesmriti.drain to finish its run"
    [ "$i" = 120 ] && die "drain still running after 30 min; nothing was restarted"
    sleep 15
  done
fi

if [ "$gw" = 1 ]; then
  say "gateway: testing the new nginx.conf in a throwaway container"
  out=$(to 120 docker run --rm --network code-smriti_codesmriti_network \
    -v "$REPO/services/api-gateway/nginx.conf:/etc/nginx/nginx.conf:ro" \
    -v "$REPO/services/api-gateway/llm-allowlist.d:/etc/nginx/llm-allowlist.d:ro" \
    -v "$REPO/services/api-gateway/ssl:/etc/letsencrypt:ro" \
    nginx:alpine nginx -t 2>&1) || die "nginx -t rejected the config; the running gateway was NOT restarted:
$out"
  say "gateway: restarting codesmriti_nginx"
  to 120 docker restart codesmriti_nginx >/dev/null 2>&1 || die "docker restart failed. Recover per OPERATIONS §7:
    colima restart default && docker start codesmriti_nginx"
  for i in $(seq 1 30); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' -m 5 -H 'Host: smriti.agsci.com' "${LAN[@]}" "$GW/health")" = 200 ] && break
    [ "$i" = 30 ] && die "gateway not answering 30 s after restart"
    sleep 1
  done
  gw_done=1
fi

if [ "$api" = 1 ]; then
  say "api-server: rebuilding (log: $BUILDLOG)"
  mkdir -p "$(dirname "$BUILDLOG")"
  (cd "$REPO" && to 1200 docker-compose up -d --build --no-deps api-server) >"$BUILDLOG" 2>&1 ||
    { tail -20 "$BUILDLOG" >&2; die "api-server rebuild failed${gw_done:+ (the gateway was ALREADY restarted at $(git rev-parse --short HEAD); the box is half-deployed)}"; }
  for i in $(seq 1 60); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' -m 5 -H 'Host: smriti.agsci.com' "${LAN[@]}" "$GW/health")" = 200 ] && break
    [ "$i" = 60 ] && die "smriti /health not 200 within 60 s of the rebuild"
    sleep 1
  done
fi
[ "$api$gw" = 00 ] && say "no api-server or gateway changes: nothing to rebuild or restart"

# ---------------------------------------------------------------- 3. verify, 4. record
verify "$gw"
[ "$fails" = 0 ] || die "$fails check(s) failed; $(git rev-parse --short HEAD) is NOT recorded as live"
"$GUARD" --done
