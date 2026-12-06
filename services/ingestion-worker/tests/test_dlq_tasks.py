"""Exhausted dead-letter entries become one cos task per file, filed once."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import dlq_tasks
from v4.dlq import DeadLetterQueue
from v4.schemas import FailureKind, FileFailure, make_dlq_id
from test_dlq_replay_attempts import _Collection


class _CB:
    def __init__(self):
        self.collection = _Collection()


def test_task_link_survives_a_re_failure():
    cb = _CB()
    q = DeadLetterQueue(cb)
    f = FileFailure(file_path="big.py", kind=FailureKind.TIMEOUT, detail="t", retried=True)
    q.record("o/r", [f])
    doc_id = make_dlq_id("o/r", "big.py", "timeout")
    assert q.mark_task_filed(doc_id, "task-1")
    q.record("o/r", [f])
    assert cb.collection.docs[doc_id]["cos_task_id"] == "task-1"
    assert cb.collection.docs[doc_id]["count"] == 2


def test_size_classification():
    assert dlq_tasks.is_size_problem({"timeout"}, 900)
    assert dlq_tasks.is_size_problem({"chunker", "summary"}, dlq_tasks.SIZE_LINES)
    assert not dlq_tasks.is_size_problem({"timeout"}, 120)
    assert not dlq_tasks.is_size_problem({"exception"}, 5000)
    assert not dlq_tasks.is_size_problem({"timeout"}, None)


def test_one_group_per_file_and_text():
    entries = [
        {"repo_id": "o/r", "file_path": "a.py", "kind": "timeout", "count": 3,
         "first_seen": "2026-12-01T00:00", "detail": "deadline"},
        {"repo_id": "o/r", "file_path": "a.py", "kind": "chunker", "count": 1,
         "first_seen": "2026-12-02T00:00"},
        {"repo_id": "o/r", "file_path": "b.py", "kind": "exception", "count": 1},
    ]
    g = dlq_tasks.group_by_file(entries)
    assert set(g) == {("o/r", "a.py"), ("o/r", "b.py")}
    text = dlq_tasks.task_text("o/r", "a.py", g[("o/r", "a.py")], 1200)
    assert text.startswith("Split a.py (1200 lines) in o/r")
    assert "4 failure(s) since 2026-12-01" in text
    other = dlq_tasks.task_text("o/r", "b.py", g[("o/r", "b.py")], 50)
    assert other.startswith("Fix ingestion failure: b.py in o/r")
    assert "replay_dlq.py --apply --repo o/r" in other
