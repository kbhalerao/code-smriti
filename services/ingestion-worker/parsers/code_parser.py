import fnmatch
import hashlib
from pathlib import Path
from typing import List, Dict, Optional
from datetime import datetime

from loguru import logger
import git

# Try to import tree-sitter, but handle missing languages gracefully
try:
    from tree_sitter import Parser, Language
    HAS_TREE_SITTER = True
except ImportError:
    HAS_TREE_SITTER = False
    logger.warning("tree-sitter not installed")

from config import WorkerConfig

config = WorkerConfig()



# --- .smritiignore ----------------------------------------------------------
# A repo can opt files out of ingestion by committing a `.smritiignore` at its
# root: one pattern per line, `#` comments, paths relative to the repo root.
#   path/to/file.py     exact path (fnmatch globs allowed: docs/*.html)
#   generated/          a directory and everything under it
#   *.snap              no slash: matched against the file name anywhere
# The repo owns the decision (e.g. a file deployed as one artifact that must
# not be split), so it lives with the repo rather than in code-smriti config.
SMRITIIGNORE = ".smritiignore"
_ignore_cache: Dict[str, tuple] = {}


def _ignore_patterns(root: Path) -> List[str]:
    f = root / SMRITIIGNORE
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return []
    hit = _ignore_cache.get(str(root))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    pats = [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]
    _ignore_cache[str(root)] = (mtime, pats)
    return pats


def ignored_by_repo(file_path: Path, repos_root: Optional[Path] = None) -> bool:
    """True if the file's repo lists it in its .smritiignore. Only absolute
    paths under the clone root can be resolved to a repo."""
    base = Path(repos_root or config.repos_path)
    try:
        rel = file_path.relative_to(base)
    except ValueError:
        return False
    if len(rel.parts) < 2:
        return False
    root, inner = base / rel.parts[0], "/".join(rel.parts[1:])
    for pat in _ignore_patterns(root):
        pat = pat.lstrip("/")
        if pat.endswith("/"):
            if inner.startswith(pat) or fnmatch.fnmatch(inner, pat + "*"):
                return True
        elif "/" in pat:
            if fnmatch.fnmatch(inner, pat):
                return True
        elif fnmatch.fnmatch(file_path.name, pat):
            return True
    return False


def should_skip_file(file_path: Path) -> bool:
    """
    Check if a file should be skipped during ingestion

    Skips:
    - Minified files (.min.js, .min.css)
    - Build artifacts (dist/, build/, .next/)
    - Dependencies (node_modules/)
    - Generated files (*generated*, *.g.dart, *.pb.go)
    - Large binary/media files
    """
    path_str = str(file_path)
    file_name = file_path.name

    if ignored_by_repo(file_path):
        return True

    # Skip minified files by extension
    if file_name.endswith('.min.js') or file_name.endswith('.min.css'):
        return True

    # Skip bundle files (often minified even without .min. extension)
    if any(keyword in file_name.lower() for keyword in ['bundle', 'vendor', 'chunk', 'runtime']):
        return True

    # Skip source maps
    if file_name.endswith('.map'):
        return True

    # Skip lock files (huge and not useful for search)
    if file_name in ['package-lock.json', 'yarn.lock', 'Cargo.lock', 'poetry.lock',
                     'Pipfile.lock', 'Gemfile.lock', 'go.sum', 'pnpm-lock.yaml']:
        return True

    # Skip build directories and static assets
    build_dirs = ['node_modules', 'dist', 'build', '__pycache__', '.next',
                  'target', 'vendor', '.venv', 'venv', '.git', '.svn',
                  'staticfiles', 'static', 'assets/vendor', 'public/vendor']
    if any(f'/{dir}/' in path_str or path_str.startswith(f'{dir}/') for dir in build_dirs):
        return True

    # Skip test fixtures: captured pages, payloads and data, not code anyone
    # searches for. A 400KB scraped HTML fixture in farmworthdb ran past the
    # file budget on every replay (DLQ, 2026-11-28).
    if any(f'/{d}/' in path_str or path_str.startswith(f'{d}/')
           for d in ('tests/fixtures', 'test/fixtures')):
        return True

    # Skip design mockups: exported design canvases (*.dc.html) and kaiycee's
    # concepts/ tree. They are 100KB-3MB of generated HTML; on 2026-12-06 they
    # were most of the 77 files kaiycee's full re-ingest retried, each running
    # out the file budget, and indexed they help no code search.
    if file_name.endswith('.dc.html'):
        return True
    if '/concepts/' in path_str or path_str.startswith('concepts/'):
        return True

    # Skip generated files
    if 'generated' in file_name.lower() or 'codegen' in file_name.lower():
        return True

    # Skip protocol buffer and generated code
    if file_name.endswith('.pb.go') or file_name.endswith('.g.dart'):
        return True

    # Skip very large files (>500KB - likely minified/bundled)
    try:
        file_size = file_path.stat().st_size
        if file_size > 500_000:
            logger.debug(f"Skipping large file: {file_name} ({file_size} bytes)")
            return True

        # For JS/CSS files, detect minified content by checking line length
        if file_name.endswith(('.js', '.css')) and file_size > 50_000:
            # Read first 10KB to check if minified
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                sample = f.read(10_000)
                lines = sample.split('\n')[:10]  # Check first 10 lines
                # If any line is super long (>500 chars), likely minified
                if any(len(line) > 500 for line in lines):
                    logger.debug(f"Skipping minified file (long lines): {file_name}")
                    return True
    except Exception as e:
        logger.debug(f"Error checking file size/content for {file_name}: {e}")
        pass

    return False


class CodeChunk:
    """Represents a parsed code chunk with metadata"""

    def __init__(
        self,
        repo_id: str,
        file_path: str,
        chunk_type: str,
        code_text: str,
        language: str,
        metadata: Dict
    ):
        # Generate deterministic chunk ID based on git commit, location, and content
        # This ensures uniqueness: same file + same code = same ID
        # Different code in same file = different ID (via content hash)
        commit_hash = metadata.get("commit_hash", "no_commit")

        # Content fingerprint: first 16 chars of SHA256 hash of code
        content_hash = hashlib.sha256(code_text.encode()).hexdigest()[:16]

        # Chunk ID: hash(repo:file:commit:content_fingerprint)
        # This guarantees uniqueness while supporting incremental updates at file level
        chunk_key = f"{repo_id}:{file_path}:{commit_hash}:{content_hash}"
        self.chunk_id = hashlib.sha256(chunk_key.encode()).hexdigest()

        # Debug logging (sample for verification)
        import random
        if random.random() < 0.0002:  # Log ~0.02% of chunks
            logger.debug(f"Chunk ID: {self.chunk_id[:16]}... from key: {chunk_key}")

        self.type = "code_chunk"
        self.repo_id = repo_id
        self.file_path = file_path
        self.chunk_type = chunk_type  # function, class, import, etc.
        self.code_text = code_text
        self.language = language
        self.metadata = metadata
        self.embedding = None  # Will be populated by EmbeddingGenerator
        self.created_at = datetime.utcnow().isoformat()

    def to_dict(self) -> Dict:
        """Convert to dictionary for storage

        Note: Removes commit_message from metadata before storage
        (commit messages are stored in separate CommitChunk documents)
        """
        # Create a copy of metadata without commit_message
        storage_metadata = {k: v for k, v in self.metadata.items() if k != "commit_message"}

        return {
            "chunk_id": self.chunk_id,
            "type": self.type,
            "repo_id": self.repo_id,
            "file_path": self.file_path,
            "chunk_type": self.chunk_type,
            "content": self.code_text,  # Unified schema: code_text -> content
            "language": self.language,
            "metadata": storage_metadata,  # Filtered metadata
            "embedding": self.embedding,
            "created_at": self.created_at
        }


class CodeParser:
    """
    Parses code files using tree-sitter for semantic chunking
    """

    # Max chunk size to stay within Nomic's 8192 token limit
    # ~0.75 tokens per char for code, so 6000 chars ≈ 4500-7500 tokens (safe margin)
    MAX_CHUNK_SIZE = 6000  # characters

    def __init__(self):
        """Initialize parsers for supported languages"""
        logger.info("Initializing code parsers")

        # Initialize tree-sitter parsers
        self.parsers = {}

        # Load individual tree-sitter language packages (tree-sitter 0.22+ API)
        try:
            from tree_sitter import Language, Parser

            # Map of language name -> (module_name, language_func_name)
            language_configs = {
                "python": ("tree_sitter_python", "language"),
                "javascript": ("tree_sitter_javascript", "language"),
                "typescript": ("tree_sitter_typescript", "language_typescript"),
                "tsx": ("tree_sitter_typescript", "language_tsx"),
                "html": ("tree_sitter_html", "language"),
                "css": ("tree_sitter_css", "language"),
                "svelte": ("tree_sitter_svelte", "language"),
                "java": ("tree_sitter_java", "language"),
                "swift": ("tree_sitter_swift", "language"),
                "elixir": ("tree_sitter_elixir", "language"),
                "rust": ("tree_sitter_rust", "language"),
                # Note: tree-sitter-erlang is not on PyPI; erlang remains file-level only.
            }

            for lang_name, (module_name, func_name) in language_configs.items():
                try:
                    mod = __import__(module_name)
                    lang_func = getattr(mod, func_name)
                    lang = Language(lang_func())
                    parser = Parser(lang)
                    self.parsers[lang_name] = parser
                except ImportError:
                    logger.debug(f"{module_name} not available, {lang_name} will use regex fallback")
                except Exception as e:
                    logger.debug(f"Could not load {lang_name} parser: {e}")

            logger.info(f"✓ Tree-sitter parsers loaded: {list(self.parsers.keys())}")
        except ImportError:
            logger.warning("tree-sitter not available, will use regex fallback")
        except Exception as e:
            logger.warning(f"Failed to load tree-sitter parsers: {e}, will use regex fallback")

        logger.info(f"✓ Parsers initialized: {list(self.parsers.keys()) if self.parsers else 'regex fallback mode'}")

    def create_metadata_chunk(self, file_path: str, content: str, language: str, git_metadata: Dict, repo_id: str) -> CodeChunk:
        """
        Create a metadata chunk for the file.
        Contains module docstring, imports, and list of top-level symbols.
        """
        lines = content.split('\n')
        # First 50 lines or until first class/def
        preview_lines = []
        for line in lines[:50]:
            if line.strip().startswith(('class ', 'def ', 'func ')):
                break
            preview_lines.append(line)
        
        preview = "\n".join(preview_lines)
        
        # TODO: Extract symbols using tree-sitter (simplified for now)
        # In a full implementation, we would parse the tree to get all top-level names
        
        return CodeChunk(
            repo_id=repo_id,
            file_path=file_path,
            chunk_type="file_metadata",
            code_text=preview,
            language=language,
            metadata={
                **git_metadata,
                "file_size": len(content),
                "line_count": len(lines)
            }
        )

    def add_context_header(self, code_text: str, relative_path: str, container_name: Optional[str] = None) -> str:
        """
        Prepend context header to code chunk.
        """
        header = f"# Context: {relative_path}\n"
        if container_name:
            header += f"# Inside: {container_name}\n"
        return header + code_text

    def truncate_chunk_text(self, text: str, context: str = "") -> str:
        """
        Truncate oversized chunks to stay within Nomic's 8192 token limit
        Keeps beginning and end for context, indicates truncation
        Logs warning when truncation occurs

        Args:
            text: Original chunk text
            context: Optional context for logging (e.g., "file.py:ClassName")

        Returns:
            Truncated text if needed
        """
        if len(text) <= self.MAX_CHUNK_SIZE:
            return text

        # Keep first 4500 and last 1400 chars with truncation marker (≈6K total)
        keep_start = 4500
        keep_end = 1400
        chars_truncated = len(text) - keep_start - keep_end

        logger.warning(
            f"Truncating oversized chunk: {len(text)} chars → {self.MAX_CHUNK_SIZE} chars "
            f"(removed {chars_truncated} chars) {context}"
        )

        truncated = (
            text[:keep_start] +
            f"\n... [truncated {chars_truncated} chars] ...\n" +
            text[-keep_end:]
        )
        return truncated

    def detect_language(self, file_path: Path) -> Optional[str]:
        """
        Detect programming language from file extension

        Args:
            file_path: Path to the file

        Returns:
            Language name or None if not supported
        """
        extension_map = {
            ".py": "python",
            ".js": "javascript",
            ".jsx": "javascript",
            ".ts": "typescript",
            ".tsx": "typescript",
            ".svelte": "svelte",
            ".vue": "vue",
            ".html": "html",
            ".htm": "html",
            ".css": "css",
            ".scss": "css",
            ".sass": "css",
            ".sql": "sql",
            ".java": "java",
            ".kt": "kotlin",
            ".swift": "swift",
            ".erl": "erlang",
            ".hrl": "erlang",
            ".ex": "elixir",
            ".exs": "elixir",
            ".rs": "rust",
            # No tree-sitter grammar for shell, so these yield no symbols
            # and reach the corpus through the LLM chunker — the same route
            # .sql, .vue and .kt already take. Mapping them anyway matters:
            # detect_language returning None makes parse_file bail before it
            # reads the file, and leaves metadata.language unset.
            ".sh": "shell",
            ".bash": "shell",
            ".zsh": "shell",
        }

        return extension_map.get(file_path.suffix)

    def get_git_metadata(self, repo_path: Path, file_path: str) -> Dict:
        """
        Extract git metadata for a file
        Note: commit_message is stored separately in CommitChunk documents

        Args:
            repo_path: Path to the repository
            file_path: Relative path to the file

        Returns:
            Dictionary with commit information (excluding message)
        """
        try:
            repo = git.Repo(repo_path)

            # Get the latest commit that modified this file
            commits = list(repo.iter_commits(paths=file_path, max_count=1))

            if commits:
                commit = commits[0]
                return {
                    "commit_hash": commit.hexsha,
                    "commit_date": commit.committed_datetime.isoformat(),
                    "author": commit.author.email,
                    # Note: commit_message stored in separate CommitChunk for deduplication
                    # Temporary: keep it for CommitParser extraction, will be removed from storage
                    "commit_message": commit.message.strip()
                }
        except Exception as e:
            logger.warning(f"Could not extract git metadata for {file_path}: {e}")

        return {}

    async def parse_python_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict
    ) -> List[CodeChunk]:
        """
        Parse a Python file into semantic chunks

        Args:
            file_path: Path to the file
            content: File content
            repo_id: Repository identifier
            relative_path: Relative path within repo
            git_metadata: Git commit metadata

        Returns:
            List of CodeChunk objects
        """
        chunks = []

        try:
            # Fallback if parser not available
            if "python" not in self.parsers:
                logger.warning("Parser for python not found, using regex fallback")
                return self._regex_parse_python(content, relative_path, repo_id, git_metadata)

            parser = self.parsers["python"]
            tree = parser.parse(bytes(content, "utf8"))
            root = tree.root_node

            # Extract functions
            for node in root.children:
                if node.type == "function_definition":
                    func_name_node = node.child_by_field_name("name")
                    func_name = func_name_node.text.decode("utf8") if func_name_node else "unknown"

                    # Get parameters
                    params_node = node.child_by_field_name("parameters")
                    params = params_node.text.decode("utf8") if params_node else "()"

                    # Get docstring if available
                    docstring = None
                    body = node.child_by_field_name("body")
                    if body and body.children:
                        first_stmt = body.children[0]
                        if first_stmt.type == "expression_statement":
                            expr = first_stmt.children[0]
                            if expr.type == "string":
                                docstring = expr.text.decode("utf8")

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{func_name}()"
                    )
                    
                    # Add context header
                    code_text = self.add_context_header(code_text, relative_path)

                    metadata = {
                        "language": "python",
                        "function_name": func_name,
                        "parameters": params,
                        "start_line": node.start_point[0] + 1,
                        "end_line": node.end_point[0] + 1,
                        "docstring": docstring,
                        **git_metadata
                    }

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="function",
                        code_text=code_text,
                        language="python",
                        metadata=metadata
                    ))

                # Extract classes and their methods
                elif node.type == "class_definition":
                    class_name_node = node.child_by_field_name("name")
                    class_name = class_name_node.text.decode("utf8") if class_name_node else "unknown"

                    # Get class body to extract methods
                    body_node = node.child_by_field_name("body")

                    if body_node:
                        # Create class header chunk (definition + docstring, not full body)
                        # Extract just the class signature + docstring
                        class_header_end = body_node.start_byte
                        class_header = content[node.start_byte:class_header_end].rstrip()

                        # Get class docstring if available
                        class_docstring = None
                        if body_node.children and len(body_node.children) > 1:
                            first_stmt = body_node.children[1]  # Skip the colon
                            if first_stmt.type == "expression_statement":
                                expr = first_stmt.children[0] if first_stmt.children else None
                                if expr and expr.type == "string":
                                    class_docstring = expr.text.decode("utf8")

                        # Add docstring to header if present
                        if class_docstring:
                            class_header += f":\n{class_docstring}"

                        # Create class header chunk.
                        #
                        # `code_text` is deliberately the signature + docstring
                        # only — methods are emitted as their own chunks below,
                        # so including the body would duplicate them.
                        #
                        # The line range, though, describes the *class*, not this
                        # chunk's text. It previously ended at the body's first
                        # line (`body_node.start_point[0] + 2`), which made every
                        # class look ~3 lines long. Two things read that range and
                        # both broke: `SymbolRef.is_significant` requires >= 5
                        # lines, so 13,337 of 15,908 classes (84%) never got their
                        # own symbol_index document, and the `get_file` tool uses
                        # it to slice source, returning a bare `class Foo:` line
                        # instead of the class.
                        chunks.append(CodeChunk(
                            repo_id=repo_id,
                            file_path=relative_path,
                            chunk_type="class",
                            code_text=self.add_context_header(class_header[:6000], relative_path),  # Keep within limit
                            language="python",
                            metadata={
                                "language": "python",
                                "class_name": class_name,
                                "start_line": node.start_point[0] + 1,
                                "end_line": node.end_point[0] + 1,
                                "docstring": class_docstring,
                                **git_metadata
                            }
                        ))

                        # Extract each method in the class separately
                        for child in body_node.children:
                            if child.type == "function_definition":
                                method_name_node = child.child_by_field_name("name")
                                method_name = method_name_node.text.decode("utf8") if method_name_node else "unknown"

                                # Get method parameters
                                params_node = child.child_by_field_name("parameters")
                                params = params_node.text.decode("utf8") if params_node else "()"

                                # Get method docstring
                                method_docstring = None
                                method_body = child.child_by_field_name("body")
                                if method_body and method_body.children:
                                    first_stmt = method_body.children[0]
                                    if first_stmt.type == "expression_statement":
                                        expr = first_stmt.children[0]
                                        if expr.type == "string":
                                            method_docstring = expr.text.decode("utf8")

                                # Get method code
                                method_code = content[child.start_byte:child.end_byte]
                                method_code = self.truncate_chunk_text(
                                    method_code,
                                    context=f"in {relative_path}::{class_name}.{method_name}()"
                                )
                                
                                # Add context header
                                method_code = self.add_context_header(method_code, relative_path, class_name)

                                # Create method chunk
                                chunks.append(CodeChunk(
                                    repo_id=repo_id,
                                    file_path=relative_path,
                                    chunk_type="method",
                                    code_text=method_code,
                                    language="python",
                                    metadata={
                                        "language": "python",
                                        "class_name": class_name,
                                        "function_name": method_name,
                                        "method_name": method_name,
                                        "parameters": params,
                                        "start_line": child.start_point[0] + 1,
                                        "end_line": child.end_point[0] + 1,
                                        "docstring": method_docstring,
                                        **git_metadata
                                    }
                                ))
                    else:
                        # Class without body (shouldn't happen, but handle it)
                        code_text = content[node.start_byte:node.end_byte]
                        chunks.append(CodeChunk(
                            repo_id=repo_id,
                            file_path=relative_path,
                            chunk_type="class",
                            code_text=code_text[:6000],
                            language="python",
                            metadata={
                                "language": "python",
                                "class_name": class_name,
                                "start_line": node.start_point[0] + 1,
                                "end_line": node.end_point[0] + 1,
                                **git_metadata
                            }
                        ))

        except Exception as e:
            logger.error(f"Error parsing Python file {file_path}: {e}")

        return chunks

    def _regex_parse_python(self, content: str, relative_path: str, repo_id: str, git_metadata: Dict) -> List[CodeChunk]:
        """Fallback regex parser for Python"""
        import re
        chunks = []
        
        # Find functions
        func_pattern = re.compile(r'^def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', re.MULTILINE)
        for match in func_pattern.finditer(content):
            func_name = match.group(1)
            start_idx = match.start()
            
            # Simple heuristic for end index (indentation based or next def)
            # This is imperfect but better than nothing
            next_match = func_pattern.search(content, match.end())
            end_idx = next_match.start() if next_match else len(content)
            
            code_text = content[start_idx:end_idx]
            code_text = self.truncate_chunk_text(code_text, context=f"in {relative_path}::{func_name}()")
            code_text = self.add_context_header(code_text, relative_path)
            
            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type="function",
                code_text=code_text,
                language="python",
                metadata={
                    "language": "python",
                    "function_name": func_name,
                    "start_line": content.count('\n', 0, start_idx) + 1,
                    "end_line": content.count('\n', 0, end_idx) + 1,
                    **git_metadata
                }
            ))
            
        # Find classes
        class_pattern = re.compile(r'^class\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*[:\(]', re.MULTILINE)
        for match in class_pattern.finditer(content):
            class_name = match.group(1)
            start_idx = match.start()
            next_match = class_pattern.search(content, match.end())
            end_idx = next_match.start() if next_match else len(content)
            
            code_text = content[start_idx:end_idx]
            code_text = self.truncate_chunk_text(code_text, context=f"in {relative_path}::class {class_name}")
            code_text = self.add_context_header(code_text, relative_path)
            
            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type="class",
                code_text=code_text,
                language="python",
                metadata={
                    "language": "python",
                    "class_name": class_name,
                    "start_line": content.count('\n', 0, start_idx) + 1,
                    "end_line": content.count('\n', 0, end_idx) + 1,
                    **git_metadata
                }
            ))
            
        return chunks

    def _regex_parse_javascript(self, content: str, relative_path: str, repo_id: str, git_metadata: Dict, is_typescript: bool) -> List[CodeChunk]:
        """Fallback regex parser for JS/TS"""
        import re
        chunks = []
        lang = "typescript" if is_typescript else "javascript"
        
        # Find functions (function foo() {})
        func_pattern = re.compile(r'function\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', re.MULTILINE)
        for match in func_pattern.finditer(content):
            func_name = match.group(1)
            start_idx = match.start()
            # Very rough end detection
            end_idx = content.find('}', start_idx) + 1
            if end_idx <= 0: end_idx = len(content)
            
            code_text = content[start_idx:end_idx]
            code_text = self.truncate_chunk_text(code_text, context=f"in {relative_path}::{func_name}()")
            code_text = self.add_context_header(code_text, relative_path)
            
            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type="function",
                code_text=code_text,
                language=lang,
                metadata={
                    "language": lang,
                    "function_name": func_name,
                    "start_line": content.count('\n', 0, start_idx) + 1,
                    "end_line": content.count('\n', 0, end_idx) + 1,
                    **git_metadata
                }
            ))

        # Find const/let exports (export const MyComponent = ...)
        export_pattern = re.compile(r'export\s+(?:const|let|var)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*=', re.MULTILINE)
        for match in export_pattern.finditer(content):
            name = match.group(1)
            start_idx = match.start()
            end_idx = content.find(';', start_idx) + 1
            if end_idx <= 0: end_idx = len(content)
            
            code_text = content[start_idx:end_idx]
            code_text = self.truncate_chunk_text(code_text, context=f"in {relative_path}::{name}")
            code_text = self.add_context_header(code_text, relative_path)
            
            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type="variable",
                code_text=code_text,
                language=lang,
                metadata={
                    "language": lang,
                    "function_name": name,
                    "start_line": content.count('\n', 0, start_idx) + 1,
                    "end_line": content.count('\n', 0, end_idx) + 1,
                    **git_metadata
                }
            ))
            
        return chunks

    async def parse_javascript_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict,
        is_typescript: bool = False
    ) -> List[CodeChunk]:
        """
        Parse a JavaScript/TypeScript file into semantic chunks
        """
        chunks = []

        try:
            parser_key = "typescript" if is_typescript else "javascript"
            
            # Fallback if parser not available
            if parser_key not in self.parsers:
                logger.warning(f"Parser for {parser_key} not found, using regex fallback")
                return self._regex_parse_javascript(content, relative_path, repo_id, git_metadata, is_typescript)

            parser = self.parsers[parser_key]
            tree = parser.parse(bytes(content, "utf8"))
            root = tree.root_node

            def extract_functions(node, parent_chunks):
                """Recursively extract function declarations"""

                # Function declaration
                if node.type in ["function_declaration", "function"]:
                    name_node = node.child_by_field_name("name")
                    func_name = name_node.text.decode("utf8") if name_node else "anonymous"

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{func_name}()"
                    )
                    
                    # Add context header
                    code_text = self.add_context_header(code_text, relative_path)

                    metadata = {
                        "language": parser_key,
                        "function_name": func_name,
                        "start_line": node.start_point[0] + 1,
                        "end_line": node.end_point[0] + 1,
                        **git_metadata
                    }

                    parent_chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="function",
                        code_text=code_text,
                        language=parser_key,
                        metadata=metadata
                    ))

                # Arrow function
                elif node.type == "arrow_function":
                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::arrow_function"
                    )
                    
                    # Add context header
                    code_text = self.add_context_header(code_text, relative_path)

                    metadata = {
                        "language": parser_key,
                        "function_name": "arrow_function",
                        "start_line": node.start_point[0] + 1,
                        "end_line": node.end_point[0] + 1,
                        **git_metadata
                    }

                    parent_chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="arrow_function",
                        code_text=code_text,
                        language=parser_key,
                        metadata=metadata
                    ))

                # Class declaration
                elif node.type == "class_declaration":
                    name_node = node.child_by_field_name("name")
                    class_name = name_node.text.decode("utf8") if name_node else "anonymous"

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::class {class_name}"
                    )
                    
                    # Add context header
                    code_text = self.add_context_header(code_text, relative_path)

                    metadata = {
                        "language": parser_key,
                        "class_name": class_name,
                        "start_line": node.start_point[0] + 1,
                        "end_line": node.end_point[0] + 1,
                        **git_metadata
                    }

                    parent_chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="class",
                        code_text=code_text,
                        language=parser_key,
                        metadata=metadata
                    ))

                # Recurse into children
                for child in node.children:
                    extract_functions(child, parent_chunks)

            extract_functions(root, chunks)

        except Exception as e:
            logger.error(f"Error parsing {'TypeScript' if is_typescript else 'JavaScript'} file {file_path}: {e}")

        return chunks

    async def parse_java_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict,
    ) -> List[CodeChunk]:
        """
        Parse a Java file into semantic chunks.

        Emits a chunk per class/interface/enum/record (with full body) and
        per method/constructor. Mirrors the JS walker's flat-emission style
        so symbol_index gets one entry per significant symbol.
        """
        chunks: List[CodeChunk] = []

        if "java" not in self.parsers:
            return chunks

        try:
            parser = self.parsers["java"]
            tree = parser.parse(bytes(content, "utf8"))
            root = tree.root_node

            type_decls = {
                "class_declaration": "class",
                "interface_declaration": "interface",
                "enum_declaration": "enum",
                "record_declaration": "record",
                "annotation_type_declaration": "annotation",
            }
            method_decls = {
                "method_declaration": "function",
                "constructor_declaration": "function",
            }

            def walk(node, enclosing: Optional[str]):
                chunk_kind = type_decls.get(node.type)
                if chunk_kind is not None:
                    name_node = node.child_by_field_name("name")
                    type_name = name_node.text.decode("utf8") if name_node else "anonymous"

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{chunk_kind} {type_name}"
                    )
                    code_text = self.add_context_header(code_text, relative_path)

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type=chunk_kind,
                        code_text=code_text,
                        language="java",
                        metadata={
                            "language": "java",
                            "class_name": type_name,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    enclosing = type_name

                elif node.type in method_decls:
                    name_node = node.child_by_field_name("name")
                    method_name = name_node.text.decode("utf8") if name_node else "anonymous"
                    qualified = f"{enclosing}.{method_name}" if enclosing else method_name

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{qualified}()"
                    )
                    code_text = self.add_context_header(code_text, relative_path, container_name=enclosing)

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type=method_decls[node.type],
                        code_text=code_text,
                        language="java",
                        metadata={
                            "language": "java",
                            "function_name": method_name,
                            "class_name": enclosing,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Don't recurse into method bodies — local classes are rare
                    # and would produce noisy chunks.
                    return

                for child in node.children:
                    walk(child, enclosing)

            walk(root, None)

        except Exception as e:
            logger.error(f"Error parsing Java file {file_path}: {e}")

        return chunks

    async def parse_rust_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict,
    ) -> List[CodeChunk]:
        """
        Parse a Rust file into semantic chunks.

        Node kinds verified against the corpus rather than assumed — across the 52
        Rust files present: function_item 630, struct_item 48, impl_item 33,
        mod_item 26, enum_item 8, type_item 1.

        `impl_item` is the wrinkle. It carries no `name`; it is identified by its
        `type` field, and an inherent block (`impl Hillshade`) and a trait block
        (`impl Default for Hillshade`) share that type. Naming the trait block
        "Default for Hillshade" keeps the two apart and says which is which — the
        alternative is two symbols with one name, which identity would then have
        to break apart by span.

        `const_item` and `static_item` are deliberately not emitted: they are data
        rather than behaviour, and summarising several hundred of them would cost
        LLM calls to describe values already visible in one line.
        """
        chunks: List[CodeChunk] = []

        if "rust" not in self.parsers:
            return chunks

        try:
            parser = self.parsers["rust"]
            tree = parser.parse(bytes(content, "utf8"))
            root = tree.root_node

            type_decls = {
                "struct_item": "struct",
                "enum_item": "enum",
                "trait_item": "trait",
                "union_item": "struct",
                "mod_item": "module",
                "type_item": "type",
            }

            def text_of(node) -> Optional[str]:
                return node.text.decode("utf8") if node is not None else None

            def walk(node, enclosing: Optional[str]):
                kind = type_decls.get(node.type)

                if node.type == "impl_item":
                    type_name = text_of(node.child_by_field_name("type")) or "anonymous"
                    trait_name = text_of(node.child_by_field_name("trait"))
                    impl_name = f"{trait_name} for {type_name}" if trait_name else type_name

                    code_text = self.truncate_chunk_text(
                        content[node.start_byte:node.end_byte],
                        context=f"in {relative_path}::impl {impl_name}",
                    )
                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="impl",
                        code_text=self.add_context_header(code_text, relative_path),
                        language="rust",
                        metadata={
                            "language": "rust",
                            "class_name": impl_name,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Methods qualify by the type they are implemented on, not by
                    # the trait, so `Hillshade.render` reads the same either way.
                    for child in node.children:
                        walk(child, type_name)
                    return

                if kind is not None:
                    name = text_of(node.child_by_field_name("name")) or "anonymous"
                    code_text = self.truncate_chunk_text(
                        content[node.start_byte:node.end_byte],
                        context=f"in {relative_path}::{kind} {name}",
                    )
                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type=kind,
                        code_text=self.add_context_header(code_text, relative_path),
                        language="rust",
                        metadata={
                            "language": "rust",
                            "class_name": name,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    for child in node.children:
                        walk(child, name if node.type == "mod_item" else enclosing)
                    return

                if node.type == "function_item":
                    fn_name = text_of(node.child_by_field_name("name")) or "anonymous"
                    qualified = f"{enclosing}.{fn_name}" if enclosing else fn_name
                    code_text = self.truncate_chunk_text(
                        content[node.start_byte:node.end_byte],
                        context=f"in {relative_path}::{qualified}()",
                    )
                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="method" if enclosing else "function",
                        code_text=self.add_context_header(
                            code_text, relative_path, container_name=enclosing
                        ),
                        language="rust",
                        metadata={
                            "language": "rust",
                            "function_name": fn_name,
                            "method_name": fn_name,
                            "class_name": enclosing,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Nested fns inside a body are rare and produce noise.
                    return

                for child in node.children:
                    walk(child, enclosing)

            walk(root, None)

        except Exception as e:
            logger.error(f"Error parsing Rust file {file_path}: {e}")

        return chunks

    async def parse_swift_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict,
    ) -> List[CodeChunk]:
        """
        Parse a Swift file into semantic chunks.

        Emits a chunk per type declaration (class/struct/enum/protocol/extension/actor)
        and per function/initializer. Uses the empirically verified tree-sitter-swift
        grammar (alex-pinkus, v0.7.2) node types:

        - `class_declaration`: covers class, struct, enum, extension, actor.
          The `declaration_kind` field child carries the keyword text.
          Name is extracted from the `name` field (type_identifier or user_type).
        - `protocol_declaration`: separate node type; name via `name` field.
        - `function_declaration`: name via `name` field (simple_identifier).
        - `init_declaration`: no distinct name; emitted as "<Container>.init".
        - `deinit_declaration`: no name; emitted as "<Container>.deinit".
        """
        chunks: List[CodeChunk] = []

        if "swift" not in self.parsers:
            return chunks

        try:
            parser = self.parsers["swift"]
            tree = parser.parse(bytes(content, "utf8"))
            root = tree.root_node

            # Node types that declare a named type scope.
            TYPE_DECL_NODES = frozenset({
                "class_declaration",
                "protocol_declaration",
            })
            # Node types that declare a callable.
            FUNC_DECL_NODES = frozenset({
                "function_declaration",
                "init_declaration",
                "deinit_declaration",
            })

            def _type_name(node) -> str:
                """Extract the declared type name from a class_declaration or
                protocol_declaration node."""
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    return name_node.text.decode("utf8")
                return "anonymous"

            def _type_kind(node) -> str:
                """Return the Swift keyword describing the type
                (class/struct/enum/extension/actor/protocol)."""
                # For class_declaration the declaration_kind field child
                # holds the keyword token.
                decl_kind = node.child_by_field_name("declaration_kind")
                if decl_kind is not None:
                    return decl_kind.text.decode("utf8")
                # Fallback: scan children for keyword tokens.
                for child in node.children:
                    if child.type in (
                        "class", "struct", "enum", "extension", "actor", "protocol"
                    ):
                        return child.type
                return node.type

            def _func_name(node) -> str:
                """Extract the function/init/deinit name."""
                if node.type == "deinit_declaration":
                    return "deinit"
                if node.type == "init_declaration":
                    return "init"
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    return name_node.text.decode("utf8")
                return "anonymous"

            def walk(node, enclosing: Optional[str]) -> None:
                if node.type in TYPE_DECL_NODES:
                    type_name = _type_name(node)
                    type_kind = _type_kind(node)

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{type_kind} {type_name}"
                    )
                    code_text = self.add_context_header(code_text, relative_path)

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type=type_kind,
                        code_text=code_text,
                        language="swift",
                        metadata={
                            "language": "swift",
                            "class_name": type_name,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Recurse into the body with the new enclosing type name.
                    for child in node.children:
                        walk(child, type_name)
                    return

                if node.type in FUNC_DECL_NODES:
                    func_name = _func_name(node)
                    qualified = f"{enclosing}.{func_name}" if enclosing else func_name

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{qualified}()"
                    )
                    code_text = self.add_context_header(
                        code_text, relative_path, container_name=enclosing
                    )

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="function",
                        code_text=code_text,
                        language="swift",
                        metadata={
                            "language": "swift",
                            "function_name": func_name,
                            "class_name": enclosing,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Don't recurse into function bodies to avoid nested closures.
                    return

                for child in node.children:
                    walk(child, enclosing)

            walk(root, None)

        except Exception as e:
            logger.error(f"Error parsing Swift file {file_path}: {e}")

        return chunks

    async def parse_elixir_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict,
    ) -> List[CodeChunk]:
        """
        Parse an Elixir file into semantic chunks.

        The tree-sitter-elixir grammar (v0.3.5) represents the entire language
        as generic `call` nodes. Constructs are identified by the text of the
        `target` identifier child:

        - `defmodule`: module declaration; name is in the first child of the
          `arguments` sibling (an `alias` or `dot` node).
        - `def` / `defp` / `defmacro` / `defmacrop`: function/macro declarations;
          name is extracted from the first named child of `arguments`.
          When the function has explicit parentheses, that child is itself a `call`
          whose first child is the name identifier. When using the keyword form
          (e.g. `def foo, do: expr`), the first named child is an `identifier`.

        The `do_block` sibling contains nested declarations.
        """
        chunks: List[CodeChunk] = []

        if "elixir" not in self.parsers:
            return chunks

        MODULE_CALLS = frozenset({"defmodule"})
        FUNC_CALLS = frozenset({"def", "defp", "defmacro", "defmacrop"})

        try:
            parser = self.parsers["elixir"]
            tree = parser.parse(bytes(content, "utf8"))
            root = tree.root_node

            def _call_verb(node) -> Optional[str]:
                """Return the identifier text of a call node's target, or None."""
                if node.type != "call":
                    return None
                # target is always the first child; it has field name 'target'.
                for child in node.children:
                    if child.type == "identifier":
                        return child.text.decode("utf8")
                return None

            def _module_name(call_node) -> str:
                """Extract module name from a defmodule call node.

                Structure: call[identifier='defmodule', arguments[alias|dot], do_block]
                """
                # arguments is the second child (index 1, after the identifier)
                children = call_node.children
                if len(children) >= 2:
                    args_node = children[1]
                    # args_node is the `arguments` node; its first named child is
                    # the alias (e.g. `MyApp.Router`)
                    named = [c for c in args_node.children if c.is_named]
                    if named:
                        return named[0].text.decode("utf8")
                return "anonymous"

            def _func_name(call_node) -> str:
                """Extract function name from a def/defp/defmacro call node.

                Two forms:
                  def foo(args) do … end
                    → arguments[call[identifier='foo', arguments[…]], do_block]
                  def foo, do: expr
                    → arguments[identifier='foo', keywords[…]]
                """
                children = call_node.children
                if len(children) < 2:
                    return "anonymous"
                args_node = children[1]
                named = [c for c in args_node.children if c.is_named]
                if not named:
                    return "anonymous"
                first = named[0]
                if first.type == "identifier":
                    # Keyword form: def foo, do: …
                    return first.text.decode("utf8")
                if first.type == "call":
                    # Parenthesised form: def foo(args) do … end
                    # First child of this inner call is the function name identifier.
                    for child in first.children:
                        if child.type == "identifier":
                            return child.text.decode("utf8")
                if first.type == "binary_operator":
                    # Guard clause form: def foo(args) when guard do … end
                    # The left child of the binary_operator is the call `foo(args)`.
                    left = first.child_by_field_name("left")
                    if left is not None and left.type == "call":
                        for child in left.children:
                            if child.type == "identifier":
                                return child.text.decode("utf8")
                # Fallback: use raw text of first named arg, truncated.
                return first.text.decode("utf8", errors="replace")[:64]

            def _do_block(call_node):
                """Return the do_block child of a call node, if present."""
                children = call_node.children
                # do_block is the last child when present.
                if children and children[-1].type == "do_block":
                    return children[-1]
                return None

            def walk(node, enclosing_module: Optional[str]) -> None:
                verb = _call_verb(node)

                if verb in MODULE_CALLS:
                    mod_name = _module_name(node)

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::defmodule {mod_name}"
                    )
                    code_text = self.add_context_header(code_text, relative_path)

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="module",
                        code_text=code_text,
                        language="elixir",
                        metadata={
                            "language": "elixir",
                            "class_name": mod_name,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Recurse into the do_block with this module as enclosing context.
                    do_block = _do_block(node)
                    if do_block:
                        for child in do_block.children:
                            walk(child, mod_name)
                    return

                if verb in FUNC_CALLS:
                    func_name = _func_name(node)
                    qualified = (
                        f"{enclosing_module}.{func_name}"
                        if enclosing_module
                        else func_name
                    )

                    code_text = content[node.start_byte:node.end_byte]
                    code_text = self.truncate_chunk_text(
                        code_text,
                        context=f"in {relative_path}::{qualified}/?"
                    )
                    code_text = self.add_context_header(
                        code_text, relative_path, container_name=enclosing_module
                    )

                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="function",
                        code_text=code_text,
                        language="elixir",
                        metadata={
                            "language": "elixir",
                            "function_name": func_name,
                            "class_name": enclosing_module,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            **git_metadata,
                        },
                    ))
                    # Don't recurse into function bodies — nested defs are rare
                    # (only in macros) and would produce ambiguous chunks.
                    return

                # For non-matching nodes, recurse into all children.
                for child in node.children:
                    walk(child, enclosing_module)

            walk(root, None)

        except Exception as e:
            logger.error(f"Error parsing Elixir file {file_path}: {e}")

        return chunks

    async def parse_svelte_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict
    ) -> List[CodeChunk]:
        """
        Parse Svelte file by extracting script, template, and style sections

        Args:
            file_path: Path to the file
            content: File content
            repo_id: Repository identifier
            relative_path: Relative path within repo
            git_metadata: Git commit metadata

        Returns:
            List of CodeChunk objects
        """
        import re
        chunks = []

        # Extract <script> section (can be TS or JS)
        script_match = re.search(r'<script(?:\s+lang=["\']ts["\'])?(?:\s+context=["\']module["\'])?\s*>(.*?)</script>', content, re.DOTALL)
        if script_match:
            script_content = script_match.group(1).strip()
            is_typescript = 'lang="ts"' in script_match.group(0) or "lang='ts'" in script_match.group(0)

            if script_content:
                # Parse script section as JS/TS
                try:
                    script_chunks = await self.parse_javascript_file(
                        file_path, script_content, repo_id, relative_path + " <script>",
                        git_metadata, is_typescript=is_typescript
                    )
                    chunks.extend(script_chunks)
                except Exception as e:
                    logger.debug(f"Could not parse Svelte script section: {e}")
                    # Fallback: create single chunk for script
                    chunks.append(CodeChunk(
                        repo_id=repo_id,
                        file_path=relative_path,
                        chunk_type="svelte_script",
                        code_text=self.truncate_chunk_text(script_content, f"in {relative_path} <script>"),
                        language="svelte",
                        metadata={
                            "language": "svelte",
                            "section": "script",
                            **git_metadata
                        }
                    ))

        # Extract <style> section
        style_match = re.search(r'<style(?:\s+lang=["\'](?:scss|sass)["\'])?\s*>(.*?)</style>', content, re.DOTALL)
        if style_match:
            style_content = style_match.group(1).strip()
            if style_content:
                chunks.append(CodeChunk(
                    repo_id=repo_id,
                    file_path=relative_path,
                    chunk_type="svelte_style",
                    code_text=self.truncate_chunk_text(style_content, f"in {relative_path} <style>"),
                    language="svelte",
                    metadata={
                        "language": "svelte",
                        "section": "style",
                        **git_metadata
                    }
                ))

        # Extract template (everything outside script/style)
        template = content
        template = re.sub(r'<script(?:\s+[^>]*)?>.*?</script>', '', template, flags=re.DOTALL)
        template = re.sub(r'<style(?:\s+[^>]*)?>.*?</style>', '', template, flags=re.DOTALL)
        template = template.strip()

        if template:
            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type="svelte_template",
                code_text=self.truncate_chunk_text(template, f"in {relative_path} <template>"),
                language="svelte",
                metadata={
                    "language": "svelte",
                    "section": "template",
                    **git_metadata
                }
            ))

        return chunks

    async def parse_sql_file(
        self,
        file_path: Path,
        content: str,
        repo_id: str,
        relative_path: str,
        git_metadata: Dict
    ) -> List[CodeChunk]:
        """
        Parse SQL file into statement chunks.

        Extracts:
        - CREATE TABLE/VIEW/INDEX/FUNCTION/PROCEDURE statements
        - Named queries (identified by comments)
        - Complex SELECT statements
        """
        import re
        chunks = []

        # Pattern to match SQL statements
        # Split on semicolons but preserve the statement
        statements = re.split(r';\s*(?=\n|$)', content)

        # Pattern for extracting names from CREATE statements
        create_patterns = {
            'table': re.compile(r'CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?(\w+)[`"\]]?', re.IGNORECASE),
            'view': re.compile(r'CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?(\w+)[`"\]]?', re.IGNORECASE),
            'index': re.compile(r'CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?(\w+)[`"\]]?', re.IGNORECASE),
            'function': re.compile(r'CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+[`"\[]?(\w+)[`"\]]?', re.IGNORECASE),
            'procedure': re.compile(r'CREATE\s+(?:OR\s+REPLACE\s+)?PROCEDURE\s+[`"\[]?(\w+)[`"\]]?', re.IGNORECASE),
            'trigger': re.compile(r'CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+[`"\[]?(\w+)[`"\]]?', re.IGNORECASE),
        }

        # Pattern for comment-named queries (e.g., "-- Query: GetUserById")
        comment_name_pattern = re.compile(r'--\s*(?:Query|Name|Function):\s*(\w+)', re.IGNORECASE)

        for statement in statements:
            statement = statement.strip()
            if not statement or len(statement) < 20:
                continue

            # Try to identify the statement type and name
            stmt_type = None
            stmt_name = None

            # Check CREATE patterns
            for obj_type, pattern in create_patterns.items():
                match = pattern.search(statement)
                if match:
                    stmt_type = f"sql_{obj_type}"
                    stmt_name = match.group(1)
                    break

            # Check for named query comments
            if not stmt_name:
                comment_match = comment_name_pattern.search(statement)
                if comment_match:
                    stmt_name = comment_match.group(1)
                    stmt_type = "sql_query"

            # If no name found, use line number or first keywords
            if not stmt_name:
                first_words = statement.split()[:3]
                stmt_name = '_'.join(w.upper() for w in first_words if w.upper() in
                                    ['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'WITH', 'ALTER', 'DROP'])
                if not stmt_name:
                    stmt_name = "statement"
                stmt_type = "sql_statement"

            # Add the chunk
            chunk_text = self.truncate_chunk_text(
                statement,
                f"{relative_path}::{stmt_name}"
            )

            # Calculate line numbers
            start_line = content[:content.find(statement)].count('\n') + 1 if statement in content else 1

            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type=stmt_type or "sql_statement",
                code_text=self.add_context_header(chunk_text, relative_path, stmt_name),
                language="sql",
                metadata={
                    "language": "sql",
                    "statement_type": stmt_type,
                    "symbol_name": stmt_name,
                    "start_line": start_line,
                    **git_metadata
                }
            ))

        # If no statements were extracted, create a single file chunk
        if not chunks:
            chunks.append(CodeChunk(
                repo_id=repo_id,
                file_path=relative_path,
                chunk_type="sql_file",
                code_text=self.add_context_header(
                    self.truncate_chunk_text(content, relative_path),
                    relative_path
                ),
                language="sql",
                metadata={
                    "language": "sql",
                    "symbol_name": Path(relative_path).stem,
                    "start_line": 1,
                    "end_line": content.count('\n') + 1,
                    **git_metadata
                }
            ))

        return chunks

    async def parse_file(
        self,
        file_path: Path,
        repo_path: Path,
        repo_id: str
    ) -> List[CodeChunk]:
        """
        Parse a code file into chunks

        Args:
            file_path: Path to the file
            repo_path: Path to the repository root
            repo_id: Repository identifier

        Returns:
            List of CodeChunk objects
        """
        language = self.detect_language(file_path)

        if not language:
            return []

        try:
            # Read file content
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            # Skip empty or very small files (< 100 chars)
            # These are typically empty __init__.py, license headers, or boilerplate
            if len(content.strip()) < 100:
                logger.debug(f"Skipping empty/small file: {file_path} ({len(content)} chars)")
                return []

            # Get relative path
            relative_path = str(file_path.relative_to(repo_path))

            # Get git metadata
            git_metadata = self.get_git_metadata(repo_path, relative_path)

            # 1. Create metadata chunk (for all files)
            metadata_chunk = self.create_metadata_chunk(
                relative_path, content, language, git_metadata, repo_id
            )
            chunks = [metadata_chunk]

            # 2. Check file size - if small, index as one chunk
            if len(content) < 6000:
                chunks.append(CodeChunk(
                    repo_id=repo_id,
                    file_path=relative_path,
                    chunk_type="code",
                    code_text=self.add_context_header(content, relative_path),
                    language=language,
                    metadata=git_metadata
                ))
                return chunks

            # 3. Large file: split with tree-sitter
            if language == "python":
                chunks.extend(await self.parse_python_file(
                    file_path, content, repo_id, relative_path, git_metadata
                ))
            elif language == "javascript":
                chunks.extend(await self.parse_javascript_file(
                    file_path, content, repo_id, relative_path, git_metadata, is_typescript=False
                ))
            elif language == "typescript":
                chunks.extend(await self.parse_javascript_file(
                    file_path, content, repo_id, relative_path, git_metadata, is_typescript=True
                ))
            elif language == "svelte" or language == "vue":
                chunks.extend(await self.parse_svelte_file(
                    file_path, content, repo_id, relative_path, git_metadata
                ))
            elif language == "html" or language == "css":
                # For HTML/CSS, create single file chunk
                chunks.append(self.create_metadata_chunk(
                    relative_path, content, language, git_metadata, repo_id
                ))
            elif language == "sql":
                # Parse SQL file into statement chunks
                chunks.extend(await self.parse_sql_file(
                    file_path, content, repo_id, relative_path, git_metadata
                ))
            elif language == "swift":
                chunks.extend(await self.parse_swift_file(
                    file_path, content, repo_id, relative_path, git_metadata
                ))
            elif language == "elixir":
                chunks.extend(await self.parse_elixir_file(
                    file_path, content, repo_id, relative_path, git_metadata
                ))

            return chunks

        except Exception as e:
            logger.error(f"Error parsing file {file_path}: {e}")

        return []

    async def parse_repository(
        self,
        repo_path: Path,
        repo_id: str
    ) -> List[CodeChunk]:
        """
        Parse all code files in a repository

        Args:
            repo_path: Path to the repository
            repo_id: Repository identifier

        Returns:
            List of all CodeChunk objects from the repository
        """
        all_chunks = []

        logger.info(f"Parsing repository: {repo_path}")

        # Find all code files
        for ext in config.supported_code_extensions:
            for file_path in repo_path.rglob(f"*{ext}"):
                # Skip junk files using comprehensive filter
                if should_skip_file(file_path):
                    logger.debug(f"Skipping junk file: {file_path.name}")
                    continue

                chunks = await self.parse_file(file_path, repo_path, repo_id)
                all_chunks.extend(chunks)

        logger.info(f"Parsed {len(all_chunks)} code chunks from {repo_path}")
        return all_chunks
