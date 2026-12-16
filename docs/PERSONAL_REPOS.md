# Personal repos in the shared index

**Status:** proposed 2026-12-15. The code is in this pull request; it does nothing until `PERSONAL_OWNERS` is set.

## Problem

People want cos to answer questions about their own side projects. Indexed as they are today, those repos would turn up in everybody's work searches, in sales answers and in the reports.

## Proposal

Keep one index, and mark some GitHub owners as personal:

```bash
PERSONAL_OWNERS=some-owner,another-owner
```

Every search and listing then covers **work** repos unless it asks for `personal` or `all`. Naming a repo in `repo_filter` always reaches it.

| Where | What changes when an owner is listed |
|---|---|
| `POST /api/rag/search`, `GET /api/rag/repos` | New `scope`: `work` (default), `personal` or `all` |
| `/api/rag/ask`, `/ask/code`, `/ask/proposal`, `/agsci`, the older chat agent | Work only, unless the question names a repo (`/agsci` never reaches personal ones) |
| Inspector neighbours | Same scope as the document being looked at |
| Inspector repo list | No change: it lists everything |
| Velocity report, daily digest, BDR briefs | Work only |
| Ingestion queue | Personal repos wait until no work repo is queued |
| Commit sizing for billing | No change: it already covers only `COMMIT_SIZE_REPOS` |

The filter sits inside the knn clause, so personal documents don't use up candidate slots. Each result is checked again after it's fetched.

No schema change, no index rebuild and no re-ingest. Repos that are already indexed follow the setting straight away.

## Why not a second index

A separate bucket and Search index would also need a second set of clones, a second ingestion run and a fix to every place that names `code_kosha` or `code_vector_index`. It would buy access control, which isn't the goal here.

## What this doesn't do

- **It isn't access control.** Anyone with a valid login can ask for `personal` and read what's there. Only add repos whose owner is fine with that.
- **Personal means everyone's.** With two owners listed, `personal` covers both. `repo_filter` narrows it to one repo.
- **A large personal repo can still delay work.** The queue picks work first, but doesn't stop a repo that has started.
- **Failed files still create follow-up tasks**, for personal repos as for work ones.

## Turning it on

The order matters: a repo shared before step 2 goes into work searches.

1. Deploy this pull request, then the matching one in chief-of-staff. An older code-smriti ignores `scope` and would answer a personal search with work results.
2. Set `PERSONAL_OWNERS` in both the root `.env` (API server) and `services/ingestion-worker/.env` (ingestion), and recreate the API container.
3. The repo's owner shares it with the GitHub account whose token runs ingestion. The scan indexes whatever that token can see, so sharing is how a repo is added, and unsharing removes it. GitHub gives collaborators on a personal account's repo write access.
4. The owner can add a `.smritiignore` for large or generated files.

To turn it off, clear the variable. Unshare the repos first, or they join the work scope.

## Checking it on the live index

The tests fake the Search service, so run this once after step 2, with at least one personal repo indexed:

```bash
for scope in work personal all; do
  curl -s https://smriti.agsci.com/api/rag/search -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"query\": \"readme\", \"level\": \"file\", \"limit\": 20, \"scope\": \"$scope\"}" |
    python3 -c "import json,sys; r=json.load(sys.stdin)['results']; print('$scope', len(r), sorted({x['repo_id'].split('/')[0] for x in r}))"
done
```

`work` should return 20 results and no personal owner. Fewer than 20 would mean the index isn't applying the filter and only the second check is. `personal` should return personal owners only.
