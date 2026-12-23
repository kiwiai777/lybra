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
from collections import Counter
from typing import Any, Iterable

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

def _scan_bare_identity_reads(tools_dir: Path | None = None, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Scan tools/aipos_cli/*.py for bare .get('claimed_by') / .get('agent_instance') reads.
    Returns list of {file, line, field, type, text}; `line` 只作诊断输出, 不参与棘轮比较(AIPOS-F329 件⑥)。"""
    import re
    tools_dir = TOOLS_DIR if tools_dir is None else tools_dir
    repo_root = REPO_ROOT if repo_root is None else repo_root
    results: list[dict[str, Any]] = []
    pattern = re.compile(r"""\.get\(\s*['"](?:claimed_by|agent_instance)['"]\s*\)""")
    for py_file in sorted(tools_dir.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                # Determine which field
                field = "claimed_by" if "claimed_by" in line else "agent_instance"
                results.append({
                    "file": str(py_file.relative_to(repo_root)),
                    "line": lineno,
                    "field": field,
                    "type": f"bare_{field}",
                    "text": line.strip()[:120],
                })
    return results


def _scan_scattered_task_mode_comparisons(tools_dir: Path | None = None, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Scan tools/aipos_cli/*.py for scattered task_mode == / in comparisons.
    Excludes known centralized functions (task_mode_is_audit, task_mode_executor, etc.)."""
    import re
    tools_dir = TOOLS_DIR if tools_dir is None else tools_dir
    repo_root = REPO_ROOT if repo_root is None else repo_root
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
    for py_file in sorted(tools_dir.glob("*.py")):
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
                    "file": str(py_file.relative_to(repo_root)),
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


def _cell(entry: dict[str, Any]) -> tuple[str, str, str]:
    """棘轮格 = 文件 × 类型 × 字段(身份裸读按 claimed_by / agent_instance 分格; task_mode 比较无字段 = 空串)。
    行号不参与(AIPOS-F329 件⑥): 纯行号偏移不算增减, 基线文件不存行号。"""
    return (str(entry["file"]), str(entry["type"]), str(entry.get("field", "")))


def _cell_counts(entries: Iterable[dict[str, Any]]) -> Counter[tuple[str, str, str]]:
    return Counter(_cell(entry) for entry in entries)


def _ratchet_violations(baseline: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[str]:
    """逐格比较(单一判定口, 两类棘轮共用): 现计数 > 基线计数(基线无此格 = 0)即违规, 每违规格一行说明。
    不比总数: 某格减少不能抵消另一格增加。"""
    base = _cell_counts(baseline)
    return [f"{file}:{kind}/{field or '-'}: 基线 {base.get((file, kind, field), 0)} → 现状 {count}"
            for (file, kind, field), count in sorted(_cell_counts(current).items())
            if count > base.get((file, kind, field), 0)]


_IDENTITY_TYPES = ("bare_claimed_by", "bare_agent_instance")


class TestIdentityBareReadRatchet:
    """AIPOS-F322 件③: Identity bare-read & task_mode comparison ratchet (only-decrease).
    AIPOS-F329 件⑥: 按「文件 × 类型(字段)」格计数比较, 基线不存行号。"""

    def test_bare_identity_reads_only_decrease(self) -> None:
        """Bare .get('claimed_by') / .get('agent_instance') reads: every file×field cell ≤ baseline; new cell = 0."""
        baseline = [e for e in _load_baseline() if e.get("type") in _IDENTITY_TYPES]
        violations = _ratchet_violations(baseline, _scan_bare_identity_reads())
        assert not violations, (
            "裸身份读取棘轮违规(逐格只减不增, 新格 = 0):\n" + "\n".join(f"  {item}" for item in violations))

    def test_task_mode_comparisons_only_decrease(self) -> None:
        """Scattered task_mode comparisons: every file cell ≤ baseline; new file = 0."""
        baseline = [e for e in _load_baseline() if e.get("type") == "task_mode_comparison"]
        violations = _ratchet_violations(baseline, _scan_scattered_task_mode_comparisons())
        assert not violations, (
            "散落 task_mode 比较棘轮违规(逐格只减不增, 新格 = 0):\n" + "\n".join(f"  {item}" for item in violations))

    def test_baseline_stores_no_line_numbers(self) -> None:
        """基线文件不得存行号(存了就会被当成比较键 / 诱发「同步行号」提交); 条目只许 file / type / field / text。"""
        entries = _load_baseline()
        assert entries, "基线为空"
        offenders = [e for e in entries if "line" in e or set(e) - {"file", "type", "field", "text"}]
        assert not offenders, offenders[:3]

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


class TestRatchetCellCounterProofs:
    """AIPOS-F329 件⑥ 反证(真实扫描函数 + 临时 tools 目录, 不碰真实仓): 纯行号偏移不红; 同文件多一处红; 新文件出现一处红;
    A 文件减少不能抵消 B 文件增加。身份裸读与 task_mode 比较两类都证。"""

    CLAIMED_BY = 'owner = card.get("claimed_by")\n'
    TASK_MODE = 'mode = "audit" if card.task_mode == "audit" else "code"\n'
    KINDS = ("identity", "task_mode")

    @pytest.fixture
    def tools(self, tmp_path: Path) -> Path:
        tools_dir = tmp_path / "tools" / "aipos_cli"
        tools_dir.mkdir(parents=True)
        return tools_dir

    @staticmethod
    def _write(tools_dir: Path, files: dict[str, str]) -> None:
        for name, body in files.items():
            (tools_dir / name).write_text(body, encoding="utf-8")

    def _scan(self, kind: str, tmp_path: Path) -> list[dict[str, Any]]:
        tools_dir = tmp_path / "tools" / "aipos_cli"
        if kind == "identity":
            return _scan_bare_identity_reads(tools_dir, tmp_path)
        return _scan_scattered_task_mode_comparisons(tools_dir, tmp_path)

    def _line(self, kind: str) -> str:
        return self.CLAIMED_BY if kind == "identity" else self.TASK_MODE

    def test_line_offset_alone_is_not_red(self, tools: Path, tmp_path: Path) -> None:
        """两类: 顶部插入 7 行(行号全变) → 各格计数不变 → 不红; 旧式 file:line 键会把这些当成新增。"""
        body = ("def a(card):\n    " + self.CLAIMED_BY + "def b(card):\n    " + self.TASK_MODE)
        self._write(tools, {"mod.py": body})
        before = {kind: self._scan(kind, tmp_path) for kind in self.KINDS}
        assert [len(before[k]) for k in self.KINDS] == [1, 1]
        self._write(tools, {"mod.py": "# shift\n" * 7 + body})
        for kind in self.KINDS:
            after = self._scan(kind, tmp_path)
            assert {e["line"] for e in after} != {e["line"] for e in before[kind]}  # 行号确实偏移了
            assert {f"{e['file']}:{e['line']}" for e in after} - {f"{e['file']}:{e['line']}" for e in before[kind]}  # 旧法会判「新增」
            assert _ratchet_violations(before[kind], after) == []

    @pytest.mark.parametrize("kind", KINDS)
    def test_same_file_one_more_is_red(self, tools: Path, tmp_path: Path, kind: str) -> None:
        body = "def a(card):\n    " + self._line(kind)
        self._write(tools, {"mod.py": body})
        baseline = self._scan(kind, tmp_path)
        self._write(tools, {"mod.py": body + "def z(card):\n    " + self._line(kind)})  # 同文件再多一处
        violations = _ratchet_violations(baseline, self._scan(kind, tmp_path))
        assert len(violations) == 1, violations
        assert violations[0].startswith("tools/aipos_cli/mod.py:") and violations[0].endswith("现状 2"), violations[0]

    @pytest.mark.parametrize("kind", KINDS)
    def test_new_file_with_one_is_red(self, tools: Path, tmp_path: Path, kind: str) -> None:
        body = "def a(card):\n    " + self._line(kind)
        self._write(tools, {"mod.py": body})
        baseline = self._scan(kind, tmp_path)
        self._write(tools, {"mod.py": body, "other.py": "def q(card):\n    " + self._line(kind)})  # 新文件出现一处(基线无此格 = 0)
        violations = _ratchet_violations(baseline, self._scan(kind, tmp_path))
        assert len(violations) == 1, violations
        assert violations[0].startswith("tools/aipos_cli/other.py:") and "基线 0 → 现状 1" in violations[0], violations[0]

    @pytest.mark.parametrize("kind", KINDS)
    def test_decrease_in_one_file_cannot_offset_increase_in_another(self, tools: Path, tmp_path: Path, kind: str) -> None:
        body = "def a(card):\n    " + self._line(kind)
        self._write(tools, {"mod.py": body})
        baseline = self._scan(kind, tmp_path)
        # mod.py 减 1(删掉) + other.py 增 1: 总数不变(比总数会放过), 但 other.py 格 0 → 1 仍红
        self._write(tools, {"mod.py": "def a(card):\n    return None\n", "other.py": "def q(card):\n    " + self._line(kind)})
        after = self._scan(kind, tmp_path)
        assert len(after) == len(baseline)
        violations = _ratchet_violations(baseline, after)
        assert len(violations) == 1 and violations[0].startswith("tools/aipos_cli/other.py:"), violations
