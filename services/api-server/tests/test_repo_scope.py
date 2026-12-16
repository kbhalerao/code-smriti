"""
Personal repos stay out of every search and listing that does not ask for them.

Search is faked by an evaluator for the few query forms scoped_filter builds, so
these pin which documents each scope lets through. Whether the live index reads
the filter the same way is checked by hand: docs/PERSONAL_REPOS.md.
"""

import os
import sys
from pathlib import Path

for k, v in {"COUCHBASE_PASSWORD": "x", "JWT_SECRET": "x", "API_USERNAME": "x",
             "API_PASSWORD": "x", "AES_ENCRYPTION_KEY": "x" * 32}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, str(Path(__file__).parent.parent))

import httpx  # noqa: E402
import pytest  # noqa: E402

from app.rag import orchestrator as orch  # noqa: E402
from app.rag import tools  # noqa: E402
from app.rag.models import SearchLevel  # noqa: E402
from app.rag.scope import RepoScope, in_scope, scope_of, scoped_filter  # noqa: E402
from app.reports.routes import aggregate_velocity  # noqa: E402

DOCS = {
    "w1": {"type": "file_index", "repo_id": "acme/api", "content": "work", "embedding": [1.0, 0.0]},
    "w2": {"type": "file_index", "repo_id": "samwise/api", "content": "work", "embedding": [0.9, 0.1]},
    "p1": {"type": "file_index", "repo_id": "Sam/Game", "content": "mine", "embedding": [1.0, 0.0]},
    "s1": {"type": "repo_summary", "repo_id": "acme/api", "content": "work", "embedding": [1.0, 0.0]},
    "s2": {"type": "repo_summary", "repo_id": "Sam/Game", "content": "mine", "embedding": [1.0, 0.0]},
}
TYPE = {"term": "file_index", "field": "type"}


def matches(q, doc):
    if "must" in q:
        return matches(q["must"], doc) and not matches(q["must_not"], doc)
    if "conjuncts" in q:
        return all(matches(c, doc) for c in q["conjuncts"])
    if "disjuncts" in q:
        return any(matches(c, doc) for c in q["disjuncts"])
    if "match" in q:
        return True
    value = doc[q["field"]].lower()
    return value == q["term"] if "term" in q else value.startswith(q["prefix"])


@pytest.fixture(autouse=True)
def owners(monkeypatch):
    monkeypatch.setenv("PERSONAL_OWNERS", " Sam ,")


@pytest.fixture(params=[True, False], ids=["index filters", "index ignores the filter"])
def search(request, monkeypatch):
    """The Search service. The second form is why callers check what comes back."""
    class Client:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return None
        async def post(self, url, json=None, auth=None, timeout=None):
            q = json["knn"][0]["filter"] if "knn" in json else json["query"]
            hits = [{"id": i, "fields": {"repo_id": d["repo_id"]}} for i, d in DOCS.items()
                    if not request.param or matches(q, d)]
            return httpx.Response(200, json={"hits": hits}, request=httpx.Request("POST", url))

    async def vector(*a): return [1.0, 0.0]
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(tools, "embed_query", vector)


class DB:
    async def get_doc(self, bucket, doc_id): return DOCS[doc_id]
    async def query(self, *a): return [{"repo_id": r, "doc_count": 1} for r in ("acme/api", "Sam/Game")]


async def found(**kw):
    return {r.repo_id for r in await tools.search_code(DB(), None, "q", **kw)}


@pytest.mark.asyncio
async def test_search_leaves_personal_repos_out_unless_asked(search):
    assert await found() == {"acme/api", "samwise/api"}
    assert await found(scope=RepoScope.PERSONAL) == {"Sam/Game"}
    assert await found(scope=RepoScope.ALL) == {"acme/api", "samwise/api", "Sam/Game"}


@pytest.mark.asyncio
async def test_personal_is_empty_when_nobody_is_listed(search, monkeypatch):
    monkeypatch.setenv("PERSONAL_OWNERS", "")
    assert await found(scope=RepoScope.PERSONAL) == set()
    assert await found() == {"acme/api", "samwise/api", "Sam/Game"}


@pytest.mark.asyncio
async def test_answers_neither_search_nor_route_to_personal_repos(search):
    o = orch.RetrievalOrchestrator(DB(), None)
    assert {r.repo_id for r in await o._search_level([1.0, 0.0], SearchLevel.FILE)} == {"acme/api", "samwise/api"}
    assert "Sam/Game" not in await o._lex_query("q", None, 5)


@pytest.mark.asyncio
async def test_naming_a_repo_reaches_it(search):
    o = orch.RetrievalOrchestrator(DB(), None)
    hits = await o._search_level([1.0, 0.0], SearchLevel.FILE, repo_filter=["Sam/Game"])
    assert {r.repo_id for r in hits} == {"Sam/Game"}


@pytest.mark.asyncio
async def test_listing_follows_the_scope():
    async def ids(*a): return [r.repo_id for r in await tools.list_repos(DB(), "b", *a)]
    assert await ids() == ["acme/api"]
    assert await ids(RepoScope.PERSONAL) == ["Sam/Game"]
    assert len(await ids(RepoScope.ALL)) == 2


def test_only_the_whole_owner_name_counts():
    assert scope_of("SAM/x") == RepoScope.PERSONAL
    assert scope_of("samwise/x") == scope_of("acme/sam") == scope_of(None) == RepoScope.WORK
    assert in_scope("sam/x", RepoScope.ALL)


def test_the_filter_is_unchanged_when_nobody_is_listed(monkeypatch):
    monkeypatch.delenv("PERSONAL_OWNERS")
    assert scoped_filter([TYPE], RepoScope.WORK) == TYPE
    assert scoped_filter([TYPE, TYPE], RepoScope.WORK) == {"conjuncts": [TYPE, TYPE]}


def test_velocity_counts_work_repos_only():
    row = {"commit_date": "2026-12-01T10:00:00Z", "author": "a@b.c", "file_count": 1}
    rows = [{**row, "repo_id": "acme/api", "commit_hash": "1"}, {**row, "repo_id": "Sam/Game", "commit_hash": "2"}]
    assert [r["repo"] for r in aggregate_velocity(rows, ["2026-W49"])] == ["acme/api"]
