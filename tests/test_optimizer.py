"""
Tests for mcp_optimizer.optimizer:
  - MCPOptimizer.tool() decorator (cache, strip, compress_prompts)
  - cache_stats, cache_invalidate, cache_vacuum, cache_flush
"""
# pylint: disable=missing-function-docstring,missing-class-docstring,redefined-outer-name,unused-argument
import json

import pytest

from mcp_optimizer import MCPOptimizer


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

@pytest.fixture()
def opt(tmp_path):
    """MCPOptimizer backed by a temp SQLite file."""
    return MCPOptimizer(
        server_name="test-server",
        cache_db_path=str(tmp_path / "cache.db"),
        cache_default_ttl=3600,
        log_savings=False,
    )


# ─────────────────────────────────────────────
# Basic decorator pass-through
# ─────────────────────────────────────────────

class TestToolDecorator:
    def test_decorated_function_is_called(self, opt):
        @opt.tool(cache=False, strip=False, compress_prompts=False)
        def my_tool(x: int):
            return json.dumps({"value": x})

        result = my_tool(x=7)
        assert json.loads(result)["value"] == 7

    def test_decorated_function_returns_string_result_unchanged(self, opt):
        @opt.tool(cache=False, strip=False, compress_prompts=False)
        def plain(msg: str):
            return msg

        assert plain(msg="hello") == "hello"

    def test_decorator_preserves_function_name(self, opt):
        @opt.tool()
        def fetch_issues():
            return "{}"

        assert fetch_issues.__name__ == "fetch_issues"

    def test_non_json_string_returned_as_is(self, opt):
        @opt.tool(cache=False, strip=False, compress_prompts=False)
        def raw():
            return "not-json"

        assert raw() == "not-json"


# ─────────────────────────────────────────────
# strip=True
# ─────────────────────────────────────────────

class TestStripParam:
    def test_none_params_stripped_before_function_called(self, opt):
        received = {}

        @opt.tool(cache=False, strip=True, compress_prompts=False)
        def spy_tool(**kwargs):
            received.update(kwargs)
            return json.dumps({})

        spy_tool(a=1, b=None, c="")
        assert "b" not in received
        assert "c" not in received
        assert received["a"] == 1

    def test_result_list_pruned_to_max_items(self, opt):
        @opt.tool(cache=False, strip=True, max_items=3, compress_prompts=False)
        def big_list():
            return json.dumps({"issues": [{"rule": f"R{i}", "severity": "MAJOR"} for i in range(10)]})

        result = json.loads(big_list())
        assert len(result["issues"]) == 3


# ─────────────────────────────────────────────
# cache=True
# ─────────────────────────────────────────────

class TestCaching:
    def test_second_call_returns_cached_result(self, opt):
        call_count = {"n": 0}

        @opt.tool(cache=True, strip=False, compress_prompts=False)
        def counted(project: str):
            call_count["n"] += 1
            return json.dumps({"project": project, "call": call_count["n"]})

        first  = json.loads(counted(project="my-proj"))
        second = json.loads(counted(project="my-proj"))

        assert call_count["n"] == 1          # function only called once
        assert first["call"] == second["call"] == 1

    def test_different_params_not_shared_in_cache(self, opt):
        @opt.tool(cache=True, strip=False, compress_prompts=False)
        def keyed(key: str):
            return json.dumps({"key": key})

        r1 = json.loads(keyed(key="alpha"))
        r2 = json.loads(keyed(key="beta"))
        assert r1["key"] == "alpha"
        assert r2["key"] == "beta"

    def test_token_param_excluded_from_cache_key(self, opt):
        call_count = {"n": 0}

        @opt.tool(cache=True, strip=False, compress_prompts=False)
        def with_token(query: str, token: str = ""):
            call_count["n"] += 1
            return json.dumps({"q": query})

        with_token(query="foo", token="secret1")
        with_token(query="foo", token="secret2")   # different token → same cache key
        assert call_count["n"] == 1

    def test_cache_miss_after_invalidate(self, opt):
        call_count = {"n": 0}

        @opt.tool(cache=True, strip=False, compress_prompts=False)
        def invalidatable(p: str):
            call_count["n"] += 1
            return json.dumps({"p": p})

        invalidatable(p="x")
        opt.cache_flush()  # ensure entry lands in DB before invalidating
        opt.cache_invalidate("invalidatable")
        invalidatable(p="x")
        assert call_count["n"] == 2


# ─────────────────────────────────────────────
# compress_prompts=True
# ─────────────────────────────────────────────

class TestCompressPrompts:
    def test_prompt_key_compressed_in_result(self, opt):
        @opt.tool(cache=False, strip=False, compress_prompts=True)
        def with_prompt():
            return json.dumps({"fix_prompt": "## Header\n**Bold**: value"})

        result = json.loads(with_prompt())
        assert "## Header" not in result["fix_prompt"]

    def test_non_prompt_keys_not_modified(self, opt):
        @opt.tool(cache=False, strip=False, compress_prompts=True)
        def normal():
            return json.dumps({"rule": "S1", "severity": "MAJOR"})

        result = json.loads(normal())
        assert result["rule"] == "S1"
        assert result["severity"] == "MAJOR"


# ─────────────────────────────────────────────
# Cache management helpers
# ─────────────────────────────────────────────

class TestCacheManagement:
    def test_cache_stats_returns_valid_json(self, opt):
        raw = opt.cache_stats()
        parsed = json.loads(raw)
        assert "total_entries" in parsed

    def test_cache_invalidate_returns_valid_json(self, opt):
        raw = opt.cache_invalidate()
        parsed = json.loads(raw)
        assert parsed["status"] == "invalidated"
        assert parsed["server"] == "test-server"

    def test_cache_invalidate_with_tool_name(self, opt):
        raw = opt.cache_invalidate(tool_name="my_tool")
        parsed = json.loads(raw)
        assert parsed["tool"] == "my_tool"

    def test_cache_vacuum_returns_valid_json(self, opt):
        raw = opt.cache_vacuum()
        parsed = json.loads(raw)
        assert "expired_removed" in parsed

    def test_cache_flush_does_not_raise(self, opt):
        opt.cache_flush()  # should complete without exception
