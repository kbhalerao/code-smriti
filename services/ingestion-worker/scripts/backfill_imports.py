"""Recompute file_index.metadata.imports with the fixed extractor.

Until 2026-12-05 `FileProcessor.extract_imports` missed `import ... from '...'`
for JS/TS/Svelte/Vue, so most of those files stored no imports, and every
language was capped at 30. likely_cochange builds its import graph from this
field, so the corpus needs the corrected values, not just new ingestion.

Imports are recomputed from each repo's clone at the document's own
`commit_hash` (`git cat-file`), falling back to the working tree, and written
with a sub-document replace of `metadata.imports` only. No LLM, no embedding,
no lock needed: nothing else reads or writes that field during ingestion, and a
file re-ingested meanwhile already carries the fixed extractor's output.

Dry run by default.

    cd services/ingestion-worker
    ./.venv/bin/python scripts/backfill_imports.py                      # all repos, dry run
    ./.venv/bin/python scripts/backfill_imports.py --repo owner/name --apply
"""

import argparse
import os
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).parent.parent))
load_dotenv(Path(__file__).parents[3] / ".env")

from couchbase.auth import PasswordAuthenticator  # noqa: E402
from couchbase.cluster import Cluster  # noqa: E402
from couchbase.exceptions import DocumentNotFoundException, PathNotFoundException  # noqa: E402
from couchbase.options import ClusterOptions, QueryOptions  # noqa: E402
import couchbase.subdocument as SD  # noqa: E402

from v4.file_processor import FileProcessor  # noqa: E402

LANGS = ("javascript", "typescript", "svelte", "vue", "python")
OLD_CAP = 30


def clone_dir(repos_path: Path, repo_id: str) -> Path:
    return repos_path / repo_id.replace("/", "_")


class Blobs:
    """`git cat-file --batch` over one clone: content of <commit>:<path>."""

    def __init__(self, root: Path):
        self.p = subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def get(self, rev: str, path: str):
        self.p.stdin.write(f"{rev}:{path}\n".encode()); self.p.stdin.flush()
        header = self.p.stdout.readline().decode().split()
        if len(header) < 3 or header[1] != "blob":
            return None
        data = self.p.stdout.read(int(header[2])); self.p.stdout.read(1)
        return data.decode("utf-8", errors="ignore")

    def close(self):
        self.p.stdin.close(); self.p.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", action="append", help="limit to repo_id (repeatable)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    repos_path = Path(os.getenv("REPOS_PATH", os.path.expanduser("~/codesmriti-repos")))
    cluster = Cluster("couchbase://localhost", ClusterOptions(
        PasswordAuthenticator("Administrator", os.environ["COUCHBASE_PASSWORD"])))
    coll = cluster.bucket("code_kosha").default_collection()

    where = "type = 'file_index' AND metadata.`language` IN $langs"
    params = {"langs": list(LANGS)}
    if a.repo:
        where += " AND repo_id IN $repos"
        params["repos"] = a.repo
    rows = list(cluster.query(
        f"SELECT META().id AS id, repo_id, file_path, commit_hash, metadata.`language` AS lang, "
        f"metadata.imports AS imports FROM code_kosha WHERE {where}",
        QueryOptions(named_parameters=params)))
    by_repo = defaultdict(list)
    for r in rows:
        by_repo[r["repo_id"]].append(r)

    stats = Counter()
    per_lang = defaultdict(Counter)
    for repo_id, docs in sorted(by_repo.items()):
        root = clone_dir(repos_path, repo_id)
        if not (root / ".git").exists():
            stats["no clone (docs)"] += len(docs)
            continue
        blobs = Blobs(root)
        changed = 0
        for d in docs:
            lang, old = d["lang"], d.get("imports") or []
            # Python's extraction did not change; only its cap did.
            if lang == "python" and len(old) < OLD_CAP:
                stats["python, not capped"] += 1
                continue
            text = blobs.get(d.get("commit_hash") or "HEAD", d["file_path"])
            if text is None:
                p = root / d["file_path"]
                text = p.read_text(errors="ignore") if p.exists() else None
                stats["read from worktree"] += text is not None
            if text is None:
                stats["source not found"] += 1
                continue
            new = FileProcessor.extract_imports(None, text, lang)
            if new == old:
                stats["unchanged"] += 1
                continue
            per_lang[lang]["changed"] += 1
            per_lang[lang]["was empty"] += not old
            changed += 1
            if a.apply:
                try:
                    coll.mutate_in(d["id"], [SD.replace("metadata.imports", new)])
                    stats["written"] += 1
                except (DocumentNotFoundException, PathNotFoundException):
                    stats["doc gone meanwhile"] += 1
        blobs.close()
        if changed:
            print(f"  {repo_id}: {changed} of {len(docs)} file_index docs change")

    print(f"\nfile_index docs considered: {len(rows)}  ({'APPLIED' if a.apply else 'dry run'})")
    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}")
    for lang, c in sorted(per_lang.items()):
        print(f"  {lang}: {c['changed']} change, {c['was empty']} of them stored no imports")


if __name__ == "__main__":
    main()
