"""Personal Access Token validation.

code-smriti does not mint PATs. They are created in the Chief of Staff
web UI (API Tokens panel) and stored as ``api_token`` documents in the
shared ``chief_of_staff`` bucket. CoS and code-smriti run against the
same Couchbase cluster, so a PAT minted in CoS is a valid Bearer
credential here too.

This module is validation-only — minting and revocation live in
chief-of-staff. Only the SHA-256 hash of a token is ever persisted.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Optional

from couchbase.options import QueryOptions
from loguru import logger

from ..config import settings
from ..database import get_cluster

PAT_PREFIX = "cos_pat_"
DOC_TYPE = "api_token"
TOUCH_INTERVAL = timedelta(minutes=1)


def hash_token(token: str) -> str:
    """SHA-256 hex digest of a raw token — only the hash is ever stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def find_api_token_by_hash(token_hash: str) -> Optional[dict]:
    """Look up a non-revoked PAT by its hash in the shared CoS store.

    Returns ``{"id", "user_id", "last_used_at"}`` for a live token, ``None`` if the
    token is unknown or has been revoked.
    """
    bucket = settings.couchbase_bucket_cos
    fqn = f"`{bucket}`.`_default`.`documents`"
    # The type is a literal, not a parameter: cos's partial index
    # idx_api_token_hash (token_hash) WHERE type = 'api_token' is chosen only
    # when the query states that predicate verbatim. As `$type` the planner
    # cannot prove it and falls back to a PrimaryScan of the whole collection
    # (~440 ms per PAT request, against ~1 ms on the index).
    query = (
        f"SELECT t.id, t.user_id, t.revoked_at, t.last_used_at "
        f"FROM {fqn} t WHERE t.type = '{DOC_TYPE}' AND t.token_hash = $hash "
        f"LIMIT 1"
    )
    rows = list(
        get_cluster().query(
            query,
            QueryOptions(named_parameters={"hash": token_hash}),
        )
    )
    if not rows:
        return None
    row = rows[0]
    if row.get("revoked_at"):
        return None
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "last_used_at": row.get("last_used_at"),
    }


def touch_due(last_used_at: Optional[str], now: Optional[datetime] = None) -> bool:
    """True unless ``last_used_at`` is under TOUCH_INTERVAL old.

    Same throttle as cos (cos_service/api/db/api_tokens.py), so a busy PAT
    costs one write a minute instead of one per request. A missing or
    unparseable value is always due.
    """
    if not last_used_at:
        return True
    try:
        last = datetime.fromisoformat(last_used_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return now - last >= TOUCH_INTERVAL


def touch_api_token(token_id: str, last_used_at: Optional[str] = None) -> None:
    """Best-effort ``last_used_at`` update, at most once per TOUCH_INTERVAL.
    Never raises — auth must not depend on this write succeeding."""
    if not touch_due(last_used_at):
        return
    bucket = settings.couchbase_bucket_cos
    doc_id = f"api_token::{token_id}"
    try:
        collection = (
            get_cluster()
            .bucket(bucket)
            .scope("_default")
            .collection("documents")
        )
        doc = collection.get(doc_id).content_as[dict]
        doc["last_used_at"] = datetime.now(timezone.utc).isoformat()
        collection.replace(doc_id, doc)
    except Exception as e:
        logger.debug(f"PAT touch failed for {token_id}: {e}")
