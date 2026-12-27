"""
Commit aggregates for cos: weekly velocity and per-repo change digests.

cos's /velocity page and its weekly project digest read these through cos-api,
with the caller's bearer. cos never queries code_kosha itself, so the schema
knowledge (commit_index fields, which file_index is current) stays here.

Both endpoints are **admin only** (decision 2026-12-06). The API has no scopes
and any token sees everything it exposes, while these tabulate client repository
names against activity, which kpi.html kept LAN-only. "Admin" is cos's global
admin role (`chief_of_staff._default.rbac`, type user_role, role admin), so the
two products agree on who that is without a second list to keep in sync.

Nothing here writes, and nothing reads the billing collection.
"""

import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Dict, List, Optional, Tuple

from couchbase.options import QueryOptions
from fastapi import APIRouter, Depends, HTTPException, Query
from loguru import logger

from ..config import settings
from ..database.couchbase_client import CouchbaseClient
from ..dependencies import get_current_user, get_db
from ..rag.scope import is_personal

velocity_router = APIRouter()
digest_router = APIRouter()

_SAFE_IDENT = re.compile(r"^[A-Za-z0-9_-]+$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

MAX_WEEKS = 104
MAX_DIGEST_REPOS = 50
MAX_DIGEST_DAYS = 31
MAX_FILES_PER_REPO = 300

# --- admin ------------------------------------------------------------------

_ADMIN_TTL = 60.0
_admin_cache: Dict[str, Tuple[float, bool]] = {}


def _ident(name: str) -> str:
    if not _SAFE_IDENT.match(name):
        raise HTTPException(status_code=500, detail="Invalid bucket identifier")
    return name


async def _is_cos_admin(db: CouchbaseClient, email: str) -> bool:
    hit = _admin_cache.get(email)
    if hit and time.monotonic() - hit[0] < _ADMIN_TTL:
        return hit[1]
    bucket = _ident(settings.couchbase_bucket_cos)
    rows = await db.query(
        f"SELECT COUNT(*) AS n FROM `{bucket}`.`_default`.`rbac` r "
        "WHERE r.type = 'user_role' AND r.`role` = 'admin' AND r.user_id = $u",
        QueryOptions(named_parameters={"u": email}),
    )
    ok = bool(rows and rows[0].get("n"))
    _admin_cache[email] = (time.monotonic(), ok)
    return ok


async def require_admin(
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[CouchbaseClient, Depends(get_db)],
) -> dict:
    email = (current_user.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=403, detail="Admin only")
    try:
        ok = await _is_cos_admin(db, email)
    except Exception as e:
        logger.error(f"admin check failed for {email}: {e}")
        raise HTTPException(status_code=503, detail="Admin check unavailable")
    if not ok:
        raise HTTPException(status_code=403, detail="Admin only")
    return current_user


Admin = Annotated[dict, Depends(require_admin)]
DB = Annotated[CouchbaseClient, Depends(get_db)]

# --- commit rules -----------------------------------------------------------

_BOT_LOCAL = re.compile(r"(^|[-_.+])bot$")


def is_bot(author: Optional[str]) -> bool:
    """A rule, not a list of people: GitHub App accounts (`name[bot]`) and
    addresses whose local part is a bot (`renovate-bot@`, `ci.bot@`).
    Agent-authored commits (Claude, Copilot) are work done for a person and
    count; their AI share is billing's business, not velocity's."""
    a = (author or "").strip().lower()
    if "[bot]" in a:
        return True
    local = a.split("@", 1)[0]
    local = local.split("+", 1)[-1]  # GitHub noreply: 12345+name@users.noreply...
    return bool(_BOT_LOCAL.search(local))


def is_merge(message: Optional[str], file_count: Optional[int]) -> bool:
    """Merge commits carry no diff of their own (file_count 0 in the index), and
    a PR's work is already counted in its commits; cos counts merged PRs from
    delivery links."""
    m = (message or "").lstrip()
    return (file_count or 0) == 0 and (m.startswith("Merge pull request") or m.startswith("Merge branch"))


def parse_when(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_labels(today: date, weeks: int) -> List[str]:
    monday = today - timedelta(days=today.weekday())
    return [iso_week(monday - timedelta(weeks=i)) for i in range(weeks - 1, -1, -1)]


def aggregate_velocity(rows: List[dict], labels: List[str]) -> List[dict]:
    """rows: commit_index rows (repo_id, author, commit_date, message,
    file_count, lines_added, lines_deleted). Weeks are the commit's own local
    calendar week, as the author experienced it."""
    want = set(labels)
    per: Dict[str, Dict[str, List[int]]] = defaultdict(lambda: {w: [0, 0, 0] for w in labels})
    bots: Dict[str, int] = defaultdict(int)
    seen = set()
    for r in rows:
        when = parse_when(r.get("commit_date"))
        repo = r.get("repo_id")
        if not when or not repo or is_personal(repo):
            continue
        wk = iso_week(when.date())
        if wk not in want:
            continue
        key = (repo, r.get("commit_hash"))
        if key[1] and key in seen:
            continue
        seen.add(key)
        if is_merge(r.get("message"), r.get("file_count")):
            continue
        if is_bot(r.get("author")):
            bots[repo] += 1
            continue
        cell = per[repo][wk]
        cell[0] += 1
        cell[1] += int(r.get("lines_added") or 0)
        cell[2] += int(r.get("lines_deleted") or 0)
    out = []
    for repo in sorted(set(per) | set(bots)):
        weekly = per[repo] if repo in per else {w: [0, 0, 0] for w in labels}
        out.append({
            "repo": repo,
            "weekly": [{"week": w, "commits": c, "lines_added": a, "lines_removed": d}
                       for w, (c, a, d) in ((w, weekly[w]) for w in labels)],
            "bot_commits": bots.get(repo, 0),
        })
    return out


# --- velocity ---------------------------------------------------------------

@velocity_router.get("/velocity")
async def velocity(_: Admin, db: DB, weeks: int = Query(26, ge=1, le=MAX_WEEKS)) -> dict:
    """Weekly commits and lines per repo for the last `weeks` ISO weeks
    (the current, partial week last). Bots and merge commits are excluded from
    the counts; `bot_commits` says how many bot commits were left out."""
    now = datetime.now(timezone.utc)
    labels = week_labels(now.date(), weeks)
    monday = now.date() - timedelta(days=now.weekday()) - timedelta(weeks=weeks - 1)
    # commit_date is ISO with the author's offset, so a string bound is only
    # approximate; widen by a day and let the week filter decide.
    since = (monday - timedelta(days=1)).isoformat()
    bucket = _ident(settings.couchbase_bucket_code)
    rows = await db.query(
        f"SELECT d.repo_id, d.author, d.commit_date, d.commit_hash, d.content AS message, "
        f"d.metadata.file_count, d.metadata.lines_added, d.metadata.lines_deleted "
        f"FROM `{bucket}` d WHERE d.type = 'commit_index' AND d.commit_date >= $since",
        QueryOptions(named_parameters={"since": since}),
    )
    return {"as_of": now.isoformat(), "weeks": labels, "repos": aggregate_velocity(rows, labels)}


# --- digest -----------------------------------------------------------------

def _parse_bound(name: str, value: str) -> datetime:
    d = parse_when(value)
    if d is None:
        raise HTTPException(status_code=422, detail=f"{name} must be an ISO 8601 datetime")
    return d


def newest_summaries(rows: List[dict]) -> Dict[str, Optional[str]]:
    """One summary per file_path: the newest file_index wins (incremental
    updates can leave an older generation behind until reconciled)."""
    best: Dict[str, Tuple[str, Optional[str]]] = {}
    for r in rows:
        fp = r.get("file_path")
        created = r.get("created") or ""
        if fp and (fp not in best or created > best[fp][0]):
            best[fp] = (created, r.get("summary"))
    return {fp: s for fp, (_, s) in best.items()}


@digest_router.get("/changes")
async def changes(
    _: Admin,
    db: DB,
    repos: str = Query(..., description="Comma-separated owner/name list"),
    since: str = Query(..., description="ISO 8601, inclusive"),
    until: str = Query(..., description="ISO 8601, exclusive"),
) -> dict:
    """Per repo: the commits in [since, until) and the files they changed, each
    with its current stored summary (null if the file is not indexed, e.g.
    deleted, skipped or not yet ingested). Merge commits are left out; bot
    commits are kept and flagged, since a digest may want to mention them."""
    names = [r.strip() for r in repos.split(",") if r.strip()]
    if not names or len(names) > MAX_DIGEST_REPOS or not all(_REPO.match(n) for n in names):
        raise HTTPException(status_code=422,
                            detail=f"repos must be 1-{MAX_DIGEST_REPOS} owner/name values")
    lo, hi = _parse_bound("since", since), _parse_bound("until", until)
    if hi <= lo or hi - lo > timedelta(days=MAX_DIGEST_DAYS):
        raise HTTPException(status_code=422,
                            detail=f"until must be after since, at most {MAX_DIGEST_DAYS} days")
    bucket = _ident(settings.couchbase_bucket_code)
    rows = await db.query(
        f"SELECT d.repo_id, d.author, d.commit_date, d.commit_hash, d.content AS message, "
        f"d.metadata.file_count, d.metadata.files_changed "
        f"FROM `{bucket}` d WHERE d.type = 'commit_index' AND d.repo_id IN $repos "
        f"AND d.commit_date >= $lo AND d.commit_date < $hi",
        QueryOptions(named_parameters={
            "repos": names,
            "lo": (lo - timedelta(days=1)).date().isoformat(),
            "hi": (hi + timedelta(days=1)).date().isoformat(),
        }),
    )
    by_repo: Dict[str, List[dict]] = defaultdict(list)
    seen = set()
    for r in rows:
        when = parse_when(r.get("commit_date"))
        if not when or not (lo <= when < hi):
            continue
        key = (r["repo_id"], r.get("commit_hash"))
        if key in seen or is_merge(r.get("message"), r.get("file_count")):
            continue
        seen.add(key)
        by_repo[r["repo_id"]].append({
            "sha": r.get("commit_hash"),
            "author": r.get("author"),
            "date": r.get("commit_date"),
            "message": r.get("message"),
            "bot": is_bot(r.get("author")),
            "files": list(r.get("files_changed") or []),
        })

    out = []
    for name in names:
        commits = sorted(by_repo.get(name, []), key=lambda c: parse_when(c["date"]))
        paths = sorted({f for c in commits for f in c["files"]})
        truncated = len(paths) > MAX_FILES_PER_REPO
        paths = paths[:MAX_FILES_PER_REPO]
        summaries: Dict[str, Optional[str]] = {}
        if paths:
            summaries = newest_summaries(await db.query(
                f"SELECT d.file_path, d.content AS summary, d.version.created_at AS created "
                f"FROM `{bucket}` d WHERE d.type = 'file_index' AND d.repo_id = $r "
                f"AND d.file_path IN $paths",
                QueryOptions(named_parameters={"r": name, "paths": paths}),
            ))
        out.append({
            "repo": name,
            "commits": commits,
            "files": [{"path": p, "summary": summaries.get(p)} for p in paths],
            "files_truncated": truncated,
        })
    return {"since": lo.isoformat(), "until": hi.isoformat(), "repos": out}
