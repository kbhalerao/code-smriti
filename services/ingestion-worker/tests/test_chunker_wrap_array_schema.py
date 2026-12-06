"""
`llm_chunker_wrap_array_schema` works around Qwen4 (on Ollama and oMLX alike),
which emits `[]` as its only token under any top-level array json_schema.
With the flag on, the chunker sends the array wrapped as {"items": [...]} and
hands callers the unwrapped array, so nothing downstream changes. With it off
(the default), the request must be byte-for-byte what it was before.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import llm_chunker
from test_chunker_failure_visibility import FakeChunker, FakeResponse, _message

ARRAY = {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}}}}


class RecordingChunker(FakeChunker):
    def __init__(self, items):
        super().__init__(items)
        self.payloads = []
        orig = self._fake.post

        async def post(url, json=None):
            self.payloads.append(json)
            return await orig(url, json=json)

        self._fake.post = post


def _call(chunker, schema):
    return asyncio.run(chunker._call_llm("p", schema=schema))


@pytest.fixture
def wrap_on(monkeypatch):
    monkeypatch.setattr(llm_chunker.config, "llm_chunker_wrap_array_schema", True)


def test_on_by_default():
    assert llm_chunker.config.llm_chunker_wrap_array_schema is True


def test_off_sends_array_schema_unchanged(monkeypatch):
    monkeypatch.setattr(llm_chunker.config, "llm_chunker_wrap_array_schema", False)
    ch = RecordingChunker([FakeResponse(_message('[{"name": "a"}]'))])
    assert _call(ch, ARRAY) == '[{"name": "a"}]'
    assert ch.payloads[0]["text"]["format"]["schema"] == ARRAY


def test_wraps_request_and_unwraps_reply(wrap_on):
    ch = RecordingChunker([FakeResponse(_message('{"items": [{"name": "a"}]}'))])
    out = _call(ch, ARRAY)
    assert json.loads(out) == [{"name": "a"}]
    sent = ch.payloads[0]["text"]["format"]["schema"]
    assert sent["type"] == "object" and sent["properties"]["items"] == ARRAY


def test_wrapped_empty_stays_a_genuine_empty_result(wrap_on):
    ch = RecordingChunker([FakeResponse(_message('{"items": []}'))])
    assert json.loads(_call(ch, ARRAY)) == []


def test_object_schemas_are_never_wrapped(wrap_on):
    obj = {"type": "object", "properties": {"x": {"type": "string"}}}
    ch = RecordingChunker([FakeResponse(_message('{"x": "y"}'))])
    assert _call(ch, obj) == '{"x": "y"}'
    assert ch.payloads[0]["text"]["format"]["schema"] == obj
