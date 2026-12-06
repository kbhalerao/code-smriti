"""Measure likely_cochange against a repo's commit history.

For every commit touching 2-30 graph files, each touched file in turn is the
seed; recall@k is the share of the commit's other graph files that the ranking
puts in its top k. Commits are weighted equally. Folder-only and graph-only
rankings are reported alongside, so a repo where fusion does not help shows it.

This is what produced MEASURED_RECALL in app/rag/cochange.py. Re-run it before
quoting numbers for a new repo, and add the repo there if they hold.

    cd services/api-server
    uv run python scripts/eval_likely_cochange.py kbhalerao/labcore
    uv run python scripts/eval_likely_cochange.py kbhalerao/agkit.io-backend --since 2026-09-01
"""

import argparse
import os
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from couchbase.auth import PasswordAuthenticator
from couchbase.cluster import Cluster
from couchbase.options import ClusterOptions, QueryOptions
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).parent.parent))
from app.rag.cochange import _ranks, build_graph, lang_of, personalized_pagerank, rank_cochange  # noqa: E402

KS = (5, 10, 20, 40)


def load(repo, since):
    load_dotenv(Path(__file__).parents[3] / ".env")
    c = Cluster("couchbase://localhost", ClusterOptions(
        PasswordAuthenticator("Administrator", os.environ["COUCHBASE_PASSWORD"])))
    opts = QueryOptions(named_parameters={"r": repo})
    files = list(c.query(
        "SELECT file_path, metadata.imports AS imports, version.created_at AS created FROM code_kosha "
        "WHERE type='file_index' AND repo_id=$r", opts))
    commits = list(c.query(
        "SELECT commit_date, metadata.files_changed AS files FROM code_kosha "
        "WHERE type='commit_index' AND repo_id=$r", opts))
    newest = {}
    for r in files:
        fp = r["file_path"]
        if lang_of(fp) and (fp not in newest or (r.get("created") or "") > (newest[fp].get("created") or "")):
            newest[fp] = r
    g = build_graph({fp: r.get("imports") or [] for fp, r in newest.items()})
    commits = [x for x in commits if not since or x["commit_date"] >= since]
    return g, commits


def single_signal(g, seed, which):
    if which == "folder":
        sc = {n: 2.0 * (g.leaf[n] == g.leaf[seed]) + (g.app[n] == g.app[seed]) for n in g.adj}
    else:
        sc = personalized_pagerank(g.adj, [seed])
    r = _ranks(sc, {seed})
    # break ties randomly, as an agent reading a tied list would
    rnd = random.Random(seed)
    return sorted(r, key=lambda n: (r[n], rnd.random()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("--since", help="only commits on/after this ISO date")
    a = ap.parse_args()
    g, commits = load(a.repo, a.since)
    nodes = set(g.adj)
    evals = [sorted(set(x["files"] or []) & nodes) for x in commits]
    evals = [f for f in evals if 2 <= len(f) <= 30]
    print(f"{a.repo}: graph {len(nodes)} files / {g.edge_count} edges; "
          f"{len(evals)} usable commits of {len(commits)}")
    if not evals:
        return
    rankers = {
        "fused (shipped)": lambda s: [c.file_path for c in rank_cochange(g, [s], limit=max(KS))],
        "folder only": lambda s: single_signal(g, s, "folder"),
        "graph only": lambda s: single_signal(g, s, "graph"),
    }
    per = defaultdict(list)
    for name, fn in rankers.items():
        for fs in evals:
            rows = []
            for s in fs:
                ranked, others = fn(s), set(fs) - {s}
                rows.append([len(others & set(ranked[:k])) / len(others) for k in KS])
            per[name].append([statistics.mean(col) for col in zip(*rows)])
    print(f"{'ranker':18}" + "".join(f"{'@' + str(k):>8}" for k in KS))
    for name, v in per.items():
        print(f"{name:18}" + "".join(f"{statistics.mean(x[i] for x in v):8.3f}" for i in range(len(KS))))
    for other in ("folder only", "graph only"):
        cis = []
        for i, k in enumerate(KS):
            d = [x[i] - y[i] for x, y in zip(per["fused (shipped)"], per[other])]
            rnd = random.Random(1)
            ms = sorted(statistics.mean(rnd.choice(d) for _ in d) for _ in range(2000))
            cis.append(f"@{k} {statistics.mean(d):+.3f} [{ms[50]:+.3f},{ms[1949]:+.3f}]")
        print(f"fused - {other}: " + "  ".join(cis))


if __name__ == "__main__":
    main()
