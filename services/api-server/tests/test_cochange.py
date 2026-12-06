"""Tests for likely co-change: import resolution, app detection, PPR, ranking."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.rag.cochange import (
    app_of,
    config_hubs,
    strength_of,
    build_graph,
    excluded,
    personalized_pagerank,
    rank_cochange,
    resolve_import,
    resolve_js_import,
    _ranks,
    guide_for,
)

BY_MODULE = {
    "clients": "clients/__init__.py",
    "clients.models": "clients/models/__init__.py",
    "clients.models.farm": "clients/models/farm.py",
    "clients.views": "clients/views.py",
    "common.utils": "common/utils.py",
}


@pytest.mark.parametrize("src,imp,want", [
    ("clients/views.py", "clients.models", "clients/models/__init__.py"),
    ("clients/views.py", "clients.models.farm", "clients/models/farm.py"),
    # `from clients.models.farm import Farm` is stored as the module; a deeper
    # attribute path falls back to the longest prefix that is a file.
    ("clients/views.py", "clients.models.farm.Farm", "clients/models/farm.py"),
    ("clients/views.py", ".models", "clients/models/__init__.py"),
    ("clients/models/farm.py", "..views", "clients/views.py"),
    ("clients/models/farm.py", ".", "clients/models/__init__.py"),
    ("clients/views.py", "django.db", None),
    ("clients/views.py", "common.missing", None),
])
def test_resolve_import(src, imp, want):
    assert resolve_import(src, imp, BY_MODULE) == want


def test_app_is_nearest_apps_py_else_top_dir():
    dirs = {"tier1apps/clients", "orders"}
    assert app_of("tier1apps/clients/models/farm.py", dirs) == "tier1apps/clients"
    assert app_of("orders/views.py", dirs) == "orders"
    assert app_of("network_helpers/x.py", dirs) == "network_helpers"


@pytest.mark.parametrize("path,skip", [
    ("manage.py", True),
    ("clients/migrations/0001_initial.py", True),
    ("clients/tests/test_models.py", True),
    ("clients/test_views.py", True),
    ("clients/views.py", False),
])
def test_excluded(path, skip):
    assert excluded(path) is skip


def test_ppr_matches_networkx_on_small_graph():
    nx = pytest.importorskip("networkx")
    edges = [("a", "b", 2), ("b", "c", 1), ("c", "d", 1), ("a", "c", 1), ("e", "f", 1)]
    G = nx.Graph()
    G.add_weighted_edges_from(edges)
    G.add_node("iso")
    adj = {n: {m: d["weight"] for m, d in G[n].items()} for n in G}
    # networkx defaults to a uniform start and tol=1e-6, which leaves residual
    # mass on the unreachable component; start at the seed for the exact answer.
    want = nx.pagerank(G, personalization={"a": 1}, nstart={"a": 1}, weight="weight", tol=1e-12, max_iter=1000)
    got = personalized_pagerank(adj, ["a"])
    for n in G:
        assert got.get(n, 0.0) == pytest.approx(want[n], abs=1e-6)


def _graph():
    return build_graph({
        "shop/apps.py": [],
        "shop/models.py": [],
        "shop/views.py": ["shop.models", "billing.invoice"],
        "shop/admin.py": ["shop.models"],
        "billing/apps.py": [],
        "billing/invoice.py": ["shop.models"],
        "billing/tax.py": [],
        "reports/apps.py": [],
        "reports/monthly.py": [],
        "proj/settings.py": [],
        "shop/migrations/0001_initial.py": ["shop.models"],
    })


def test_ranking_prefers_both_signals_and_labels_them():
    g = _graph()
    assert "shop/migrations/0001_initial.py" not in g.adj
    assert g.config_hubs == ["proj/settings.py"]
    out = rank_cochange(g, ["shop/models.py"], limit=10)
    paths = [c.file_path for c in out]
    assert "shop/models.py" not in paths
    # same folder AND imports the seed beats cross-app import, beats folder-only
    assert paths.index("shop/views.py") < paths.index("billing/invoice.py")
    views = next(c for c in out if c.file_path == "shop/views.py")
    assert (views.folder, views.imports) == ("same folder", "imports seed")
    inv = next(c for c in out if c.file_path == "billing/invoice.py")
    assert (inv.folder, inv.imports) == ("-", "imports seed")
    # no folder relation and no graph path: no evidence, not listed
    assert "reports/monthly.py" not in paths
    assert [c.rank for c in out] == list(range(1, len(out) + 1))


@pytest.mark.parametrize("folder,imports,want", [
    ("same folder", "imports seed", "strong"),
    ("same folder", "2 hops", "strong"),
    ("same app", "both", "strong"),
    ("-", "imported by seed", "moderate"),
    ("same folder", "-", "moderate"),
    ("same folder", "indirect", "moderate"),
    ("same app", "2 hops", "moderate"),
    ("same app", "indirect", "weak"),
    ("-", "2 hops", "weak"),
])
def test_strength_tiers(folder, imports, want):
    assert strength_of(folder, imports) == want


def test_config_hubs_find_project_package_and_settings_by_any_name():
    paths = {
        "labcore/wsgi.py", "labcore/asgi.py", "labcore/__init__.py", "labcore/base.py",
        "labcore/urls.py", "organizations/app_settings.py", "clients/views.py",
        "clients/tests/settings.py",
    }
    assert config_hubs(paths) == [
        "labcore/base.py", "organizations/app_settings.py", "labcore/urls.py",
    ]


JS_PATHS = {
    "src/lib/components/Card.svelte",
    "src/lib/api/index.ts",
    "src/lib/stores/session.svelte.ts",
    "src/lib/util.ts",
    "src/routes/farms/+page.svelte",
    "src/routes/farms/+page.ts",
}


@pytest.mark.parametrize("src,spec,want", [
    ("src/routes/farms/+page.svelte", "$lib/components/Card.svelte", "src/lib/components/Card.svelte"),
    ("src/routes/farms/+page.svelte", "$lib/api", "src/lib/api/index.ts"),
    ("src/routes/farms/+page.svelte", "$lib/stores/session.svelte", "src/lib/stores/session.svelte.ts"),
    ("src/routes/farms/+page.svelte", "./+page", "src/routes/farms/+page.ts"),
    ("src/lib/components/Card.svelte", "../util.js", "src/lib/util.ts"),  # TS: .js means .ts
    ("src/lib/components/Card.svelte", "@/lib/util", "src/lib/util.ts"),
    ("src/routes/farms/+page.svelte", "./$types", None),   # generated, not a file
    ("src/routes/farms/+page.svelte", "svelte", None),     # package
    ("src/routes/farms/+page.svelte", "$lib/assets/logo.png", None),
])
def test_resolve_js_import(src, spec, want):
    assert resolve_js_import(src, spec, JS_PATHS) == want


@pytest.mark.parametrize("path,skip", [
    ("svelte.config.js", True),
    ("src/lib/util.test.ts", True),
    ("e2e/login.spec.ts", True),
    ("src/app.d.ts", True),
    ("src/lib/Card.stories.svelte", True),
    ("src/lib/Card.svelte", False),
])
def test_js_excluded(path, skip):
    assert excluded(path) is skip


def test_average_rank_for_ties():
    r = _ranks({"a": 3, "b": 2, "c": 2, "d": 2, "e": 1, "f": 0}, exclude={"e"})
    assert r == {"a": 0, "b": 2, "c": 2, "d": 2}  # tie at positions 1-3 -> 2; f has no evidence


def test_js_graph_has_no_app_level_and_links_within_language_only():
    g = build_graph({
        "src/lib/components/Card.svelte": ["../util"],
        "src/lib/util.ts": [],
        "src/routes/farms/+page.svelte": ["$lib/components/Card.svelte", "svelte"],
        "src/routes/farms/+page.ts": ["$lib/util"],
        "backend/apps.py": [],
        "backend/views.py": ["backend.models"],
        "backend/models.py": [],
    })
    assert g.app["src/routes/farms/+page.svelte"] == "src/routes/farms"   # app == own folder
    assert g.app["backend/views.py"] == "backend"
    assert set(g.adj["src/routes/farms/+page.svelte"]) == {"src/lib/components/Card.svelte"}
    out = rank_cochange(g, ["src/routes/farms/+page.svelte"], limit=10)
    paths = [c.file_path for c in out]
    assert paths[0] in ("src/routes/farms/+page.ts", "src/lib/components/Card.svelte")
    assert not any(p.startswith("backend/") for p in paths)
    assert all(c.folder != "same app" for c in out)


def test_monorepo_roots_for_both_languages():
    g = build_graph({
        "frontend/src/routes/+page.svelte": ["$lib/Map.svelte"],
        "frontend/src/lib/Map.svelte": [],
        "backend/manage.py": [],
        "backend/apps/__init__.py": [],
        "backend/apps/fields/__init__.py": [],
        "backend/apps/fields/views.py": ["apps.fields.models"],
        "backend/apps/fields/models.py": [],
    })
    assert "frontend/src/lib/Map.svelte" in g.adj["frontend/src/routes/+page.svelte"]
    assert "backend/apps/fields/models.py" in g.adj["backend/apps/fields/views.py"]


@pytest.mark.parametrize("folder,imports,want", [
    ("-", "imports seed", "strong"),          # direct import is strong in JS wherever it sits
    ("same folder", "both", "strong"),
    ("same folder", "2 hops", "moderate"),
    ("same folder", "-", "moderate"),
    ("-", "2 hops", "weak"),
    ("-", "indirect", "weak"),
])
def test_js_strength_tiers(folder, imports, want):
    assert strength_of(folder, imports, "js") == want


def test_sveltekit_config_hubs():
    paths = {"src/hooks.server.ts", "src/routes/+layout.svelte", "src/routes/(app)/+layout.server.ts",
             "src/routes/farms/+layout.svelte", "src/lib/Card.svelte"}
    assert config_hubs(paths) == [
        "src/hooks.server.ts", "src/routes/(app)/+layout.server.ts", "src/routes/+layout.svelte",
    ]


def test_guide_matches_seed_language():
    js, py = guide_for(["js"]), guide_for(["python"])
    assert "JS/TS/Svelte (SvelteKit):" in js and "Python (Django):" not in js
    assert "Python (Django):" in py and "JS/TS/Svelte (SvelteKit):" not in py


def test_local_recall_file_is_optional_and_typed(tmp_path):
    from app.rag import cochange
    assert cochange._load_local_recall(tmp_path / "missing.json") == {}
    f = tmp_path / "r.json"
    f.write_text('{"o/r": {"5": 0.3, "10": 0.4}}')
    assert cochange._load_local_recall(f) == {"o/r": {5: 0.3, 10: 0.4}}
    f.write_text("not json")
    assert cochange._load_local_recall(f) == {}
