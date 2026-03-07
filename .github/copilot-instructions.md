# mcp-optimizer

Python middleware library that reduces token usage for FastMCP servers via caching, payload stripping, and prompt compression.

## Architecture

```
src/mcp_optimizer/
  __init__.py       — public API (MCPOptimizer, DiskCache, PayloadStripper, SnippetExtractor, PromptCompressor)
  optimizer.py      — MCPOptimizer: drop-in @optimizer.tool() decorator
  disk_cache.py     — DiskCache: SQLite WAL cache with bloom filter, LRU eviction, TTL, zlib compression
  transforms.py     — PayloadStripper, SnippetExtractor, PromptCompressor (stateless, pure)
tests/
  conftest.py             — sys.path bootstrap (adds src/ to path)
  test_transforms.py      — unit tests for all three transform classes
  test_disk_cache.py      — unit tests for BloomFilter and DiskCache
  test_optimizer.py       — integration tests for MCPOptimizer decorator
```

## Build & Test

```bash
# Run tests
python3.12 -m pytest tests/ -v

# Lint (must score >= 9.0)
python3.12 -m pylint src/mcp_optimizer/ tests/
```

No external dependencies — stdlib only (`sqlite3`, `zlib`, `hashlib`, `threading`, `json`, `re`, `math`, `pathlib`). Python 3.10+ required.

## Conventions

- **No external deps**: Keep stdlib-only. Do not add third-party packages.
- **Transforms are stateless**: `PayloadStripper`, `SnippetExtractor`, `PromptCompressor` must remain pure/stateless — safe to share across servers.
- **SQLite thread safety**: `DiskCache` uses per-call connections (not thread-local). Always use `with self._connect() as conn:` — never hold a connection across operations.
- **Cache stores `result_out`**: The cache always stores the already-serialised output (string), not the parsed dict, so cache hits return the same type as cache misses.
- **`vacuum()` checkpoints in a separate connection**: `PRAGMA wal_checkpoint` must run outside any open write transaction.
- **Pylint target: 10.00/10**: `fail-under=9.0` is enforced in `.pylintrc`. Fix all issues; suppress with `# pylint: disable=` only when the warning is a false positive (document why).
- **Test file header**: Each test file starts with a module docstring followed by a `# pylint: disable=` line suppressing test-specific noise (`missing-function-docstring`, `missing-class-docstring`, `redefined-outer-name`, `protected-access`, `attribute-defined-outside-init`).
- **cache_invalidate() only hits DB**: The write buffer is not cleared by `invalidate()`. Flush before invalidating in tests.
- **`_make_key` excludes volatile params**: `token`, `auth_token`, `timestamp`, `request_id`, `dry_run` are excluded from the cache key by design — do not add them back.

## Git

- Commit style: [Conventional Commits](https://www.conventionalcommits.org/) (`fix:`, `feat:`, `chore:`, `test:`, `refactor:`)
- Never commit `__pycache__/`, `*.pyc`, `.DS_Store`, `.pytest_cache/` — all covered by `.gitignore`

## Response Style
- Code-first. No preamble, no "here's what I changed" narration.
- Skip explaining standard design patterns — assume senior Java/Spring Boot knowledge.
- Omit obvious inline comments in generated code.
- If asked for code, return code. Explanation only if explicitly requested.
- Use compressed prose for any non-code response. No bullet padding.