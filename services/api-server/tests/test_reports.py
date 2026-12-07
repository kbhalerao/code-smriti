"""Velocity and digest endpoints: rules, aggregation, admin gate."""

import os
import sys
from datetime import date
from pathlib import Path

for k, v in {"COUCHBASE_PASSWORD": "x", "JWT_SECRET": "x", "API_USERNAME": "x",
             "API_PASSWORD": "x", "AES_ENCRYPTION_KEY": "x" * 32}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.dependencies import get_current_user, get_db  # noqa: E402
from app.reports import routes  # noqa: E402
from app.reports.routes import (  # noqa: E402
    aggregate_velocity, is_bot, is_merge, newest_summaries, week_labels,
)


@pytest.mark.parametrize("author,bot", [
    ("dependabot[bot]@users.noreply.github.com", True),
    ("49699333+dependabot[bot]@users.noreply.github.com", True),
    ("renovate-bot@example.com", True),
    ("ci.bot@example.com", True),
    ("noreply@anthropic.com", False),                      # agent-authored work counts
    ("198982749+Copilot@users.noreply.github.com", False),
    ("abbott@example.com", False),                         # ends in "bott", not a bot
    ("bhalerao.1@gmail.com", False),
    (None, False),
])
def test_is_bot(author, bot):
    assert is_bot(author) is bot


def test_is_merge_needs_no_files():
    assert is_merge("Merge pull request #5 from a/b", 0)
    assert is_merge("Merge branch 'main' into x", None)
    assert not is_merge("Merge pull request #5 from a/b", 3)   # conflict-resolution diff
    assert not is_merge("Fix merge sort", 0)


def test_week_labels_end_with_current_week():
    labels = week_labels(date(2026, 12, 6), 3)   # a Sunday, ISO week 49
    assert labels == ["2026-W47", "2026-W48", "2026-W49"]


def test_aggregate_velocity():
    labels = ["2026-W48", "2026-W49"]
    rows = [
        {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-12-01T10:00:00-06:00",
         "commit_hash": "1", "message": "feat", "file_count": 2, "lines_added": 10, "lines_deleted": 3},
        {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-12-01T10:00:00-06:00",
         "commit_hash": "1", "message": "feat", "file_count": 2, "lines_added": 10, "lines_deleted": 3},  # duplicate
        {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-11-24T09:00:00+00:00",
         "commit_hash": "2", "message": "fix", "file_count": 1, "lines_added": 1, "lines_deleted": 1},
        {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-12-02T09:00:00+00:00",
         "commit_hash": "3", "message": "Merge pull request #1", "file_count": 0},
        {"repo_id": "o/b", "author": "dependabot[bot]", "commit_date": "2026-12-02T09:00:00+00:00",
         "commit_hash": "4", "message": "bump", "file_count": 1, "lines_added": 5},
        {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-10-01T09:00:00+00:00",
         "commit_hash": "5", "message": "old", "file_count": 1, "lines_added": 99},   # outside the window
    ]
    out = {r["repo"]: r for r in aggregate_velocity(rows, labels)}
    assert out["o/a"]["weekly"] == [
        {"week": "2026-W48", "commits": 1, "lines_added": 1, "lines_removed": 1},
        {"week": "2026-W49", "commits": 1, "lines_added": 10, "lines_removed": 3},
    ]
    assert out["o/a"]["bot_commits"] == 0
    assert out["o/b"]["bot_commits"] == 1
    assert all(w["commits"] == 0 for w in out["o/b"]["weekly"])


def test_newest_summary_wins():
    rows = [{"file_path": "a.py", "summary": "old", "created": "2026-01-01"},
            {"file_path": "a.py", "summary": "new", "created": "2026-02-01"}]
    assert newest_summaries(rows) == {"a.py": "new"}


class FakeDB:
    def __init__(self, admin=True, commits=(), files=()):
        self.admin, self.commits, self.files = admin, list(commits), list(files)

    async def query(self, statement, options=None):
        if "rbac" in statement:
            return [{"n": 1 if self.admin else 0}]
        if "commit_index" in statement:
            return self.commits
        if "file_index" in statement:
            return self.files
        return []


def client(db, email="admin@example.com"):
    routes._admin_cache.clear()
    app = FastAPI()
    app.include_router(routes.velocity_router, prefix="/api/kpi")
    app.include_router(routes.digest_router, prefix="/api/digest")
    app.dependency_overrides[get_current_user] = lambda: {"email": email}
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_non_admin_is_refused():
    c = client(FakeDB(admin=False))
    assert c.get("/api/kpi/velocity").status_code == 403
    assert c.get("/api/digest/changes", params={
        "repos": "o/a", "since": "2026-11-30T00:00:00Z", "until": "2026-12-07T00:00:00Z"}).status_code == 403


def test_velocity_shape():
    body = client(FakeDB()).get("/api/kpi/velocity", params={"weeks": 4}).json()
    assert set(body) == {"as_of", "weeks", "repos"}
    assert len(body["weeks"]) == 4


def test_digest_changes():
    db = FakeDB(
        commits=[
            {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-12-01T10:00:00-06:00",
             "commit_hash": "abc", "message": "feat: thing", "file_count": 2,
             "files_changed": ["a.py", "gone.py"]},
            {"repo_id": "o/a", "author": "x@y", "commit_date": "2026-12-08T10:00:00Z",   # after until
             "commit_hash": "late", "message": "later", "file_count": 1, "files_changed": ["b.py"]},
        ],
        files=[{"file_path": "a.py", "summary": "does a", "created": "2026-12-01"}],
    )
    body = client(db).get("/api/digest/changes", params={
        "repos": "o/a,o/empty", "since": "2026-11-30T00:00:00Z", "until": "2026-12-07T00:00:00Z"}).json()
    a, empty = body["repos"]
    assert [c["sha"] for c in a["commits"]] == ["abc"]
    assert a["files"] == [{"path": "a.py", "summary": "does a"}, {"path": "gone.py", "summary": None}]
    assert empty == {"repo": "o/empty", "commits": [], "files": [], "files_truncated": False}


@pytest.mark.parametrize("params", [
    {"repos": "not a repo", "since": "2026-11-30T00:00:00Z", "until": "2026-12-07T00:00:00Z"},
    {"repos": "o/a", "since": "2026-12-07T00:00:00Z", "until": "2026-11-30T00:00:00Z"},
    {"repos": "o/a", "since": "2026-01-01T00:00:00Z", "until": "2026-12-07T00:00:00Z"},   # > 31 days
    {"repos": "o/a", "since": "yesterday", "until": "2026-12-07T00:00:00Z"},
])
def test_digest_validation(params):
    assert client(FakeDB()).get("/api/digest/changes", params=params).status_code == 422
