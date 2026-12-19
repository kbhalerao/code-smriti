"""SYMBOL-level search includes the LLM chunker's semantic units, labelled as regions."""
import sys
from pathlib import Path

from app.rag.models import SearchLevel, SearchResult, doc_types_for_level
from app.rag.synthesis import Synthesizer

# The MCP formatter lives in lib/smriti-client at the repo root.
for _up in Path(__file__).resolve().parents:
    if (_up / "lib" / "smriti-client").is_dir():
        sys.path.insert(0, str(_up / "lib" / "smriti-client"))
        break
from smriti_client.format import format_search  # noqa: E402


def test_symbol_level_searches_both_types():
    assert doc_types_for_level(SearchLevel.SYMBOL) == ["symbol_index", "semantic_unit"]
    assert doc_types_for_level(SearchLevel.FILE) == ["file_index"]


def _unit() -> SearchResult:
    return SearchResult(
        document_id="u1", doc_type="semantic_unit", repo_id="o/r",
        file_path="db/schema.sql", symbol_type="sql", label="device run rollup",
        content="Aggregates runs per device.", score=0.8, start_line=10, end_line=40,
    )


def test_synthesis_header_marks_a_region():
    header = Synthesizer._result_header(1, _unit())
    assert header == "### 1. Region: device run rollup (sql) in db/schema.sql [lines 10-40]"


def test_mcp_format_marks_a_region():
    out = format_search("symbol", False, {"results": [_unit().model_dump()]})
    assert "### Region: device run rollup (sql) in db/schema.sql [lines 10-40]" in out
