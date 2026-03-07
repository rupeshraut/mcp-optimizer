"""
sonar_server_optimized.py
─────────────────────────
Shows the DIFF between the original server.py and the optimized version.
Only the changed lines are shown — everything else is identical.

BEFORE (original server.py):
─────────────────────────────
    from fastmcp import FastMCP
    ...
    mcp = FastMCP(name="sonar-mcp-server", ...)

    @mcp.tool()
    def sonar_fetch_all_issues(...) -> str:
        ...

    @mcp.tool()
    def sonar_fix_issue(...) -> str:
        ...

AFTER (3 changes total):
────────────────────────
    1. Add one import
    2. Add one optimizer instance
    3. Add @optimizer.tool(...) above each @mcp.tool()

That's it. Zero changes to tool logic.
"""

import json
from typing import Optional

from fastmcp import FastMCP  # pylint: disable=import-error
from mcp_optimizer import MCPOptimizer  # ← ADD 1: import  # pylint: disable=import-self
from tools.sonar_remote_client import SonarRemoteClient  # pylint: disable=import-error
from tools.sonar_lint_runner import SonarLintRunner  # pylint: disable=import-error
from tools.issue_fixer import IssueFixer  # pylint: disable=import-error
from tools.file_utils import FileUtils  # pylint: disable=import-error
from tools.fixable_rules import FIXABLE_RULES  # pylint: disable=import-error

mcp = FastMCP(
    name="sonar-mcp-server",
    version="1.0.0",
)

# ← ADD 2: one optimizer instance per server
optimizer = MCPOptimizer(
    server_name="sonar-mcp-server",
    cache_db_path="~/.mcp-optimizer/cache.db",   # shared across all 14 servers
    cache_max_entries=50_000,
    cache_max_size_mb=200.0,
    cache_default_ttl=86_400 * 7,                # 7 days
    log_savings=True,
)


# ─────────────────────────────────────────────
# Tool annotations — the only per-tool decision
# ─────────────────────────────────────────────
#
# cache=True   → results persisted to SQLite WAL, shared across restarts
# cache=False  → still strips + compresses, just no persistence
#
# max_snippet_lines controls how wide a file window is allowed.
# For single-line rules (S1125, S106) this is ignored — SnippetExtractor
# enforces 2-line context regardless of what the tool requests.
#
# Rule of thumb:
#   Remote fetch tools   → cache=True  (API calls are expensive)
#   Local lint runners   → cache=False (filesystem is fast, freshness matters)
#   File read/write      → cache=False (always needs latest content)
#   Fix tools            → cache=True  (same rule → same fix pattern)


@mcp.tool()
@optimizer.tool(cache=True,  strip=True, max_items=200, compress_prompts=False)   # ← ADD 3
def sonar_fetch_remote_issues(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    sonar_url: str,
    project_key: str,
    token: str,
    severities: str = "BLOCKER,CRITICAL,MAJOR",
    types: str = "BUG,VULNERABILITY,CODE_SMELL",
    branch: str = "main",
    max_issues: int = 100,
) -> str:
    """Fetch issues from a remote SonarQube or SonarCloud server."""
    client = SonarRemoteClient(sonar_url, token)
    issues = client.fetch_issues(
        project_key=project_key, severities=severities,
        types=types, branch=branch, max_issues=max_issues,
    )
    formatted = [_format_remote_issue(i) for i in issues]
    return json.dumps({
        "total": len(formatted),
        "by_severity": _group_by(formatted, "severity"),
        "by_type": _group_by(formatted, "type"),
        "issues": formatted,
    }, indent=2)


@mcp.tool()
@optimizer.tool(cache=False, strip=True, max_items=200, compress_prompts=False)
def sonar_run_local_lint(
    project_path: str,
    files: Optional[str] = None,
    language: Optional[str] = None,
    sonar_url: Optional[str] = None,
    project_key: Optional[str] = None,
    token: Optional[str] = None,
) -> str:
    """Run SonarLint analysis locally."""
    runner = SonarLintRunner(project_path)
    connected_mode = (
        {"sonar_url": sonar_url, "project_key": project_key, "token": token}
        if sonar_url else None
    )
    file_list = [f.strip() for f in files.split(",")] if files else None
    issues = runner.analyze(files=file_list, language=language, connected_mode=connected_mode)
    formatted = [_format_local_issue(i) for i in issues]
    return json.dumps({
        "total": len(formatted),
        "by_severity": _group_by(formatted, "severity"),
        "issues": formatted,
    }, indent=2)


@mcp.tool()
@optimizer.tool(cache=True,  strip=True, max_items=500, compress_prompts=False)
def sonar_fetch_all_issues(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    project_path: str,
    sonar_url: str,
    project_key: str,
    token: str,
    severities: str = "BLOCKER,CRITICAL,MAJOR",
    branch: str = "main",
) -> str:
    """Fetch remote + local issues, merged and deduplicated."""
    client = SonarRemoteClient(sonar_url, token)
    runner = SonarLintRunner(project_path)
    remote_issues, local_issues = [], []
    remote_error, local_error = None, None
    try:
        remote_issues = client.fetch_issues(
            project_key=project_key, severities=severities,
            branch=branch, max_issues=500
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        remote_error = str(e)
    try:
        local_issues = runner.analyze(connected_mode={
            "sonar_url": sonar_url, "project_key": project_key, "token": token
        })
    except Exception as e:  # pylint: disable=broad-exception-caught
        local_error = str(e)

    remote_fmt = [_format_remote_issue(i) for i in remote_issues]
    local_fmt  = [_format_local_issue(i)  for i in local_issues]
    merged     = _merge_issues(remote_fmt, local_fmt)
    return json.dumps({
        "remote_count": len(remote_fmt), "local_count": len(local_fmt),
        "merged_total": len(merged),
        "remote_error": remote_error, "local_error": local_error,
        "by_severity": _group_by(merged, "severity"),
        "issues": merged,
    }, indent=2)


@mcp.tool()
@optimizer.tool(cache=False, strip=False, max_snippet_lines=10, compress_prompts=False)
def sonar_explain_issue(
    file_path: str, line: int, rule: str, message: str, severity: str = "MAJOR",
) -> str:
    """Read a file and explain a specific SonarQube issue with code context."""
    snippet = FileUtils.read_snippet(file_path, line, context=10)
    return json.dumps({
        "rule": rule, "severity": severity, "message": message,
        "file": file_path, "line": line, "code_snippet": snippet,
        "instructions": _build_fix_instructions(rule, message, snippet),
    }, indent=2)


@mcp.tool()
@optimizer.tool(cache=True,  strip=True, max_snippet_lines=10, compress_prompts=True)
def sonar_fix_issue(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    file_path: str, line: int, rule: str, message: str,
    fix_strategy: Optional[str] = None, dry_run: bool = False,
) -> str:
    """Apply an automated fix for a specific SonarQube issue."""
    fixer = IssueFixer()
    result = fixer.fix(file_path=file_path, line=line, rule=rule, message=message,
                       fix_strategy=fix_strategy, dry_run=dry_run)
    return json.dumps(result, indent=2)


@mcp.tool()
@optimizer.tool(cache=False, strip=True, max_items=200, compress_prompts=True)
def sonar_fix_file_issues(
    file_path: str, issues: str, dry_run: bool = False, backup_file: bool = True,
) -> str:
    """Fix ALL SonarQube issues in a single file."""
    issue_list = json.loads(issues)
    if backup_file and not dry_run:
        FileUtils.backup(file_path)
    fixer = IssueFixer()
    results = fixer.fix_all(file_path=file_path, issues=issue_list, dry_run=dry_run)
    return json.dumps({
        "file": file_path, "total_issues": len(issue_list),
        "fixed":   sum(1 for r in results if r["status"] == "fixed"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "results": results,
    }, indent=2)


@mcp.tool()
@optimizer.tool(cache=True,  strip=False, compress_prompts=False)
def sonar_list_fixable_rules() -> str:
    """List all SonarQube rules this server can automatically fix."""
    return json.dumps(FIXABLE_RULES, indent=2)


@mcp.tool()
@optimizer.tool(cache=False, strip=False, max_snippet_lines=20, compress_prompts=False)
def sonar_read_file(
    file_path: str, start_line: Optional[int] = None, end_line: Optional[int] = None,
) -> str:
    """Read a source file with line numbers."""
    return FileUtils.read_with_line_numbers(file_path, start_line, end_line)


@mcp.tool()
@optimizer.tool(cache=False, strip=False, compress_prompts=False)
def sonar_write_fix(
    file_path: str, start_line: int, end_line: int,
    replacement: str, backup_first: bool = True,
) -> str:
    """Write a Copilot-generated fix back to a source file."""
    backup_path = FileUtils.backup(file_path) if backup_first else None
    FileUtils.replace_lines(file_path, start_line, end_line, replacement)
    return json.dumps({
        "status": "success", "file": file_path,
        "lines_replaced": f"{start_line}-{end_line}",
        "backup": backup_path,
    }, indent=2)


# ── Cache management tools (expose to Copilot) ──────────────────────────────

@mcp.tool()
def sonar_cache_stats() -> str:
    """Show disk cache statistics: hit rate, size, evictions per tool."""
    return optimizer.cache_stats()


@mcp.tool()
def sonar_cache_vacuum() -> str:
    """Remove expired cache entries and reclaim disk space."""
    return optimizer.cache_vacuum()


# ── Helpers (unchanged from original server.py) ──────────────────────────────

def _group_by(items, key):
    result = {}
    for item in items:
        k = item.get(key, "UNKNOWN")
        result[k] = result.get(k, 0) + 1
    return result

def _format_remote_issue(i):
    component = i.get("component", "")
    return {
        "source": "remote", "rule": i.get("rule"), "severity": i.get("severity"),
        "type": i.get("type"), "message": i.get("message"),
        "file": component.split(":")[-1] if ":" in component else component,
        "line": i.get("line") or (i.get("textRange") or {}).get("startLine"),
        "status": i.get("status"),
    }

def _format_local_issue(i):
    return {
        "source": "local", "rule": i.get("ruleKey") or i.get("rule"),
        "severity": i.get("severity", "MAJOR"), "type": i.get("type", "CODE_SMELL"),
        "message": i.get("message"), "file": i.get("inputFile") or i.get("file"),
        "line": i.get("startLine") or i.get("line", 1),
    }

SEVERITY_ORDER = {"BLOCKER": 0, "CRITICAL": 1, "MAJOR": 2, "MINOR": 3, "INFO": 4}

def _merge_issues(remote, local):
    seen, merged = set(), []
    for issue in remote + local:
        key = f"{issue.get('file')}:{issue.get('line')}:{issue.get('rule')}"
        if key not in seen:
            seen.add(key)
            merged.append(issue)
    return sorted(merged, key=lambda i: SEVERITY_ORDER.get(i.get("severity", "INFO"), 5))

def _build_fix_instructions(rule, message, _snippet):
    return f"Fix {rule}: {message}\nMinimal change only. Preserve logic, style, imports."

if __name__ == "__main__":
    import atexit
    atexit.register(optimizer.cache_flush)   # flush write buffer on clean shutdown
    mcp.run()
