"""Likely co-change: which other files a change to these files will probably need.

Ranks every file in a repo by fusing two signals that were measured to predict
co-change on real history, and that each catch pairs the other misses:

- **folder**: same leaf folder, then (Python only) same app, the nearest
  ancestor holding ``apps.py``;
- **import graph**: personalized PageRank from the seed files over the
  undirected import graph built from ``file_index.metadata.imports``.

They are combined by reciprocal-rank fusion, the folder ranking weighted per
language (``Profile``). A candidate a signal gives no evidence for (different
app; unreachable in the graph) gets nothing from it.

Python and JS/TS/Svelte/Vue are supported. Python imports resolve as dotted
modules from the repo root and from any directory holding manage.py or a src/
layout; ES specifiers resolve relative to the file, or through ``$lib``/``@``/
``~`` from the file's package root (its ``src/``), so monorepos work.
Migrations, tests, stories, type declarations and root-level files are
excluded: they import everything and were excluded from the evaluation.

Evaluation (2026-12-05): recall@k of the files a commit actually co-changed,
one seed file at a time, commits weighted equally. Python from the corpus
(``scripts/eval_likely_cochange.py``); SvelteKit from each clone's git history
with imports extracted by the fixed ingestion regex, which is what the corpus
holds once ``scripts/backfill_imports.py`` has run.

    repo                          commits  @5    @10   @20   @40   vs graph-only @10
    kbhalerao/labcore             166      0.31  0.43  0.56  0.68  +0.12 (sig.)
    kbhalerao/agkit.io-backend    47       0.48  0.63  0.73  0.79  +0.15 (sig.)
    SvelteKit A*                  479      0.27  0.40  0.55  0.69  +0.01 (tie)
    SvelteKit B*                  267      0.27  0.41  0.51  0.58  +0.02 (sig.)
    SvelteKit C*                  237      0.33  0.45  0.59  0.69  +0.06 (sig.)
    SvelteKit D (held out)        304      0.29  0.42  0.56  0.68  (fork: +0.01 sig.)
    SvelteKit E (held out)        219      0.27  0.37  0.48  0.59  +0.04 (sig.)
    SvelteKit F (held out)        44       0.31  0.40  0.53  0.67  +0.05
    SvelteKit G (held out)        81       0.29  0.38  0.53  0.69  +0.05 (sig.)
    SvelteKit H (held out)        56       0.26  0.40  0.56  0.70  +0.03
    (* the three the SvelteKit folder weight was tuned on. Repos other than
    labcore and agkit.io-backend are anonymised here; their per-repo numbers
    live in the gitignored measured_recall.local.json beside this module.)

Fusion beat folder-only everywhere and was never significantly worse than
graph-only at any k; "sig." = paired-bootstrap 95% CI excludes zero. A
prototype also held Python commits out by date and fusion held up there.
Co-change *history* was tested as a third signal and rejected: 35-55% of the
files a held-out commit touches have no prior co-change, and adding it never
helped and sometimes hurt.
"""

from __future__ import annotations

import json
import posixpath
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from couchbase.options import QueryOptions
from loguru import logger
from pydantic import BaseModel

from app.database.couchbase_client import CouchbaseClient

RRF_K = 60
PPR_ALPHA = 0.85
PPR_ITERATIONS = 100
PPR_TOL = 1e-10
CACHE_TTL_SECONDS = 600
MIN_GRAPH_FILES = 20

# Measured recall@k of the fused ranking, per repo. Quoted in every response so
# the caller reads a rank against what that rank has historically been worth.
MEASURED_RECALL: Dict[str, Dict[int, float]] = {
    "kbhalerao/labcore": {5: 0.31, 10: 0.43, 20: 0.56, 40: 0.68},
    "kbhalerao/agkit.io-backend": {5: 0.48, 10: 0.63, 20: 0.73, 40: 0.79},
}
# Measurements on repos that must not be named in this (public) repository are
# kept in a gitignored JSON file beside this module: {"owner/name": {"5": 0.27,
# ...}}. The api-server image copies app/ whole, so a local build picks it up.
MEASURED_RECALL_LOCAL = Path(__file__).with_name("measured_recall.local.json")


def _load_local_recall(path: Path) -> Dict[str, Dict[int, float]]:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning(f"cochange: ignoring unreadable {path.name}: {e}")
        return {}
    return {repo: {int(k): float(v) for k, v in ks.items()} for repo, ks in raw.items()}


MEASURED_RECALL.update(_load_local_recall(MEASURED_RECALL_LOCAL))

GUIDE_COMMON = """\
How to read this ranking
- It predicts which files a change will ALSO touch, from two signals: folder
  proximity and import-graph proximity (personalized PageRank). It is a
  checklist for completeness, not proof of a dependency.
- The score is a fused rank (reciprocal-rank fusion), meaningful only as an
  order within this response. Do not compare scores across calls or repos.
- Measured on real commits across 2 Python and 9 SvelteKit repos, the top 5
  held 24-48% of the files that actually changed together, the top 10 37-63%,
  the top 40 58-79%. Most of a list is NOT going to change; read it top down
  and stop when entries stop looking relevant to the change you are making.
- It is NOT a modularity score. A well-modularised change touches few files
  and leaves little to predict; a high-scoring list can just mean dense
  coupling. Use it to scope a change, not to judge the design.
"""

GUIDE_PYTHON = """\
Python (Django): strength = how much more often such pairs co-changed than a
random pair (labcore, agkit.io-backend):
    strong   (12-54x) same folder with a direct import or 2 hops; same app
             with a direct import
    moderate (5-14x)  direct import across apps; same folder with no link;
             same app at 2 hops
    weak     (<2x)    everything else -- barely better than chance
  Blind spots: Django settings and root URL registration (reached via
  django.conf / include(), not imports), string model references
  ('app.Model'), templates, migrations, tests. About a fifth of co-change was
  across apps with no import path, much of it a settings module changing with
  an app: check the config hubs yourself.
"""

GUIDE_JS = """\
JS/TS/Svelte (SvelteKit): a direct import is the signal; sharing a folder is
weaker than in Python because component folders are flat and large. Strength
from 4 SvelteKit repos:
    strong   (13-161x) a direct import, in either direction, any folder
    moderate (1-32x)   same folder at 2 hops or with no link -- varies a lot
                       by repo, from barely-above-chance to strong
    weak     (<3x)     another folder at 2+ hops or with no link
  Blind spots: a page and the endpoint it calls with fetch('/api/...')
  (src/routes/api/**/+server.*) are coupled over HTTP, not by import; so are
  shared schemas used on both sides, root layouts and hooks. 17-37% of
  co-change was across folders with no import path, concentrated there. If the
  file you are changing fetches an endpoint, open that +server file yourself.
  Generated ./$types and asset imports are not files and are ignored.
"""


# =============================================================================
# Response models
# =============================================================================

class CochangeCandidate(BaseModel):
    file_path: str
    rank: int
    score: float
    folder: str            # "same folder" | "same app" | "-"
    imports: str           # "imports seed" | "imported by seed" | "both" | "2 hops" | "indirect" | "-"
    strength: str          # "strong" | "moderate" | "weak" -- see strength_of
    graph_rank: Optional[int] = None
    folder_rank: Optional[int] = None


class LikelyCochangeResult(BaseModel):
    repo_id: str
    seeds: List[str]
    unmatched_seeds: List[str]
    candidates: List[CochangeCandidate]
    graph_files: int
    graph_edges: int
    measured_recall: Dict[int, float]
    config_hubs: List[str]
    guide: str
    supported: bool
    note: str = ""


# =============================================================================
# Graph construction (pure; unit-tested)
# =============================================================================

JS_EXTS = (".svelte", ".ts", ".js", ".tsx", ".jsx", ".mjs", ".vue")
JS_EXCLUDED_DIRS = {"node_modules", "tests", "test", "e2e", "__tests__", "__mocks__",
                    "static", "build", "dist", ".svelte-kit"}
# Path aliases. SvelteKit always defines $lib; @/ and ~/ are the common Vite
# conventions. Per-repo aliases live in svelte.config.js / tsconfig.json, which
# the corpus does not hold; every SvelteKit repo measured used only $lib.
JS_ALIASES = {"$lib": "src/lib", "@": "src", "~": "src"}


@dataclass(frozen=True)
class Profile:
    """How much the folder signal is worth, per language, from measured history.

    Python (Django): leaf folder then app (apps.py) both carry signal, and the
    folder ranking is fused at full weight. SvelteKit: folders are flat and
    large (src/lib/components) and route segments are too coarse to be an app,
    so the app level is dropped and the folder ranking fused at 0.3. Tuned on
    SvelteKit repos A, B and C; checked on held-out
    repos (see module docstring).
    """
    folder_weight: float
    use_app: bool


PROFILES = {"python": Profile(1.0, True), "js": Profile(0.3, False)}


def lang_of(path: str) -> Optional[str]:
    if path.endswith(".py"):
        return "python"
    if path.endswith(JS_EXTS):
        return "js"
    return None


def excluded(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    if len(parts) == 1:
        return True  # root-level scripts and config
    if lang_of(path) == "js":
        return (
            bool(JS_EXCLUDED_DIRS & set(parts))
            or re.search(r"\.(test|spec)\.\w+$", name) is not None
            or name.endswith(".d.ts")
            or "stories" in name
        )
    return "migrations" in parts or "tests" in parts or name.startswith("test")


def module_name(path: str) -> str:
    m = path[:-3].replace("/", ".")
    return m[: -len(".__init__")] if m.endswith(".__init__") else m


def python_modules(files: List[str], all_paths: Set[str]) -> Dict[str, str]:
    """Dotted module name -> file, from the repo root and from source roots.

    A Django project in a subdirectory (backend/manage.py) imports its apps as
    ``apps.accounts``, not ``backend.apps.accounts``, so every directory that
    holds manage.py, or is a ``src`` layout, is also a root. Names from the repo
    root win on a clash.
    """
    roots = {p.rsplit("/", 1)[0] + "/" for p in all_paths if p.endswith("/manage.py")}
    roots |= {p[: p.find("src/") + 4] for p in files if p.startswith("src/") or "/src/" in p}
    by_module: Dict[str, str] = {}
    for p in files:
        by_module[module_name(p)] = p
    for p in files:
        for r in roots:
            if p.startswith(r):
                by_module.setdefault(module_name(p[len(r):]), p)
    return by_module


def resolve_import(src: str, imp: str, by_module: Dict[str, str]) -> Optional[str]:
    """Map an import string from ``src`` to a file in the repo, or None.

    Relative imports are resolved against src's package. The longest in-repo
    dotted prefix wins, so ``from pkg.mod import Name`` (stored as ``pkg.mod``)
    and ``import pkg.mod.sub`` both land on the deepest file that exists.
    """
    if imp.startswith("."):
        level = len(imp) - len(imp.lstrip("."))
        package = src[:-3].split("/")[:-1]
        if level > 1:
            package = package[: len(package) - (level - 1)]
        rest = imp.lstrip(".")
        imp = ".".join(package + ([rest] if rest else []))
    parts = imp.split(".")
    while parts:
        hit = by_module.get(".".join(parts))
        if hit:
            return hit
        parts.pop()
    return None


def resolve_js_import(src: str, spec: str, paths: Set[str]) -> Optional[str]:
    """Map an ES module specifier from ``src`` to a file in the repo, or None.

    Relative specifiers resolve against src's directory, aliased ones through
    JS_ALIASES; bare package names are external. Extensions are tried the way
    Vite resolves them, including TypeScript's `.js`-means-`.ts` convention.
    SvelteKit's generated ``./$types`` and asset imports resolve to nothing,
    correctly: they are not source files.
    """
    if spec.startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(src), spec))
    else:
        head, _, rest = spec.partition("/")
        if head not in JS_ALIASES:
            return None
        # Aliases are relative to the importing file's package root: the path
        # up to its src/ directory. In a monorepo (frontend/src/...) that is
        # frontend/, not the repo root.
        i = ("/" + src).find("/src/")
        root = src[:i] if i > 0 else ""
        base = root + JS_ALIASES[head] + ("/" + rest if rest else "")
    stem = re.sub(r"\.(js|mjs)$", "", base)
    candidates = [base] + [stem + e for e in (".ts", ".js", ".svelte", ".tsx", ".jsx",
                                                ".svelte.ts", ".svelte.js", ".mjs", ".vue")]
    candidates += [base + e for e in ("/index.ts", "/index.js", "/index.svelte")]
    for c in candidates:
        if c in paths:
            return c
    return None


def app_of(path: str, app_dirs: Set[str]) -> str:
    """Nearest ancestor directory holding apps.py, else the top-level directory."""
    parts = path.split("/")[:-1]
    for i in range(len(parts), 0, -1):
        d = "/".join(parts[:i])
        if d in app_dirs:
            return d
    return parts[0] if parts else ""


def config_hubs(paths: Set[str]) -> List[str]:
    """Files whose coupling imports cannot show: settings and URL roots.

    The Django project package is the directory holding wsgi.py or asgi.py;
    its modules (settings under any name, root urls, routing) are reached via
    DJANGO_SETTINGS_MODULE and include(), not imports. Settings-named files
    elsewhere are added. labcore's settings are ``labcore/base.py``, so the
    name alone is not enough.
    """
    project_dirs = {p.rsplit("/", 1)[0] for p in paths if p.endswith(("/wsgi.py", "/asgi.py"))}
    hubs = set()
    for p in paths:
        d, _, name = p.rpartition("/")
        if "tests" in p.split("/") or name in ("__init__.py", "wsgi.py", "asgi.py"):
            continue
        if d in project_dirs or re.search(r"settings", name):
            hubs.add(p)
        # SvelteKit: hooks and the root layouts wrap every route without being
        # imported by any of them.
        elif re.search(r"(^|/)src/hooks\.(server|client)\.[jt]s$", p) or re.search(
                r"(^|/)src/routes/(\([^/]+\)/)?\+layout(\.server)?\.(svelte|[jt]s)$", p):
            hubs.add(p)
    # settings first: they are where the unexplained co-change concentrated
    return sorted(hubs, key=lambda p: ("settings" not in p and not p.endswith("/base.py") and "hooks" not in p, p))


@dataclass
class RepoGraph:
    adj: Dict[str, Dict[str, float]] = field(default_factory=dict)   # undirected, weighted
    out: Dict[str, Set[str]] = field(default_factory=dict)           # directed: file -> imported files
    app: Dict[str, str] = field(default_factory=dict)
    leaf: Dict[str, str] = field(default_factory=dict)
    lang: Dict[str, str] = field(default_factory=dict)
    config_hubs: List[str] = field(default_factory=list)

    @property
    def files(self) -> List[str]:
        return sorted(self.adj)

    @property
    def edge_count(self) -> int:
        return sum(len(v) for v in self.adj.values()) // 2


def build_graph(file_imports: Dict[str, List[str]]) -> RepoGraph:
    """Build the graph from {source file path: import strings}.

    Python and JS/TS/Svelte files share one graph but never link to each other;
    each resolves its own imports. A JS file's "app" is its own folder, so the
    app level contributes nothing for it (see Profile).
    """
    all_paths = {p for p in file_imports if lang_of(p)}
    app_dirs = {p.rsplit("/", 1)[0] for p in all_paths if p.endswith("/apps.py")}
    files = {p: file_imports[p] for p in all_paths if not excluded(p)}
    by_module = python_modules([p for p in files if lang_of(p) == "python"], all_paths)

    g = RepoGraph()
    for p in files:
        g.adj[p] = {}
        g.out[p] = set()
        g.leaf[p] = p.rsplit("/", 1)[0]
        g.app[p] = app_of(p, app_dirs) if PROFILES[lang_of(p)].use_app else g.leaf[p]
        g.lang[p] = lang_of(p)
    for p, imps in files.items():
        js = g.lang[p] == "js"
        for imp in imps or []:
            t = resolve_js_import(p, imp, all_paths) if js else resolve_import(p, imp, by_module)
            if t is None or t == p or t not in files:
                continue
            g.out[p].add(t)
            g.adj[p][t] = g.adj[p].get(t, 0.0) + 1.0
            g.adj[t][p] = g.adj[t].get(p, 0.0) + 1.0
    g.config_hubs = config_hubs(all_paths)
    return g


def strength_of(folder: str, imports: str, lang: str = "python") -> str:
    """Tier a candidate by its labels, from measured co-change lift.

    Lift = share of co-changing pairs with these labels / share of all pairs
    with them (labcore, agkit.io-backend; 2026-12-05):

        same folder + direct    50x / 54x     same folder + no link   7x / 5x
        same folder + 2 hops    24x / 15x     same app + 2 hops       6x / 14x
        same app + direct       30x / 12x     other app + direct     12x / 6x
        same app + no link     1.7x / 1.9x    other app + 2 hops    1.7x / 1.5x
    """
    direct = imports in ("imports seed", "imported by seed", "both")
    two = imports == "2 hops"
    if lang == "js":
        # SvelteKit repos A / D / C / B (module docstring):
        #   direct, same folder 161/58/61/13x   direct, other folder 88/42/28/22x
        #   same folder, 2 hops 32/10/14/12x    same folder, no link 11/1.3/12/2.3x
        #   other folder, 2 hops 3.0/1.5/1.5/1.7x
        if direct:
            return "strong"
        return "moderate" if folder == "same folder" else "weak"
    if (folder == "same folder" and (direct or two)) or (folder == "same app" and direct):
        return "strong"
    if direct or folder == "same folder" or (folder == "same app" and two):
        return "moderate"
    return "weak"


def personalized_pagerank(adj: Dict[str, Dict[str, float]], seeds: Iterable[str]) -> Dict[str, float]:
    """Power iteration matching networkx.pagerank(personalization=seeds, weight=...).

    Dangling mass (isolated nodes) returns to the seeds, as networkx does when
    ``dangling`` is unset.
    """
    seeds = [s for s in seeds if s in adj]
    if not seeds:
        return {}
    p = {s: 1.0 / len(seeds) for s in seeds}
    wsum = {n: sum(nb.values()) for n, nb in adj.items()}
    x = dict(p)
    for _ in range(PPR_ITERATIONS):
        nxt: Dict[str, float] = defaultdict(float)
        dangling = 0.0
        for n, v in x.items():
            if wsum[n] == 0:
                dangling += v
                continue
            for m, w in adj[n].items():
                nxt[m] += PPR_ALPHA * v * w / wsum[n]
        for s, ps in p.items():
            nxt[s] += (PPR_ALPHA * dangling + (1 - PPR_ALPHA)) * ps
        err = sum(abs(nxt.get(n, 0.0) - x.get(n, 0.0)) for n in set(nxt) | set(x))
        x = dict(nxt)
        if err < len(adj) * PPR_TOL:
            break
    return x


def _ranks(scores: Dict[str, float], exclude: Set[str]) -> Dict[str, float]:
    """Tied scores share their average rank: the expected rank under a random
    tie-break.

    The folder signal is coarse (every file in a folder ties). Ordinal ranks
    would let alphabetical order pick which sibling gets the fusion credit, and
    giving every tied file the best rank lets a 200-file folder flood the top
    with siblings that each look as good as the best graph hit. Average ranks
    fixed both: on SvelteKit repos top-40 recall went 0.49 -> 0.67, and labcore
    did not drop (0.295 -> 0.306 at top 5).
    """
    order = sorted((n for n, s in scores.items() if s > 0 and n not in exclude), key=lambda n: -scores[n])
    ranks: Dict[str, float] = {}
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        for n in order[i:j + 1]:
            ranks[n] = (i + j) / 2
        i = j + 1
    return ranks


def rank_cochange(g: RepoGraph, seeds: List[str], limit: int = 20) -> List[CochangeCandidate]:
    seedset = set(seeds)
    folder_score: Dict[str, float] = defaultdict(float)
    for s in seeds:
        for n in g.adj:
            folder_score[n] += 2.0 * (g.leaf[n] == g.leaf[s]) + (g.app[n] == g.app[s])
    ppr = personalized_pagerank(g.adj, seeds)
    fr = _ranks(folder_score, seedset)
    gr = _ranks(ppr, seedset)
    fw = sum(PROFILES[g.lang[s]].folder_weight for s in seeds) / len(seeds)
    fused = {
        n: (fw / (RRF_K + fr[n]) if n in fr else 0.0) + (1.0 / (RRF_K + gr[n]) if n in gr else 0.0)
        for n in g.adj if n not in seedset
    }
    order = sorted((n for n, s in fused.items() if s > 0), key=lambda n: (-fused[n], n))[:limit]

    direct_out = set().union(*(g.out[s] for s in seeds))
    direct_in = {n for n in g.adj if g.out[n] & seedset}
    two_hop = {m for s in seeds for n in g.adj[s] for m in g.adj[n]}

    out = []
    for i, n in enumerate(order):
        if any(g.leaf[n] == g.leaf[s] for s in seeds):
            folder = "same folder"
        elif any(g.app[n] == g.app[s] for s in seeds):
            folder = "same app"
        else:
            folder = "-"
        if n in direct_out and n in direct_in:
            link = "both"
        elif n in direct_out:
            link = "imported by seed"
        elif n in direct_in:
            link = "imports seed"
        elif n in two_hop:
            link = "2 hops"
        elif n in gr:
            link = "indirect"
        else:
            link = "-"
        out.append(CochangeCandidate(
            file_path=n, rank=i + 1, score=round(fused[n], 5), folder=folder, imports=link,
            strength=strength_of(folder, link, g.lang[n]),
            graph_rank=int(gr[n]) + 1 if n in gr else None,
            folder_rank=int(fr[n]) + 1 if n in fr else None,
        ))
    return out


# =============================================================================
# Loading (Couchbase) and the entry point
# =============================================================================

_cache: Dict[Tuple[str, str], Tuple[float, RepoGraph]] = {}


async def load_repo_graph(db: CouchbaseClient, repo_id: str, tenant_id: str) -> RepoGraph:
    key = (tenant_id, repo_id)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_SECONDS:
        return hit[1]
    # file_index can hold superseded generations of a path (nothing purges them
    # on every path); keep the newest per file, as ingestion's newest_per_key does.
    rows = await db.query(
        f"SELECT file_path, metadata.`language` AS lang, metadata.imports AS imports, "
        f"version.created_at AS created FROM `{tenant_id}` "
        f"WHERE type = 'file_index' AND repo_id = $repo_id",
        QueryOptions(named_parameters={"repo_id": repo_id}),
    )
    newest: Dict[str, dict] = {}
    for r in rows:
        fp = r.get("file_path") or ""
        if not lang_of(fp):
            continue
        if fp not in newest or (r.get("created") or "") > (newest[fp].get("created") or ""):
            newest[fp] = r
    g = build_graph({fp: r.get("imports") or [] for fp, r in newest.items()})
    _cache[key] = (time.monotonic(), g)
    logger.info(f"cochange graph {repo_id}: {len(g.adj)} files, {g.edge_count} edges")
    return g


def _match_seed(seed: str, files: List[str]) -> Optional[str]:
    seed = seed.lstrip("./")
    if seed in files:
        return seed
    hits = [f for f in files if f.endswith("/" + seed) or seed.endswith("/" + f)]
    return hits[0] if len(hits) == 1 else None


def guide_for(langs: Iterable[str]) -> str:
    langs = set(langs)
    parts = [GUIDE_COMMON]
    if "python" in langs:
        parts.append(GUIDE_PYTHON)
    if "js" in langs:
        parts.append(GUIDE_JS)
    return "\n".join(parts)


async def likely_cochange(
    db: CouchbaseClient, repo_id: str, changed_files: List[str], limit: int = 20,
    tenant_id: str = "code_kosha",
) -> LikelyCochangeResult:
    g = await load_repo_graph(db, repo_id, tenant_id)
    files = g.files
    base = dict(
        repo_id=repo_id, graph_files=len(files), graph_edges=g.edge_count,
        measured_recall=MEASURED_RECALL.get(repo_id, {}), config_hubs=g.config_hubs[:10],
        guide=guide_for(set(g.lang.values())),
    )
    if len(files) < MIN_GRAPH_FILES:
        return LikelyCochangeResult(
            seeds=[], unmatched_seeds=changed_files, candidates=[], supported=False,
            note=f"Only {len(files)} indexed Python or JS/TS/Svelte files; too few to rank.",
            **base,
        )
    seeds, unmatched = [], []
    for s in changed_files:
        m = _match_seed(s, files)
        (seeds.append(m) if m else unmatched.append(s))
    note = ""
    if unmatched:
        note = ("Unmatched seeds are not in the graph: not Python or JS/TS/Svelte, a "
                "migration, test or root-level config file, not indexed, or ambiguous "
                "(give the repo-relative path).")
    if not seeds:
        return LikelyCochangeResult(seeds=[], unmatched_seeds=unmatched, candidates=[],
                                    supported=True, note=note, **base)
    if len(seeds) > 1:
        note = (note + " " if note else "") + (
            "Several seeds are ranked jointly; the measured recall is for one seed at a time.")
    base["guide"] = guide_for(g.lang[s] for s in seeds)
    return LikelyCochangeResult(
        seeds=seeds, unmatched_seeds=unmatched, candidates=rank_cochange(g, seeds, limit),
        supported=True, note=note, **base,
    )
