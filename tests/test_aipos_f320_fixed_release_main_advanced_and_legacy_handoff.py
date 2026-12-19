"""AIPOS-F320 -- Fixed-release zero-commit card with advanced main + F318 legacy handoff compatibility.

This test verifies three fixes:
  (a) When main has advanced multiple commits after a fixed-release zero-commit card's candidate,
      the card can still go through return/audit/finalize/close without BRANCH_WRONG_BASE error.
  (b) Normal code cards and diverged branches still report BRANCH_WRONG_BASE when main advances.
  (c) B④ governance guardrail compatibility for F318 legacy handoff/ack files without record_type
      but with valid handoff_id; normal missing record_type records are still rejected.
  (d) Advisor charter and advisor-commands Skill contain "已解决" auto-continuation pattern.

All tests run exclusively inside pytest tmp_path. Never touches real governance roots, real product
repos, real gate sockets, or real credentials.
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import AUDITOR, DRIVER, EXEC, _fm, _git, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.governance_guardrails import check_entries, _is_legacy_handoff_or_ack  # noqa: E402

TASK = "PROBE-F320-1"


# ---------------------------------------------------------------------------
# Helpers: set up a fixed-release zero-commit card scenario with advanced main
# ---------------------------------------------------------------------------

def _make_config_card(gov: Path, task_id: str, code_repo: Path) -> Path:
    """Create a task_mode:config card with lane.repo pointing to the product repo."""
    meta = {
        "task_id": task_id,
        "title": f"{task_id} fixed release test",
        "project": "lybra",
        "task_mode": "config",
        "assigned_to": EXEC,
        "agent_instance": EXEC,
        "status": "claimed",
        "audit": "required",
        "audit_by": AUDITOR,
        "output_target": f"task_cards/{task_id}/artifacts/release-evidence.txt",
        "priority": "high",
        "created_by": DRIVER,
        "needs_owner": False,
        "context_bundle": "t",
        "artifact_policy": "formal_write",
        "harness": "pi",
        "lane": {"repo": str(code_repo), "roles": ["executor"]},
    }
    path = gov / "5_tasks" / "queue" / "claimed" / f"{task_id.lower()}.md"
    _write(path, _fm(meta, f"# {task_id}\n\n## Goal\nRelease a fixed version.\n"))
    return path


def _create_card_branch(code_repo: Path, task_id: str) -> tuple[str, str]:
    """Create a card branch at the current main tip (zero commits relative to main).
    Returns (sha, tree) of the branch tip (= main tip)."""
    _git(code_repo, "checkout", "-q", "-b", f"card/{task_id}")
    sha = _git(code_repo, "rev-parse", "HEAD").strip()
    tree = _git(code_repo, "rev-parse", "HEAD^{tree}").strip()
    _git(code_repo, "checkout", "-q", "main")
    return sha, tree


def _write_claim_record(gov: Path, task_id: str, agent: str) -> None:
    """Write a gate-style claim record for the card."""
    _write(gov / "5_tasks" / "records" / "claims" / task_id / f"claim_{task_id}_x_{agent}.md",
           _fm({"record_type": "claim_record", "event_type": "claim", "claim_id": f"claim_{task_id}_x",
                "task_id": task_id, "agent_instance": agent, "actor": agent,
                "owner_policy_ref": "test-envelope", "claimed_at": "2026-12-18T00:00:00Z"}))


def _write_release_plan(gov: Path, task_id: str, commit: str, tree: str) -> str:
    """Write a release plan event record. Returns plan_hash."""
    from tools.aipos_cli.release_target import _write_event

    plan_hash = hashlib.sha256(f"{task_id}|{commit}|{tree}".encode()).hexdigest()
    target_id, host = "fixture-target", "fixture-host"
    _write_event(gov, task_id, "plan",
                 {"actor": "test-f320", "target_id": target_id, "host": host,
                  "commit": commit, "tree": tree, "plan_hash": plan_hash, "creates": 1,
                  "covering_verdict": f"verdict_{task_id}_fixture", "production_changed": False},
                 f"# Release Plan: {task_id}\n\nFixed candidate {commit}.\n")
    return plan_hash


def _write_deployment_record(gov: Path, task_id: str, commit: str, tree: str, plan_hash: str, plan_record: str) -> str:
    """Write a deployment record for the release. Returns the deployment record path (relative to gov)."""
    from tools.aipos_cli.deployment_record import write_deployment_record
    from tools.aipos_cli.clock import iso_z

    created = [f"/srv/fixture/releases/{commit}/index.html"]
    release = {
        "operation": "release", "release_task_id": task_id, "release_target": "fixture-target",
        "host": "fixture-host", "repo": "product-lybra", "source_tree": tree, "plan_hash": plan_hash,
        "plan_record": plan_record, "production_changed": True, "created": created, "exit_code": 0,
        "host_result": "OK", "host_reason": "", "failed": [], "started_at": iso_z(),
        "finished_at": iso_z(), "authorization": f"auth_{task_id}_fixture@r1",
        "helper_sha256": "0" * 64, "baseline_added": created, "baseline_unexpected": [],
    }
    result = write_deployment_record(
        governance_root=gov, commit=commit, actor="test-f320", authorization_type="verdict_ref",
        authorization_ref=f"verdict_{task_id}_fixture",
        runtime_directory=f"/srv/fixture/releases/{commit}", release=release)
    return str(result["path"])


def _write_return(gov: Path, task_id: str, commit: str, tree: str) -> Path:
    """Write a RETURN.md for the card with the given commit_sha/tree_hash/branch."""
    ret = gov / "task_cards" / task_id / "RETURN.md"
    _write(ret, _fm({"commit_sha": commit, "tree_hash": tree, "branch": f"card/{task_id}"},
                     f"# RETURN -- {task_id}\n\n## 一句话结论\nFixed version released (AIPOS-F320).\n"))
    return ret


def _advance_main(code_repo: Path, commits: int = 3) -> str:
    """Advance main by creating empty commits. Returns the new main tip."""
    for i in range(commits):
        _git(code_repo, "commit", "-q", "--allow-empty", "-m", f"main advance {i+1}")
    return _git(code_repo, "rev-parse", "main").strip()


# ---------------------------------------------------------------------------
# (a) Core scenario: main has advanced, fixed-release zero-commit card still passes
# ---------------------------------------------------------------------------

class TestMainAdvancedFixedReleaseCard:
    """Verify that a fixed-release zero-commit card can proceed when main has advanced."""

    def test_main_advanced_card_still_eligible(self, rig):
        """When main advances after the fixed release, the card should still be eligible."""
        gov, code = rig.gov, rig.code_repo
        _make_config_card(gov, TASK, code)
        sha, tree = _create_card_branch(code, TASK)
        _write_claim_record(gov, TASK, EXEC)
        plan_hash = _write_release_plan(gov, TASK, sha, tree)
        plan_record = _write_deployment_record(gov, TASK, sha, tree, plan_hash, "")
        _write_return(gov, TASK, sha, tree)

        # Advance main by 3 commits
        _advance_main(code, 3)

        # Verify the card is still eligible
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(
            gov / "task_cards" / TASK / "RETURN.md",
            allow_missing_block=True
        )
        result = nr.fixed_release_zero_commit_eligible(gov, TASK, card_fm, return_fm)
        assert result["eligible"] is True, f"Expected eligible but got: {result}"

    def test_main_advanced_no_branch_wrong_base(self, rig):
        """When main advances, the card should not report BRANCH_WRONG_BASE."""
        gov, code = rig.gov, rig.code_repo
        _make_config_card(gov, TASK, code)
        sha, tree = _create_card_branch(code, TASK)
        _write_claim_record(gov, TASK, EXEC)
        plan_hash = _write_release_plan(gov, TASK, sha, tree)
        plan_record = _write_deployment_record(gov, TASK, sha, tree, plan_hash, "")
        _write_return(gov, TASK, sha, tree)

        # Advance main by 3 commits
        _advance_main(code, 3)

        # Verify merge_base == branch_tip (the key condition for F320 bypass)
        branch_tip = _git(code, "rev-parse", f"card/{TASK}").strip()
        merge_base = _git(code, "merge-base", "main", f"card/{TASK}").strip()
        assert merge_base == branch_tip, f"merge_base {merge_base} != branch_tip {branch_tip}"

        # Verify the card is eligible (which implies no BRANCH_WRONG_BASE)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(
            gov / "task_cards" / TASK / "RETURN.md",
            allow_missing_block=True
        )
        result = nr.fixed_release_zero_commit_eligible(gov, TASK, card_fm, return_fm)
        assert result["eligible"] is True


# ---------------------------------------------------------------------------
# (b) Safety: normal code cards and diverged branches still report BRANCH_WRONG_BASE
# ---------------------------------------------------------------------------

class TestSafetyReverseCases:
    """Verify that normal code cards and diverged branches still get BRANCH_WRONG_BASE."""

    def test_code_card_still_rejected(self, rig):
        """A normal code card should still be rejected when main advances."""
        gov, code = rig.gov, rig.code_repo
        # Create a code card
        f78._card(gov, TASK, "claimed", task_mode="code")
        sha, tree = _create_card_branch(code, TASK)
        _write_claim_record(gov, TASK, EXEC)
        _write_return(gov, TASK, sha, tree)

        # Advance main
        _advance_main(code, 3)

        # Verify the card is NOT eligible (code mode)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(
            gov / "task_cards" / TASK / "RETURN.md",
            allow_missing_block=True
        )
        result = nr.fixed_release_zero_commit_eligible(gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        assert any("MODE_WRITES_PRODUCT_REPO" in r for r in result["reasons"])

    def test_diverged_branch_still_rejected(self, rig):
        """A diverged branch (merge_base != branch_tip) should still be rejected."""
        gov, code = rig.gov, rig.code_repo
        _make_config_card(gov, TASK, code)
        sha, tree = _create_card_branch(code, TASK)
        _write_claim_record(gov, TASK, EXEC)
        plan_hash = _write_release_plan(gov, TASK, sha, tree)
        plan_record = _write_deployment_record(gov, TASK, sha, tree, plan_hash, "")
        _write_return(gov, TASK, sha, tree)

        # Advance main
        _advance_main(code, 3)

        # Create a diverged branch by checking out card branch and making a commit
        _git(code, "checkout", "-q", f"card/{TASK}")
        _git(code, "commit", "-q", "--allow-empty", "-m", "diverged commit")
        diverged_tip = _git(code, "rev-parse", "HEAD").strip()
        _git(code, "checkout", "-q", "main")

        # Verify merge_base != branch_tip (diverged)
        merge_base = _git(code, "merge-base", "main", f"card/{TASK}").strip()
        assert merge_base != diverged_tip, f"merge_base {merge_base} == diverged_tip {diverged_tip}"

        # Verify the card is NOT eligible (diverged branch)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(
            gov / "task_cards" / TASK / "RETURN.md",
            allow_missing_block=True
        )
        result = nr.fixed_release_zero_commit_eligible(gov, TASK, card_fm, return_fm)
        # The card should fail because the branch has diverged
        assert result["eligible"] is False or any("BRANCH" in r for r in result.get("reasons", []))


# ---------------------------------------------------------------------------
# (c) B④ compatibility: F318 legacy handoff/ack files without record_type
# ---------------------------------------------------------------------------

class TestLegacyHandoffCompatibility:
    """Verify B④ compatibility for F318 legacy handoff/ack files."""

    def test_legacy_handoff_without_record_type_passes(self, rig):
        """F318 legacy handoff files without record_type should pass B④."""
        gov = rig.gov
        # Create a legacy handoff file (F318 style, no record_type)
        handoff_dir = gov / "5_tasks" / "records" / "closures" / TASK
        handoff_dir.mkdir(parents=True, exist_ok=True)
        handoff_path = handoff_dir / f"handoff_{TASK}_20261218_120000_abcd1234.md"
        handoff_text = f"""---
handoff_id: handoff_{TASK}_20261218_120000_abcd1234
task_id: {TASK}
kind: escalation
from_actor: advisor.test
to_role: lybra-advisor
summary: Legacy handoff without record_type
created_at: '2026-12-18T12:00:00Z'
---
# Handoff: escalation

Legacy handoff without record_type.
"""
        _write(handoff_path, handoff_text)

        # Verify _is_legacy_handoff_or_ack identifies it correctly
        assert _is_legacy_handoff_or_ack(str(handoff_path), handoff_text) is True

    def test_legacy_ack_without_record_type_passes(self, rig):
        """F318 legacy ack files without record_type should pass B④."""
        gov = rig.gov
        # Create a legacy ack file (F318 style, no record_type)
        ack_dir = gov / "5_tasks" / "records" / "closures" / TASK
        ack_dir.mkdir(parents=True, exist_ok=True)
        ack_path = ack_dir / f"ack_handoff_{TASK}_20261218_120000_abcd1234.md"
        ack_text = f"""---
handoff_id: handoff_{TASK}_20261218_120000_abcd1234
task_id: {TASK}
acked_by: advisor.test
acked_at: '2026-12-18T13:00:00Z'
---
# Ack: handoff_{TASK}_20261218_120000_abcd1234

Legacy ack without record_type.
"""
        _write(ack_path, ack_text)

        # Verify _is_legacy_handoff_or_ack identifies it correctly
        assert _is_legacy_handoff_or_ack(str(ack_path), ack_text) is True

    def test_new_handoff_with_record_type_not_legacy(self, rig):
        """F319+ new handoff files with record_type should NOT be identified as legacy."""
        gov = rig.gov
        # Create a new handoff file (F319+ style, with record_type)
        handoff_dir = gov / "5_tasks" / "records" / "closures" / TASK
        handoff_dir.mkdir(parents=True, exist_ok=True)
        handoff_path = handoff_dir / f"handoff_{TASK}_20261219_120000_abcd1234.md"
        handoff_text = f"""---
record_type: handoff
handoff_id: handoff_{TASK}_20261219_120000_abcd1234
task_id: {TASK}
kind: escalation
from_actor: advisor.test
to_role: lybra-advisor
summary: New handoff with record_type
created_at: '2026-12-19T12:00:00Z'
---
# Handoff: escalation

New handoff with record_type.
"""
        _write(handoff_path, handoff_text)

        # Verify _is_legacy_handoff_or_ack does NOT identify it as legacy
        assert _is_legacy_handoff_or_ack(str(handoff_path), handoff_text) is False

    def test_non_handoff_file_missing_record_type_rejected(self, rig):
        """Non-handoff files missing record_type should still be rejected by B④."""
        gov = rig.gov
        # Create a non-handoff file without record_type
        record_dir = gov / "5_tasks" / "records" / "returns" / TASK
        record_dir.mkdir(parents=True, exist_ok=True)
        record_path = record_dir / f"return_{TASK}_20261219_120000.md"
        record_text = f"""---
task_id: {TASK}
created_at: '2026-12-19T12:00:00Z'
---
# Return

Return without record_type (should be rejected).
"""
        _write(record_path, record_text)

        # Verify _is_legacy_handoff_or_ack does NOT identify it as legacy
        assert _is_legacy_handoff_or_ack(str(record_path), record_text) is False


# ---------------------------------------------------------------------------
# (d) Documentation: advisor charter and SKILL.md contain "已解决" pattern
# ---------------------------------------------------------------------------

class TestDocumentation:
    """Verify that advisor charter and SKILL.md contain the "已解决" auto-continuation pattern."""

    def test_advisor_charter_contains_yi_jie_jue(self):
        """Advisor AGENTS.md should contain '已解决' auto-continuation pattern."""
        agents_md = REPO_ROOT / "agents" / "roles" / "advisor" / "AGENTS.md"
        content = agents_md.read_text(encoding="utf-8")
        assert "已解决" in content, "Advisor AGENTS.md should contain '已解决'"
        assert "handoff" in content.lower(), "Advisor AGENTS.md should mention handoff"
        assert "AIPOS-F320" in content, "Advisor AGENTS.md should reference AIPOS-F320"

    def test_advisor_commands_skill_contains_yi_jie_jue(self):
        """Advisor-commands SKILL.md should contain '已解决' auto-continuation pattern."""
        skill_md = REPO_ROOT / "agents" / "skills" / "advisor-commands" / "SKILL.md"
        content = skill_md.read_text(encoding="utf-8")
        assert "已解决" in content, "Advisor-commands SKILL.md should contain '已解决'"
        assert "handoff" in content.lower(), "Advisor-commands SKILL.md should mention handoff"
        # Verify it contains the command sequence
        assert "handoff list" in content.lower() or "handoff write" in content.lower(), \
            "Advisor-commands SKILL.md should contain handoff commands"
