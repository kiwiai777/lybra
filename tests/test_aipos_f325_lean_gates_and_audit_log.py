"""AIPOS-F325: Lean gates, project-level gate profile, and unified audit log CLI.

Tests (all in tmp_path with separated repos, gov_root != product_repo):
(a) lybra project set-gate-profile: dry-run zero writes + --confirm switch lean/strict + audit fields + invalid fail-closed
(b) strict blocks soft format missing vs lean downgrades to warnings with gate_warnings recorded (B4 valid)
(c) Reverse safety: lean mode still BLOCKs credential hits in RETURN.md
(d) lybra audit log --json / --task-id / --with-warnings / --since aggregates correctly, pure read-only

Never touches real governance roots, real product repos, or real credentials.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def separated_roots(tmp_path: Path) -> dict[str, Path]:
    """Create separated governance root and product repo (gov_root != product_repo)."""
    gov_root = tmp_path / "governance"
    gov_root.mkdir()
    product_repo = tmp_path / "product"
    product_repo.mkdir()

    # Create minimal project.json
    project_json = {
        "project": "test-project",
        "config_version": 1,
        "repos": {
            "default": "product",
            "items": {"product": {"path": str(product_repo)}},
        },
        "code_repo": "product",
        "paths": {
            "return_root": "5_tasks/records/returns",
            "verdict_root": "5_tasks/records/audit_verdicts",
        },
    }
    (gov_root / "project.json").write_text(json.dumps(project_json, indent=2) + "\n")

    # Create queue structure
    queue_dir = gov_root / "5_tasks" / "queue" / "claimed"
    queue_dir.mkdir(parents=True)

    # Create records structure
    records_dir = gov_root / "5_tasks" / "records"
    for kind in ("returns", "audit_verdicts", "finalizations", "closures", "events", "handoffs"):
        (records_dir / kind).mkdir(parents=True, exist_ok=True)

    # Copy schema directory for schema_loader
    schema_src = REPO_ROOT / "schema"
    schema_dst = gov_root / "schema"
    if schema_src.is_dir() and not schema_dst.exists():
        shutil.copytree(schema_src, schema_dst)

    return {"gov_root": gov_root, "product_repo": product_repo}


# ---------------------------------------------------------------------------
# (a) set-gate-profile: dry-run + confirm + audit fields + invalid fail-closed
# ---------------------------------------------------------------------------

class TestSetGateProfile:
    """AIPOS-F325 item 1: project_gate_profile reader and set_gate_profile writer."""

    def test_default_is_strict(self, separated_roots: dict) -> None:
        """Missing gate_profile section defaults to strict."""
        from tools.aipos_cli.workspace_config import project_gate_profile

        profile = project_gate_profile(separated_roots["gov_root"])
        assert profile["mode"] == "strict"
        assert profile["source"] == "default"

    def test_dry_run_zero_writes(self, separated_roots: dict) -> None:
        """dry_run=True does not modify project.json."""
        from tools.aipos_cli.workspace_config import set_gate_profile

        original = (separated_roots["gov_root"] / "project.json").read_text()
        outcome = set_gate_profile(
            separated_roots["gov_root"],
            profile="lean",
            owner_ref="test decision",
            actor="test-actor",
            dry_run=True,
        )
        after = (separated_roots["gov_root"] / "project.json").read_text()
        assert original == after, "dry_run must not modify project.json"
        assert outcome["dry_run"] is True
        assert outcome["gate_profile"]["mode"] == "lean"

    def test_confirm_writes_lean(self, separated_roots: dict) -> None:
        """--confirm writes gate_profile with mode=lean and audit fields."""
        from tools.aipos_cli.workspace_config import project_gate_profile, set_gate_profile

        outcome = set_gate_profile(
            separated_roots["gov_root"],
            profile="lean",
            owner_ref="Owner 2026-12-19 lean gates裁定",
            actor="advisor.lybra.kiwiai-dev",
            dry_run=False,
        )
        assert outcome["written"] is True
        assert outcome["gate_profile"]["mode"] == "lean"
        assert outcome["gate_profile"]["owner_ref"] == "Owner 2026-12-19 lean gates裁定"
        assert outcome["gate_profile"]["updated_by"] == "advisor.lybra.kiwiai-dev"
        assert outcome["gate_profile"]["updated_at"] is not None

        # Verify reader returns the written value
        profile = project_gate_profile(separated_roots["gov_root"])
        assert profile["mode"] == "lean"
        assert profile["source"] == "project.json"

    def test_switch_back_to_strict(self, separated_roots: dict) -> None:
        """Switching from lean back to strict works."""
        from tools.aipos_cli.workspace_config import project_gate_profile, set_gate_profile

        set_gate_profile(separated_roots["gov_root"], profile="lean", owner_ref="test1", dry_run=False)
        set_gate_profile(separated_roots["gov_root"], profile="strict", owner_ref="test2", dry_run=False)

        profile = project_gate_profile(separated_roots["gov_root"])
        assert profile["mode"] == "strict"

    def test_invalid_mode_fail_closed(self, separated_roots: dict) -> None:
        """Invalid profile value raises GateProfileError (fail-closed)."""
        from tools.aipos_cli.workspace_config import GateProfileError, set_gate_profile

        with pytest.raises(GateProfileError, match="GATE_PROFILE_INVALID"):
            set_gate_profile(separated_roots["gov_root"], profile="invalid_mode", owner_ref="test", dry_run=False)

    def test_invalid_mode_in_project_json_fail_closed(self, separated_roots: dict) -> None:
        """Invalid mode value in project.json raises GateProfileError (fail-closed)."""
        from tools.aipos_cli.workspace_config import GateProfileError, project_gate_profile

        pj_path = separated_roots["gov_root"] / "project.json"
        data = json.loads(pj_path.read_text())
        data["gate_profile"] = {"mode": "bogus_value"}
        pj_path.write_text(json.dumps(data, indent=2) + "\n")

        with pytest.raises(GateProfileError, match="GATE_PROFILE_INVALID"):
            project_gate_profile(separated_roots["gov_root"])


# ---------------------------------------------------------------------------
# (b) strict blocks soft format vs lean downgrades to warnings
# ---------------------------------------------------------------------------

class TestLeanGateRelaxation:
    """AIPOS-F325 item 2: lean mode downgrades soft format checks to warnings."""

    def test_strict_blocks_summary_missing(self, separated_roots: dict) -> None:
        """In strict mode, missing summary section is a BLOCK."""
        from tools.aipos_cli.artifact_ingest import _apply_lean_gate

        # Simulate a validation result with INGEST_SUMMARY_MISSING
        result = {
            "ok": False,
            "category": "INGEST_SUMMARY_MISSING",
            "reasons": ["RETURN.md: missing summary section"],
            "exit_code": 2,
        }
        # In strict mode (default), no downgrade
        modified = _apply_lean_gate(result, separated_roots["gov_root"])
        assert modified["ok"] is False
        assert modified["category"] == "INGEST_SUMMARY_MISSING"

    def test_lean_downgrades_summary_missing_to_warning(self, separated_roots: dict) -> None:
        """In lean mode, missing summary section becomes a warning."""
        from tools.aipos_cli.workspace_config import set_gate_profile
        from tools.aipos_cli.artifact_ingest import _apply_lean_gate

        # Set lean mode
        set_gate_profile(separated_roots["gov_root"], profile="lean", owner_ref="test", dry_run=False)

        result = {
            "ok": False,
            "category": "INGEST_SUMMARY_MISSING",
            "reasons": ["RETURN.md: missing summary section"],
            "exit_code": 2,
        }
        modified = _apply_lean_gate(result, separated_roots["gov_root"])
        assert modified["ok"] is True
        assert modified["category"] == "OK"
        assert "gate_warnings" in modified
        assert len(modified["gate_warnings"]) > 0
        assert "missing summary section" in modified["gate_warnings"][0]

    def test_lean_does_not_downgrade_hard_red_lines(self, separated_roots: dict) -> None:
        """Lean mode does NOT downgrade credential guard or other hard checks."""
        from tools.aipos_cli.workspace_config import set_gate_profile
        from tools.aipos_cli.artifact_ingest import _apply_lean_gate

        set_gate_profile(separated_roots["gov_root"], profile="lean", owner_ref="test", dry_run=False)

        # Credential guard category should NOT be downgraded
        result = {
            "ok": False,
            "category": "INGEST_CREDENTIAL_HIT",
            "reasons": ["credential detected in report"],
            "exit_code": 2,
        }
        modified = _apply_lean_gate(result, separated_roots["gov_root"])
        assert modified["ok"] is False
        assert modified["category"] == "INGEST_CREDENTIAL_HIT"

    def test_lean_does_not_downgrade_code_verification(self, separated_roots: dict) -> None:
        """Lean mode does NOT downgrade code verification failures."""
        from tools.aipos_cli.workspace_config import set_gate_profile
        from tools.aipos_cli.artifact_ingest import _apply_lean_gate

        set_gate_profile(separated_roots["gov_root"], profile="lean", owner_ref="test", dry_run=False)

        result = {
            "ok": False,
            "category": "INGEST_TIP_MISMATCH",
            "reasons": ["branch tip mismatch"],
            "exit_code": 2,
        }
        modified = _apply_lean_gate(result, separated_roots["gov_root"])
        assert modified["ok"] is False
        assert modified["category"] == "INGEST_TIP_MISMATCH"


# ---------------------------------------------------------------------------
# (c) Reverse safety: lean still BLOCKs credential hits
# ---------------------------------------------------------------------------

class TestLeanSafetyReverse:
    """AIPOS-F325: lean mode still BLOCKs hard red lines."""

    def test_credential_guard_not_affected_by_lean(self, separated_roots: dict) -> None:
        """Credential guard categories are never downgraded by lean mode."""
        from tools.aipos_cli.artifact_ingest import _LEAN_SOFT_CATEGORIES

        # Verify credential-related categories are NOT in soft categories
        hard_categories = {
            "INGEST_CREDENTIAL_HIT",
            "INGEST_CODE_CHANGE_EMPTY",
            "INGEST_TIP_MISMATCH",
            "INGEST_TREE_MISMATCH",
            "INGEST_BRANCH_MISSING",
            "INGEST_FRONTMATTER_UNREADABLE",
            "INGEST_RETURN_MISSING",
            "INGEST_VERDICT_MISSING",
        }
        for cat in hard_categories:
            assert cat not in _LEAN_SOFT_CATEGORIES, f"{cat} should NOT be in lean soft categories"

    def test_authorization_checks_not_affected(self, separated_roots: dict) -> None:
        """Authorization/cross-project checks are never downgraded."""
        from tools.aipos_cli.artifact_ingest import _LEAN_SOFT_CATEGORIES

        auth_categories = {
            "EXECUTOR_DIVISION_REFUSED",
            "INGEST_REPO_MISMATCH",
            "TASK_AMBIGUOUS",
        }
        for cat in auth_categories:
            assert cat not in _LEAN_SOFT_CATEGORIES


# ---------------------------------------------------------------------------
# (d) lybra audit log aggregation
# ---------------------------------------------------------------------------

class TestAuditLog:
    """AIPOS-F325 item 3: Unified audit log CLI."""

    def test_empty_records_returns_empty(self, separated_roots: dict) -> None:
        """Empty records directory returns empty list."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        entries = aggregate_audit_log(separated_roots["gov_root"])
        assert entries == []

    def test_aggregates_returns_records(self, separated_roots: dict) -> None:
        """Aggregates return records by task_id."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        # Create a mock return record
        returns_dir = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / "TEST-1"
        returns_dir.mkdir(parents=True)
        record_content = """---
record_type: return_record
task_id: TEST-1
returned_at: '2026-12-19T10:00:00Z'
commit_sha: abc123def456
verdict: pass
---
# Return record for TEST-1
"""
        (returns_dir / "return_TEST-1_20261219_100000_agent.md").write_text(record_content)

        entries = aggregate_audit_log(separated_roots["gov_root"])
        assert len(entries) == 1
        assert entries[0]["task_id"] == "TEST-1"
        assert len(entries[0]["records"]) == 1
        assert entries[0]["records"][0]["kind"] == "returns"

    def test_filter_by_task_id(self, separated_roots: dict) -> None:
        """--task-id filters to a single task."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        # Create records for two tasks
        for tid in ("TEST-1", "TEST-2"):
            d = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / tid
            d.mkdir(parents=True)
            (d / f"return_{tid}_20261219.md").write_text(
                f"---\nrecord_type: return_record\ntask_id: {tid}\nreturned_at: '2026-12-19T10:00:00Z'\n---\n# Record\n"
            )

        entries = aggregate_audit_log(separated_roots["gov_root"], task_id="TEST-1")
        assert len(entries) == 1
        assert entries[0]["task_id"] == "TEST-1"

    def test_with_warnings_filter(self, separated_roots: dict) -> None:
        """--with-warnings only shows tasks with gate_warnings."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        # Create a record with warnings
        d1 = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / "TEST-WARN"
        d1.mkdir(parents=True)
        (d1 / "return_TEST-WARN.md").write_text(
            "---\nrecord_type: return_record\ntask_id: TEST-WARN\n"
            "returned_at: '2026-12-19T10:00:00Z'\n"
            "gate_warnings:\n- 'soft format warning 1'\n---\n# Record\n"
        )

        # Create a record without warnings
        d2 = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / "TEST-OK"
        d2.mkdir(parents=True)
        (d2 / "return_TEST-OK.md").write_text(
            "---\nrecord_type: return_record\ntask_id: TEST-OK\n"
            "returned_at: '2026-12-19T10:00:00Z'\n---\n# Record\n"
        )

        entries = aggregate_audit_log(separated_roots["gov_root"], with_warnings=True)
        assert len(entries) == 1
        assert entries[0]["task_id"] == "TEST-WARN"
        assert entries[0]["has_warnings"] is True

    def test_since_filter(self, separated_roots: dict) -> None:
        """--since filters records by date."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        d = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / "TEST-1"
        d.mkdir(parents=True)
        (d / "return_TEST-1_old.md").write_text(
            "---\nrecord_type: return_record\ntask_id: TEST-1\nreturned_at: '2026-01-01T10:00:00Z'\n---\n# Old\n"
        )
        (d / "return_TEST-1_new.md").write_text(
            "---\nrecord_type: return_record\ntask_id: TEST-1\nreturned_at: '2026-12-19T10:00:00Z'\n---\n# New\n"
        )

        entries = aggregate_audit_log(separated_roots["gov_root"], since="2026-06-01")
        # Should only include the new record
        assert len(entries) == 1
        assert entries[0]["records"][0]["timestamp"] >= "2026-06-01"

    def test_json_output(self, separated_roots: dict) -> None:
        """--json produces valid JSON output."""
        from tools.aipos_cli.audit_log import aggregate_audit_log, render_audit_log_json

        d = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / "TEST-1"
        d.mkdir(parents=True)
        (d / "return_TEST-1.md").write_text(
            "---\nrecord_type: return_record\ntask_id: TEST-1\nreturned_at: '2026-12-19T10:00:00Z'\n"
            "commit_sha: abc123\n---\n# Record\n"
        )

        entries = aggregate_audit_log(separated_roots["gov_root"])
        json_output = render_audit_log_json(entries)
        parsed = json.loads(json_output)
        assert isinstance(parsed, list)
        assert len(parsed) == 1
        assert parsed[0]["task_id"] == "TEST-1"

    def test_pure_read_only(self, separated_roots: dict) -> None:
        """audit log is pure read-only - no files are created or modified."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        # Snapshot all files before
        all_files_before = set()
        for f in separated_roots["gov_root"].rglob("*"):
            if f.is_file():
                all_files_before.add(str(f))

        aggregate_audit_log(separated_roots["gov_root"])

        # Snapshot all files after
        all_files_after = set()
        for f in separated_roots["gov_root"].rglob("*"):
            if f.is_file():
                all_files_after.add(str(f))

        assert all_files_before == all_files_after, "audit log must be pure read-only"

    def test_limit_parameter(self, separated_roots: dict) -> None:
        """--limit restricts the number of tasks returned."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        # Create records for 5 tasks
        for i in range(5):
            tid = f"TEST-{i}"
            d = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / tid
            d.mkdir(parents=True)
            (d / f"return_{tid}.md").write_text(
                f"---\nrecord_type: return_record\ntask_id: {tid}\n"
                f"returned_at: '2026-12-{10+i:02d}T10:00:00Z'\n---\n# Record\n"
            )

        entries = aggregate_audit_log(separated_roots["gov_root"], limit=3)
        assert len(entries) == 3

    def test_multiple_record_kinds_aggregated(self, separated_roots: dict) -> None:
        """Records from returns, audit_verdicts, closures are all aggregated."""
        from tools.aipos_cli.audit_log import aggregate_audit_log

        # Create return record
        d1 = separated_roots["gov_root"] / "5_tasks" / "records" / "returns" / "TEST-1"
        d1.mkdir(parents=True)
        (d1 / "return_TEST-1.md").write_text(
            "---\nrecord_type: return_record\ntask_id: TEST-1\nreturned_at: '2026-12-19T10:00:00Z'\n---\n# Return\n"
        )

        # Create verdict record
        d2 = separated_roots["gov_root"] / "5_tasks" / "records" / "audit_verdicts" / "TEST-1"
        d2.mkdir(parents=True)
        (d2 / "verdict_TEST-1.md").write_text(
            "---\nrecord_type: audit_verdict\ntask_id: TEST-1\nverdict_at: '2026-12-19T11:00:00Z'\nverdict: PASS\n---\n# Verdict\n"
        )

        entries = aggregate_audit_log(separated_roots["gov_root"], task_id="TEST-1")
        assert len(entries) == 1
        assert len(entries[0]["records"]) == 2
        kinds = {r["kind"] for r in entries[0]["records"]}
        assert "returns" in kinds
        assert "audit_verdicts" in kinds
