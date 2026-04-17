"""
Tests for mcp_optimizer.transforms:
  - PayloadStripper
  - SnippetExtractor
  - PromptCompressor
"""
# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access,attribute-defined-outside-init
from mcp_optimizer.transforms import PayloadStripper, SnippetExtractor, PromptCompressor


# ─────────────────────────────────────────────
# PayloadStripper
# ─────────────────────────────────────────────

class TestPayloadStripper:
    def setup_method(self):
        self.s = PayloadStripper()

    # strip_params
    def test_strip_params_removes_none_values(self):
        result = self.s.strip_params({"a": 1, "b": None, "c": "x"})
        assert result == {"a": 1, "c": "x"}

    def test_strip_params_removes_empty_string(self):
        result = self.s.strip_params({"a": "", "b": "hello"})
        assert result == {"b": "hello"}

    def test_strip_params_keeps_zero_and_false(self):
        result = self.s.strip_params({"zero": 0, "flag": False, "empty": ""})
        assert result == {"zero": 0, "flag": False}

    def test_strip_params_empty_dict(self):
        assert self.s.strip_params({}) == {}

    # strip_result — list path
    def test_strip_result_list_truncates_to_max_items(self):
        items = [{"rule": f"R{i}", "key": "drop"} for i in range(10)]
        result = self.s.strip_result(items, server="unknown-server", max_items=3)
        assert len(result) == 3

    def test_strip_result_list_applies_no_allowlist_for_unknown_server(self):
        items = [{"rule": "X", "severity": "MAJOR", "key": "should-be-dropped"}]
        result = self.s.strip_result(items, server="unknown-server", max_items=50)
        assert result[0].get("key") is None        # global drop
        assert result[0].get("rule") == "X"        # non-global field kept

    # strip_result — dict containing 'issues'
    def test_strip_result_dict_issues_key_truncated(self):
        payload = {"issues": [{"rule": f"R{i}"} for i in range(20)]}
        result = self.s.strip_result(payload, server="sonar-mcp-server", max_items=5)
        assert len(result["issues"]) == 5

    def test_strip_result_dict_sonar_server_allowlist(self):
        payload = {
            "issues": [
                {
                    "rule": "S106", "severity": "MAJOR", "message": "Use logger",
                    "key": "drop-me", "effort": "5min", "author": "alice",
                }
            ]
        }
        result = self.s.strip_result(payload, server="sonar-mcp-server", max_items=50)
        item = result["issues"][0]
        assert item["rule"] == "S106"
        assert item["severity"] == "MAJOR"
        assert item["message"] == "Use logger"
        assert "key" not in item
        assert "effort" not in item
        assert "author" not in item

    def test_strip_result_unknown_server_no_allowlist_applied(self):
        # For unknown server, only global drops apply — non-global custom fields survive
        items = [{"custom_field": "keep", "tags": "drop"}]
        result = self.s.strip_result(items, server="no-such-server", max_items=50)
        assert result[0].get("custom_field") == "keep"
        assert "tags" not in result[0]

    def test_strip_result_non_collection_returned_unchanged(self):
        assert self.s.strip_result("plain string", "sonar-mcp-server") == "plain string"
        assert self.s.strip_result(42, "sonar-mcp-server") == 42

    def test_strip_result_dict_without_list_fields_unchanged(self):
        payload = {"total": 3, "status": "ok"}
        result = self.s.strip_result(payload, server="sonar-mcp-server")
        assert result == {"total": 3, "status": "ok"}

    def test_global_drop_fields_removed_for_all_servers(self):
        global_drop_sample = {
            "key": "x", "organization": "y", "effort": "5min",
            "rule": "S1", "severity": "MAJOR",
        }
        result = self.s._strip_item(global_drop_sample, allowlist=None)
        assert "key" not in result
        assert "organization" not in result
        assert "effort" not in result
        assert result["rule"] == "S1"


# ─────────────────────────────────────────────
# SnippetExtractor
# ─────────────────────────────────────────────

class TestSnippetExtractor:
    def setup_method(self):
        self.e = SnippetExtractor()

    # constrain

    def test_constrain_no_file_path_returns_unchanged(self):
        params = {"line": 10, "rule": "java:S106"}
        assert self.e.constrain(params) == params

    def test_constrain_no_line_returns_unchanged(self):
        params = {"file_path": "/tmp/Foo.java"}
        assert self.e.constrain(params) == params

    def test_constrain_default_context(self):
        params = {"file_path": "/tmp/Foo.java", "line": 50}
        result = self.e.constrain(params, default_context_lines=10)
        assert result["start_line"] == 40
        assert result["end_line"] == 60

    def test_constrain_single_line_rule_uses_2_lines(self):
        params = {"file_path": "/tmp/Foo.java", "line": 50, "rule": "java:S106"}
        result = self.e.constrain(params)
        assert result["start_line"] == 48
        assert result["end_line"] == 52

    def test_constrain_wide_context_rule_uses_20_lines(self):
        params = {"file_path": "/tmp/Foo.java", "line": 50, "rule": "java:S3776"}
        result = self.e.constrain(params)
        assert result["start_line"] == 30
        assert result["end_line"] == 70

    def test_constrain_start_line_never_below_1(self):
        params = {"file_path": "/tmp/Foo.java", "line": 3, "rule": "java:S3776"}
        result = self.e.constrain(params)
        assert result["start_line"] >= 1

    def test_constrain_respects_existing_narrower_bounds(self):
        # Caller already constrained tighter than default — we should not widen.
        params = {
            "file_path": "/tmp/Foo.java", "line": 50,
            "start_line": 48, "end_line": 52,
        }
        result = self.e.constrain(params, default_context_lines=10)
        assert result["start_line"] >= 40   # can't be less than 40 (line - 10)
        assert result["end_line"] <= 60

    def test_constrain_does_not_mutate_original_params(self):
        original = {"file_path": "/tmp/Foo.java", "line": 50}
        self.e.constrain(original)
        assert "start_line" not in original

    # extract_snippet

    def test_extract_snippet_line_numbers_present(self, tmp_path):
        src = tmp_path / "sample.py"
        src.write_text("\n".join(f"line{i}" for i in range(1, 31)))
        snippet = self.e.extract_snippet(str(src), line=15, rule="python:S1135")
        # Single-line rule → context = 2
        assert "15 |" in snippet or "  15 |" in snippet

    def test_extract_snippet_returns_string(self, tmp_path):
        src = tmp_path / "sample.py"
        src.write_text("a\nb\nc\n")
        result = self.e.extract_snippet(str(src), line=2)
        assert isinstance(result, str)
        assert len(result) > 0

    # security: path traversal / containment

    def test_extract_snippet_rejects_path_outside_allowed_root(self, tmp_path):
        import pytest  # pylint: disable=import-outside-toplevel

        allowed = tmp_path / "project"
        allowed.mkdir()
        inside = allowed / "src.py"
        inside.write_text("x\n")

        outside = tmp_path / "secret.txt"
        outside.write_text("SUPER_SECRET\n")

        e = SnippetExtractor(allowed_root=allowed)
        # inside the root → works
        assert "x" in e.extract_snippet(str(inside), line=1)
        # outside the root → rejected
        with pytest.raises(ValueError, match="outside allowed_root"):
            e.extract_snippet(str(outside), line=1)

    def test_extract_snippet_rejects_symlink_escaping_allowed_root(self, tmp_path):
        import os  # pylint: disable=import-outside-toplevel
        import pytest  # pylint: disable=import-outside-toplevel

        allowed = tmp_path / "project"
        allowed.mkdir()
        target = tmp_path / "outside.txt"
        target.write_text("SECRET\n")
        link = allowed / "escape.txt"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            pytest.skip("symlink not supported in this environment")

        e = SnippetExtractor(allowed_root=allowed)
        with pytest.raises(ValueError, match="outside allowed_root"):
            e.extract_snippet(str(link), line=1)

    def test_extract_snippet_rejects_traversal_with_dotdot(self, tmp_path):
        import pytest  # pylint: disable=import-outside-toplevel

        allowed = tmp_path / "project"
        allowed.mkdir()
        outside = tmp_path / "passwd"
        outside.write_text("root:x:0:0\n")

        e = SnippetExtractor(allowed_root=allowed)
        traversal = str(allowed / ".." / "passwd")
        with pytest.raises(ValueError, match="outside allowed_root"):
            e.extract_snippet(traversal, line=1)

    def test_extract_snippet_rejects_oversized_file(self, tmp_path):
        import pytest  # pylint: disable=import-outside-toplevel

        big = tmp_path / "big.txt"
        big.write_bytes(b"A" * 2048)

        e = SnippetExtractor(max_file_bytes=1024)
        with pytest.raises(ValueError, match="max_file_bytes"):
            e.extract_snippet(str(big), line=1)

    def test_extract_snippet_rejects_empty_file_path(self):
        import pytest  # pylint: disable=import-outside-toplevel

        e = SnippetExtractor()
        with pytest.raises(ValueError, match="non-empty string"):
            e.extract_snippet("", line=1)

    def test_extract_snippet_rejects_non_regular_file(self, tmp_path):
        import pytest  # pylint: disable=import-outside-toplevel

        d = tmp_path / "a_dir"
        d.mkdir()
        e = SnippetExtractor()
        with pytest.raises(ValueError, match="not a regular file"):
            e.extract_snippet(str(d), line=1)

    def test_extract_snippet_raises_filenotfound_for_missing_path(self, tmp_path):
        import pytest  # pylint: disable=import-outside-toplevel

        e = SnippetExtractor()
        with pytest.raises(FileNotFoundError):
            e.extract_snippet(str(tmp_path / "does-not-exist"), line=1)


# ─────────────────────────────────────────────
# PromptCompressor
# ─────────────────────────────────────────────

class TestPromptCompressor:
    def setup_method(self):
        self.c = PromptCompressor()

    def test_compress_removes_h2_headers(self):
        text = "## Introduction\nsome content"
        result = self.c.compress(text)
        assert "## Introduction" not in result
        assert "some content" in result

    def test_compress_removes_bold_label_colon(self):
        text = "**Label**: value"
        result = self.c.compress(text)
        assert "**" not in result
        assert "Label: value" in result

    def test_compress_collapses_multiple_blank_lines(self):
        text = "a\n\n\n\nb"
        result = self.c.compress(text)
        assert "\n\n\n" not in result

    def test_compress_strips_boilerplate_requirements(self):
        text = (
            "Fix the issue.\n"
            "- Minimal change only.\n"
            "- Keep same coding style.\n"
            "- Code must compile.\n"
            "- Do not add new imports.\n"
            "- Show only the changed lines.\n"
        )
        result = self.c.compress(text)
        assert "Minimal change" not in result
        assert "Keep same coding" not in result

    def test_compress_dict_compresses_prompt_key(self):
        payload = {"fix_prompt": "## Header\n**Bold**: val", "rule": "S1"}
        result = self.c.compress(payload)
        assert "## Header" not in result["fix_prompt"]
        assert result["rule"] == "S1"   # untouched

    def test_compress_dict_compresses_instructions_key(self):
        payload = {"fix_instructions": "## Step\nDo something"}
        result = self.c.compress(payload)
        assert "## Step" not in result["fix_instructions"]

    def test_compress_dict_leaves_non_prompt_keys_intact(self):
        payload = {"severity": "MAJOR", "rule": "S106"}
        result = self.c.compress(payload)
        assert result == payload

    def test_compress_list_recurses(self):
        items = [{"fix_prompt": "## H\ntext"}, {"fix_prompt": "## H2\ntext2"}]
        result = self.c.compress(items)
        assert all("## H" not in item["fix_prompt"] for item in result)

    def test_compress_non_string_non_collection_returned_unchanged(self):
        assert self.c.compress(42) == 42
        assert self.c.compress(None) is None

    def test_estimate_tokens(self):
        text = "a" * 400
        assert self.c.estimate_tokens(text) == 100

    def test_estimate_tokens_empty_string(self):
        assert self.c.estimate_tokens("") == 0
