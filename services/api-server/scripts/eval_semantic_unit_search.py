"""Does adding semantic_unit to the SYMBOL level help or hurt search?

Read-only against the live corpus. Mirrors search_code: one KNN per type
(k = limit*5), cosine re-rank from stored embeddings, merge, cut to limit.

Set A (gain): queries from a unit's `metadata.purpose` lead sentence.
  Target = its file. Biased toward units by construction, so the fair
  comparator is FILE level, which users already have.
Set B (regression): queries from a symbol summary's lead sentence.
  Target = that exact symbol doc. Do units crowd it out?

Usage (read-only; needs Couchbase and Ollama on localhost):
    python eval_semantic_unit_search.py /path/to/.env /tmp/out.json

Result, 2026-12-18 (global search, limit 5; sym = symbol_index only,
mix = symbol_index + semantic_unit, file = file_index):

    A, files with parsed symbols (n=100)  hit@5  sym 0.52  mix 0.78  file 0.42
    A, files with no symbols     (n=60)   hit@5  sym 0.00  mix 0.50  file 0.25
    B, symbol targets            (n=150)  hit@5  sym 0.967 mix 0.967 (none lost)
                                          hit@1  sym 0.893 mix 0.873 (3 demoted,
                                          0 promoted, McNemar p = 0.25)

34 of 160 A queries found their file only with units, at no level otherwise.
Set A's queries come from the chunker's own `purpose` text, so its gain is an
upper bound; set B is the unbiased half.
"""
import asyncio, json, os, random, re, sys
import httpx, numpy as np
from dotenv import load_dotenv

load_dotenv(sys.argv[1])
AUTH = ("Administrator", os.environ["COUCHBASE_PASSWORD"])
FTS = "http://localhost:8094/api/index/code_vector_index/query"
N1QL = "http://localhost:8093/query/service"
OLLAMA = "http://localhost:11434/api/embed"
PREFIX = "task: search result | query: "
TAG = "embeddinggemma-2:740m-nvfp4"
LIMIT = 5
random.seed(7)


async def n1ql(c, stmt, **args):
    r = await c.post(N1QL, auth=AUTH, data={"statement": stmt, **{f"${k}": json.dumps(v) for k, v in args.items()}}, timeout=300)
    j = r.json()
    if j.get("errors"):
        raise RuntimeError(j["errors"])
    return j["results"]


async def embed(c, text):
    r = await c.post(OLLAMA, json={"model": TAG, "input": PREFIX + text, "keep_alive": -1}, timeout=120)
    v = np.array(r.json()["embeddings"][0])
    return v / np.linalg.norm(v)


async def knn(c, vec, dtype):
    body = {"knn": [{"field": "embedding", "vector": vec.tolist(), "k": LIMIT * 5,
                     "filter": {"term": dtype, "field": "type"}}], "size": LIMIT * 5}
    r = await c.post(FTS, auth=AUTH, json=body, timeout=60)
    return [h["id"] for h in r.json().get("hits", [])]


DOC_CACHE = {}


async def fetch(c, ids):
    need = [i for i in ids if i not in DOC_CACHE]
    if need:
        rows = await n1ql(c, "SELECT META(d).id id, d.type, d.repo_id, d.file_path, d.embedding "
                             "FROM code_kosha._default._default d USE KEYS $ids", ids=need)
        for r in rows:
            DOC_CACHE[r["id"]] = r
    return [DOC_CACHE[i] for i in ids if i in DOC_CACHE]


async def search(c, vec, types):
    ids = [i for t in types for i in await knn(c, vec, t)]
    docs = [d for d in await fetch(c, ids) if d["type"] in types and d.get("embedding")]
    for d in docs:
        d["_s"] = float(np.dot(vec, np.array(d["embedding"])))
    return sorted(docs, key=lambda d: d["_s"], reverse=True)[:LIMIT]


def lead(text):
    t = re.sub(r"^#+.*$", "", text, flags=re.M)
    t = re.sub(r"[*`]", "", t).strip()
    return re.split(r"(?<=[.!?])\s", t, maxsplit=1)[0][:300]


async def main():
    async with httpx.AsyncClient() as c:
        units = await n1ql(c, """
            SELECT d.repo_id, d.file_path, d.parent_id, d.metadata.purpose purpose
            FROM code_kosha._default._default d
            WHERE d.type='semantic_unit' AND d.metadata.purpose IS VALUED AND LENGTH(d.metadata.purpose) > 40
            ORDER BY RANDOM() LIMIT 1500""")
        seen, A = set(), []
        for u in units:
            key = (u["repo_id"], u["file_path"])
            if key in seen:
                continue
            seen.add(key)
            A.append(u)
        parents = list({u["parent_id"] for u in A})
        counts = {r["p"]: r["n"] for r in await n1ql(c, """
            SELECT d.parent_id p, COUNT(*) n FROM code_kosha._default._default d
            WHERE d.type='symbol_index' AND d.parent_id IN $ps GROUP BY d.parent_id""", ps=parents)}
        parsed = [u for u in A if counts.get(u["parent_id"], 0) > 0][:100]
        bare = [u for u in A if counts.get(u["parent_id"], 0) == 0][:60]

        syms = await n1ql(c, """
            SELECT META(d).id id, d.content FROM code_kosha._default._default d
            WHERE d.type='symbol_index' AND LENGTH(d.content) > 120 ORDER BY RANDOM() LIMIT 150""")

        out = {"A_parsed": [], "A_bare": [], "B": []}
        for name, group in (("A_parsed", parsed), ("A_bare", bare)):
            for u in group:
                q = lead(u["purpose"])
                v = await embed(c, q)
                row = {"q": q}
                for cfg, types in (("sym", ["symbol_index"]), ("mix", ["symbol_index", "semantic_unit"]), ("file", ["file_index"])):
                    res = await search(c, v, types)
                    row[cfg] = next((i + 1 for i, d in enumerate(res)
                                     if d["repo_id"] == u["repo_id"] and d["file_path"] == u["file_path"]), None)
                out[name].append(row)
        for s in syms:
            q = lead(s["content"])
            if len(q) < 30:
                continue
            v = await embed(c, q)
            row = {"q": q}
            for cfg, types in (("sym", ["symbol_index"]), ("mix", ["symbol_index", "semantic_unit"])):
                res = await search(c, v, types)
                row[cfg] = next((i + 1 for i, d in enumerate(res) if d["id"] == s["id"]), None)
                if cfg == "mix":
                    row["units_in_top5"] = sum(d["type"] == "semantic_unit" for d in res)
            out["B"].append(row)

        json.dump(out, open(sys.argv[2], "w"), indent=1)

        def summ(rows, cfg):
            n = len(rows)
            h1 = sum(r[cfg] == 1 for r in rows) / n
            h5 = sum(r[cfg] is not None for r in rows) / n
            mrr = sum(1 / r[cfg] for r in rows if r[cfg]) / n
            return f"{cfg:5} n={n} hit@1={h1:.3f} hit@5={h5:.3f} MRR@5={mrr:.3f}"

        for name in ("A_parsed", "A_bare"):
            print(f"\n{name}: target = the unit's file")
            for cfg in ("sym", "mix", "file"):
                print("  ", summ(out[name], cfg))
            only_mix = sum(bool(r["mix"]) and not r["file"] and not r["sym"] for r in out[name])
            print(f"   found by mix but by neither sym nor file: {only_mix}")
        print("\nB: target = exact symbol doc")
        for cfg in ("sym", "mix"):
            print("  ", summ(out["B"], cfg))
        b = out["B"]
        print(f"   lost (in sym top5, not mix top5): {sum(bool(r['sym']) and not r['mix'] for r in b)}"
              f"  demoted: {sum(bool(r['sym'] and r['mix'] and r['mix'] > r['sym']) for r in b)}"
              f"  mean units in mix top5: {np.mean([r['units_in_top5'] for r in b]):.2f}")


asyncio.run(main())
