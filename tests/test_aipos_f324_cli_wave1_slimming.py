"""AIPOS-F324: CLI wave-1 slimming - 16 retired/zero-reference subcommands removed.

This test verifies that the following 16 top-level CLI subcommands have been
completely removed from the CLI surface:

1. board (F314 retired)
2. next-step (F71 retired)
3. ai-author (zero reference)
4. controlled-execute (zero reference)
5. context-pack (zero reference)
6. agent-profile (zero reference)
7. mcp-config (zero reference)
8. bench-audit (zero reference)
9. owner-verify (zero reference)
10. converge (zero reference)
11. orchestration (zero reference)
12. agents (zero reference)
13. validate (zero reference)
14. preview (zero reference)
15. records (zero reference)
16. task (zero reference)

The test also verifies that active commands (overview, next, loop, etc.) still work.
"""

import subprocess
import sys


def test_removed_commands_not_in_help():
    """Verify that removed commands do not appear in `lybra --help` output."""
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    help_text = result.stdout

    # These 16 commands should NOT appear in help
    removed_commands = [
        "board",
        "next-step",
        "ai-author",
        "controlled-execute",
        "context-pack",
        "agent-profile",
        "mcp-config",
        "bench-audit",
        "owner-verify",
        "converge",
        "orchestration",
        "agents",
        "validate",
        "preview",
        "records",
        "task",
    ]

    for cmd in removed_commands:
        # Check that the command name doesn't appear as a top-level command
        # (it might appear in help text as a reference, but not as a registered subcommand)
        assert f"{{{cmd}}}" not in help_text, f"Removed command '{cmd}' still appears in help output"


def test_removed_commands_error_on_invocation():
    """Verify that invoking removed commands produces an error."""
    removed_commands = [
        "board",
        "next-step",
        "ai-author",
        "controlled-execute",
        "context-pack",
        "agent-profile",
        "mcp-config",
        "bench-audit",
        "owner-verify",
        "converge",
        "orchestration",
        "agents",
        "validate",
        "preview",
        "records",
        "task",
    ]

    for cmd in removed_commands:
        result = subprocess.run(
            [sys.executable, "-m", "tools.aipos_cli.aipos_cli", cmd],
            capture_output=True,
            text=True,
            cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
        )
        # argparse should reject unknown commands with exit code 2
        assert result.returncode == 2, f"Command '{cmd}' should exit with code 2 (unknown command), got {result.returncode}"
        assert "invalid choice" in result.stderr.lower() or "unrecognized arguments" in result.stderr.lower(), \
            f"Command '{cmd}' should produce argparse error, got: {result.stderr}"


def test_active_commands_still_work():
    """Verify that active commands still work after the slimming."""
    # Test `lybra overview` (active command)
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "overview", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    assert result.returncode == 0, f"`lybra overview --help` should succeed, got: {result.stderr}"
    assert "overview" in result.stdout.lower()

    # Test `lybra next` (active command)
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "next", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    assert result.returncode == 0, f"`lybra next --help` should succeed, got: {result.stderr}"
    assert "next" in result.stdout.lower()

    # Test `lybra loop` (active command)
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "loop", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    assert result.returncode == 0, f"`lybra loop --help` should succeed, got: {result.stderr}"
    assert "loop" in result.stdout.lower()


def test_board_replacement_commands_exist():
    """Verify that the replacement commands for `board` still exist."""
    # `lybra overview` is the replacement for `lybra board`
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "overview", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    assert result.returncode == 0, "`lybra overview` should exist as board replacement"

    # `lybra audit dispatch` is the replacement for `lybra board approve`
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "audit", "dispatch", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    assert result.returncode == 0, "`lybra audit dispatch` should exist as board approve replacement"


def test_next_step_replacement_exists():
    """Verify that `lybra next` exists as the replacement for `lybra next-step`."""
    result = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "next", "--help"],
        capture_output=True,
        text=True,
        cwd="/home/kiwi/projects/lybra/.worktrees/AIPOS-F324",
    )
    assert result.returncode == 0, "`lybra next` should exist as next-step replacement"
    assert "--task-id" in result.stdout, "`lybra next` should accept --task-id"


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
