"""
MCPOptimizer
────────────
Single decorator that applies all token-reduction strategies to any MCP tool.
Drop-in for any FastMCP server — one import, one decorator per tool.

Usage:
    from mcp_optimizer import MCPOptimizer

    optimizer = MCPOptimizer(server_name="sonar-mcp-server")

    @mcp.tool()
    @optimizer.tool(cache=True, strip=True, max_snippet_lines=10)
    def sonar_fetch_all_issues(...): ...
"""

import functools
import json
import logging
import time
from typing import Any, Callable, Optional

from .disk_cache import DiskCache
from .transforms import PayloadStripper, PromptCompressor, SnippetExtractor

logger = logging.getLogger("mcp_optimizer")


class MCPOptimizer:
    """Drop-in decorator that applies caching, stripping, and prompt compression to MCP tools."""

    def __init__(
        self,
        server_name: str,
        cache_db_path: str = "~/.mcp-optimizer/cache.db",
        cache_max_entries: int = 50_000,
        cache_max_size_mb: float = 200.0,
        cache_default_ttl: float = 86_400 * 7,  # 7 days
        log_savings: bool = True,
    ):
        self.server_name = server_name
        self.log_savings = log_savings

        self._cache     = DiskCache(
            db_path=cache_db_path,
            max_entries=cache_max_entries,
            max_size_mb=cache_max_size_mb,
            default_ttl_seconds=cache_default_ttl,
        )
        self._stripper   = PayloadStripper()
        self._snipper    = SnippetExtractor()
        self._compressor = PromptCompressor()

    # ── Public decorator ──────────────────────

    def tool(
        self,
        cache: bool = False,
        cache_ttl: Optional[float] = None,
        strip: bool = True,
        max_items: int = 50,
        max_snippet_lines: int = 10,
        compress_prompts: bool = True,
    ) -> Callable:
        """
        Decorator factory. Apply to any @mcp.tool() function.

        Args:
            cache:              Cache results to disk (SQLite WAL)
            cache_ttl:          TTL in seconds (None = use default)
            strip:              Strip fat fields from params/results
            max_items:          Max items in any list in the result
            max_snippet_lines:  Max context lines around a file/line reference
            compress_prompts:   Compress any *_prompt / *_instructions fields
        """
        def decorator(fn: Callable) -> Callable:
            tool_name = fn.__name__

            @functools.wraps(fn)
            def wrapper(**params):
                t_start = time.monotonic()

                # ── 1. Strip empty/None params ──────────────
                if strip:
                    params = self._stripper.strip_params(params)

                # ── 2. Constrain snippet size ────────────────
                params = self._snipper.constrain(params, max_snippet_lines)

                # ── 3. Cache lookup ──────────────────────────
                if cache:
                    cached = self._cache.get(self.server_name, tool_name, params)
                    if cached is not None:
                        if self.log_savings:
                            self._log_cache_hit(tool_name, cached)
                        return cached

                # ── 4. Execute the real tool ─────────────────
                result_raw = fn(**params)

                # ── 5. Parse if the tool returned JSON string ─
                result = self._maybe_parse(result_raw)

                # ── 6. Strip fat response fields ─────────────
                if strip:
                    result = self._stripper.strip_result(result, self.server_name, max_items)

                # ── 7. Compress prompt fields ─────────────────
                if compress_prompts:
                    result = self._compressor.compress(result)

                # ── 8. Re-serialise to string (FastMCP expects str) ─
                result_out = self._maybe_serialize(result, result_raw)

                # ── 9. Write to cache ─────────────────────────
                if cache:
                    self._cache.put(
                        self.server_name, tool_name, params,
                        result_out, ttl_seconds=cache_ttl,
                    )

                if self.log_savings:
                    self._log_savings(tool_name, result_raw, result_out, time.monotonic() - t_start)

                return result_out

            return wrapper
        return decorator

    # ── Cache management ──────────────────────

    def cache_stats(self) -> str:
        """Return cache statistics as JSON string (expose as an MCP tool)."""
        return json.dumps(self._cache.stats(self.server_name), indent=2)

    def cache_invalidate(self, tool_name: Optional[str] = None) -> str:
        """Invalidate cache for this server (or a specific tool)."""
        self._cache.invalidate(self.server_name, tool_name)
        return json.dumps({"status": "invalidated", "server": self.server_name, "tool": tool_name})

    def cache_vacuum(self) -> str:
        """Remove expired entries and reclaim disk space."""
        result = self._cache.vacuum()
        return json.dumps(result)

    def cache_flush(self):
        """Force flush the write buffer — call on graceful shutdown."""
        self._cache.flush()

    # ── Helpers ───────────────────────────────

    def _maybe_parse(self, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (json.JSONDecodeError, ValueError):
                return value
        return value

    def _maybe_serialize(self, result: Any, original: Any) -> Any:
        """Re-serialize to the same type the original tool returned."""
        if isinstance(original, str) and not isinstance(result, str):
            return json.dumps(result, indent=2)
        return result

    def _log_cache_hit(self, tool_name: str, cached: Any):
        size = len(json.dumps(cached)) if not isinstance(cached, str) else len(cached)
        logger.info(
            "[%s] CACHE HIT %-40s  saved ~%d tokens",
            self.server_name, tool_name, size // 4,
        )

    def _log_savings(self, tool_name: str, before: Any, after: Any, elapsed: float):
        b_size = len(json.dumps(before) if not isinstance(before, str) else before)
        a_size = len(json.dumps(after)  if not isinstance(after,  str) else after)
        saved  = max(0, b_size - a_size)
        pct    = round(saved / b_size * 100) if b_size else 0
        logger.info(
            "[%s] %-40s  %d → %d chars  (%d%% stripped)  %.1fms",
            self.server_name, tool_name, b_size, a_size, pct, elapsed * 1000,
        )
