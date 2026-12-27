"""
Configuration for Ingestion Worker
"""

import os
import re
from pydantic_settings import BaseSettings


class WorkerConfig(BaseSettings):
    """Worker configuration loaded from environment"""

    # Couchbase Configuration
    couchbase_host: str = os.getenv("COUCHBASE_HOST", "localhost")
    couchbase_port: int = int(os.getenv("COUCHBASE_PORT", "8091"))
    couchbase_username: str = os.getenv("COUCHBASE_USERNAME", "Administrator")
    couchbase_password: str = os.getenv("COUCHBASE_PASSWORD", "")
    couchbase_bucket: str = os.getenv("COUCHBASE_BUCKET", "code_memory")

    # Repository Storage Path
    repos_path: str = os.getenv("REPOS_PATH", os.path.expanduser("~/codesmriti-repos"))

    # Embedding Configuration
    embedding_backend: str = os.getenv("EMBEDDING_BACKEND", "local")  # "local" or "ollama"
    embedding_model: str = os.getenv("EMBEDDING_MODEL", "nomic-ai/nomic-embed-text-v1.5")
    # Model is cached locally after first download
    embedding_dimensions: int = 768

    # LLM model for all summary generation (module/repo summaries, BDR, enrichment).
    # `general` is an ollama ALIAS, currently resolving to gemma4:26b-nvfp4 — check
    # with `ollama show general`, don't trust this comment. It is pinned/resident so
    # ingestion and RAG share one loaded model: no reload stalls, no cross-model GPU
    # contention. Override per deployment via LLM_MODEL.
    llm_model: str = os.getenv("LLM_MODEL", "general")

    # LLM serving endpoint. Provider-agnostic: any OpenAI-compatible server
    # exposing /v1/responses (ollama, LM Studio, vLLM, ...). Configure via env.
    llm_base_url: str = os.getenv("LLM_BASE_URL", "http://localhost:11434").rstrip("/")
    llm_provider: str = os.getenv("LLM_PROVIDER", "ollama")  # informational label
    llm_reasoning_effort: str = os.getenv("LLM_REASONING_EFFORT", "none")

    # Output-token ceiling for enrichment and summary calls (/v1/responses
    # "max_output_tokens"). Was a hard-coded 2000, which a repo summary hit
    # exactly on 2026-08-22 and returned an empty message for.
    #
    # The ceiling on this is the *context*, not the model: OLLAMA_CONTEXT_LENGTH
    # is 16384 and ollama passes --context-shift, which silently drops the head
    # of the context — the instructions — rather than erroring. So prompt +
    # max_output_tokens must stay under 16384 with room to spare. Enrichment
    # prompts carry file source and have been observed near 4k tokens; 4000 out
    # leaves ~8k of headroom. Raise both together or not at all.
    llm_max_output_tokens: int = int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "4000"))

    # Model for the LLM chunker specifically. Two hard requirements, both measured:
    #
    # 1. The runner serving it must ENFORCE the schema (`json_schema` response
    #    format). Before ollama 0.33.1 only the GGUF engine did: the MLX/
    #    safetensors runner accepted the schema and silently ignored it, returning
    #    fenced prose that then fails to parse. 0.33.1 added constrained decoding
    #    to MLX, so on ollama >= 0.33.1 a safetensors build is acceptable —
    #    *through the alias you will actually call*: gemma4's MLX renderer keys on
    #    the model NAME, and an alias returns valid-but-empty output under a
    #    schema (see the ~/code/ollama README). `ollama show` does NOT report the
    #    format; ask the API, as llm_chunker.schema_enforced does (format +
    #    /api/version):
    #      curl -s localhost:11434/api/show -d '{"model":"structured"}' \\
    #        | python3 -c "import sys,json;print(json.load(sys.stdin)['details']['format'])"
    # 2. It must not be a low-precision quant. Q4_0 costs ~18% of extractions
    #    against the same weights at higher precision — a bigger loss than the
    #    schema itself imposes (~15%).
    #
    # Measured on 20 files x 3 passes, chunks kept (0 malformed unless noted):
    #   gemma4 Q4_0 GGUF + schema        99
    #   gemma4 Q4_0 GGUF, no schema     117
    #   gemma4 Q8_0 GGUF + schema       130   <- the default until 2026-10-05
    #   gemma4 nvfp4 MLX, schema ignored 142 (136 clean, 1 parse failure)
    #
    # Q8_0 recovers the quantization loss while keeping enforcement: within ~4% of
    # the unconstrained MLX yield, with zero parse failures and zero malformed
    # chunks. Everything else in the pipeline stays on the faster MLX `general`.
    #
    # Addressed by ROLE ALIAS, not raw tag. Aliases live in ~/code/ollama/aliases/
    # (swap targets with `make repoint NAME=... MODEL=...`). Using the alias also
    # avoids ollama's duplicate-weight trap: runners are keyed by tag, so an alias
    # and its underlying tag load the same weights twice if both are called.
    #
    # Moved BACK to `structured` on 2026-08-20, reversing the 2026-08-18 switch to
    # `class-30b`. This is a deliberate speed-for-yield trade; read both halves
    # before changing it again.
    #
    # a) Why it was on `class-30b`. That model (qwen3.8:27b-q8_0, dense ~27B
    #    active) beat `structured` (gemma4 26B-A4B, ~4B active) on yield across
    #    all three seeds of the 20x3 harness — scripts/eval_chunker_models.py:
    #
    #      seed  structured  class-30b  delta
    #        0      153         164      +11
    #        1       98         122      +24
    #        2       92         112      +20
    #      total    343         398      +55  (+16.0%)
    #
    #    Per-file 31 better / 14 equal / 15 worse over 60 files — broad, not a few
    #    spikes. That result still stands and is the cost of this default.
    #
    # b) Why it moved back anyway. The chunker is the single largest cost in a
    #    run, and `class-30b` was far slower than the note above assumed. Profiled
    #    2026-08-20 on run_20260820_083610: the "last resort" chunker fired on
    #    **65% of files** at ~1.8 passes each (55 of 84 files, 99 invocations),
    #    which is essentially the entire 31-49 s/file wall clock. Idle benchmarks,
    #    identical prompts, aggregate tokens/sec:
    #
    #      class-30b  dense, 1 slot   20.7 / 20.8 / 20.8  at 1 / 2 / 4 concurrent
    #      structured MoE,   4 slots  61.9 / 90.2 / 118.6 at 1 / 2 / 4 concurrent
    #
    #    A dense model cannot batch its way out: `class-30b` is pinned near
    #    20.8 tok/s at ANY concurrency, so the pipeline's concurrent files just
    #    queue. Confirmed end-to-end on identical work (PeoplesCompany/aca-portal,
    #    same 67 files, back to back):
    #
    #      class-30b   55m17s   49.5 s/file   199 chunks   398 semantic units
    #      structured  11m00s    9.9 s/file   185 chunks   370 semantic units
    #
    #    5.03x wall clock for ~7% fewer chunks on that repo (~16% on the seeded
    #    harness). Accepted because a full labcore re-ingest is ~1,710 files: the
    #    difference is a ~5h run versus a ~23h one, and a run that does not finish
    #    inside its window is worth far less than one with 7% fewer chunks.
    #
    #    If yield matters more than latency for some future corpus, revert this
    #    default rather than tuning around it — and consider spending the 5x on a
    #    second `structured` pass instead, which would still beat `class-30b` on
    #    wall clock. Re-measure with:
    #      uv run python scripts/eval_chunker_models.py --models structured class-30b
    #
    # c) Tenancy, which the 2026-08-18 note gave as the other reason to split.
    #    `structured` is also Listings AI's extraction role (LLM_MODEL_EXTRACT in
    #    its provider.ts), so ingestion shares a runner with it again. Accepted
    #    deliberately: Listings AI is experimental and lower priority than
    #    ingestion, and it queues. The split did not really buy isolation anyway —
    #    ollama had `class-30b` at `-np 1`, so it serialised everything regardless.
    #
    #    A dedicated runner is NOT available by tagging. Two tags on the same
    #    weights cannot coexist: ollama evicts one (verified 2026-08-20 with only
    #    two models resident, so it is not OLLAMA_MAX_LOADED_MODELS). A second
    #    `ollama serve` instance does work and yields two runners on one blob, but
    #    costs a full ~28.9GB weight copy for queue isolation only — no throughput
    #    gain, since one GPU means instances split bandwidth.
    #
    # Slot grants are decided at MODEL LOAD time against free memory and ollama is
    # silent when it declines, so a model can sit at one slot for a whole run by
    # accident. `OLLAMA_CONTEXT_LENGTH=16384` in ~/Library/LaunchAgents/
    # com.ollama.server.plist keeps the KV estimate small enough that `-np 4` is
    # granted reliably. Never trust the env var — check the real value with:
    #   pgrep -fl llama-server   # look for the actual -np on the loaded blob
    #
    # `structured` is a ROLE ALIAS (~/code/ollama/aliases/structured.Modelfile,
    # `make repoint NAME=structured MODEL=...`). Address the alias, never the raw
    # tag it points at — calling both can load the same weights twice.
    #
    # UPDATE 2026-10-05 — `structured` now points at qwen3.8:27b-mlx (dense 27B on
    # MLX), not the gemma MoE GGUF that (a)-(c) above measured. Evidence and the
    # reasoning are in structured.Modelfile. What it changes for THIS pipeline:
    #   - yield: 80 chunks kept vs 41 on gemma Q8_0 GGUF over 8 files (199 vs 131
    #     over 20) — more than the +16% class-30b bought in (a).
    #   - CONCURRENCY IS THE COST. The qwen MLX build is flat at ~78 tok/s
    #     aggregate at 1/2/4 concurrent callers; the gemma MoE reached 118.6 at 4
    #     (see (b)). This pipeline runs concurrent files, so expect ~0.66x the
    #     aggregate throughput on top of ~1.5-1.95x more output per file: roughly
    #     2.3-3x longer runs than on gemma — though still ~3.7x faster than the
    #     dense GGUF rejected in (b) (20.8 tok/s flat). That figure comes from two
    #     measurements on different dates, NOT a measured end-to-end run.
    #   - Re-measure end to end before a large re-ingest. If the window matters
    #     more than yield, `make repoint NAME=structured MODEL=gemma4:26b-a4b-it-q8_0`
    #     (re-pull it first; it was removed from disk on 2026-10-05).
    #
    # Not pinned in ~/.ollama/warmup.sh, so the first chunker call of a run pays a
    # cold load (~18GB now, and the same runner as `class-30b`). It is one load
    # amortised over hours of batch work.
    llm_chunker_model: str = os.getenv("LLM_CHUNKER_MODEL", "structured")
    # Send the chunker's top-level-array schemas wrapped as {"items": [...]} and
    # unwrap the reply. On by default. Qwen4 collapses a top-level array
    # json_schema to `[]` on any server: Ollama and oMLX both gave 0 chunks from
    # 5 files unwrapped and 28 wrapped (2026-12-05). Object-wrapped schemas
    # decode normally on every model we serve, so wrapping costs nothing for
    # the others. It is set here, not in the gitignored .env, so it survives a
    # rebuilt .env and is reviewed. LLM_CHUNKER_WRAP_ARRAY_SCHEMA=0 turns it off.
    llm_chunker_wrap_array_schema: bool = os.getenv("LLM_CHUNKER_WRAP_ARRAY_SCHEMA", "1") == "1"

    # Per-request LLM timeout. This has to cover *queue* time, not just generation:
    # max_concurrent_files (10) exceeds the server's per-model concurrency
    # (OLLAMA_NUM_PARALLEL=4), so requests 5-10 of a batch sit in the server queue
    # before a slot frees. The old 60s budget timed those out and tripped the
    # circuit breaker while the server was healthy and simply busy. There is RAM
    # headroom for the queue to drain, so wait for it.
    #
    # Raised 300 -> 900 on 2026-08-18 alongside the chunker move to `class-30b`.
    # That model averages ~41s/call against `structured`'s ~12s, which cuts the
    # margin over queue time from roughly 7x to ~2x — and measured wall clock for
    # one 20-file arm varied 656s to 1116s on identical work, so the variance is
    # real and eats margin. 300s would have re-created the exact failure the
    # paragraph above describes.
    llm_timeout_seconds: float = float(os.getenv("LLM_TIMEOUT_SECONDS", "900"))

    # Commit sizing for billing (v4/incremental/commit_sizing.py). Results go to
    # code_kosha.billing.commit_size, never the _default collection.
    commit_sizing_enabled: bool = os.getenv("COMMIT_SIZING_ENABLED", "true").lower() in ("1", "true", "yes")
    # Loopback, not macstudio.home.arpa: llm-meter listens on 127.0.0.1 only
    # (METER_LISTEN_HOST), and the LAN name was refused from 2026-12-05.
    commit_size_url: str = os.getenv(
        "COMMIT_SIZE_URL",
        os.getenv("LLM_BASE_URL", "http://localhost:11434").rstrip("/") + "/v1/systemone")
    commit_size_model: str = os.getenv("COMMIT_SIZE_MODEL", "decide")  # role alias
    commit_size_timeout_seconds: float = float(os.getenv("COMMIT_SIZE_TIMEOUT_SECONDS", "120"))
    # Retry window: commits this recent on the indexed tip are re-checked (a KV
    # exists each) so a failed call is retried. Not a backfill — history older
    # than this is loaded from the StrategicPlanning run.
    commit_size_lookback_days: int = int(os.getenv("COMMIT_SIZE_LOOKBACK_DAYS", "14"))
    # Which repos are sized: comma-separated globs over the full, lower-cased
    # repo_id (owner/name). Empty sizes nothing. The real list names clients, so
    # it lives in the gitignored .env, never here — this repository is public.
    commit_size_repos: str = os.getenv("COMMIT_SIZE_REPOS", "")

    # GitHub owners whose repos are somebody's own, comma-separated. They are
    # indexed after work repos and get no BDR brief and no place in the daily
    # digest. The API server reads the same variable to keep them out of work
    # searches: docs/PERSONAL_REPOS.md.
    personal_owners: str = os.getenv("PERSONAL_OWNERS", "")

    def is_personal(self, repo_id: str) -> bool:
        return repo_id.split("/")[0].lower() in self.personal_owner_names()

    def personal_owner_names(self) -> list[str]:
        """Only what GitHub allows in a name, since these go into a query."""
        names = {n.strip().lower() for n in self.personal_owners.split(",")}
        return sorted(n for n in names if re.fullmatch(r"[a-z0-9-]+", n))

    # How many requests ingestion may have in flight against each model, enforced
    # client-side by llm_gate.LLMGate. This is the ONLY lever for prioritising
    # interactive callers over ingestion: ollama has no request priority, no queue
    # reordering and no preemption, so a caller cannot be moved up the queue —
    # ingestion can only decline to fill it.
    #
    # 2 of OLLAMA_NUM_PARALLEL's 4 slots, leaving two always free for cos-web
    # (chat on `general`, flow-select on `structured`) and scriven (`structured`).
    # Note that capping at 4 would already be free — it merely stops ingestion
    # queueing *inside* the server on top of the slots it holds, and cuts the
    # worst-case interactive wait from ~70s to ~12s at no throughput cost. Going
    # to 2 is the actual reservation and the part that costs throughput.
    #
    # The gate re-reads these on every acquire, so an adaptive limit (4 when cos
    # is cold, 2 when warm) is a change to this value, not to the mechanism.
    llm_chunker_max_inflight: int = int(os.getenv("LLM_CHUNKER_MAX_INFLIGHT", "2"))
    llm_enricher_max_inflight: int = int(os.getenv("LLM_ENRICHER_MAX_INFLIGHT", "2"))

    # Wall clock for ONE file, covering every LLM call it makes.
    #
    # There was no such bound before: llm_timeout_seconds is per *request*, and a
    # file issues one request per significant symbol plus chunker passes, so a
    # 50-symbol file had no ceiling short of the run watchdog. Worse, a file that
    # blew up vanished — pipeline.process_files caught the exception and returned
    # no file_index at all, while the commits index advanced and declared the repo
    # current. A degraded summary is acceptable; a missing file is not.
    #
    # Since 2026-11-09 this is a deadline, not a kill. LLM steps run against what
    # is left of it; at expiry the remaining steps fall back to their no-LLM
    # form and every step that already finished is kept, with one TIMEOUT
    # failure recorded. Only if the file overruns by a further
    # `file_timeout_grace_seconds` is it cancelled and reprocessed with the LLM
    # off, landing a complete BASIC document marked
    # `summary_source="timeout_fallback"`.
    #
    # 300s is roughly 25 symbol summaries at the ~12s the `structured`/`general`
    # pair average. Files far above that are the ones worth hearing about.
    file_timeout_seconds: float = float(os.getenv("FILE_TIMEOUT_SECONDS", "300"))
    # Backstop past the budget, for work that does not honour the deadline
    # (parsing, IO, a hung client). See pipeline.process_file_bounded.
    file_timeout_grace_seconds: float = float(os.getenv("FILE_TIMEOUT_GRACE_SECONDS", "120"))

    # Second chance for files that failed, taken at the END of a repo's file pass
    # rather than in place. A file usually times out because its own batch
    # saturated the slots; retrying while that batch is still in flight recreates
    # the exact condition that caused it. By end-of-pass the fan-out has drained
    # and the retry runs against free slots.
    retry_failed_files: bool = os.getenv("RETRY_FAILED_FILES", "true").lower() == "true"

    # Incremental Update Configuration
    enable_incremental_updates: bool = os.getenv("ENABLE_INCREMENTAL_UPDATES", "false").lower() == "true"

    # Async Pipeline Configuration
    max_concurrent_files: int = int(os.getenv("MAX_CONCURRENT_FILES", "10"))  # Process N files at once
    max_parsing_threads: int = int(os.getenv("MAX_PARSING_THREADS", "4"))     # Thread pool for CPU-bound parsing
    embedding_batch_size: int = int(os.getenv("EMBEDDING_BATCH_SIZE", "128")) # Chunks per embedding batch

    # GitHub Configuration
    github_token: str = os.getenv("GITHUB_TOKEN", "").strip()
    github_repos: str = os.getenv("GITHUB_REPOS", "")

    # Logging
    log_level: str = os.getenv("LOG_LEVEL", "INFO")

    # Chief of Staff (cos) API — daily digest sink.
    # cos_token is a PAT (prefix "cos_pat_"). The chief-of-staff repo's
    # COS_SERVICE_TOKEN can be reused here. cos_api_url is the cos service URL
    # (different from CODESMRITI_API_URL which points to code-smriti's own API).
    cos_api_url: str = os.getenv("COS_API_URL", "http://localhost:8001").rstrip("/")
    cos_token: str = os.getenv("COS_TOKEN", "")
    # Default to the "Chief of Staff" project UUID; override per deployment.
    cos_digest_project_id: str = os.getenv("COS_DIGEST_PROJECT_ID", "7e3aaaab-5b4c-43d9-ac52-2bcb88c8bd49")

    # Parsing Configuration
    supported_code_extensions: list = [
        ".py", ".js", ".ts", ".tsx", ".jsx",  # Python, JavaScript, TypeScript
        ".svelte", ".vue",                     # Component frameworks
        ".html", ".htm",                       # HTML
        ".css", ".scss", ".sass",              # Stylesheets
        ".sql",                                # SQL
        ".java", ".kt",                        # JVM
        ".swift",                              # iOS / macOS
        ".erl", ".hrl", ".ex", ".exs",         # BEAM
        ".rs",                                 # Rust
        ".sh", ".bash", ".zsh",                # Shell
    ]
    supported_doc_extensions: list = [
        ".md", ".rst",                    # Markdown, reStructuredText (Sphinx)
        ".txt",                           # Plain text
        ".json", ".yaml", ".yml",         # Configuration/data
        ".toml", ".ini", ".cfg"           # Config files
    ]
    max_chunk_size: int = 2000  # characters
    min_chunk_size: int = 50  # characters

    class Config:
        env_file = ".env"
        case_sensitive = False
        extra = 'ignore'  # Ignore extra env vars (e.g., MCP server configs)


# Name every LLM call from the worker and its scripts to the meter (llm_identity.py).
# config is imported by every entry point, so this covers new call sites too.
import llm_identity  # noqa: E402

llm_identity.install("smriti-ingest")
