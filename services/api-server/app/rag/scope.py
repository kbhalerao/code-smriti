"""
Which repositories a search covers: work, personal, or both.

Everything lives in one index. `PERSONAL_OWNERS` (comma-separated GitHub owners)
marks the repos that are somebody's own rather than the team's, and they stay out
of every search and listing that does not ask for them. Unset, nothing changes.

This is about relevance, not access: any caller may ask for the personal scope.
Naming a repo always reaches it, whatever the scope.
"""

import os
from enum import Enum
from typing import Optional


class RepoScope(str, Enum):
    WORK = "work"
    PERSONAL = "personal"
    ALL = "all"


def personal_owners() -> tuple[str, ...]:
    """Lowercased, because the repo_id terms in the index are."""
    names = os.getenv("PERSONAL_OWNERS", "").split(",")
    return tuple(sorted({n.strip().lower() for n in names if n.strip()}))


def is_personal(repo_id: Optional[str]) -> bool:
    return (repo_id or "").split("/")[0].lower() in personal_owners()


def in_scope(repo_id: Optional[str], scope: RepoScope) -> bool:
    if scope == RepoScope.ALL:
        return True
    return is_personal(repo_id) == (scope == RepoScope.PERSONAL)


def scope_of(repo_id: Optional[str]) -> RepoScope:
    return RepoScope.PERSONAL if is_personal(repo_id) else RepoScope.WORK


def scoped_filter(conjuncts: list[dict], scope: RepoScope) -> dict:
    """The Search filter for `conjuncts`, limited to `scope`.

    Goes inside the knn clause, so the other scope's documents never take up
    candidate slots. Callers still check `in_scope` on what comes back, as they
    already do for type and repo.
    """
    owners = [{"prefix": f"{owner}/", "field": "repo_id"} for owner in personal_owners()]
    if scope == RepoScope.PERSONAL:
        # With no owners the empty disjunction matches nothing, which is right.
        conjuncts = [*conjuncts, owners[0] if len(owners) == 1 else {"disjuncts": owners}]
    base = conjuncts[0] if len(conjuncts) == 1 else {"conjuncts": conjuncts}
    if scope == RepoScope.WORK and owners:
        return {"must": {"conjuncts": conjuncts}, "must_not": {"disjuncts": owners}}
    return base
