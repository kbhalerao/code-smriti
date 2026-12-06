"""
V4 File Processor

Processes a single file into file_index + symbol_index + semantic_unit documents.

Flow:
1. Parse with tree-sitter (correct symbol name mapping)
2. Check is_underchunked()
3. If underchunked, invoke LLM chunker for additional semantic regions
4. Summarise parsed symbols (>= 5 lines) into symbol_index docs
5. Summarise LLM regions into semantic_unit docs — a SEPARATE type, never merged
   into the symbol table, because the chunker labels regions it did not parse and
   those labels are unstable between runs (see schemas.SemanticUnit)
6. Generate file summary from both sets of summaries
7. Return documents ready for embedding
"""

import asyncio
import subprocess
from pathlib import Path
from typing import List, Tuple, Optional
from datetime import datetime

from loguru import logger

from .schemas import (
    FileIndex, SymbolIndex, SemanticUnit, SymbolRef, QualityInfo, VersionInfo,
    EnrichmentLevel, FailureKind, FileFailure, ProcessedFile, SCHEMA_VERSION,
    make_file_id, assign_symbol_ids, make_semantic_unit_id, make_content_hash,
)
from .quality import QualityTracker
from embeddings.convention import CODE_CHARS_FOR_EMBEDDING

# Import LLM chunker
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from llm_chunker import ChunkerCallFailed, LLMChunker, is_underchunked, SemanticChunk

import re as _re

# ES module specifiers: `import x from 'm'`, `import { a, b } from 'm'`,
# `import type { T } from 'm'`, `export * from 'm'`, `import 'm'` (side
# effect), and the call forms `import('m')` / `require('m')`. Multi-line named
# imports are covered: the clause between keyword and `from` may span lines.
JS_IMPORT_RE = _re.compile(
    r"""(?:^|[\s;}])(?:import|export)\s+(?:type\s+)?(?:[\w*${}\s,]+?\s+from\s+)?['"]([^'"\n]+)['"]"""
    r"""|\bimport\s*\(\s*['"]([^'"\n]+)['"]\s*\)"""
    r"""|\brequire\s*\(\s*['"]([^'"\n]+)['"]\s*\)""",
    _re.MULTILINE,
)


class FileProcessor:
    """
    Processes a single file into V4 documents.

    Uses tree-sitter for parsing, with correct symbol name mapping.
    Invokes LLM chunker for underchunked files.
    """

    def __init__(
        self,
        code_parser,
        llm_enricher,
        quality_tracker: QualityTracker,
        enable_llm: bool = True,
        llm_chunker: Optional[LLMChunker] = None,
    ):
        """
        Args:
            code_parser: CodeParser instance for tree-sitter parsing
            llm_enricher: LLMEnricher instance for summary generation
            quality_tracker: QualityTracker for metrics
            enable_llm: Whether to use LLM for summaries
            llm_chunker: LLMChunker instance for semantic chunking (created if not provided)
        """
        self.code_parser = code_parser
        self.llm_enricher = llm_enricher
        self.quality_tracker = quality_tracker
        self.enable_llm = enable_llm

        # Initialize LLM chunker for underchunked files
        if enable_llm:
            self.llm_chunker = llm_chunker or LLMChunker()
        else:
            self.llm_chunker = None

    def get_file_at_commit(
        self,
        repo_path: Path,
        file_path: str,
        commit_hash: str
    ) -> Optional[str]:
        """
        Read file content at a specific commit using git show.

        Ensures we're reading the EXACT version being indexed.
        """
        if not commit_hash:
            # Fallback to current file
            full_path = repo_path / file_path
            if full_path.exists():
                try:
                    return full_path.read_text(encoding='utf-8', errors='ignore')
                except Exception:
                    return None
            return None

        try:
            result = subprocess.run(
                ["git", "show", f"{commit_hash}:{file_path}"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10
            )

            if result.returncode == 0:
                return result.stdout

            # Try short hash
            short_hash = commit_hash[:12]
            result = subprocess.run(
                ["git", "show", f"{short_hash}:{file_path}"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode == 0:
                return result.stdout

            return None

        except subprocess.TimeoutExpired:
            logger.warning(f"git show timeout for {file_path}@{commit_hash}")
            return None
        except Exception as e:
            logger.warning(f"Could not read {file_path}@{commit_hash}: {e}")
            return None

    def extract_symbol_name(self, chunk_metadata: dict, chunk_type: str) -> str:
        """
        Extract symbol name from code_parser metadata.

        FIXED mapping from V3:
        - function -> function_name
        - class -> class_name
        - method -> method_name (with class context)
        """
        if chunk_type == "function":
            return chunk_metadata.get("function_name", "unknown")
        elif chunk_type == "class":
            return chunk_metadata.get("class_name", "unknown")
        elif chunk_type == "method":
            method_name = chunk_metadata.get("method_name", "unknown")
            class_name = chunk_metadata.get("class_name", "")
            if class_name and method_name != "unknown":
                return f"{class_name}.{method_name}"
            return method_name
        else:
            # Fallback chain
            return (
                chunk_metadata.get("function_name") or
                chunk_metadata.get("class_name") or
                chunk_metadata.get("method_name") or
                chunk_metadata.get("symbol_name") or
                "unknown"
            )

    async def extract_symbols(
        self,
        file_path: str,
        content: str,
        language: str
    ) -> List[SymbolRef]:
        """
        Extract symbols from file using tree-sitter.

        Uses CORRECT name mapping (fixed from V3).
        """
        symbols = []

        # No allowlist here: the dispatch below already ends in `else: return
        # symbols`, and keeping a second copy of the language list is how Rust
        # ended up with a loaded grammar, a working detect_language, and no
        # symbols at all.

        # Create dummy Path for parser (it uses for metadata only)
        dummy_path = Path(file_path)

        try:
            if language == "python":
                chunks = await self.code_parser.parse_python_file(
                    dummy_path, content, "", file_path, {}
                )
            elif language in ("javascript", "typescript"):
                chunks = await self.code_parser.parse_javascript_file(
                    dummy_path, content, "", file_path, {},
                    is_typescript=(language == "typescript")
                )
            elif language == "svelte":
                chunks = await self.code_parser.parse_svelte_file(
                    dummy_path, content, "", file_path, {}
                )
            elif language == "java":
                chunks = await self.code_parser.parse_java_file(
                    dummy_path, content, "", file_path, {}
                )
            elif language == "swift":
                chunks = await self.code_parser.parse_swift_file(
                    dummy_path, content, "", file_path, {}
                )
            elif language == "elixir":
                chunks = await self.code_parser.parse_elixir_file(
                    dummy_path, content, "", file_path, {}
                )
            elif language == "rust":
                chunks = await self.code_parser.parse_rust_file(
                    dummy_path, content, "", file_path, {}
                )
            else:
                return symbols

            for chunk in chunks:
                name = self.extract_symbol_name(chunk.metadata, chunk.chunk_type)
                symbols.append(SymbolRef(
                    name=name,
                    symbol_type=chunk.chunk_type,
                    start_line=chunk.metadata.get("start_line", 0),
                    end_line=chunk.metadata.get("end_line", 0),
                    docstring=chunk.metadata.get("docstring"),
                    methods=chunk.metadata.get("methods", [])
                ))

        except Exception as e:
            logger.debug(f"Symbol extraction failed for {file_path}: {e}")

        return symbols

    def extract_imports(self, content: str, language: str) -> List[str]:
        """Extract import statements from file."""
        imports = []
        import re

        if language == "python":
            for match in re.finditer(
                r'^(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))',
                content, re.MULTILINE
            ):
                imp = match.group(1) or match.group(2)
                if imp:
                    imports.append(imp)

        elif language in ("javascript", "typescript", "svelte", "vue"):
            # Until 2026-12-05 this matched only `import 'x'`, `import('x')`
            # and `require('x')` -- never `import { a } from 'x'`, which is
            # nearly every import -- so most JS/TS/Svelte files stored none and
            # likely_cochange had no graph for them. Order of first appearance,
            # de-duplicated, so the cap below keeps distinct modules.
            seen = set()
            for match in JS_IMPORT_RE.finditer(content):
                spec = match.group(1) or match.group(2) or match.group(3)
                if spec and spec not in seen:
                    seen.add(spec)
                    imports.append(spec)

        elif language == "java":
            for match in re.finditer(
                r'^\s*import\s+(?:static\s+)?([\w.]+(?:\.\*)?)\s*;',
                content, re.MULTILINE
            ):
                imports.append(match.group(1))

        elif language == "swift":
            # Swift imports: `import Foundation`, `import UIKit`, `import MyModule.Sub`
            for match in re.finditer(
                r'^\s*import\s+([\w.]+)',
                content, re.MULTILINE
            ):
                imports.append(match.group(1))

        elif language == "elixir":
            # Elixir module references: alias/import/use/require
            for match in re.finditer(
                r'^\s*(?:alias|import|use|require)\s+([\w.]+(?:\.\{[^}]+\})?)',
                content, re.MULTILINE
            ):
                imports.append(match.group(1))

        # Cap per file. 30 used to truncate large Svelte pages and Django views,
        # which drops real edges from the likely_cochange import graph.
        return imports[:80]

    def semantic_chunk_to_symbol_ref(self, chunk: SemanticChunk) -> SymbolRef:
        """
        Convert an LLM-identified SemanticChunk to a SymbolRef.

        This allows LLM chunks to be processed uniformly with tree-sitter symbols.
        """
        return SymbolRef(
            name=chunk.name,
            symbol_type=chunk.chunk_type,  # e.g., "embedded_sql", "business_logic"
            start_line=chunk.start_line,
            end_line=chunk.end_line,
            docstring=chunk.purpose,  # Use purpose as docstring
            methods=[],  # LLM chunks don't have methods
        )

    async def get_llm_chunks(
        self,
        file_path: str,
        content: str,
        language: str,
        existing_symbols: List[SymbolRef],
        deadline: Optional[float] = None,
    ) -> List[SemanticChunk]:
        """
        Invoke LLM chunker to find semantic chunks missed by tree-sitter.

        Args:
            file_path: Path to the file
            content: File content
            language: Programming language
            existing_symbols: Already extracted symbols from tree-sitter

        Returns:
            List of SemanticChunk objects identified by LLM
        """
        if not self.llm_chunker:
            return []

        try:
            # Convert existing symbols to the format LLMChunker expects
            existing_chunks = [
                {"symbol_name": s.name, "type": s.symbol_type}
                for s in existing_symbols
            ]

            # Analyze file with LLM
            semantic_chunks = await self.llm_chunker.analyze_file(
                file_path=file_path,
                content=content,
                language=language,
                existing_chunks=existing_chunks,
                deadline=deadline,
            )

            logger.info(
                f"LLM chunker found {len(semantic_chunks)} additional chunks in {file_path}"
            )

            return semantic_chunks

        except ChunkerCallFailed:
            # Re-raised, not swallowed. Returning [] here is what made a failed
            # call indistinguishable from a file with no semantic regions in it —
            # and for languages with no tree-sitter grammar the chunker is the
            # *only* source of content, so that silence emptied files. The caller
            # keeps `partial_chunks` and records the failure.
            self.quality_tracker.record_llm_call(success=False)
            raise

    def get_code_snippet(
        self,
        content: str,
        start_line: int,
        end_line: int
    ) -> str:
        """Extract code snippet for a symbol."""
        lines = content.split('\n')
        start_idx = max(0, start_line - 1)
        end_idx = min(len(lines), end_line)
        return '\n'.join(lines[start_idx:end_idx])

    async def generate_symbol_summary(
        self,
        symbol: SymbolRef,
        code_snippet: str,
        file_path: str,
        language: str
    ) -> Tuple[str, EnrichmentLevel]:
        """
        Generate summary for a symbol.

        Uses LLM if available, falls back to docstring + structure.

        Kept as a two-value return for `scripts/reconcile_symbol_documents.py`,
        which does not care why a summary degraded. Callers that must not lose
        that signal use `generate_symbol_summary_checked`.
        """
        summary, level, _failure = await self.generate_symbol_summary_checked(
            symbol, code_snippet, file_path, language
        )
        return summary, level

    async def generate_symbol_summary_checked(
        self,
        symbol: SymbolRef,
        code_snippet: str,
        file_path: str,
        language: str,
        use_llm: Optional[bool] = None,
    ) -> Tuple[str, EnrichmentLevel, Optional[str]]:
        """
        Generate a symbol summary, reporting *why* it degraded if it did.

        The third value is None on success and on a deliberate no-LLM run, and a
        message when the LLM was supposed to answer and did not. That distinction
        is invisible in the document itself: a failed enrichment and a symbol with
        a perfectly good docstring both land as `BASIC`/`"docstring"`.

        Note the enricher has already spent its own 3 attempts
        (`llm_enricher.generate`, `max_retries=2`) by the time this reports a
        failure — this is not a first try.
        """
        llm_on = self.enable_llm if use_llm is None else use_llm
        if not llm_on or not self.quality_tracker.llm_available:
            # Fallback: use docstring + structure. Deliberate, not a failure.
            summary = self._fallback_symbol_summary(symbol, file_path)
            return summary, EnrichmentLevel.BASIC, None

        try:
            # Call LLM for symbol summary
            result = await self.llm_enricher.enrich_symbol(
                symbol_name=symbol.name,
                symbol_type=symbol.symbol_type,
                code=code_snippet[:4000],  # Limit for LLM context
                file_path=file_path,
                language=language
            )

            self.quality_tracker.record_llm_call(
                success=True,
                tokens=result.get("tokens", 0)
            )

            return result.get("summary", ""), EnrichmentLevel.LLM_SUMMARY, None

        except Exception as e:
            logger.warning(f"LLM symbol summary failed for {symbol.name} in {file_path}: {e}")
            self.quality_tracker.record_llm_call(success=False)

            summary = self._fallback_symbol_summary(symbol, file_path)
            return summary, EnrichmentLevel.BASIC, f"{symbol.name}: {type(e).__name__}: {e}"

    @staticmethod
    async def _within_budget(deadline: Optional[float], llm_call, fallback_call):
        """
        Run one LLM step inside what is left of the file's budget.

        `llm_call` and `fallback_call` are zero-argument coroutine factories for
        the same step with the LLM on and off. Past the deadline, or if the step
        runs into it, the fallback answers instead. Returns (result, timed_out).

        This is what lets a slow file keep the work it already finished. The old
        bound was one `wait_for` around the whole file, which on expiry cancelled
        everything, including chunker passes and summaries that had completed,
        and rebuilt the file without the LLM.
        """
        if deadline is None:
            return await llm_call(), False
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return await fallback_call(), True
        try:
            return await asyncio.wait_for(llm_call(), timeout=remaining), False
        except asyncio.TimeoutError:
            return await fallback_call(), True

    def _fallback_symbol_summary(self, symbol: SymbolRef, file_path: str) -> str:
        """Generate fallback summary from docstring + structure."""
        parts = [
            f"{symbol.name} ({symbol.symbol_type} in {file_path}, "
            f"lines {symbol.start_line}-{symbol.end_line})"
        ]

        if symbol.docstring:
            # Clean and truncate docstring
            doc = symbol.docstring.strip().strip('"""').strip("'''").strip()
            if doc:
                parts.append(f"\n\n{doc[:300]}")

        if symbol.methods:
            method_names = [m.get("name", "?") for m in symbol.methods[:5]]
            parts.append(f"\n\nMethods: {', '.join(method_names)}")

        return ''.join(parts)

    async def generate_file_summary(
        self,
        file_path: str,
        content: str,
        language: str,
        symbols: List[SymbolRef],
        symbol_summaries: List[str],
        use_llm: Optional[bool] = None,
    ) -> Tuple[str, EnrichmentLevel, Optional[str]]:
        """
        Generate summary for a file.

        Uses LLM if available, combining symbol summaries with file preview.

        The third value is None on success and on a deliberate no-LLM run, and a
        message when the LLM was supposed to answer and did not — the document
        itself cannot carry that distinction, since a failed enrichment and a
        deliberate basic run both land as `BASIC`/`"fallback"`.
        """
        llm_on = self.enable_llm if use_llm is None else use_llm
        if not llm_on or not self.quality_tracker.llm_available:
            summary = self._fallback_file_summary(file_path, symbols, language)
            return summary, EnrichmentLevel.BASIC, None

        try:
            # Build context from symbol summaries
            symbols_context = "\n\n".join(symbol_summaries[:10])

            result = await self.llm_enricher.enrich_file(
                file_path=file_path,
                content=content[:6000],  # File preview
                language=language,
                symbols_context=symbols_context
            )

            self.quality_tracker.record_llm_call(
                success=True,
                tokens=result.get("tokens", 0)
            )

            return result.get("summary", ""), EnrichmentLevel.LLM_SUMMARY, None

        except Exception as e:
            logger.warning(f"LLM file summary failed for {file_path}: {e}")
            self.quality_tracker.record_llm_call(success=False)

            summary = self._fallback_file_summary(file_path, symbols, language)
            return summary, EnrichmentLevel.BASIC, f"{type(e).__name__}: {e}"

    def _fallback_file_summary(
        self,
        file_path: str,
        symbols: List[SymbolRef],
        language: str
    ) -> str:
        """Generate fallback file summary from structure."""
        parts = [f"File: {file_path} ({language})"]

        if symbols:
            # Group by type
            classes = [s for s in symbols if s.symbol_type == "class"]
            functions = [s for s in symbols if s.symbol_type == "function"]
            methods = [s for s in symbols if s.symbol_type == "method"]

            if classes:
                class_names = [s.name for s in classes[:5]]
                parts.append(f"\nClasses: {', '.join(class_names)}")

            if functions:
                func_names = [s.name for s in functions[:5]]
                parts.append(f"\nFunctions: {', '.join(func_names)}")

            if methods and not classes:
                method_names = [s.name for s in methods[:5]]
                parts.append(f"\nMethods: {', '.join(method_names)}")

        return ''.join(parts)

    async def process(
        self,
        file_path: Path,
        repo_path: Path,
        repo_id: str,
        commit_hash: str,
        parent_module_id: str,
        use_llm: Optional[bool] = None,
        deadline: Optional[float] = None,
    ) -> ProcessedFile:
        """
        Process a single file into V4 documents.

        Args:
            file_path: Absolute path to file
            repo_path: Path to repo root
            repo_id: Repository identifier (owner/name)
            commit_hash: Git commit hash
            parent_module_id: document_id of parent module

        Returns:
            A ProcessedFile carrying the documents AND anything that went wrong
            producing them. Degradations are never silent: a failed chunker call
            or a failed summary is reported alongside whatever the file still
            managed to produce, rather than being indistinguishable from an
            empty result.
        """
        relative_path = str(file_path.relative_to(repo_path))
        failures: List[FileFailure] = []
        # Per-call override so one file can be reprocessed without the LLM after
        # blowing its wall clock, while the rest of the run keeps it. Instance
        # state cannot express that: files are processed concurrently and share
        # this FileProcessor.
        llm_on = self.enable_llm if use_llm is None else use_llm
        # Set when the file's budget cut LLM work short. Reported once, as a
        # TIMEOUT, after the file is assembled from whatever did finish.
        budget_hit = False

        # Read content at specific commit
        content = self.get_file_at_commit(repo_path, relative_path, commit_hash)
        if not content:
            logger.warning(f"[SKIP] {relative_path}: could not read file content")
            self.quality_tracker.record_file_skipped()
            return ProcessedFile()
        if len(content.strip()) < 50:
            logger.debug(f"[SKIP] {relative_path}: file too small ({len(content.strip())} chars)")
            self.quality_tracker.record_file_skipped()
            return ProcessedFile()

        # Detect language
        language = self.code_parser.detect_language(file_path)
        line_count = content.count('\n') + 1

        # Extract symbols with CORRECT name mapping
        symbols = await self.extract_symbols(relative_path, content, language)

        # Extract imports
        imports = self.extract_imports(content, language)

        # Check if underchunked
        chunk_dicts = [{"symbol_name": s.name} for s in symbols]
        is_under, under_reason = is_underchunked(
            relative_path, content, chunk_dicts, language
        )

        # If underchunked, invoke LLM chunker for additional semantic chunks
        llm_chunks = []
        if is_under and llm_on and self.llm_chunker:
            logger.info(
                f"[LLM-CHUNK] {relative_path}: underchunked ({under_reason}), "
                f"tree-sitter found {len(symbols)} symbols, invoking LLM chunker..."
            )
            try:
                llm_chunks = await self.get_llm_chunks(
                    file_path=relative_path,
                    content=content,
                    language=language or "unknown",
                    existing_symbols=symbols,
                    deadline=deadline,
                )
            except ChunkerCallFailed as e:
                # Keep what earlier passes produced — a failure in one pass must
                # not discard work already done — and record it. For a language
                # with no tree-sitter grammar this is the file's only content,
                # so it is the difference between a thin document and an empty one.
                llm_chunks = e.partial_chunks
                logger.error(f"[LLM-CHUNK] {relative_path}: {e}")
                if e.budget_exhausted:
                    budget_hit = True
                else:
                    failures.append(FileFailure(
                        file_path=relative_path,
                        kind=FailureKind.CHUNKER,
                        detail=str(e),
                    ))

            # LLM chunks deliberately do NOT join `symbols`. They become their own
            # semantic_unit documents further down: the chunker names regions it
            # did not parse, and those names are neither stable between runs nor
            # guaranteed to exist in the file, so promoting them into the symbol
            # table poisons it for every consumer. See schemas.SemanticUnit.
            for chunk in llm_chunks:
                logger.debug(
                    f"[LLM-CHUNK] {relative_path}: region '{chunk.name}' ({chunk.chunk_type}) "
                    f"lines {chunk.start_line}-{chunk.end_line}"
                )

            if llm_chunks:
                chunk_types = [c.chunk_type for c in llm_chunks]
                logger.info(
                    f"[LLM-CHUNK] {relative_path}: added {len(llm_chunks)} semantic chunks: {chunk_types}"
                )
            elif failures:
                # Not "found no additional chunks" — that is the sentence this
                # whole change exists to stop the pipeline saying when a call
                # failed. The error above already said what happened.
                logger.debug(f"[LLM-CHUNK] {relative_path}: no chunks recovered from the failed call")
            else:
                logger.debug(f"[LLM-CHUNK] {relative_path}: LLM found no additional chunks")

        # Generate symbol summaries and create symbol_index docs
        symbol_docs = []
        symbol_summaries = []

        # Assigned over the whole list, not per symbol: whether a name needs its
        # span to identify it depends on the other symbols in the file.
        symbol_ids = assign_symbol_ids(repo_id, relative_path, symbols)

        for symbol, symbol_doc_id in zip(symbols, symbol_ids):
            if not symbol.is_significant:
                continue  # Skip symbols < 5 lines

            # Get code snippet for this symbol
            code_snippet = self.get_code_snippet(
                content, symbol.start_line, symbol.end_line
            )

            # Generate summary
            (summary, enrichment_level, summary_failure), timed_out = await self._within_budget(
                deadline,
                lambda: self.generate_symbol_summary_checked(
                    symbol, code_snippet, relative_path, language, use_llm=llm_on),
                lambda: self.generate_symbol_summary_checked(
                    symbol, code_snippet, relative_path, language, use_llm=False),
            )
            budget_hit = budget_hit or timed_out
            if summary_failure:
                failures.append(FileFailure(
                    file_path=relative_path,
                    kind=FailureKind.SUMMARY,
                    detail=summary_failure,
                ))
            symbol_summaries.append(summary)

            # Create symbol_index document
            file_doc_id = make_file_id(repo_id, relative_path)

            symbol_doc = SymbolIndex(
                document_id=symbol_doc_id,
                repo_id=repo_id,
                file_path=relative_path,
                commit_hash=commit_hash,
                symbol_name=symbol.name,
                symbol_type=symbol.symbol_type,
                language=language or "",
                content=summary,
                start_line=symbol.start_line,
                end_line=symbol.end_line,
                docstring=symbol.docstring,
                methods=symbol.methods,
                content_hash=make_content_hash(code_snippet),
                parent_id=file_doc_id,
                quality=QualityInfo(
                    enrichment_level=enrichment_level,
                    llm_available=self.quality_tracker.llm_available,
                    # "llm_failed_fallback" is deliberately distinct from
                    # "docstring": both are BASIC, but one is a symbol with a good
                    # docstring and the other is an enrichment that did not happen.
                    # Without the distinction a failure is unfindable after the fact.
                    summary_source=(
                        "llm_from_docstring_and_code" if enrichment_level == EnrichmentLevel.LLM_SUMMARY
                        else "llm_failed_fallback" if summary_failure
                        else "docstring"
                    ),
                ),
                version=VersionInfo(
                    schema_version=SCHEMA_VERSION,
                    pipeline_version=datetime.now().strftime("%Y.%m.%d"),
                    created_at=datetime.now().isoformat(),
                ),
            )
            # Store code snippet for embedding generation (not persisted)
            symbol_doc._code_for_embedding = code_snippet[:CODE_CHARS_FOR_EMBEDDING]

            symbol_docs.append(symbol_doc)
            self.quality_tracker.record_symbol_processed()

        # Build semantic_unit docs for the LLM-identified regions. Same treatment
        # as symbols — summarised and embedded — but a separate type, keyed on the
        # span rather than the label, so nothing here can be mistaken for a parsed
        # symbol by a consumer.
        file_doc_id = make_file_id(repo_id, relative_path)
        semantic_docs = []
        for chunk in llm_chunks:
            code_snippet = self.get_code_snippet(content, chunk.start_line, chunk.end_line)
            unit_ref = self.semantic_chunk_to_symbol_ref(chunk)
            (summary, enrichment_level, summary_failure), timed_out = await self._within_budget(
                deadline,
                lambda: self.generate_symbol_summary_checked(
                    unit_ref, code_snippet, relative_path, language, use_llm=llm_on),
                lambda: self.generate_symbol_summary_checked(
                    unit_ref, code_snippet, relative_path, language, use_llm=False),
            )
            budget_hit = budget_hit or timed_out
            if summary_failure:
                failures.append(FileFailure(
                    file_path=relative_path,
                    kind=FailureKind.SUMMARY,
                    detail=summary_failure,
                ))
            symbol_summaries.append(summary)

            unit_doc = SemanticUnit(
                document_id=make_semantic_unit_id(
                    repo_id, relative_path, chunk.start_line, chunk.end_line
                ),
                repo_id=repo_id,
                file_path=relative_path,
                commit_hash=commit_hash,
                label=chunk.name,
                unit_type=chunk.chunk_type,
                language=language or "",
                content=summary,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
                purpose=chunk.purpose,
                related_symbols=chunk.related_symbols,
                tags=chunk.tags,
                confidence=chunk.confidence,
                content_hash=make_content_hash(code_snippet),
                parent_id=file_doc_id,
                quality=QualityInfo(
                    enrichment_level=enrichment_level,
                    llm_available=self.quality_tracker.llm_available,
                    summary_source="llm_semantic_chunk",
                ),
                version=VersionInfo(
                    schema_version=SCHEMA_VERSION,
                    pipeline_version=datetime.now().strftime("%Y.%m.%d"),
                    created_at=datetime.now().isoformat(),
                ),
            )
            unit_doc._code_for_embedding = code_snippet[:CODE_CHARS_FOR_EMBEDDING]
            semantic_docs.append(unit_doc)

        # Generate file summary from symbol summaries
        (file_summary, file_enrichment, file_summary_failure), timed_out = await self._within_budget(
            deadline,
            lambda: self.generate_file_summary(
                relative_path, content, language, symbols, symbol_summaries, use_llm=llm_on),
            lambda: self.generate_file_summary(
                relative_path, content, language, symbols, symbol_summaries, use_llm=False),
        )
        budget_hit = budget_hit or timed_out
        if budget_hit:
            failures.append(FileFailure(
                file_path=relative_path,
                kind=FailureKind.TIMEOUT,
                detail="ran past the file budget; finished LLM work kept, the rest fell back",
            ))
        if file_summary_failure:
            failures.append(FileFailure(
                file_path=relative_path,
                kind=FailureKind.SUMMARY,
                detail=f"file summary: {file_summary_failure}",
            ))

        # Create file_index document
        file_doc_id = make_file_id(repo_id, relative_path)

        file_doc = FileIndex(
            document_id=file_doc_id,
            repo_id=repo_id,
            file_path=relative_path,
            commit_hash=commit_hash,
            content=file_summary,
            line_count=line_count,
            language=language,
            imports=imports,
            symbols=symbols,  # ALL parsed symbols listed
            content_hash=make_content_hash(content),
            parent_id=parent_module_id,
            children_ids=[d.document_id for d in (*symbol_docs, *semantic_docs)],
            quality=QualityInfo(
                enrichment_level=file_enrichment,
                llm_available=self.quality_tracker.llm_available,
                summary_source=(
                    "llm_from_symbols" if file_enrichment == EnrichmentLevel.LLM_SUMMARY
                    else "llm_failed_fallback" if file_summary_failure
                    else "fallback"
                ),
                is_underchunked=is_under,
                underchunk_reason=under_reason if is_under else "",
                llm_chunks_added=len(llm_chunks),
            ),
            version=VersionInfo(
                schema_version=SCHEMA_VERSION,
                pipeline_version=datetime.now().strftime("%Y.%m.%d"),
                created_at=datetime.now().isoformat(),
            ),
        )
        # Store embedding text (summary + code preview, not persisted)
        file_doc._embedding_text = (
            f"{file_summary}\n\nCode Preview:\n{content[:CODE_CHARS_FOR_EMBEDDING]}"
        )

        self.quality_tracker.record_file_processed()

        # Log file processing summary
        logger.info(
            f"[FILE] {relative_path}: {line_count} lines, {language or 'unknown'}, "
            f"{len(symbols)} tree-sitter symbols -> {len(symbol_docs)} symbol docs, "
            f"{len(llm_chunks)} LLM regions -> {len(semantic_docs)} semantic units, "
            f"enrichment={file_enrichment.value}"
        )

        if failures:
            logger.error(
                f"[FILE] {relative_path}: completed with {len(failures)} failure(s) — "
                f"{', '.join(sorted({f.kind.value for f in failures}))}"
            )

        return ProcessedFile(
            file_index=file_doc,
            symbols=symbol_docs,
            semantic_units=semantic_docs,
            failures=failures,
        )
