"""PAT lookup: index-friendly query shape and the last_used_at throttle."""
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

for k, v in {"COUCHBASE_PASSWORD": "x", "JWT_SECRET": "x", "API_USERNAME": "x",
             "API_PASSWORD": "x", "AES_ENCRYPTION_KEY": "x" * 32}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, str(Path(__file__).parent.parent))

from app.auth import api_tokens  # noqa: E402
from app.auth.api_tokens import find_api_token_by_hash, touch_api_token, touch_due  # noqa: E402

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def test_type_is_a_literal_so_the_partial_index_applies():
    cluster = MagicMock()
    cluster.query.return_value = [{"id": "t1", "user_id": "u", "revoked_at": None,
                                   "last_used_at": "2026-12-08T11:00:00+00:00"}]
    with patch.object(api_tokens, "get_cluster", return_value=cluster):
        rec = find_api_token_by_hash("h")
    query, opts = cluster.query.call_args.args
    assert "t.type = 'api_token'" in query and "$type" not in query
    assert rec == {"id": "t1", "user_id": "u", "last_used_at": "2026-12-08T11:00:00+00:00"}


def test_touch_due():
    assert touch_due(None, NOW)
    assert touch_due("garbage", NOW)
    assert touch_due((NOW - timedelta(minutes=1)).isoformat(), NOW)
    assert not touch_due((NOW - timedelta(seconds=30)).isoformat(), NOW)
    assert not touch_due("2026-12-08T11:59:30Z", NOW)


def test_recent_touch_skips_the_write():
    with patch.object(api_tokens, "get_cluster") as gc:
        touch_api_token("t1", datetime.now(timezone.utc).isoformat())
    gc.assert_not_called()
