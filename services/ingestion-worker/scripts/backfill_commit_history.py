#!/usr/bin/env python3
"""
Restore `commit_index` history that full rebuilds erased.

Until 2026-12-07 a rebuild ran `DELETE ... WHERE repo_id = $r` before writing,
and then re-ingested only the commits since the stored one. Every rebuild
therefore cut the repo's commit history back to that range. On 2026-12-07, 38
repos were short of 90% of their `git log --no-merges` count, about 14.7k
commits in all. cos's velocity view and the digest read this history.

For each repo whose `commit_index` count is under --min-ratio of its git history,
this re-ingests the whole history through the same `_ingest_commits` the
pipeline uses. Commit documents are upserted under an id derived from
(repo, hash), so existing ones are overwritten in place and a rerun is harmless.
It does not touch code documents or move the commits index.

Each commit is embedded (~48/s), so 15k commits take about 5-10 minutes.
Dry run unless --apply. --apply takes the ingestion lock.
"""
import argparse
import fcntl
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from loguru import logger


def git_count(path: Path) -> int:
    out = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=path, capture_output=True, text=True, timeout=30,
    )
    return int(out.stdout.strip() or 0) if out.returncode == 0 else 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write documents (default: dry run)")
    ap.add_argument("--repo", default=None, help="limit to one repo_id")
    ap.add_argument("--min-ratio", type=float, default=0.9,
                    help="backfill repos holding fewer than this share of their history")
    args = ap.parse_args()

    load_dotenv(Path(__file__).resolve().parents[3] / ".env")

    from v4.incremental.runner import IngestionRunner
    from v4.incremental.updater import IncrementalUpdater

    lock_fd = None
    if args.apply:
        lock_fd = open(IngestionRunner.LOCK_FILE, "a+")
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fd.close()
            print("The ingestion lock is held (a drain is running). Try again when it is idle.")
            return 1
        lock_fd.seek(0)
        lock_fd.truncate(0)
        lock_fd.write(f"pid={os.getpid()}\nbackfill_commit_history\n")
        lock_fd.flush()

    try:
        u = IncrementalUpdater(dry_run=not args.apply, enable_llm=False)
        have = {
            r["repo_id"]: r["n"] for r in u.cb_client.cluster.query(
                "SELECT repo_id, COUNT(*) n FROM `code_kosha` "
                "WHERE type = 'commit_index' GROUP BY repo_id")
        }
        repos = [args.repo] if args.repo else sorted(u.repo_lifecycle.get_commits_index())

        short = []
        for repo_id in repos:
            path = u.repo_lifecycle.repo_id_to_path(repo_id)
            if not path.exists():
                continue
            expected = git_count(path)
            held = have.get(repo_id, 0)
            if expected and held < args.min_ratio * expected:
                short.append((repo_id, path, held, expected))

        print(f"{len(short)} repo(s) short of history; "
              f"{sum(e - h for _, _, h, e in short)} commits missing")
        for repo_id, path, held, expected in short:
            print(f"  {repo_id}: {held} of {expected}")
            if args.apply:
                n = u._ingest_commits(repo_id, path)
                logger.info(f"{repo_id}: wrote {n} commit documents")
        if not args.apply:
            print("Dry run. Pass --apply to write.")
        return 0
    finally:
        if lock_fd is not None:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            lock_fd.close()


if __name__ == "__main__":
    sys.exit(main())
