"""
Token reduction transforms.
Each class is stateless and pure — safe to share across all MCP servers.
"""
import re
from pathlib import Path
from typing import Any, Optional, Union

# Safety cap for any single file read performed by SnippetExtractor.
# Prevents memory-exhaustion DoS from huge/pathological files (e.g. /dev/zero-
# style sources) when a server passes an untrusted file_path.
_DEFAULT_MAX_FILE_BYTES = 1 * 1024 * 1024  # 1 MiB


# ─────────────────────────────────────────────
# Payload Stripper
# ─────────────────────────────────────────────
class PayloadStripper:
    """
    Strips fat fields from params and results before they reach the model.
    Configured per server via field allowlists.
    """

    # Fields Copilot never needs — safe to drop from any result
    _GLOBAL_DROP_FIELDS = {
        "key", "organization", "project", "qualifier",
        "effort", "debt", "remFnType", "remFnBaseEffort",
        "fromHotspot", "author", "assignee", "creationDate",
        "updateDate", "closeDate", "tags", "transitions",
        "actions", "comments", "attr", "hash",
        "moduleKey", "subProject", "branch_target",
        "pull_request", "inherited", "quickFixAvailable",
    }

    # Per-server allowlists — only these fields survive in results
    _SERVER_ALLOWLISTS: dict[str, set[str]] = {
        "sonar-mcp-server": {
            "rule", "severity", "type", "message", "file", "line",
            "column", "source", "status", "copilot_fix_prompt", "description",
        },
        "kafka-mcp-server": {
            "topic", "partition", "offset", "lag", "consumer_group",
            "status", "error", "recommendation",
        },
        "openrewrite-mcp-server": {
            "recipe", "file", "line", "change_type", "diff",
            "before", "after", "description",
        },
    }

    def strip_result(
        self,
        result: Any,
        server: str,
        max_items: int = 50,
    ) -> Any:
        """Strip fat fields from a tool result, applying server allowlist and max_items cap."""
        allowlist = self._SERVER_ALLOWLISTS.get(server)

        if isinstance(result, dict):
            # Recurse into known list fields
            for key in ("issues", "results", "items", "records", "entries"):
                if key in result and isinstance(result[key], list):
                    result[key] = self._strip_list(result[key], allowlist, max_items)
            return result

        if isinstance(result, list):
            return self._strip_list(result, allowlist, max_items)

        return result

    def _strip_list(
        self, items: list, allowlist: Optional[set], max_items: int
    ) -> list:
        """Truncate to max_items and strip each item."""
        stripped = [
            self._strip_item(item, allowlist)
            for item in items[:max_items]
        ]
        return stripped

    def _strip_item(self, item: Any, allowlist: Optional[set]) -> Any:
        if not isinstance(item, dict):
            return item

        # Apply global drops first
        item = {k: v for k, v in item.items() if k not in self._GLOBAL_DROP_FIELDS}

        # Apply server-specific allowlist if present
        if allowlist:
            item = {k: v for k, v in item.items() if k in allowlist}

        return item

    def strip_params(self, params: dict) -> dict:
        """Remove empty/None params to keep the tool call payload lean."""
        return {k: v for k, v in params.items() if v is not None and v != ""}


# ─────────────────────────────────────────────
# Snippet Extractor
# ─────────────────────────────────────────────
class SnippetExtractor:
    """
    Intercepts any tool param that looks like a file path + line number
    and constrains how many lines are read — preventing full-file reads.

    Security:
        ``extract_snippet`` reads files from disk. If ``allowed_root`` is set
        (recommended for any server that passes caller-supplied paths), all
        resolved paths must live inside that root — otherwise ``ValueError``
        is raised. Symlinks are resolved before the check, blocking
        ``../../etc/passwd``-style traversal and symlink escapes. A byte cap
        (``max_file_bytes``) is always enforced even without a root.
    """

    # Rules that only need a single line of context
    _SINGLE_LINE_RULES = {
        "java:S1135",   # marks TODO comments
        "java:S1125",   # redundant boolean
        "java:S2629",   # log string concat
        "java:S106",    # System.out
        "javascript:S1135",
        "typescript:S1128",
        "python:S1135",
    }

    # Rules that need wider context (method-level)
    _WIDE_CONTEXT_RULES = {
        "java:S3776",   # cognitive complexity — need full method
        "java:S2095",   # unclosed resource — need surrounding try block
        "java:S2259",   # null dereference — need call chain
    }

    def __init__(
        self,
        allowed_root: Optional[Union[str, Path]] = None,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    ):
        """
        Args:
            allowed_root:   If provided, ``extract_snippet`` refuses to read
                            any file whose fully-resolved path does not live
                            inside this directory. Strongly recommended when
                            paths can come from untrusted callers.
            max_file_bytes: Maximum size of a file that ``extract_snippet``
                            will open. Files larger than this raise
                            ``ValueError`` before any bytes are read into
                            memory.
        """
        self._allowed_root: Optional[Path] = (
            Path(allowed_root).expanduser().resolve(strict=False)
            if allowed_root is not None
            else None
        )
        self._max_file_bytes = max_file_bytes

    def constrain(
        self,
        params: dict,
        default_context_lines: int = 10,
    ) -> dict:
        """
        If params contain file_path + line, enforce snippet boundaries.
        Modifies start_line / end_line if they'd cause excess reading.
        """
        if "file_path" not in params or "line" not in params:
            return params

        rule    = params.get("rule", "")
        line    = params["line"]
        context = self._context_for_rule(rule, default_context_lines)

        # Only constrain if the caller didn't specify bounds (or went too wide)
        current_start = params.get("start_line", line - context)
        current_end   = params.get("end_line",   line + context)

        max_start = max(1, line - context)
        max_end   = line + context

        params = dict(params)
        params["start_line"] = max(current_start, max_start)
        params["end_line"]   = min(current_end,   max_end)

        return params

    def extract_snippet(
        self, file_path: str, line: int, rule: str = ""
    ) -> str:
        """Read only the lines we actually need for this rule.

        Raises:
            ValueError: if ``file_path`` escapes ``allowed_root``, is not a
                        regular file, or exceeds ``max_file_bytes``.
            FileNotFoundError: if the path does not exist.
        """
        context = self._context_for_rule(rule, default=10)
        safe_path = self._resolve_safe_path(file_path)
        lines = safe_path.read_text(encoding="utf-8", errors="replace").split("\n")
        start = max(0, line - context - 1)
        end   = min(len(lines), line + context)
        return "\n".join(
            f"{str(start + i + 1).rjust(4)} | {l}"
            for i, l in enumerate(lines[start:end])
        )

    def _resolve_safe_path(self, file_path: str) -> Path:
        """Resolve ``file_path`` and validate it against the configured policy."""
        if not isinstance(file_path, str) or not file_path:
            raise ValueError("file_path must be a non-empty string")

        # strict=True ensures the file exists AND follows symlinks so we
        # validate the real target, not the link, against allowed_root.
        resolved = Path(file_path).expanduser().resolve(strict=True)

        if self._allowed_root is not None:
            try:
                resolved.relative_to(self._allowed_root)
            except ValueError as exc:
                raise ValueError(
                    f"file_path {file_path!r} resolves outside allowed_root"
                ) from exc

        stat = resolved.stat()
        if not resolved.is_file():
            raise ValueError(f"file_path {file_path!r} is not a regular file")
        if stat.st_size > self._max_file_bytes:
            raise ValueError(
                f"file_path {file_path!r} exceeds max_file_bytes "
                f"({stat.st_size} > {self._max_file_bytes})"
            )
        return resolved

    def _context_for_rule(self, rule: str, default: int) -> int:
        """Return the number of context lines appropriate for the given rule."""
        if rule in self._SINGLE_LINE_RULES:
            return 2
        if rule in self._WIDE_CONTEXT_RULES:
            return 20
        return default


# ─────────────────────────────────────────────
# Prompt Compressor
# ─────────────────────────────────────────────
class PromptCompressor:
    """
    Compresses any *_prompt or *_instructions field in tool results
    before they are forwarded to the model.
    """

    # Verbose markdown patterns → compact equivalents
    _REPLACEMENTS = [
        (r"## [^\n]+\n",          ""),          # strip H2 headers
        (r"\*\*([^*]+)\*\*:\s*",  r"\1: "),    # **Label**: → Label:
        (r"\*\*([^*]+)\*\*",      r"\1"),       # remaining bold
        (r"\n{3,}",               "\n\n"),       # collapse blank lines
        (r"- Minimal change[^\n]+\n",  ""),      # boilerplate requirement lines
        (r"- Keep same coding[^\n]+\n",""),
        (r"- Code must compile[^\n]+\n",""),
        (r"- Do not add new[^\n]+\n",  ""),
        (r"- Show only[^\n]+\n",       ""),
        (r"^\s*\n",               "",  ),        # leading blank lines
    ]

    def compress(self, value: Any) -> Any:
        """Recursively compress prompt/instruction fields in strings, dicts, and lists."""
        if isinstance(value, str):
            return self._compress_str(value)

        if isinstance(value, dict):
            return {
                k: self.compress(v) if k.endswith(("_prompt", "_instructions", "_message")) else v
                for k, v in value.items()
            }

        if isinstance(value, list):
            return [self.compress(item) for item in value]

        return value

    def _compress_str(self, text: str) -> str:
        """Apply all regex replacements to compress a plain string."""
        for pattern, replacement in self._REPLACEMENTS:
            text = re.sub(pattern, replacement, text, flags=re.MULTILINE)
        return text.strip()

    def estimate_tokens(self, text: str) -> int:
        """Rough token estimate: ~4 chars per token (GPT/Claude approximation)."""
        return len(text) // 4
