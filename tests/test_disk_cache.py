"""
Tests for mcp_optimizer.disk_cache:
  - BloomFilter
  - DiskCache (put, get, TTL, invalidate, vacuum, stats, flush, make_key)
"""
# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access,redefined-outer-name
import sqlite3

import pytest

from mcp_optimizer.disk_cache import BloomFilter, DiskCache


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

@pytest.fixture()
def cache(tmp_path):
    """Fresh DiskCache backed by a temp directory."""
    db = str(tmp_path / "test_cache.db")
    c = DiskCache(db_path=db, default_ttl_seconds=3600)
    yield c
    c.flush()


# ─────────────────────────────────────────────
# BloomFilter
# ─────────────────────────────────────────────

class TestBloomFilter:
    def test_might_contain_true_after_add(self):
        bf = BloomFilter(capacity=1000)
        bf.add("hello")
        assert bf.might_contain("hello") is True

    def test_might_contain_false_for_unrecognised_key(self):
        bf = BloomFilter(capacity=10_000)
        # Very unlikely to have a false positive for a single fresh key
        assert bf.might_contain("definitely-not-added-xyz-987") is False

    def test_no_false_negatives(self):
        bf = BloomFilter(capacity=1000)
        keys = [f"key:{i}" for i in range(200)]
        for k in keys:
            bf.add(k)
        # Every added key must return True
        for k in keys:
            assert bf.might_contain(k) is True

    def test_multiple_independent_keys(self):
        bf = BloomFilter(capacity=1000)
        bf.add("alpha")
        bf.add("beta")
        assert bf.might_contain("alpha") is True
        assert bf.might_contain("beta") is True


# ─────────────────────────────────────────────
# DiskCache — _make_key
# ─────────────────────────────────────────────

class TestMakeKey:
    def test_stable_regardless_of_param_insertion_order(self):
        k1 = DiskCache._make_key("srv", "tool", {"a": 1, "b": 2})
        k2 = DiskCache._make_key("srv", "tool", {"b": 2, "a": 1})
        assert k1 == k2

    def test_excludes_token_from_key(self):
        k1 = DiskCache._make_key("srv", "tool", {"query": "foo"})
        k2 = DiskCache._make_key("srv", "tool", {"query": "foo", "token": "secret"})
        assert k1 == k2

    def test_excludes_auth_token_from_key(self):
        k1 = DiskCache._make_key("srv", "tool", {"q": "bar"})
        k2 = DiskCache._make_key("srv", "tool", {"q": "bar", "auth_token": "tok"})
        assert k1 == k2

    def test_excludes_dry_run_from_key(self):
        k1 = DiskCache._make_key("srv", "tool", {"x": 1})
        k2 = DiskCache._make_key("srv", "tool", {"x": 1, "dry_run": True})
        assert k1 == k2

    def test_different_servers_produce_different_keys(self):
        k1 = DiskCache._make_key("server-a", "tool", {"q": "foo"})
        k2 = DiskCache._make_key("server-b", "tool", {"q": "foo"})
        assert k1 != k2

    def test_different_tools_produce_different_keys(self):
        k1 = DiskCache._make_key("srv", "tool-a", {"q": "foo"})
        k2 = DiskCache._make_key("srv", "tool-b", {"q": "foo"})
        assert k1 != k2

    def test_different_params_produce_different_keys(self):
        k1 = DiskCache._make_key("srv", "tool", {"q": "foo"})
        k2 = DiskCache._make_key("srv", "tool", {"q": "bar"})
        assert k1 != k2


# ─────────────────────────────────────────────
# DiskCache — put / get
# ─────────────────────────────────────────────

class TestDiskCachePutGet:
    def test_get_returns_value_from_write_buffer(self, cache):
        cache.put("srv", "tool", {"k": "v"}, {"result": 42})
        result = cache.get("srv", "tool", {"k": "v"})
        assert result == {"result": 42}

    def test_get_returns_value_from_db_after_flush(self, cache):
        cache.put("srv", "tool", {"k": "v"}, {"result": 99})
        cache.flush()
        result = cache.get("srv", "tool", {"k": "v"})
        assert result == {"result": 99}

    def test_get_returns_none_for_missing_key(self, cache):
        result = cache.get("srv", "tool", {"no": "such"})
        assert result is None

    def test_put_overwrites_existing_entry(self, cache):
        cache.put("srv", "tool", {"k": "v"}, {"v": 1})
        cache.put("srv", "tool", {"k": "v"}, {"v": 2})
        result = cache.get("srv", "tool", {"k": "v"})
        assert result == {"v": 2}

    def test_put_stores_various_json_types(self, cache):
        for value in [42, "hello", [1, 2, 3], True, None]:
            cache.put("srv", "tool", {"type": str(type(value))}, value)
            cache.flush()
            result = cache.get("srv", "tool", {"type": str(type(value))})
            assert result == value

    def test_different_params_stored_independently(self, cache):
        cache.put("srv", "tool", {"p": "a"}, "value-a")
        cache.put("srv", "tool", {"p": "b"}, "value-b")
        assert cache.get("srv", "tool", {"p": "a"}) == "value-a"
        assert cache.get("srv", "tool", {"p": "b"}) == "value-b"


# ─────────────────────────────────────────────
# DiskCache — TTL
# ─────────────────────────────────────────────

class TestDiskCacheTTL:
    def test_entry_expired_before_insertion_returns_none(self, cache):
        cache.put("srv", "tool", {"x": 1}, {"data": "stale"}, ttl_seconds=-1)
        cache.flush()  # entry lands in DB with expires_at in the past
        result = cache.get("srv", "tool", {"x": 1})
        assert result is None

    def test_entry_with_no_ttl_does_not_expire(self, tmp_path):
        db = str(tmp_path / "no_ttl.db")
        c = DiskCache(db_path=db, default_ttl_seconds=None)
        c.put("srv", "tool", {"x": 2}, "persistent", ttl_seconds=None)
        c.flush()
        result = c.get("srv", "tool", {"x": 2})
        assert result == "persistent"


# ─────────────────────────────────────────────
# DiskCache — invalidate
# ─────────────────────────────────────────────

class TestDiskCacheInvalidate:
    def test_invalidate_server_removes_all_its_entries(self, cache):
        cache.put("myserver", "toolA", {"p": 1}, "a")
        cache.put("myserver", "toolB", {"p": 2}, "b")
        cache.flush()
        cache.invalidate("myserver")
        assert cache.get("myserver", "toolA", {"p": 1}) is None
        assert cache.get("myserver", "toolB", {"p": 2}) is None

    def test_invalidate_server_leaves_other_servers_intact(self, cache):
        cache.put("server-a", "tool", {"p": 1}, "keep-me")
        cache.put("server-b", "tool", {"p": 1}, "delete-me")
        cache.flush()
        cache.invalidate("server-b")
        assert cache.get("server-a", "tool", {"p": 1}) == "keep-me"

    def test_invalidate_specific_tool_removes_only_that_tool(self, cache):
        cache.put("srv", "toolA", {"p": 1}, "a")
        cache.put("srv", "toolB", {"p": 1}, "b")
        cache.flush()
        cache.invalidate("srv", "toolA")
        assert cache.get("srv", "toolA", {"p": 1}) is None
        assert cache.get("srv", "toolB", {"p": 1}) == "b"


# ─────────────────────────────────────────────
# DiskCache — vacuum
# ─────────────────────────────────────────────

class TestDiskCacheVacuum:
    def test_vacuum_removes_expired_entries(self, cache):
        cache.put("srv", "tool", {"e": 1}, "old", ttl_seconds=-1)
        cache.flush()
        result = cache.vacuum()
        assert result["expired_removed"] >= 1

    def test_vacuum_leaves_live_entries_intact(self, cache):
        cache.put("srv", "tool", {"e": 2}, "live", ttl_seconds=3600)
        cache.flush()
        cache.vacuum()
        assert cache.get("srv", "tool", {"e": 2}) == "live"

    def test_vacuum_returns_dict_with_expected_key(self, cache):
        result = cache.vacuum()
        assert "expired_removed" in result


# ─────────────────────────────────────────────
# DiskCache — vacuum regression (commit a7b1877c)
#
# Before a7b1877c, DiskCache.vacuum() ran
#     PRAGMA wal_checkpoint(TRUNCATE)
# inside the same `with self._connect() as conn:` block that had already
# issued a DELETE. Because _connect() defers commit until the context exits,
# the checkpoint executed while a write transaction was still open, which
# SQLite rejects with:
#     sqlite3.OperationalError: database table is locked
# The fix moved the checkpoint into its own connection after the DELETE
# commits. These tests guard against regressing that ordering.
# ─────────────────────────────────────────────

class TestDiskCacheVacuumRegression:
    def test_vacuum_does_not_raise_when_expired_rows_are_deleted(self, cache):
        # Seed an expired row so vacuum's DELETE actually modifies the table
        # and opens a write transaction — this is the condition that triggered
        # the original "database table is locked" error.
        cache.put("srv", "tool", {"e": 1}, "old", ttl_seconds=-1)
        cache.flush()

        try:
            result = cache.vacuum()
        except sqlite3.OperationalError as exc:
            pytest.fail(
                "vacuum() raised sqlite3.OperationalError "
                f"(regression of commit a7b1877c): {exc}"
            )

        assert result["expired_removed"] >= 1

    def test_vacuum_does_not_raise_when_no_rows_expired(self, cache):
        # Even with nothing to delete, vacuum() must still run the checkpoint
        # and VACUUM cleanly without any "database is locked" error.
        cache.put("srv", "tool", {"e": 2}, "live", ttl_seconds=3600)
        cache.flush()

        try:
            result = cache.vacuum()
        except sqlite3.OperationalError as exc:
            pytest.fail(
                "vacuum() raised sqlite3.OperationalError "
                f"(regression of commit a7b1877c): {exc}"
            )

        assert result["expired_removed"] == 0

    def test_vacuum_is_idempotent_across_repeated_calls(self, cache):
        # Calling vacuum() multiple times in a row must not leave any
        # lingering write transaction that poisons a subsequent checkpoint.
        cache.put("srv", "tool", {"e": 3}, "old", ttl_seconds=-1)
        cache.flush()

        try:
            cache.vacuum()
            cache.vacuum()
            cache.vacuum()
        except sqlite3.OperationalError as exc:
            pytest.fail(
                "Repeated vacuum() calls raised sqlite3.OperationalError "
                f"(regression of commit a7b1877c): {exc}"
            )


# ─────────────────────────────────────────────
# DiskCache — stats
# ─────────────────────────────────────────────

class TestDiskCacheStats:
    def test_stats_returns_expected_top_level_keys(self, cache):
        stats = cache.stats()
        for key in ("total_entries", "disk_size_mb", "db_file_size_mb",
                    "bloom_filter_bits", "write_buffer_pending", "by_server_tool"):
            assert key in stats, f"Missing key: {key}"

    def test_stats_total_entries_increases_after_put_and_flush(self, cache):
        before = cache.stats()["total_entries"]
        cache.put("s", "t", {"n": 1}, "v")
        cache.flush()
        after = cache.stats()["total_entries"]
        assert after == before + 1

    def test_stats_filtered_by_server(self, cache):
        cache.put("alpha", "tool", {"p": 1}, "x")
        cache.flush()
        stats = cache.stats(server="alpha")
        # by_server_tool may be empty if no stats row yet, but the call must not raise
        assert isinstance(stats["by_server_tool"], list)
