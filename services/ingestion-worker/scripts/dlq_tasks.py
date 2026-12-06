#!/usr/bin/env python3
"""
Turn exhausted dead-letter entries into cos tasks, one per broken file.

An entry is *exhausted* once its automatic replays are used up
(`v4.dlq.MAX_REPLAY_ATTEMPTS`). By then retrying has not helped and, in
practice, the cause is almost always the file itself: it is too big for the
per-file LLM budget (`FILE_TIMEOUT_SECONDS`), so the chunker eats the budget
and the file lands in the corpus at `basic` enrichment. Nothing in ingestion
can fix that; the file has to be split. The daily dead-letter note says
"go and look", which nobody owns. A task per file does.

Each run, for every exhausted entry:

- **file gone** from the repo's clone (split, renamed or deleted): the entry is
  removed. Ingestion only clears an entry when its file reprocesses cleanly, and
  a deleted file never reprocesses, so without this a fixed file would sit in
  the queue for ever.
- **no task yet**: one cos task is filed and its id stored on the entry
  (`cos_task_id`), so it is filed once. `DeadLetterQueue.record` carries the id
  across re-failures. A file with several failure kinds gets one task.

Tasks are capped per run (`--max-tasks`, default 10) for the reason the
dead-letter module gives: `cos doc create` embeds each item, and a burst of
them is its own outage. The rest are filed on the following days.

Dry run unless --apply. Reads git clones and Couchbase only; it needs neither
the ingestion lock nor the GPU.

    ./.venv/bin/python scripts/dlq_tasks.py            # what would be filed
    ./.venv/bin/python scripts/dlq_tasks.py --apply
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from loguru import logger

# Lines above which a timeout or chunker failure is treated as a size problem.
# Measured 2026-12-05: under contention ~500-line files time out; on a quiet box
# ~800 is the ceiling. Recommend the safe side.
SIZE_LINES = int(os.getenv("DLQ_TASK_SIZE_LINES", "400"))
SPLIT_TARGET_LINES = 400
SIZE_KINDS = {"timeout", "chunker"}
COS_TIMEOUT_SECS = 120


def line_count(path: Path) -> Optional[int]:
    try:
        with path.open("rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return None


def group_by_file(entries: List[dict]) -> Dict[tuple, List[dict]]:
    """One task per (repo, file), however many failure kinds it has."""
    groups: Dict[tuple, List[dict]] = defaultdict(list)
    for e in entries:
        groups[(e["repo_id"], e["file_path"])].append(e)
    return groups


def is_size_problem(kinds: set, lines: Optional[int]) -> bool:
    return bool(kinds & SIZE_KINDS) and lines is not None and lines >= SIZE_LINES


def task_text(repo_id: str, file_path: str, entries: List[dict], lines: Optional[int]) -> str:
    kinds = sorted({e.get("kind", "?") for e in entries})
    size = is_size_problem(set(kinds), lines)
    first = min((e.get("first_seen") or "") for e in entries)[:10]
    fails = sum(e.get("count", 1) for e in entries)
    detail = next((e.get("detail") for e in entries if e.get("detail")), "")[:400]
    title = (f"Split {file_path} ({lines} lines) in {repo_id}: too large to index"
             if size else f"Fix ingestion failure: {file_path} in {repo_id}")
    if size:
        action = (
            f"Split it into modules of at most ~{SPLIT_TARGET_LINES} lines, grouped by "
            "responsibility. Make it a pure move: no behaviour change in the same commit, "
            "and keep the old import path working (re-export from the old module or a "
            "package __init__). Give each new module a docstring. If the file is "
            "generated or vendored, exclude it from ingestion instead.")
    else:
        action = (
            "Not a size problem. Reproduce with "
            f"`./.venv/bin/python scripts/replay_dlq.py --apply --repo {repo_id}` "
            "in services/ingestion-worker of code-smriti and read the failure.")
    return (
        f"{title}\n\n"
        f"code-smriti could not fully index this file: it failed ingestion and every "
        f"automatic replay ({', '.join(kinds)}; {fails} failure(s) since {first}). "
        f"It is in the corpus at basic enrichment only, so code search and agents "
        f"see it poorly.\n\n"
        f"What to do: {action}\n\n"
        f"The dead-letter entry clears by itself once the file is gone or processes "
        f"cleanly; no code-smriti change is needed.\n\n"
        f"Last error: {detail}")


def file_task(text: str, size: bool) -> Optional[str]:
    """Create the cos task; return its id, or None if it could not be filed."""
    cos = shutil.which("cos") or os.path.expanduser("~/.local/bin/cos")
    cmd = [cos, "--json", "doc", "create", "--type", "task", "--priority", "medium",
           "--tag", "ingestion", "--tag", "dlq"]
    if size:
        cmd += ["--tag", "file-size"]
    cmd.append(text)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=COS_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.error(f"cos doc create failed: {e}")
        return None
    if out.returncode != 0:
        logger.error(f"cos doc create exited {out.returncode}: {out.stderr.strip()[:300]}")
        return None
    try:
        data = json.loads(out.stdout)
    except ValueError:
        data = {}
    if isinstance(data, dict):
        for key in ("id", "doc_id", "document_id", "_id"):
            if data.get(key):
                return str(data[key])
    # Filed, but the id could not be read: store a marker so it is not refiled.
    return "filed"


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="file tasks and clear entries")
    ap.add_argument("--max-tasks", type=int, default=10, help="tasks to file per run")
    a = ap.parse_args()

    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    from config import WorkerConfig
    from storage.couchbase_client import CouchbaseClient
    from v4.dlq import DeadLetterQueue, is_exhausted

    repos = Path(WorkerConfig().repos_path)
    dlq = DeadLetterQueue(CouchbaseClient())
    exhausted = [e for e in dlq.open_entries(limit=1000) if is_exhausted(e)]

    gone = filed = pending = 0
    for (repo_id, file_path), entries in sorted(group_by_file(exhausted).items()):
        clone = repos / repo_id.replace("/", "_")
        path = clone / file_path
        if clone.is_dir() and not path.exists():
            gone += 1
            print(f"  gone   {repo_id} {file_path}: removing {len(entries)} entry/entries")
            if a.apply:
                for e in entries:
                    dlq.remove_entry(e["document_id"])
            continue
        if any(e.get("cos_task_id") for e in entries):
            continue
        if filed >= a.max_tasks:
            pending += 1
            continue
        lines = line_count(path)
        size = is_size_problem({e.get("kind") for e in entries}, lines)
        print(f"  task   {repo_id} {file_path} ({lines} lines{', size' if size else ''})")
        filed += 1
        if a.apply:
            task_id = file_task(task_text(repo_id, file_path, entries, lines), size)
            if task_id is None:
                return 1
            for e in entries:
                dlq.mark_task_filed(e["document_id"], task_id)

    verb = "" if a.apply else "would be "
    print(f"exhausted files: {len(group_by_file(exhausted))}; {verb}tasked {filed}, "
          f"{verb}cleared {gone} (file gone), left for later runs {pending}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
