"""
A full rebuild writes the new generation, then removes only what it replaced.

It used to `DELETE ... WHERE repo_id = $r` first and store at the end, which did
two kinds of damage:

- **Availability.** For the hours a rebuild ran the repo was absent from the
  corpus, and a run killed in that window (kaiycee at the 6h drain cap, on
  2026-12-06) stored nothing, leaving the repo with zero documents.
- **Data loss.** The delete matched every type keyed by repo_id. A rebuild
  re-ingests only commits since the stored one, so it erased the repo's commit
  history (kaiycee's starts 2026-12-04 because of it), and with it the repo's
  docs, specs, BDR and dead-letter entries, which nothing in the rebuild writes.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from v4.pipeline import V4Pipeline
from v4.quality import QualityTracker

REPO = Path("/repo")
OWNED_ELSEWHERE = ("commit_index", "document", "spec", "repo_bdr", "ingestion_dlq",
                   "ingestion_queue_item")


def _doc(doc_id, file_path=None):
    return SimpleNamespace(document_id=doc_id, file_path=file_path)


class _Recorder:
    def __init__(self):
        self.events = []


def _pipeline(discovered, file_indices, rec):
    p = object.__new__(V4Pipeline)
    p.quality_tracker = QualityTracker()
    p.dry_run = False
    p.storage = object()
    p.get_current_commit = lambda repo_path: "abc123"
    p.discover_files = lambda repo_path: [REPO / f for f in discovered]

    async def process_files(**kw):
        rec.events.append("process")
        return file_indices, [_doc("sym-1", "a.py")], [_doc("sem-1", "a.py")]

    async def aggregate_all(**kw):
        return [_doc("mod-1")], _doc("repo-1")

    async def generate_embeddings(**kw):
        return None

    async def store_documents(**kw):
        rec.events.append("store")
        return {}

    def replace(repo_id, keep, protect):
        rec.events.append(("replace", repo_id, set(keep), set(protect)))
        return 0

    p.process_files = process_files
    p.aggregator = SimpleNamespace(aggregate_all=aggregate_all)
    p.generate_embeddings = generate_embeddings
    p.store_documents = store_documents
    p.replace_previous_generation = replace
    return p


def _run(p):
    return asyncio.run(p.ingest_repository(REPO, "o/r"))


def test_old_generation_is_removed_only_after_the_new_one_is_stored():
    rec = _Recorder()
    p = _pipeline(["a.py", "b.py"], [_doc("file-a", "a.py"), _doc("file-b", "b.py")], rec)
    _run(p)
    kinds = [e if isinstance(e, str) else e[0] for e in rec.events]
    assert kinds == ["process", "store", "replace"]


def test_the_swap_keeps_every_id_this_run_wrote():
    rec = _Recorder()
    p = _pipeline(["a.py", "b.py"], [_doc("file-a", "a.py"), _doc("file-b", "b.py")], rec)
    _run(p)
    _, repo_id, keep, protect = rec.events[-1]
    assert repo_id == "o/r"
    assert keep == {"file-a", "file-b", "sym-1", "sem-1", "mod-1", "repo-1"}
    assert protect == set()


def test_a_file_that_produced_nothing_keeps_its_previous_documents():
    """A stale summary beats none; the DLQ retries the file."""
    rec = _Recorder()
    p = _pipeline(["a.py", "b.py", "sub/c.py"], [_doc("file-a", "a.py")], rec)
    _run(p)
    _, _, _, protect = rec.events[-1]
    assert protect == {"b.py", "sub/c.py"}


def test_a_rebuild_that_processes_nothing_deletes_nothing():
    """The killed or failed rebuild: the previous generation must survive whole."""
    rec = _Recorder()
    p = _pipeline(["a.py"], [], rec)
    result = _run(p)
    assert "error" in result
    assert not [e for e in rec.events if isinstance(e, tuple)]


def test_a_repo_with_no_code_left_has_its_code_documents_removed():
    rec = _Recorder()
    p = _pipeline([], [], rec)
    _run(p)
    assert rec.events == [("replace", "o/r", set(), set())]


# --- the query itself ---------------------------------------------------------

class _Result:
    def __iter__(self):
        return iter([])

    def metadata(self):
        return SimpleNamespace(metrics=lambda: SimpleNamespace(mutation_count=lambda: 7))


def _query_pipeline(dry_run=False):
    p = object.__new__(V4Pipeline)
    p.dry_run = dry_run
    p.calls = []

    def query(q, opts):
        p.calls.append((q, opts))
        return _Result()

    p.storage = SimpleNamespace(cluster=SimpleNamespace(query=query))
    return p


def _params(opts):
    # QueryOptions is a dict subclass in the couchbase SDK
    return dict(opts).get("named_parameters") or opts._named_parameters


def test_the_swap_never_touches_types_another_job_owns():
    p = _query_pipeline()
    n = p.replace_previous_generation("o/r", {"x"}, {"b.py"})
    assert n == 7
    q, opts = p.calls[0]
    params = _params(opts)
    assert params["repo_id"] == "o/r"
    assert params["keep"] == ["x"]
    assert params["protect"] == ["b.py"]
    for t in OWNED_ELSEWHERE:
        assert t not in params["types"], t
    assert {"file_index", "symbol_index", "semantic_unit", "module_summary",
            "repo_summary"} <= set(params["types"])
    assert "META().id NOT IN $keep" in q
    # documents without a file_path (module and repo summaries) must still be
    # eligible: `file_path NOT IN` alone is MISSING for them, which is falsy
    assert "file_path IS NOT VALUED OR" in q


def test_dry_run_deletes_nothing():
    p = _query_pipeline(dry_run=True)
    assert p.replace_previous_generation("o/r", set(), set()) == 0
    assert p.calls == []
