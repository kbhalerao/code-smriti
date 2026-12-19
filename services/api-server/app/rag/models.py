"""
RAG Tool Models

Pydantic models for tool inputs and outputs.
"""

from enum import Enum
from typing import List, Optional, Dict
from pydantic import BaseModel, Field


class SearchLevel(str, Enum):
    """Granularity level for search operations."""
    SYMBOL = "symbol"      # symbol_index - functions, classes
    FILE = "file"          # file_index - individual files
    MODULE = "module"      # module_summary - folders/directories
    REPO = "repo"          # repo_summary - repository overview
    DOC = "doc"            # document - documentation files (RST, MD, etc.)
    SPEC = "spec"          # spec - feature specs with L0-L5 constraints
    COMMIT = "commit"      # commit_index - git commit messages


# Maps SearchLevel to V4 document types
LEVEL_TO_DOCTYPE = {
    SearchLevel.SYMBOL: "symbol_index",
    SearchLevel.FILE: "file_index",
    SearchLevel.MODULE: "module_summary",
    SearchLevel.REPO: "repo_summary",
    SearchLevel.DOC: "document",
    SearchLevel.SPEC: "spec",
    SearchLevel.COMMIT: "commit_index",
}

# Levels that span more than one document type. Two independent search paths
# consume this — `tools.search` (explicit level, used by the MCP tools) and
# `orchestrator._search_level` (the routed pipeline) — and they had already
# drifted once, so the mapping lives here rather than in either of them.
#
# DOC covers specs as well as prose. Specs sit in the same docs/ tree and a
# documentation question is often really about intended behaviour: which paths
# were required, which edge cases the user story enumerated. Those live only in
# specs. Both types are ranked on score alone, with no boost — a shipped
# feature's spec stops being maintained while its docs keep up, so a spec should
# surface only when it genuinely matches better. Synthesis marks spec hits as
# design-time intent so they are not read as current behaviour.
#
# SYMBOL covers the LLM chunker's semantic units as well as parsed symbols.
# Units are regions tree-sitter did not name: embedded SQL, business rules inside
# a function, and the whole content of files with no grammar (.sql, .sh, .vue).
# They were embedded and indexed but unreachable from any level until 2026-12-18.
# Measured on the live corpus (300+ queries, global search, limit 5): a query
# describing a unit found its file 0.78 at hit@5 with units against 0.52 without,
# and 0.50 against 0.00 for files with no parsed symbols. A query describing a
# symbol kept hit@5 at 0.967 with none lost; 3 of 150 slipped from rank 1, n.s.
# A unit's `label` is the LLM's name for a region, not an identifier, so results
# carry it as `label` and never as `symbol_name`.
MULTI_TYPE_LEVELS = {
    SearchLevel.DOC: ["document", "spec"],
    SearchLevel.SYMBOL: ["symbol_index", "semantic_unit"],
}


def doc_types_for_level(level: "SearchLevel") -> List[str]:
    """Document types to search for a given level."""
    return MULTI_TYPE_LEVELS.get(level, [LEVEL_TO_DOCTYPE[level]])


class RepoInfo(BaseModel):
    """Repository information."""
    repo_id: str = Field(description="Repository identifier (owner/repo)")
    doc_count: int = Field(description="Number of indexed documents")
    languages: List[str] = Field(default_factory=list, description="Primary languages")


class FileInfo(BaseModel):
    """File information within a directory."""
    name: str = Field(description="File name")
    path: str = Field(description="Full path relative to repo root")
    language: str = Field(default="", description="Programming language")
    line_count: int = Field(default=0, description="Number of lines")
    has_summary: bool = Field(default=False, description="True if file_index exists")


class StructureInfo(BaseModel):
    """Directory structure information."""
    repo_id: str = Field(description="Repository identifier")
    path: str = Field(description="Current path (empty string for root)")
    directories: List[str] = Field(default_factory=list, description="Subdirectories")
    files: List[FileInfo] = Field(default_factory=list, description="Files in directory")
    key_files: Dict[str, str] = Field(
        default_factory=dict,
        description="Auto-detected key files: {type: path}"
    )
    summary: Optional[str] = Field(
        default=None,
        description="Module summary content if include_summaries=True"
    )


class SearchResult(BaseModel):
    """Search result from semantic search."""
    document_id: str = Field(description="Couchbase document ID")
    doc_type: str = Field(description="Document type (symbol_index, file_index, etc.)")
    repo_id: str = Field(description="Repository identifier")
    file_path: Optional[str] = Field(default=None, description="File path (for file/symbol)")
    symbol_name: Optional[str] = Field(default=None, description="Symbol name (for symbol)")
    symbol_type: Optional[str] = Field(
        default=None,
        description="Symbol type (function, class); for a semantic_unit, its unit type (business_logic, sql, ...)",
    )
    label: Optional[str] = Field(
        default=None,
        description="Semantic unit only: the LLM chunker's descriptive name for the region. Not an identifier in the code.",
    )
    content: str = Field(description="LLM-generated summary")
    score: float = Field(description="Bi-encoder relevance score (cosine sim or BM25)")
    rerank_score: Optional[float] = Field(
        default=None,
        description="Cross-encoder relevance against the original query, 0-1 (sigmoid-normalized)",
    )

    # Hierarchy navigation
    parent_id: Optional[str] = Field(default=None, description="Parent document ID")
    children_ids: List[str] = Field(default_factory=list, description="Child document IDs")

    # For code retrieval
    start_line: Optional[int] = Field(default=None, description="Start line number")
    end_line: Optional[int] = Field(default=None, description="End line number")

    # For commit retrieval
    commit_hash: Optional[str] = Field(default=None, description="Git commit hash")
    author: Optional[str] = Field(default=None, description="Commit author")
    commit_date: Optional[str] = Field(default=None, description="Commit date (ISO 8601)")

    # For documentation retrieval. Doc and spec files are chunked on header
    # boundaries, so the header path is what tells a reader which part of a long
    # document a chunk came from.
    header_path: Optional[str] = Field(
        default=None,
        description="Header hierarchy of the chunk, e.g. 'Title > Section > Subsection'",
    )

    # For spec retrieval — a spec states intended behaviour at authoring time,
    # which is why its L-levels are worth surfacing: L4 carries user paths (the
    # happy paths) and L3 the state contracts (the edge cases).
    spec_name: Optional[str] = Field(default=None, description="Feature name from the spec title")
    l_levels: List[str] = Field(
        default_factory=list,
        description="Constraint levels present in the spec, e.g. ['L3', 'L4']",
    )
    intent_patterns: List[str] = Field(
        default_factory=list,
        description="Interaction patterns the spec declares, e.g. ['ownership-gated-edit']",
    )


class FileContent(BaseModel):
    """File content from get_file."""
    repo_id: str = Field(description="Repository identifier")
    file_path: str = Field(description="File path")
    code: str = Field(description="Actual source code")
    start_line: int = Field(description="Start line returned")
    end_line: int = Field(description="End line returned")
    total_lines: int = Field(description="Total lines in file")
    language: str = Field(default="", description="Programming language")
    truncated: bool = Field(default=False, description="True if content was truncated")
