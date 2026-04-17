"""
DiskCache
─────────
SQLite-backed cache with:
  - WAL mode          → safe concurrent reads/writes across multiple MCP server processes
  - zlib compression  → snippets and fix templates shrink 60-80%
  - LRU eviction      → bounded disk usage, configurable max entries
  - TTL per entry     → stale patterns auto-expire
  - Bloom filter      → skip disk hit for guaranteed misses (pure memory, tiny)
  - Batch writes      → group inserts to reduce fsync overhead
"""

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("mcp_optimizer.disk_cache")

# Whitelist of stats columns that may be referenced by name in a formatted
# SQL statement. Any value outside this set is rejected to prevent SQL
# injection via a hostile column name.
_ALLOWED_STATS_COLUMNS = frozenset({"hits", "misses", "evictions"})


# ─────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────
_DDL = """
CREATE TABLE IF NOT EXISTS cache (
    key         TEXT    PRIMARY KEY,
    value       BLOB    NOT NULL,          -- zlib-compressed JSON
    server      TEXT    NOT NULL,          -- which MCP server owns this entry
    tool        TEXT    NOT NULL,          -- tool name
    hits        INTEGER NOT NULL DEFAULT 0,
    created_at  REAL    NOT NULL,
    accessed_at REAL    NOT NULL,
    expires_at  REAL,                      -- NULL = never expires
    size_bytes  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_server_tool  ON cache(server, tool);
CREATE INDEX IF NOT EXISTS idx_accessed_at  ON cache(accessed_at);
CREATE INDEX IF NOT EXISTS idx_expires_at   ON cache(expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS stats (
    server      TEXT    NOT NULL,
    tool        TEXT    NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 0,
    misses      INTEGER NOT NULL DEFAULT 0,
    evictions   INTEGER NOT NULL DEFAULT 0,
    bytes_saved INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (server, tool)
);
"""


# ─────────────────────────────────────────────
# Bloom filter — avoids disk hit for certain misses
# ─────────────────────────────────────────────
class BloomFilter:
    """
    Minimal counting bloom filter.
    False-positive rate ~1% at capacity. Zero false negatives.
    Uses ~1.2 bytes per expected item.
    """
    def __init__(self, capacity: int = 10_000, error_rate: float = 0.01):
        self.size    = self._optimal_size(capacity, error_rate)
        self.hashes  = self._optimal_hashes(self.size, capacity)
        self.bits    = bytearray(math.ceil(self.size / 8))
        self._lock   = threading.Lock()

    def add(self, key: str):
        """Set all bit positions for key."""
        with self._lock:
            for pos in self._positions(key):
                self.bits[pos >> 3] |= 1 << (pos & 7)

    def might_contain(self, key: str) -> bool:
        """Return True if key might be present (no false negatives)."""
        return all(
            self.bits[pos >> 3] & (1 << (pos & 7))
            for pos in self._positions(key)
        )

    def _positions(self, key: str):
        # md5/sha1 here are used strictly as fast, well-distributed non-
        # cryptographic hashes for the bloom filter — NEVER for authentication
        # or integrity. ``usedforsecurity=False`` both documents this and keeps
        # the library working on FIPS-enabled hosts where md5/sha1 are
        # otherwise disabled.
        encoded = key.encode()
        h1 = int(hashlib.md5(encoded, usedforsecurity=False).hexdigest(), 16)
        h2 = int(hashlib.sha1(encoded, usedforsecurity=False).hexdigest(), 16)
        return [(h1 + i * h2) % self.size for i in range(self.hashes)]

    @staticmethod
    def _optimal_size(n: int, p: float) -> int:
        return int(-n * math.log(p) / (math.log(2) ** 2))

    @staticmethod
    def _optimal_hashes(m: int, n: int) -> int:
        return max(1, round(m / n * math.log(2)))


# ─────────────────────────────────────────────
# Write buffer — batches inserts to reduce fsync
# ─────────────────────────────────────────────
@dataclass
class _WriteBuffer:
    entries: dict = field(default_factory=dict)   # key → row tuple
    lock:    threading.Lock = field(default_factory=threading.Lock)
    max_size: int = 50
    flush_interval: float = 2.0                   # seconds
    last_flush: float = field(default_factory=time.monotonic)

    def should_flush(self) -> bool:
        """Return True when the buffer is full or the flush interval has elapsed."""
        return (
            len(self.entries) >= self.max_size or
            time.monotonic() - self.last_flush >= self.flush_interval
        )


# ─────────────────────────────────────────────
# Main cache
# ─────────────────────────────────────────────
class DiskCache:  # pylint: disable=too-many-instance-attributes
    """SQLite-backed cache with WAL, zlib compression, LRU eviction, TTL, and bloom filter."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        db_path: str = "~/.mcp-optimizer/cache.db",
        max_entries: int = 50_000,
        max_size_mb: float = 200.0,
        default_ttl_seconds: Optional[float] = 86_400 * 7,  # 7 days
        compress: bool = True,
        compress_level: int = 6,                             # zlib 1-9, 6 = good balance
    ):
        self.db_path     = Path(db_path).expanduser()
        self.max_entries = max_entries
        self.max_size_mb = max_size_mb
        self.default_ttl = default_ttl_seconds
        self.compress    = compress
        self.compress_level = compress_level

        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._bloom  = BloomFilter(capacity=max_entries)
        self._buffer = _WriteBuffer()
        self._lock   = threading.RLock()

        self._init_db()
        self._warm_bloom()

        # Background flush thread
        self._flush_thread = threading.Thread(
            target=self._background_flush, daemon=True
        )
        self._flush_thread.start()

    # ── Public API ────────────────────────────

    def get(self, server: str, tool: str, params: dict) -> Optional[Any]:
        """Return cached value or None. Updates hit count and access time."""
        key = self._make_key(server, tool, params)

        # Bloom filter: if definitely not present, skip disk entirely
        if not self._bloom.might_contain(key):
            self._update_stats(server, tool, hit=False)
            return None

        # Check write buffer first (recently written, not yet flushed)
        with self._buffer.lock:
            if key in self._buffer.entries:
                row = self._buffer.entries[key]
                self._update_stats(server, tool, hit=True)
                return self._deserialize(row[1])

        # Hit the DB
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value, expires_at FROM cache WHERE key = ?", (key,)
            ).fetchone()

        if not row:
            self._update_stats(server, tool, hit=False)
            return None

        value_blob, expires_at = row

        # TTL check
        if expires_at and time.time() > expires_at:
            self._delete(key)
            self._update_stats(server, tool, hit=False)
            return None

        # Update access metadata (non-blocking, buffered)
        self._touch(key, server, tool)
        self._update_stats(server, tool, hit=True)
        return self._deserialize(value_blob)

    def put(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        server: str,
        tool: str,
        params: dict,
        value: Any,
        ttl_seconds: Optional[float] = None,
    ):
        """Store a value. Triggers eviction if over capacity."""
        key        = self._make_key(server, tool, params)
        blob       = self._serialize(value)
        now        = time.time()
        ttl        = ttl_seconds if ttl_seconds is not None else self.default_ttl
        expires_at = (now + ttl) if ttl else None

        row = (key, blob, server, tool, 0, now, now, expires_at, len(blob))

        with self._buffer.lock:
            self._buffer.entries[key] = row
            self._bloom.add(key)
            if self._buffer.should_flush():
                self._flush_buffer_locked()

    def invalidate(self, server: str, tool: Optional[str] = None):
        """Invalidate all entries for a server, or a specific tool."""
        with self._connect() as conn:
            if tool:
                conn.execute(
                    "DELETE FROM cache WHERE server = ? AND tool = ?", (server, tool)
                )
            else:
                conn.execute("DELETE FROM cache WHERE server = ?", (server,))

    def stats(self, server: Optional[str] = None) -> dict:
        """Return hit/miss/eviction stats and disk usage."""
        with self._connect() as conn:
            if server:
                rows = conn.execute(
                    "SELECT * FROM stats WHERE server = ?", (server,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM stats").fetchall()

            total_entries = conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
            total_bytes   = conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM cache"
            ).fetchone()[0]

        return {
            "total_entries":  total_entries,
            "disk_size_mb":   round(total_bytes / 1_048_576, 2),
            "db_file_size_mb": round(self.db_path.stat().st_size / 1_048_576, 2),
            "bloom_filter_bits": len(self._bloom.bits) * 8,
            "write_buffer_pending": len(self._buffer.entries),
            "by_server_tool": [
                {
                    "server":      r[0], "tool":       r[1],
                    "hits":        r[2], "misses":     r[3],
                    "evictions":   r[4], "bytes_saved_mb": round(r[5] / 1_048_576, 2),
                }
                for r in rows
            ],
        }

    def flush(self):
        """Force flush the write buffer to disk."""
        with self._buffer.lock:
            self._flush_buffer_locked()

    def vacuum(self):
        """Remove expired entries and reclaim disk space."""
        with self._connect() as conn:
            deleted = conn.execute(
                "DELETE FROM cache WHERE expires_at IS NOT NULL AND expires_at < ?",
                (time.time(),),
            ).rowcount
        # Checkpoint and VACUUM must run outside any active write transaction
        with self._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with self._connect() as conn:
            conn.execute("VACUUM")
        return {"expired_removed": deleted}

    # ── Internals ─────────────────────────────

    def _init_db(self):
        with self._connect() as conn:
            conn.executescript(_DDL)
            # WAL mode: readers don't block writers, writers don't block readers
            conn.execute("PRAGMA journal_mode = WAL")
            # Sync only at WAL checkpoint, not every write — huge perf win
            conn.execute("PRAGMA synchronous = NORMAL")
            # Keep 64MB in memory page cache
            conn.execute("PRAGMA cache_size = -65536")
            # Store temp tables in memory
            conn.execute("PRAGMA temp_store = MEMORY")
            # WAL auto-checkpoint at 1000 pages
            conn.execute("PRAGMA wal_autocheckpoint = 1000")

    def _warm_bloom(self):
        """Pre-populate bloom filter from existing DB keys on startup."""
        with self._connect() as conn:
            for (key,) in conn.execute("SELECT key FROM cache"):
                self._bloom.add(key)

    @contextmanager
    def _connect(self):
        """Thread-local SQLite connection with WAL pragmas."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _flush_buffer_locked(self):
        """Must be called with _buffer.lock held."""
        if not self._buffer.entries:
            return
        rows = list(self._buffer.entries.values())
        with self._connect() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO cache
                   (key, value, server, tool, hits, created_at, accessed_at, expires_at, size_bytes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        self._buffer.entries.clear()
        self._buffer.last_flush = time.monotonic()
        self._evict_if_needed()

    def _background_flush(self):
        """Daemon thread that flushes the write buffer periodically."""
        while True:
            time.sleep(self._buffer.flush_interval)
            try:
                with self._buffer.lock:
                    if self._buffer.entries:
                        self._flush_buffer_locked()
            except Exception:  # pylint: disable=broad-exception-caught
                # Never crash the daemon; surface at DEBUG so cache-write
                # failures (disk full, DB corruption, permission changes) are
                # observable in verbose logs without spamming normal output.
                logger.debug("background flush failed", exc_info=True)

    def _evict_if_needed(self):
        """LRU eviction when over capacity or size limit."""
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
            total_bytes = conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM cache"
            ).fetchone()[0]

            over_count = max(0, count - self.max_entries)
            over_bytes = max(0, total_bytes - int(self.max_size_mb * 1_048_576))

            if over_count > 0 or over_bytes > 0:
                # Evict least-recently-accessed entries
                evict_n = max(over_count, 1, count // 10)  # at least 10%
                evicted = conn.execute(
                    """DELETE FROM cache WHERE key IN (
                         SELECT key FROM cache ORDER BY accessed_at ASC LIMIT ?
                       )""",
                    (evict_n,),
                ).rowcount
                # Update eviction stats
                conn.execute(
                    """INSERT INTO stats(server, tool, evictions)
                       VALUES ('_all', '_all', ?)
                       ON CONFLICT(server, tool) DO UPDATE SET evictions = evictions + ?""",
                    (evicted, evicted),
                )

    def _touch(self, key: str, server: str, tool: str):
        """Non-blocking access time update via write buffer."""
        # We don't buffer touches — they're low priority
        # Use a fire-and-forget approach
        threading.Thread(
            target=self._do_touch, args=(key, server, tool), daemon=True
        ).start()

    def _do_touch(self, key: str, _server: str, _tool: str):
        try:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE cache SET accessed_at = ?, hits = hits + 1 WHERE key = ?",
                    (time.time(), key),
                )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("touch failed for key=%s", key, exc_info=True)

    def _delete(self, key: str):
        with self._connect() as conn:
            conn.execute("DELETE FROM cache WHERE key = ?", (key,))

    def _update_stats(self, server: str, tool: str, hit: bool):
        col = "hits" if hit else "misses"
        threading.Thread(
            target=self._do_update_stats, args=(server, tool, col), daemon=True
        ).start()

    def _do_update_stats(self, server: str, tool: str, col: str):
        # Defence in depth: even though the only callers pass a hardcoded
        # "hits" / "misses" / "evictions", validate against a whitelist before
        # interpolating into the SQL statement — SQLite does not support
        # parameterised identifiers, so a future caller forwarding an
        # attacker-controlled column name would otherwise yield direct SQLi.
        if col not in _ALLOWED_STATS_COLUMNS:
            raise ValueError(f"invalid stats column: {col!r}")
        try:
            with self._connect() as conn:
                conn.execute(
                    f"""INSERT INTO stats(server, tool, {col})
                        VALUES (?, ?, 1)
                        ON CONFLICT(server, tool) DO UPDATE SET {col} = {col} + 1""",
                    (server, tool),
                )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug(
                "stats update failed server=%s tool=%s col=%s",
                server, tool, col, exc_info=True,
            )

    def _serialize(self, value: Any) -> bytes:
        raw = json.dumps(value, separators=(",", ":")).encode()
        if self.compress:
            compressed = zlib.compress(raw, level=self.compress_level)
            # Only use compression if it actually saves space
            return compressed if len(compressed) < len(raw) else raw
        return raw

    def _deserialize(self, blob: bytes) -> Any:
        try:
            return json.loads(zlib.decompress(blob))
        except zlib.error:
            return json.loads(blob)

    @staticmethod
    def _make_key(server: str, tool: str, params: dict) -> str:
        """
        Stable cache key. Sorts param keys so order doesn't matter.
        Excludes volatile/non-semantic params (tokens, timestamps).
        """
        exclude = {"token", "auth_token", "timestamp", "request_id", "dry_run"}
        stable = {k: v for k, v in params.items() if k not in exclude}
        canonical = json.dumps(stable, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(f"{server}:{tool}:{canonical}".encode()).hexdigest()[:16]
        return f"{server}:{tool}:{digest}"
