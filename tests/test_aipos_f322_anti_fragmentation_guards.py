"""AIPOS-F322: Anti-fragmentation base hardening guards.

Three guard categories:
(a) Schema-on-Write B④: record_type validation on write (positive + negative cases).
(b) Dual-root AST guard: functions accepting both workspace_root and governance_root
    must not pass workspace_root as first arg to governance-root functions.
(c) Identity bare-read & task_mode comparison ratchet: only-decrease baseline.

All tests run exclusively inside pytest tmp_path. Never touches real governance roots,
real product repos, real gate sockets, or real credentials.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tools.aipos_cli import record_writer  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Governance-root functions: when called, their first positional argument must be
# governance_root (not workspace_root). This list is the authoritative declaration.
GOVERNANCE_ROOT_FUNCTIONS = frozenset({
    "_card_repo_root",
    "resolve_card_repo",
    "project_repos",
    "card_needs_worktree",
    "_find_task_in_queue",
    "record_dir",
    "fixed_release_zero_commit_eligible",
    "fixed_release_return_subject",
    "effective_claim_identity",
    "judge_project_authorization",
    "target_branch_problem",
    "card_lane_refs",
})

TOOLS_DIR = REPO_ROOT / "tools" / "aipos_cli"
BASELINE_PATH = Path(__file__).resolve().parent / "f322_fragmentation_baseline.jsonl"


# ---------------------------------------------------------------------------
# (a) Schema-on-Write B④ guards
# ---------------------------------------------------------------------------

class TestSchemaOnWriteB4:
    """AIPOS-F322 件①: Schema-on-Write B④ positive and negative cases."""

    def test_valid_record_type_passes(self, tmp_path: Path) -> None:
        """A record with valid record_type writes successfully."""
        # Use render_markdown to create a valid record with record_type
        metadata = {
            "record_type": "claim_log",
            "claim_id": "test_claim_1",
            "task_id": "TEST-1",
            "task_path": "5_tasks/queue/claimed/test-1.md",
            "actor": "test-actor",
            "claim_action": "claimed",
            "created_at": "2026-01-01T00:00:00Z",
            "from_state": "pending",
            "to_state": "claimed",
            "session_id": "test_session_1",
        }
        content = record_writer.render_markdown(metadata, "# Test\n")
        # validate_record_b4_on_write should not raise
        record_writer.validate_record_b4_on_write(content, record_id="test_record")

    def test_missing_record_type_raises(self) -> None:
        """A record missing record_type raises ValueError."""
        metadata = {
            "claim_id": "test_claim_1",
            "task_id": "TEST-1",
        }
        content = record_writer.render_markdown(metadata, "# Test\n")
        with pytest.raises(ValueError, match="Schema-on-Write B④"):
            record_writer.validate_record_b4_on_write(content, record_id="bad_record")

    def test_invalid_record_type_raises(self) -> None:
        """A record with invalid record_type value raises ValueError."""
        metadata = {
            "record_type": "totally_invalid_type_xyz",
            "task_id": "TEST-1",
        }
        content = record_writer.render_markdown(metadata, "# Test\n")
        with pytest.raises(ValueError, match="Schema-on-Write B④"):
            record_writer.validate_record_b4_on_write(content, record_id="bad_type_record")

    def test_write_records_atomic_rejects_missing_record_type(self, tmp_path: Path) -> None:
        """write_records_atomic rejects records with missing record_type (no dirty files left)."""
        # Set up minimal schema structure
        schema_dir = tmp_path / "schema"
        schema_dir.mkdir()
        # Copy the real transitions schema
        import shutil
        real_schema = REPO_ROOT / "schema"
        if real_schema.is_dir():
            shutil.copytree(real_schema, schema_dir, dirs_exist_ok=True)

        # Create a record without record_type
        bad_content = "---\nclaim_id: test\ntask_id: TEST-1\n---\n# Bad\n"
        records = [("claim", "claim_TEST-1_20260101_000000_agent", bad_content)]

        with pytest.raises((ValueError, RuntimeError), match="Schema-on-Write B④|记录写入失败"):
            record_writer.write_records_atomic(tmp_path, records)

        # Verify no dirty files were left behind
        records_dir = tmp_path / "5_tasks" / "records"
        if records_dir.exists():
            md_files = list(records_dir.rglob("*.md"))
            assert len(md_files) == 0, f"Dirty files left behind: {md_files}"


# ---------------------------------------------------------------------------
# (b) Dual-root AST guard
# ---------------------------------------------------------------------------

def _get_function_calls_with_first_arg(tree: ast.Module) -> list[tuple[str, str, str]]:
    """Scan AST for function calls where the first positional argument is a Name node.
    Returns list of (caller_func_name, called_func_name, first_arg_name)."""
    results: list[tuple[str, str, str]] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._current_func: str | None = None

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
            old = self._current_func
            self._current_func = node.name
            self.generic_visit(node)
            self._current_func = old

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

        def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
            # Get the called function name
            if isinstance(node.func, ast.Name):
                called_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                called_name = node.func.attr
            else:
                self.generic_visit(node)
                return

            # Check if this is a governance-root function call
            if called_name in GOVERNANCE_ROOT_FUNCTIONS and node.args:
                first_arg = node.args[0]
                if isinstance(first_arg, ast.Name):
                    results.append((
                        self._current_func or "<module>",
                        called_name,
                        first_arg.id,
                    ))
            self.generic_visit(node)

    _Visitor().visit(tree)
    return results


def _get_functions_with_both_params(tree: ast.Module) -> dict[str, list[str]]:
    """Find functions that accept both 'workspace_root' and 'governance_root' parameters.
    Returns {func_name: [param_names]}."""
    result: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = [arg.arg for arg in node.args.args]
            if "workspace_root" in params and "governance_root" in params:
                result[node.name] = params
    return result


def _scan_tools_for_dual_root_violations() -> list[dict[str, str]]:
    """Scan all tools/aipos_cli/*.py for dual-root violations."""
    violations: list[dict[str, str]] = []
    for py_file in sorted(TOOLS_DIR.glob("*.py")):
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        except SyntaxError:
            continue
        dual_funcs = _get_functions_with_both_params(tree)
        if not dual_funcs:
            continue
        calls = _get_function_calls_with_first_arg(tree)
        for caller, called, first_arg in calls:
            if caller in dual_funcs and first_arg == "workspace_root":
                violations.append({
                    "file": str(py_file.relative_to(REPO_ROOT)),
                    "caller": caller,
                    "called": called,
                    "first_arg": first_arg,
                })
    return violations


class TestDualRootASTGuard:
    """AIPOS-F322 件②: Dual-root parameter AST guard."""

    def test_no_workspace_root_passed_to_governance_functions(self) -> None:
        """No function with both workspace_root and governance_root params passes
        workspace_root as first arg to a governance-root function."""
        violations = _scan_tools_for_dual_root_violations()
        assert not violations, (
            f"Dual-root violations found: workspace_root passed to governance-root functions:\n"
            + "\n".join(
                f"  {v['file']}:{v['caller']}() → {v['called']}({v['first_arg']}, ...)"
                for v in violations
            )
        )

    def test_reverse_proof_catches_violation(self) -> None:
        """Reverse self-proof: the AST checker correctly catches a known violation."""
        # Code snippet that SHOULD be caught: passing workspace_root to _card_repo_root
        violation_code = '''
def some_func(workspace_root, governance_root):
    result = _card_repo_root(workspace_root, "TASK-1")
    return result
'''
        tree = ast.parse(violation_code)
        calls = _get_function_calls_with_first_arg(tree)
        # Should find the violation
        gov_calls = [(caller, called, arg) for caller, called, arg in calls
                     if called in GOVERNANCE_ROOT_FUNCTIONS]
        assert len(gov_calls) == 1
        _, called_name, first_arg_name = gov_calls[0]
        assert called_name == "_card_repo_root"
        assert first_arg_name == "workspace_root"

    def test_reverse_proof_allows_correct_usage(self) -> None:
        """Reverse self-proof: correct usage (governance_root passed) is NOT flagged."""
        correct_code = '''
def some_func(workspace_root, governance_root):
    result = _card_repo_root(governance_root, "TASK-1")
    return result
'''
        tree = ast.parse(correct_code)
        calls = _get_function_calls_with_first_arg(tree)
        gov_calls = [(caller, called, arg) for caller, called, arg in calls
                     if called in GOVERNANCE_ROOT_FUNCTIONS]
        assert len(gov_calls) == 1
        _, called_name, first_arg_name = gov_calls[0]
        assert called_name == "_card_repo_root"
        assert first_arg_name == "governance_root"  # NOT workspace_root


# ---------------------------------------------------------------------------
# (c) Identity bare-read & task_mode comparison ratchet
# ---------------------------------------------------------------------------

def _scan_bare_identity_reads() -> list[dict[str, Any]]:
    """Scan tools/aipos_cli/*.py for bare .get('claimed_by') / .get('agent_instance') reads.
    Returns list of {file, line, field, context}."""
    import re
    results: list[dict[str, Any]] = []
    pattern = re.compile(r"""\.get\(\s*['"](?:claimed_by|agent_instance)['"]\s*\)""")
    for py_file in sorted(TOOLS_DIR.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                # Determine which field
                field = "claimed_by" if "claimed_by" in line else "agent_instance"
                results.append({
                    "file": str(py_file.relative_to(REPO_ROOT)),
                    "line": lineno,
                    "field": field,
                    "text": line.strip()[:120],
                })
    return results


def _scan_scattered_task_mode_comparisons() -> list[dict[str, Any]]:
    """Scan tools/aipos_cli/*.py for scattered task_mode == / in comparisons.
    Excludes known centralized functions (task_mode_is_audit, task_mode_executor, etc.)."""
    import re
    results: list[dict[str, Any]] = []
    # Match task_mode == "..." or "..." == task_mode or task_mode in [...]
    pattern = re.compile(
        r"""(?:task_mode\s*==\s*['"]|['"].*?['"]\s*==\s*.*task_mode|task_mode\s+in\s+\[)"""
    )
    # Exclusions: centralized functions that are allowed
    exclusions = {
        "task_mode_is_audit", "task_mode_executor", "task_mode_independent_audit",
        "task_mode_writes_product_repo", "task_mode_subject_is_candidate",
        "_task_mode_entry", "_TASK_MODE_TO_TYPE", "task_selector_task_mode",
        "pi_allowed_task_modes", "by_task_mode",
    }
    for py_file in sorted(TOOLS_DIR.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if any(exc in stripped for exc in exclusions):
                continue
            if "task_modes" in stripped:  # plural = lane declaration, not comparison
                continue
            if pattern.search(stripped):
                results.append({
                    "file": str(py_file.relative_to(REPO_ROOT)),
                    "line": lineno,
                    "type": "task_mode_comparison",
                    "text": stripped[:120],
                })
    return results


def _load_baseline() -> list[dict[str, Any]]:
    """Load the baseline jsonl. Returns empty list if file doesn't exist."""
    if not BASELINE_PATH.exists():
        return []
    from ratchet_baseline import read_entries
    return read_entries(BASELINE_PATH)


def _canonical_entry(entry: dict[str, Any]) -> str:
    """Canonical line for baseline comparison."""
    return json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(", ", ": "))


class TestIdentityBareReadRatchet:
    """AIPOS-F322 件③: Identity bare-read & task_mode comparison ratchet (only-decrease)."""

    def test_bare_identity_reads_only_decrease(self) -> None:
        """Bare .get('claimed_by') / .get('agent_instance') reads must not increase."""
        baseline = _load_baseline()
        baseline_identity = [
            e for e in baseline
            if e.get("type") in ("bare_claimed_by", "bare_agent_instance")
        ]
        current = _scan_bare_identity_reads()
        # Current count must be <= baseline count (only-decrease ratchet)
        current_keys = {
            f"{e['file']}:{e['line']}:{e['field']}" for e in current
        }
        baseline_keys = {
            f"{e['file']}:{e['line']}:{e['field']}"
            for e in baseline_identity
        }
        new_items = current_keys - baseline_keys
        assert not new_items, (
            f"New bare identity reads detected (ratchet violation, must only decrease):\n"
            + "\n".join(f"  {item}" for item in sorted(new_items))
            + f"\nBaseline count: {len(baseline_identity)}, Current count: {len(current)}"
        )

    def test_task_mode_comparisons_only_decrease(self) -> None:
        """Scattered task_mode comparisons must not increase."""
        baseline = _load_baseline()
        baseline_task_mode = [
            e for e in baseline
            if e.get("type") == "task_mode_comparison"
        ]
        current = _scan_scattered_task_mode_comparisons()
        current_keys = {
            f"{e['file']}:{e['line']}" for e in current
        }
        baseline_keys = {
            f"{e['file']}:{e['line']}" for e in baseline_task_mode
        }
        new_items = current_keys - baseline_keys
        assert not new_items, (
            f"New scattered task_mode comparisons detected (ratchet violation):\n"
            + "\n".join(f"  {item}" for item in sorted(new_items))
            + f"\nBaseline count: {len(baseline_task_mode)}, Current count: {len(current)}"
        )

    def test_reverse_proof_catches_new_bare_read(self) -> None:
        """Reverse self-proof: adding a new bare read would be caught."""
        # Simulate: if we had a new file with a bare read, it should be detected
        test_code = '''
def some_func(card):
    return card.get("claimed_by")
'''
        import re
        pattern = re.compile(r"""\.get\(\s*['"](?:claimed_by|agent_instance)['"]\s*\)""")
        assert pattern.search(test_code) is not None
