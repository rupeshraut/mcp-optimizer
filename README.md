# MCP Optimizer — Disk-Backed Token Reduction Library

Shared library for all MCP servers. Reduces tokens sent to remote models
by 70–90% via payload stripping, snippet constraining, prompt compression,
and a **SQLite WAL disk cache** that never goes out of bounds.

---

## The Cache Problem It Solves

| In-memory cache | DiskCache (this library) |
|-----------------|--------------------------|
| Lost on restart | Persists across restarts |
| One per process | **Shared across all 14 servers** |
| Unbounded growth | Hard cap: `max_entries` + `max_size_mb` |
| No eviction | LRU eviction with configurable policy |
| No TTL | Per-entry TTL (default 7 days) |
| No observability | Hit/miss/eviction stats per server+tool |

---

## Architecture

```
@optimizer.tool(cache=True, strip=True, ...)
        │
        ├─ 1. strip_params()          remove None/empty fields
        ├─ 2. constrain()             enforce snippet line limits  
        ├─ 3. BloomFilter.check()     O(1) guaranteed-miss fast path
        │         │ miss
        │         └─ SQLite WAL read  sub-millisecond indexed lookup
        │                │ hit → return cached result
        │                │ miss → call real tool
        ├─ 4. fn(**params)            real tool executes
        ├─ 5. strip_result()          drop fat fields from response
        ├─ 6. compress()              shrink *_prompt/*_instructions fields
        └─ 7. WriteBuffer.put()       batch insert → SQLite WAL flush
```

### Why SQLite WAL

WAL (Write-Ahead Logging) mode means:
- **Readers never block writers** — 14 server processes read concurrently without locking
- **Writers don't block readers** — a cache write doesn't pause a cache read
- **`synchronous = NORMAL`** — only syncs at WAL checkpoint, not every write
- **Single file** — `~/.mcp-optimizer/cache.db` shared by all servers
- **Inspectable** — open with any SQLite browser to see what's cached

### Bloom Filter

Before any disk access, a bloom filter answers "definitely not in cache."
- Zero false negatives — if it says miss, it's a miss, no disk needed
- ~1% false positive rate at capacity — occasionally does a disk read that finds nothing
- Memory cost: ~1.2 bytes per expected entry (60KB for 50,000 entries)
- **Result: most cache misses never touch disk at all**

### Write Buffer

Groups inserts into batches of 50 (or flushes every 2 seconds) to amortize
SQLite's per-transaction overhead. A tool that fires 50 times in a burst pays
for one fsync instead of 50.

### LRU Eviction

When `max_entries` or `max_size_mb` is exceeded, the least-recently-accessed
10% of entries are evicted. Ensures the cache stays bounded forever.

---

## Installation

```bash
pip install -e /path/to/mcp-optimizer
```

Or copy `src/mcp_optimizer/` into each server's source tree.

---

## Usage — Per Server (3 changes)

```python
# 1. Import
from mcp_optimizer import MCPOptimizer

# 2. One instance per server (shared DB across all servers)
optimizer = MCPOptimizer(
    server_name="sonar-mcp-server",
    cache_db_path="~/.mcp-optimizer/cache.db",
    cache_max_entries=50_000,
    cache_max_size_mb=200.0,
    cache_default_ttl=86_400 * 7,
)

# 3. Decorate each tool
@mcp.tool()
@optimizer.tool(cache=True, strip=True, max_snippet_lines=10)
def sonar_fetch_all_issues(...): ...
```

---

## Decorator Options

| Option | Default | Effect |
|--------|---------|--------|
| `cache` | `False` | Persist result to SQLite WAL |
| `cache_ttl` | server default | Per-tool TTL override (seconds) |
| `strip` | `True` | Remove fat fields from params + results |
| `max_items` | `50` | Truncate any list in the result |
| `max_snippet_lines` | `10` | Max lines around file/line references |
| `compress_prompts` | `True` | Shrink `*_prompt` / `*_instructions` fields |

---

## Per-Tool Guidelines Across Your 14 Servers

| Tool type | `cache` | `strip` | `max_snippet_lines` | `compress_prompts` |
|-----------|---------|---------|--------------------|--------------------|
| Remote API fetch (Sonar, Kafka) | `True` | `True` | n/a | `False` |
| Local analysis (SonarLint, lint) | `False` | `True` | n/a | `False` |
| File read | `False` | `False` | `10–20` | `False` |
| Fix/patch tool | `True` | `True` | `10` | `True` |
| Rule/recipe lists | `True` | `False` | n/a | `False` |
| Write/mutate tool | `False` | `False` | n/a | `False` |

---

## Cache Management

Expose these as MCP tools in any server for Copilot visibility:

```python
@mcp.tool()
def cache_stats() -> str:
    return optimizer.cache_stats()   # hit rate, size, evictions per tool

@mcp.tool()
def cache_vacuum() -> str:
    return optimizer.cache_vacuum()  # remove expired, reclaim disk

# On graceful shutdown
import atexit
atexit.register(optimizer.cache_flush)
```

---

## Disk Usage Estimates

| Scenario | Entries | Avg value size (compressed) | Disk usage |
|----------|---------|-----------------------------|------------|
| 14 servers, 110 tools, light use | 5,000 | 800 bytes | ~4 MB |
| Heavy use, large codebases | 50,000 | 1.2 KB | ~60 MB |
| Hard cap (default) | 50,000 | any | ≤ 200 MB |

zlib compression reduces JSON payloads by 60–80%, so a 4KB Sonar issue
list typically stores as ~800 bytes.

---

## Files

```
mcp_optimizer/
├── __init__.py          exports MCPOptimizer, DiskCache, transforms
├── disk_cache.py        SQLite WAL cache + bloom filter + write buffer + LRU eviction
├── transforms.py        PayloadStripper, SnippetExtractor, PromptCompressor
└── optimizer.py         MCPOptimizer decorator — wires everything together

sonar_server_optimized.py   annotated example: original server + optimizer applied
```
