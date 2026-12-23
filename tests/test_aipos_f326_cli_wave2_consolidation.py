"""AIPOS-F326: CLI wave-2 consolidation — lybra --help top-level visible commands
reduced from 46 to 23 orthogonal core commands, with 23 overlapping/historical
commands hidden as compatibility aliases (still callable, just not in --help).

Also verifies that consolidated sub-commands (governance commit, audit verdict, etc.)
are available under their parent commands and route to the same handlers.
"""

import re
import subprocess
import sys
from pathlib import Path

# AIPOS-F329: run the CLI from the checkout this test file lives in (no machine-specific worktree path).
WORKTREE = str(Path(__file__).resolve().parents[1])

# 23 core top-level commands that MUST be visible in lybra --help
CORE_VISIBLE_COMMANDS = {
    "setup", "config", "serve", "home", "project",
    "roles", "sync", "kickoff",
    "draft", "queue", "next", "loop", "artifact", "finalize", "governance",
    "owner", "handoff", "session", "release", "overview",
    "audit", "state", "run-long",
}

# 23 historical/overlapping commands that MUST be hidden (not in lybra --help)
HIDDEN_ALIAS_COMMANDS = {
    "governance-commit", "audit-verdict", "mark-concluded", "history",
    "evidence", "regression", "needs-owner", "owner-decision",
    "charter", "skills", "my-tasks", "card",
    "onboarding", "roadmap", "updates", "migrate", "workspace",
    "brief", "envelope", "agent", "mcp", "gate", "task-progress",
}


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    """Run lybra CLI in the worktree and return the result."""
    return subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", *args],
        capture_output=True,
        text=True,
        cwd=WORKTREE,
    )


def _parse_visible_commands(help_text: str) -> set[str]:
    """Parse the visible top-level commands from lybra --help output.

    The commands appear in the positional arguments section, indented with
    4 spaces, followed by their help text.
    """
    commands = set()
    in_commands_section = False
    for line in help_text.split("\n"):
        # Look for the positional arguments section
        if "positional arguments:" in line:
            in_commands_section = True
            continue
        if in_commands_section:
            # End of section = next section header or options
            if line.startswith("options:") or (line.startswith("-") and not line.startswith("    ")):
                break
            # Command lines start with exactly 4 spaces followed by a letter
            match = re.match(r"^    ([a-z][a-z0-9-]+)\s", line)
            if match:
                commands.add(match.group(1))
    return commands


def test_visible_command_count_is_23():
    """AIPOS-F326 件①: lybra --help shows exactly 23 visible top-level commands."""
    result = _run_cli("--help")
    assert result.returncode == 0, f"lybra --help failed: {result.stderr}"
    visible = _parse_visible_commands(result.stdout)
    assert len(visible) == 23, f"Expected 23 visible commands, got {len(visible)}: {sorted(visible)}"


def test_exact_23_core_commands_visible():
    """AIPOS-F326 件①: The 23 visible commands are exactly the core orthogonal set."""
    result = _run_cli("--help")
    assert result.returncode == 0, f"lybra --help failed: {result.stderr}"
    visible = _parse_visible_commands(result.stdout)
    assert visible == CORE_VISIBLE_COMMANDS, (
        f"Visible commands mismatch.\n"
        f"Missing from visible: {CORE_VISIBLE_COMMANDS - visible}\n"
        f"Extra in visible: {visible - CORE_VISIBLE_COMMANDS}"
    )


def test_hidden_commands_not_in_help():
    """AIPOS-F326 件①: The 23 hidden commands do NOT appear in lybra --help."""
    result = _run_cli("--help")
    assert result.returncode == 0, f"lybra --help failed: {result.stderr}"
    visible = _parse_visible_commands(result.stdout)
    for cmd in HIDDEN_ALIAS_COMMANDS:
        assert cmd not in visible, f"Hidden command '{cmd}' should NOT appear in lybra --help"


def test_hidden_commands_still_callable():
    """AIPOS-F326 件①: Hidden commands are still callable (100% backward compat)."""
    for cmd in HIDDEN_ALIAS_COMMANDS:
        result = _run_cli(cmd, "--help")
        assert result.returncode == 0, (
            f"Hidden alias '{cmd}' should still be callable (--help), "
            f"got exit {result.returncode}: {result.stderr}"
        )


def test_core_commands_help_exit_zero():
    """AIPOS-F326 件③: All 23 core top-level commands --help exits 0."""
    for cmd in sorted(CORE_VISIBLE_COMMANDS):
        result = _run_cli(cmd, "--help")
        assert result.returncode == 0, (
            f"Core command '{cmd}' --help should exit 0, "
            f"got exit {result.returncode}: {result.stderr}"
        )


def test_consolidated_subcommands_help_exit_zero():
    """AIPOS-F326 件③: All consolidated sub-commands --help exit 0."""
    consolidated = [
        ("governance", "commit"),
        ("audit", "verdict"),
        ("audit", "conclude"),
        ("audit", "history"),
        ("audit", "evidence"),
        ("audit", "regression"),
        ("owner", "pending"),
        ("owner", "record-decision"),
        ("roles", "charter"),
        ("roles", "skills"),
        ("queue", "my-tasks"),
        ("queue", "card"),
        ("project", "onboarding"),
        ("project", "roadmap"),
        ("project", "updates"),
        ("project", "migrate"),
        ("project", "workspace"),
        ("project", "brief"),
        ("overview", "brief"),
    ]
    for parent, sub in consolidated:
        result = _run_cli(parent, sub, "--help")
        assert result.returncode == 0, (
            f"Consolidated sub-command '{parent} {sub}' --help should exit 0, "
            f"got exit {result.returncode}: {result.stderr}"
        )


def test_consolidated_subcommands_have_same_args_as_original():
    """AIPOS-F326 件②: Consolidated sub-commands accept the same args as the original."""
    # Spot-check a few key ones
    checks = [
        # (parent, sub, original_cmd, expected_arg)
        ("governance", "commit", "governance-commit", "--actor"),
        ("audit", "verdict", "audit-verdict", "--reviewed-task-id"),
        ("audit", "conclude", "mark-concluded", "--task-id"),
        ("owner", "pending", "needs-owner", "--json"),
        ("owner", "record-decision", "owner-decision", "--decision-id"),
        ("roles", "charter", "charter", "--role"),
        ("roles", "skills", "skills", "--role"),
        ("queue", "my-tasks", "my-tasks", "--actor"),
        ("project", "updates", "updates", "--actor"),
        ("project", "brief", "brief", "--json"),
        ("overview", "brief", "brief", "--json"),
    ]
    for parent, sub, _original, expected_arg in checks:
        result = _run_cli(parent, sub, "--help")
        assert result.returncode == 0, f"'{parent} {sub} --help' failed: {result.stderr}"
        assert expected_arg in result.stdout, (
            f"'{parent} {sub}' should accept '{expected_arg}' (same as original), "
            f"got help output: {result.stdout[:200]}"
        )


def test_overview_still_works_without_subcommand():
    """AIPOS-F326 件②: lybra overview --help still shows the original --view interface."""
    result = _run_cli("overview", "--help")
    assert result.returncode == 0, f"lybra overview --help failed: {result.stderr}"
    assert "--view" in result.stdout, "lybra overview --help should still show --view"
    assert "home" in result.stdout, "lybra overview --help should still list view choices"


def test_subcommand_tree_mirrored():
    """AIPOS-F326 件②: Sub-commands with their own sub-commands are properly mirrored."""
    # audit history search should work
    result = _run_cli("audit", "history", "search", "--help")
    assert result.returncode == 0, f"'audit history search --help' failed: {result.stderr}"

    # audit evidence record should work
    result = _run_cli("audit", "evidence", "record", "--help")
    assert result.returncode == 0, f"'audit evidence record --help' failed: {result.stderr}"

    # audit regression baseline should work
    result = _run_cli("audit", "regression", "baseline", "--help")
    assert result.returncode == 0, f"'audit regression baseline --help' failed: {result.stderr}"

    # queue card render should work
    result = _run_cli("queue", "card", "render", "--help")
    assert result.returncode == 0, f"'queue card render --help' failed: {result.stderr}"

    # project onboarding guide should work
    result = _run_cli("project", "onboarding", "guide", "--help")
    assert result.returncode == 0, f"'project onboarding guide --help' failed: {result.stderr}"

    # project roadmap show should work
    result = _run_cli("project", "roadmap", "show", "--help")
    assert result.returncode == 0, f"'project roadmap show --help' failed: {result.stderr}"

    # project migrate record-type should work
    result = _run_cli("project", "migrate", "record-type", "--help")
    assert result.returncode == 0, f"'project migrate record-type --help' failed: {result.stderr}"

    # project workspace roots should work
    result = _run_cli("project", "workspace", "roots", "--help")
    assert result.returncode == 0, f"'project workspace roots --help' failed: {result.stderr}"


def test_metavar_is_command():
    """AIPOS-F326 件①: The subparsers metavar is '<command>' (cleaner than the default {cmd1,cmd2,...})."""
    result = _run_cli("--help")
    assert result.returncode == 0
    assert "<command>" in result.stdout, "subparsers metavar should be '<command>'"


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
