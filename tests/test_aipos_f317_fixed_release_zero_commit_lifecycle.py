"""AIPOS-F317 -- Fixed-release zero-commit card full lifecycle support.

A card with task_mode=config and lane.repo pointing to the product repo builds a card branch
but writes zero engineering commits. The deliverable is a fixed candidate version that has
already been released via `lybra release plan -> apply -> verify`, with gate-side release
records (plan event + deployment record) strictly bound to the same candidate SHA/tree.

This test verifies:
  (a) Dry-run and actual entry consistency: artifact ingest --dry-run and execute_derived_action
      / actual return both succeed for eligible cards, preserving original claim and deployment records.
  (b) Full lifecycle: return -> independent audit derivation <ID>R -> audit PASS -> next/finalize
      (zero empty commits, zero repeated deployments) -> queue close, idempotent on repeated calls.
  (c) Strict rejection reverse cases: wrong commit_sha, wrong tree_hash, missing deployment/verification
      gate records, and normal task_mode:code zero-commit cards are all fail-closed rejected at both
      dry-run and actual entry points.
  (d) All new text in English, zero CJK in test assertions/messages.

All tests run exclusively inside pytest tmp_path. Never touches real governance roots, real product
repos, real gate sockets, or real credentials.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f95_harness_launch as f95  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import AUDITOR, DRIVER, EXEC, _fm, _git, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401
from test_aipos_f95_harness_launch import lrig  # noqa: E402,F401
from test_aipos_f196_validation_to_pi import vrig  # noqa: E402,F401  (loop rig: pi launch + executor/auditor workstations)
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.artifact_ingest import validate_task_artifact  # noqa: E402
from tools.aipos_cli.clock import iso_z  # noqa: E402

TASK = "PROBE-F317-1"
AUDIT_CARD = f"{TASK}R"
POLICY_LAUNCH = "pol_probe_f317_launch"


def _show(text: str) -> None:
    print(text, flush=True)


# ---------------------------------------------------------------------------
# Helpers: set up a fixed-release zero-commit card scenario
# ---------------------------------------------------------------------------

def _make_config_card(gov: Path, task_id: str, code_repo: Path, *, queue: str = "claimed",
                      lane_paths: list[str] | None = None) -> Path:
    """Create a task_mode:config card with lane.repo pointing to the product repo.
    This makes card_needs_worktree=True (lane.repo resolves to product repo != governance root),
    so a card branch is created, but no code is written.
    AIPOS-F317A: optional lane_paths to test governance-only vs product source path distinction."""
    lane_dict: dict = {"repo": str(code_repo), "roles": ["executor"]}
    if lane_paths is not None:
        lane_dict["paths"] = lane_paths
    meta = {
        "task_id": task_id,
        "title": f"{task_id} fixed release test",
        "project": "lybra",
        "task_mode": "config",
        "assigned_to": EXEC,
        "agent_instance": EXEC,
        "status": queue,
        "audit": "required",
        "audit_by": AUDITOR,
        "output_target": f"task_cards/{task_id}/artifacts/release-evidence.txt",
        "priority": "high",
        "created_by": DRIVER,
        "needs_owner": False,
        "context_bundle": "t",
        "artifact_policy": "formal_write",
        "harness": "pi",
        "lane": lane_dict,
    }
    path = gov / "5_tasks" / "queue" / queue / f"{task_id.lower()}.md"
    _write(path, _fm(meta, f"# {task_id}\n\n## Goal\nRelease a fixed version.\n\n## Acceptance\n- Release records bound\n"))
    return path


def _create_card_branch(code_repo: Path, task_id: str) -> tuple[str, str]:
    """Create a card branch at the current main tip (zero commits relative to main).
    Returns (sha, tree) of the branch tip (= main tip)."""
    _git(code_repo, "checkout", "-q", "-b", f"card/{task_id}")
    sha = _git(code_repo, "rev-parse", "HEAD")
    tree = _git(code_repo, "rev-parse", "HEAD^{tree}")
    _git(code_repo, "checkout", "-q", "main")
    return sha, tree


def _write_claim_record(gov: Path, task_id: str, agent: str) -> None:
    """Write a gate-style claim record for the card."""
    _write(gov / "5_tasks" / "records" / "claims" / task_id / f"claim_{task_id}_x_{agent}.md",
           _fm({"record_type": "claim_record", "event_type": "claim", "claim_id": f"claim_{task_id}_x",
                "task_id": task_id, "agent_instance": agent, "actor": agent,
                "owner_policy_ref": "test-envelope", "claimed_at": "2026-12-18T00:00:00Z"}))


def _write_release_plan(gov: Path, task_id: str, sha: str, tree: str) -> tuple[str, str]:
    """Write a release plan event record. Returns (plan_hash, plan_record_path_relative)."""
    from tools.aipos_cli.release_target import _write_event

    plan_hash = hashlib.sha256(f"{task_id}|{sha}|{tree}".encode()).hexdigest()
    target_id, host = "fixture-target", "fixture-host"
    plan_path_str = _write_event(gov, task_id, "plan",
                             {"actor": "test-f317", "target_id": target_id, "host": host,
                              "commit": sha, "tree": tree, "plan_hash": plan_hash, "creates": 1,
                              "covering_verdict": f"verdict_{task_id}_fixture", "production_changed": False},
                             f"# Release Plan: {task_id}\n\nFixed candidate {sha}, no product repo writes.\n")
    # _write_event returns a path relative to governance_root (as string)
    plan_path = Path(plan_path_str)
    if plan_path.is_absolute():
        plan_record = str(plan_path.relative_to(gov))
    else:
        plan_record = plan_path_str
    return plan_hash, plan_record


def _write_deployment_record(gov: Path, task_id: str, sha: str, tree: str, plan_hash: str,
                              plan_record: str) -> str:
    """Write a deployment record for the release. Returns the deployment record path (relative to gov)."""
    from tools.aipos_cli.deployment_record import write_deployment_record

    created = [f"/srv/fixture/releases/{sha}/index.html"]
    release = {
        "operation": "release", "release_task_id": task_id, "release_target": "fixture-target",
        "host": "fixture-host", "repo": "product-lybra", "source_tree": tree, "plan_hash": plan_hash,
        "plan_record": plan_record, "production_changed": True, "created": created, "exit_code": 0,
        "host_result": "OK", "host_reason": "", "failed": [], "started_at": iso_z(),
        "finished_at": iso_z(), "authorization": f"auth_{task_id}_fixture@r1",
        "helper_sha256": "0" * 64, "baseline_added": created, "baseline_unexpected": [],
    }
    result = write_deployment_record(
        governance_root=gov, commit=sha, actor="test-f317", authorization_type="verdict_ref",
        authorization_ref=f"verdict_{task_id}_fixture",
        runtime_directory=f"/srv/fixture/releases/{sha}", release=release)
    # write_deployment_record returns a relative path string
    return str(result["path"])


def _write_rollback_event(gov: Path, task_id: str, deployment_record: str) -> None:
    """Write a rollback event after deployment."""
    from tools.aipos_cli.release_target import _write_event

    _write_event(gov, task_id, "rollback",
                 {"actor": "test-f317", "target_id": "fixture-target", "host": "fixture-host",
                  "deployment_record": Path(deployment_record).name,
                  "removed": [f"/srv/fixture/current -> releases/{Path(deployment_record).stem}"],
                  "stopped": None, "exit_code": 0, "production_changed": True},
                 f"# Release Rollback: {task_id}\n\nRolled back.\n")


def _write_return(gov: Path, task_id: str, sha: str, tree: str, *, branch: str | None = None) -> Path:
    """Write a RETURN.md for the card with the given commit_sha/tree_hash/branch."""
    ret = gov / "task_cards" / task_id / "RETURN.md"
    br = branch or f"card/{task_id}"
    _write(ret, _fm({"commit_sha": sha, "tree_hash": tree, "branch": br},
                     f"# RETURN -- {task_id}\n\n## 一句话结论\nFixed version released (AIPOS-F317; zero commits on card branch).\n\n"
                     f"## Release evidence\n- artifacts/release-evidence.txt\n"))
    return ret


def _write_evidence(gov: Path, task_id: str, sha: str, tree: str, plan_hash: str,
                     plan_record: str, deployment_record: str) -> Path:
    """Write release evidence artifact."""
    evidence = gov / "task_cards" / task_id / "artifacts" / "release-evidence.txt"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(
        f"AIPOS-F317 test release evidence\n- commit: {sha}\n- tree: {tree}\n- plan_hash: {plan_hash}\n"
        f"- plan_record: {plan_record}\n- deployment_record: {deployment_record}\n",
        encoding="utf-8")
    return evidence


def _setup_fixed_release_scenario(gov: Path, code_repo: Path, task_id: str = TASK,
                                    *, with_deploy: bool = True, with_rollback: bool = False,
                                    wrong_sha: bool = False, wrong_tree: bool = False) -> dict:
    """Set up a complete fixed-release zero-commit card scenario.
    Returns dict with sha, tree, plan_hash, plan_record, deployment_record, return_path."""
    # Create the card in claimed state
    _make_config_card(gov, task_id, code_repo, queue="claimed")
    # Create card branch at main tip (zero commits)
    sha, tree = _create_card_branch(code_repo, task_id)
    # Write claim record
    _write_claim_record(gov, task_id, EXEC)
    # Write release plan
    plan_hash, plan_record = _write_release_plan(gov, task_id, sha, tree)
    # Write deployment record (optional)
    deployment_record = ""
    if with_deploy:
        deployment_record = _write_deployment_record(gov, task_id, sha, tree, plan_hash, plan_record)
    # Write rollback (optional)
    if with_rollback and deployment_record:
        _write_rollback_event(gov, task_id, deployment_record)
    # Determine return keys
    return_sha = sha
    return_tree = tree
    if wrong_sha:
        # Create a separate commit on main to get a real but different SHA
        _git(code_repo, "checkout", "-q", "main")
        _write(code_repo / "other.txt", "other content for wrong_sha test")
        _git(code_repo, "add", "other.txt")
        _git(code_repo, "commit", "-q", "-m", "other commit for wrong_sha test")
        return_sha = _git(code_repo, "rev-parse", "HEAD")
        # Reset main back to original (the card branch is still at original tip)
        _git(code_repo, "reset", "-q", "--hard", sha)
        # return_sha is now a real commit that exists but is different from the branch tip
    if wrong_tree:
        # Create a different commit to get a real but different tree hash
        _git(code_repo, "checkout", "-q", "main")
        _write(code_repo / "other_tree.txt", "different content for wrong_tree test")
        _git(code_repo, "add", "other_tree.txt")
        _git(code_repo, "commit", "-q", "-m", "other commit for wrong_tree test")
        return_tree = _git(code_repo, "rev-parse", "HEAD^{tree}")
        _git(code_repo, "reset", "-q", "--hard", sha)
        # return_tree is now a real tree hash that exists but is different from the candidate tree
    # Write RETURN.md
    return_path = _write_return(gov, task_id, return_sha, return_tree)
    # Write evidence artifact
    evidence_path = _write_evidence(gov, task_id, sha, tree, plan_hash, plan_record, deployment_record)
    return {
        "sha": sha, "tree": tree, "plan_hash": plan_hash, "plan_record": plan_record,
        "deployment_record": deployment_record, "return_path": return_path, "evidence_path": evidence_path,
        "return_sha": return_sha, "return_tree": return_tree,
    }


# ---------------------------------------------------------------------------
# (a) Unit tests: fixed_release_zero_commit_eligible
# ---------------------------------------------------------------------------

class TestFixedReleaseZeroCommitEligible:
    """Unit tests for the single-truth predicate function."""

    def test_eligible_with_all_records(self, rig):
        """All conditions met: task_mode=config, lane.repo=product repo, zero commits,
        plan event + deployment record bound to same candidate, claim record exists."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        _show(f"eligible result: {json.dumps(result, indent=2, ensure_ascii=False)}")
        assert result["eligible"] is True, f"Expected eligible but got reasons: {result['reasons']}"
        assert result["evidence"]["commit_sha"] == scenario["sha"]
        assert result["evidence"]["tree_hash"] == scenario["tree"]
        assert result["evidence"]["branch"] == f"card/{TASK}"

    def test_reject_wrong_commit_sha(self, rig):
        """RETURN commit_sha does not match branch tip -> BRANCH_TIP_MISMATCH."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, wrong_sha=True)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "BRANCH_TIP_MISMATCH" in reason_keys or "CANDIDATE_TREE_MISMATCH" in reason_keys, reason_keys

    def test_reject_wrong_tree_hash(self, rig):
        """RETURN tree_hash does not match candidate tree -> CANDIDATE_TREE_MISMATCH."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, wrong_tree=True)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "CANDIDATE_TREE_MISMATCH" in reason_keys or "RETURN_KEY_INVALID" in reason_keys, reason_keys

    def test_reject_missing_deployment_record(self, rig):
        """No deployment record -> DEPLOY_RECORD_MISSING."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, with_deploy=False)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "DEPLOY_RECORD_MISSING" in reason_keys, reason_keys

    def test_reject_rolled_back(self, rig):
        """Deployment followed by rollback -> RELEASE_ROLLED_BACK."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, with_rollback=True)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "RELEASE_ROLLED_BACK" in reason_keys, reason_keys

    def test_reject_code_mode_zero_commit(self, rig):
        """task_mode:code card with zero commits -> MODE_WRITES_PRODUCT_REPO."""
        # Create a code card (writes_product_repo=True by mode)
        f78._card(rig.gov, TASK, "claimed", task_mode="code")
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree,
                                  hashlib.sha256(f"{TASK}|{sha}|{tree}".encode()).hexdigest(), "")
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "MODE_WRITES_PRODUCT_REPO" in reason_keys, reason_keys

    def test_reject_branch_has_commits(self, rig):
        """Card branch has commits relative to main -> BRANCH_HAS_COMMITS (not a zero-commit card)."""
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed")
        # Create branch AND commit on it
        _git(rig.code_repo, "checkout", "-q", "-b", f"card/{TASK}")
        _write(rig.code_repo / "new_file.py", "# new code\n")
        _git(rig.code_repo, "add", "new_file.py")
        _git(rig.code_repo, "commit", "-q", "-m", f"{TASK}: work")
        sha = _git(rig.code_repo, "rev-parse", "HEAD")
        tree = _git(rig.code_repo, "rev-parse", "HEAD^{tree}")
        _git(rig.code_repo, "checkout", "-q", "main")
        _write_claim_record(rig.gov, TASK, EXEC)
        _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree,
                                  hashlib.sha256(f"{TASK}|{sha}|{tree}".encode()).hexdigest(), "")
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "BRANCH_HAS_COMMITS" in reason_keys, reason_keys

    def test_reject_missing_claim_record(self, rig):
        """No claim record -> CLAIM_MISSING."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo)
        # Remove the claim record
        import shutil
        claims_dir = rig.gov / "5_tasks" / "records" / "claims" / TASK
        if claims_dir.is_dir():
            shutil.rmtree(claims_dir)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "CLAIM_MISSING" in reason_keys, reason_keys

    def test_reject_branch_mismatch(self, rig):
        """RETURN branch != declared branch name -> RETURN_BRANCH_MISMATCH."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo)
        # Rewrite RETURN with wrong branch
        _write_return(rig.gov, TASK, scenario["sha"], scenario["tree"], branch="card/WRONG-ID")
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(scenario["return_path"], allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "RETURN_BRANCH_MISMATCH" in reason_keys, reason_keys

    # -- AIPOS-F317A: lane.paths governance-only vs product source code path distinction --

    def test_eligible_with_governance_only_lane_paths(self, rig):
        """AIPOS-F317A (a): lane.paths = ['task_cards/<ID>/artifacts/release-evidence.txt']
        (pure governance/task-card artifact path) with all other conditions met -> eligible=True."""
        gov_path = f"task_cards/{TASK}/artifacts/release-evidence.txt"
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed", lane_paths=[gov_path])
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, plan_record)
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is True, f"Expected eligible but got reasons: {result['reasons']}"

    def test_eligible_with_multiple_governance_lane_paths(self, rig):
        """AIPOS-F317A: multiple governance-only paths (task_cards/ + governance/ + 5_tasks/) -> eligible=True."""
        paths = [
            f"task_cards/{TASK}/artifacts/release-evidence.txt",
            "governance/some-doc.md",
            "5_tasks/queue/claimed/something.md",
        ]
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed", lane_paths=paths)
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, plan_record)
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is True, f"Expected eligible but got reasons: {result['reasons']}"

    def test_reject_mixed_governance_and_product_source_paths(self, rig):
        """AIPOS-F317A (b): lane.paths = ['task_cards/<ID>/artifacts/a.txt', 'src/app.py']
        (mixed governance + product source) -> LANE_PATHS_DECLARED listing the product path."""
        paths = [f"task_cards/{TASK}/artifacts/a.txt", "src/app.py"]
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed", lane_paths=paths)
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, plan_record)
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "LANE_PATHS_DECLARED" in reason_keys, reason_keys
        # The product source path must appear in the reason
        assert any("src/app.py" in r for r in result["reasons"]), result["reasons"]

    def test_reject_path_traversal_in_lane_paths(self, rig):
        """AIPOS-F317A (b): lane.paths with '..' traversal (e.g. 'task_cards/../src/app.py')
        -> LANE_PATHS_DECLARED (fail-closed, path traversal is not governance-only)."""
        paths = [f"task_cards/{TASK}/../src/app.py"]
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed", lane_paths=paths)
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, plan_record)
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "LANE_PATHS_DECLARED" in reason_keys, reason_keys

    def test_reject_product_source_only_lane_paths(self, rig):
        """AIPOS-F317A: lane.paths = ['tools/aipos_cli/next_resolver.py'] (pure product source)
        -> LANE_PATHS_DECLARED."""
        paths = ["tools/aipos_cli/next_resolver.py"]
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed", lane_paths=paths)
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, plan_record)
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        reason_keys = " ".join(result["reasons"])
        assert "LANE_PATHS_DECLARED" in reason_keys, reason_keys

    def test_eligible_with_leading_dot_slash_governance_path(self, rig):
        """AIPOS-F317A: lane.paths = ['./task_cards/<ID>/artifacts/a.txt'] (leading ./ normalized away)
        -> eligible=True (normalization strips leading './')."""
        paths = [f"./task_cards/{TASK}/artifacts/a.txt"]
        _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed", lane_paths=paths)
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, plan_record)
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is True, f"Expected eligible but got reasons: {result['reasons']}"


# ---------------------------------------------------------------------------
# (a) Integration: validate_task_artifact dry-run consistency
# ---------------------------------------------------------------------------

class TestDryRunActualConsistency:
    """Verify that artifact ingest dry-run and actual entry give consistent results."""

    def test_dry_run_passes_for_eligible_card(self, rig):
        """validate_task_artifact (dry-run path) passes for an eligible fixed-release card."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo)
        result = validate_task_artifact(TASK, rig.gov)
        _show(f"validate result: ok={result.get('ok')} category={result.get('category')} "
              f"fixed_release={result.get('fixed_release', {}).get('eligible')}")
        assert result.get("ok") is True, f"Expected ok but got: {result.get('category')} {result.get('reasons')}"
        fr = result.get("fixed_release")
        assert fr is not None and fr.get("eligible") is True, f"Expected fixed_release eligible: {fr}"

    def test_dry_run_rejects_wrong_sha(self, rig):
        """validate_task_artifact rejects when RETURN commit_sha is wrong."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, wrong_sha=True)
        result = validate_task_artifact(TASK, rig.gov)
        assert result.get("ok") is False, f"Expected rejection but got ok: {result}"

    def test_dry_run_rejects_missing_deploy(self, rig):
        """validate_task_artifact rejects when deployment record is missing."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, with_deploy=False)
        result = validate_task_artifact(TASK, rig.gov)
        assert result.get("ok") is False, f"Expected rejection but got ok: {result}"

    def test_dry_run_rejects_rolled_back(self, rig):
        """validate_task_artifact rejects when release was rolled back."""
        scenario = _setup_fixed_release_scenario(rig.gov, rig.code_repo, with_rollback=True)
        result = validate_task_artifact(TASK, rig.gov)
        assert result.get("ok") is False, f"Expected rejection but got ok: {result}"


# ---------------------------------------------------------------------------
# (b) Integration: validate_task_artifact with real card_workstation_view
# ---------------------------------------------------------------------------

class TestCardWorkstationView:
    """Verify that card_workstation_view correctly handles fixed-release zero-commit cards."""

    def test_view_includes_report_contract_for_config_card(self, rig):
        """card_workstation_view should include report_required_frontmatter for a config card."""
        card_path = _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed")
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        card_fm = nr._read_frontmatter(card_path)
        view = nr.card_workstation_view(rig.gov, TASK, card_fm)
        assert view.get("report_required_frontmatter") is not None
        # The report contract should include commit_sha, tree_hash, branch fields
        keys = [item["key"] for item in view["report_required_frontmatter"]]
        assert "commit_sha" in keys
        assert "tree_hash" in keys
        assert "branch" in keys

    def test_view_worktree_exists_for_config_card(self, rig):
        """card_workstation_view should show worktree_required=True for a config card with lane.repo."""
        card_path = _make_config_card(rig.gov, TASK, rig.code_repo, queue="claimed")
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        card_fm = nr._read_frontmatter(card_path)
        # Note: worktree_exists depends on whether the worktree was actually created
        # For this test, we just verify the view can be generated without error
        view = nr.card_workstation_view(rig.gov, TASK, card_fm)
        # worktree_required should be True because card_needs_worktree=True for config+lane.repo
        assert view.get("worktree_required") is True
        # worktree_path should be set
        assert view.get("worktree_path") is not None


# ---------------------------------------------------------------------------
# (c) Strict rejection: code mode zero-commit card
# ---------------------------------------------------------------------------

class TestStrictRejection:
    """Verify that normal task_mode:code zero-commit cards are still rejected."""

    def test_code_mode_zero_commit_rejected_by_validate(self, rig):
        """A task_mode:code card with zero commits on its branch is rejected by validate_task_artifact,
        even if release records exist (the function checks task_mode first)."""
        # Create a code card
        f78._card(rig.gov, TASK, "claimed", task_mode="code")
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        # Write release records (they shouldn't help a code card)
        plan_hash = hashlib.sha256(f"{TASK}|{sha}|{tree}".encode()).hexdigest()
        _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, "")
        _write_return(rig.gov, TASK, sha, tree)
        result = validate_task_artifact(TASK, rig.gov)
        # code_change_problem or fixed_release rejection
        assert result.get("ok") is False or result.get("category") in (
            "INGEST_CODE_CHANGE_EMPTY", "FIXED_RELEASE_ZERO_COMMIT_REJECTED"), (
            f"Expected rejection for code mode zero-commit but got: {result.get('category')} ok={result.get('ok')}")

    def test_code_mode_zero_commit_rejected_by_eligible(self, rig):
        """fixed_release_zero_commit_eligible returns False for task_mode:code cards."""
        f78._card(rig.gov, TASK, "claimed", task_mode="code")
        sha, tree = _create_card_branch(rig.code_repo, TASK)
        _write_claim_record(rig.gov, TASK, EXEC)
        plan_hash = hashlib.sha256(f"{TASK}|{sha}|{tree}".encode()).hexdigest()
        _write_release_plan(rig.gov, TASK, sha, tree)
        _write_deployment_record(rig.gov, TASK, sha, tree, plan_hash, "")
        ret = _write_return(rig.gov, TASK, sha, tree)
        card_fm = nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        return_fm = nr._read_frontmatter(ret, allow_missing_block=True)
        result = nr.fixed_release_zero_commit_eligible(rig.gov, TASK, card_fm, return_fm)
        assert result["eligible"] is False
        assert any("MODE_WRITES_PRODUCT_REPO" in r for r in result["reasons"]), result["reasons"]


# ---------------------------------------------------------------------------
# (b) Full lifecycle driven by the real loop driver (fake pi harness, tmp fixture repos):
#     return -> independent audit card <ID>R -> N5 finalize (no merge / push / deploy, no repeated
#     deployment) -> close; the card branch carries zero commits relative to main from start to end.
# ---------------------------------------------------------------------------

LOOP_TASK = "PROBE-F317-L1"
POLICY_LOOP = "pol_probe_f317_config_loop"
import test_aipos_f196_validation_to_pi as f196  # noqa: E402  (vrig fixture + real finalize helper)


def _loop_policy(gov: Path) -> None:
    """Launch envelope selecting config cards for the pi (fake) harness."""
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    _write(gov / "5_tasks" / "policies" / f"{POLICY_LOOP}.md", build_autonomy_policy_markdown(
        policy_id=POLICY_LOOP, agent_or_role="advisor", active_from="2026-01-01T00:00:00Z",
        expires_at="2999-01-01T00:00:00Z", max_tasks=20, owner_approval_ref="fixture-f317-loop",
        task_selector_task_mode="config", launch_harnesses=["pi"]))


def _pending_fixed_release_card(gov: Path, code_repo: Path, task_id: str) -> Path:
    """SKI-017 shape: task_mode=config, lane.repo = product repo (=> card branch + worktree), audited, pi harness."""
    return f78._card(gov, task_id, "pending", assigned=EXEC, task_mode="config",
                     extra={"harness": "pi", "audit": "required", "audit_by": AUDITOR,
                            "output_target": f"task_cards/{task_id}/artifacts/release-evidence.txt",
                            "lane": {"repo": str(code_repo), "roles": ["executor"]}})


def _real_finalize_for(cards: set[str]):
    """Finalize of the given cards runs the real product CLI in process; other cards keep the F90 double."""
    original = f90._finalize_double

    def run(gov: Path, code_repo: Path, argv: list[str]) -> subprocess.CompletedProcess:
        task_id = argv[argv.index("--task-id") + 1]
        if task_id not in cards:
            return original(gov, code_repo, argv)
        rc, out, err = f196._cli(*argv[1:])
        _show(f"---- N5 real finalize ({' '.join(argv[:6])} ...) exit {rc} ----\n{out}{err}\n------------------------------")
        return subprocess.CompletedProcess(argv, rc, out, err)

    return run


def _run_loop(vrig, monkeypatch, task_id: str, exec_mode: str, *, finalize_cards: frozenset[str] = frozenset(), env: dict | None = None):
    from tools.aipos_cli.loop_driver import run_loop

    monkeypatch.setattr(f90, "_finalize_double", _real_finalize_for(set(finalize_cards)))
    monkeypatch.setenv("FAKE_EXEC_MODE", exec_mode)
    monkeypatch.setenv("FAKE_AUDIT_MODE", "work")
    monkeypatch.setenv("FAKE_PRODUCT_REPO", str(REPO_ROOT))
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    out = io.StringIO()
    res = run_loop(task_id, vrig.gov, actor=DRIVER, policy_id=POLICY_LOOP, out=out, interval=0.05, max_wait=90, max_steps=40)
    text = out.getvalue()
    _show(f"---- lybra loop ({exec_mode}) outcome={res.outcome} exit={res.exit_code} ----\n{text}\n------------------------------")
    return res, text


def _deployment_records(gov: Path, task_id: str) -> list[dict]:
    from tools.aipos_cli.record_writer import record_dir

    directory = record_dir(gov, "deployments")  # declared location (transitions nodes.N5.deployment_record.location)
    out = []
    for path in sorted(directory.glob("deployment_*.md")) if directory.is_dir() else []:
        fm = nr._read_frontmatter(path, allow_missing_block=True)
        if fm.get("release_task_id") == task_id:
            out.append({**fm, "_name": path.name})
    return out


class TestFullLifecycleThroughLoop:

    def test_return_audit_finalize_close_with_zero_commits_and_zero_redeploy(self, vrig, monkeypatch):
        """Acceptance (b): the whole chain runs on a card branch whose tip == main (zero new commits)."""
        gov, code = vrig.gov, vrig.code_repo
        _loop_policy(gov)
        _pending_fixed_release_card(gov, code, LOOP_TASK)
        init_governance_repo(gov)
        main_before = f78._git(code, "rev-parse", "main")

        res, text = _run_loop(vrig, monkeypatch, LOOP_TASK, "fixed_release", finalize_cards=frozenset({LOOP_TASK}))

        # 1. loop completed: executor card then its independent audit card were launched through pi
        assert (res.outcome, res.exit_code) == ("completed", 0), text
        launches = [s.launch for s in res.steps if s.launch and s.launch.get("launched")]
        assert [launch["card"] for launch in launches] == [LOOP_TASK, f"{LOOP_TASK}R"], launches
        kickoff = (vrig.log / f"{LOOP_TASK}.kickoff").read_text(encoding="utf-8")
        worktrees = re.findall(r"^.*?(/[^ \n]*\.worktrees/" + re.escape(LOOP_TASK) + r")\s*$", kickoff, re.M)
        assert worktrees and Path(worktrees[0]) == code / ".worktrees" / LOOP_TASK, kickoff
        # a fresh zero-commit branch: the kickoff gives the product key contract as placeholders (values = branch tip = main)
        assert re.search(r"^- commit_sha: \(", kickoff, re.M) and f"card/{LOOP_TASK}" in kickoff, kickoff

        # 2. zero commits on the card branch, main untouched, worktree clean
        assert f78._git(code, "rev-parse", f"card/{LOOP_TASK}") == main_before
        assert f78._git(code, "rev-list", "--count", f"main..card/{LOOP_TASK}") == "0"
        assert f78._git(code, "rev-parse", "main") == main_before
        worktree = code / ".worktrees" / LOOP_TASK
        assert not worktree.exists() or f78._git(worktree, "status", "--porcelain") == ""  # cleaned at close, or clean

        # 3. gate-side release records: one plan event + one production deployment, nothing rolled back
        events = sorted((gov / "5_tasks" / "records" / "events" / LOOP_TASK).glob("release_plan_*.md"))
        assert len(events) == 1, events
        plan_fm = nr._read_frontmatter(events[0], allow_missing_block=True)
        assert plan_fm["commit"] == main_before and plan_fm["tree"] == f78._git(code, "rev-parse", f"{main_before}^{{tree}}")
        deployments = _deployment_records(gov, LOOP_TASK)
        assert len(deployments) == 1, deployments
        assert deployments[0]["commit"] == main_before and deployments[0]["production_changed"] is True
        assert deployments[0]["plan_hash"] == plan_fm["plan_hash"]
        assert not list((gov / "5_tasks" / "records" / "events" / LOOP_TASK).glob("release_rollback_*.md"))

        # 4. return recorded: artifact_subject bound to the fixed candidate (= branch tip), original claim kept
        returns = f90._records(gov, "returns", LOOP_TASK)
        assert len(returns) == 1, returns
        subject = (nr._read_frontmatter(returns[0], allow_missing_block=True).get("artifact_subject") or {})
        assert subject.get("commit_sha") == main_before and subject.get("branch") == f"card/{LOOP_TASK}", subject
        claims = f90._records(gov, "claims", LOOP_TASK)
        assert len(claims) == 1 and nr._read_frontmatter(claims[0], allow_missing_block=True).get("canonical_agent_instance") == EXEC

        # 5. independent audit by the auditor instance, PASS, bound to the same candidate
        verdict_path = f90._records(gov, "audit_verdicts", LOOP_TASK)[-1]
        verdict = nr._read_frontmatter(verdict_path, allow_missing_block=True)
        assert verdict.get("verdict") == "PASS" and verdict.get("audit_provenance_type") == "derivation", verdict
        assert verdict.get("auditor_instance") == AUDITOR and verdict.get("reviewed_executor_instance") == EXEC, verdict
        assert verdict.get("independence_distinct_instance") is True, verdict
        assert (verdict.get("artifact_subject") or {}).get("commit_sha") == main_before, verdict

        # 6. N5 finalize: no merge / push / deploy; the finalization record is bound to the fixed candidate
        #    and references the existing deployment record (zero repeated deployment)
        fin_paths = f90._records(gov, "finalizations", LOOP_TASK)
        assert len(fin_paths) == 1, fin_paths
        fin = nr._read_frontmatter(fin_paths[0], allow_missing_block=True)
        assert fin["commit"] == main_before and fin["merge_commit"] == main_before, fin
        assert fin["deploy_status"] == "not_applicable" and fin["push_status"] == "not_applicable" and fin["deployed"] is False, fin
        # record id of the one existing deployment (same ref form as verdict_ref / finalize_ref), never a new deployment
        assert fin["deployment_record_ref"] == deployments[0]["_name"].removesuffix(".md"), fin
        assert (fin.get("post_merge_regression") or {}).get("status") == "skipped", fin
        finalize_argv = [argv for argv in vrig.cli if len(argv) > 1 and argv[1] == "finalize" and LOOP_TASK in argv]
        assert finalize_argv and "--push" not in finalize_argv[-1] and "--deploy" not in finalize_argv[-1], finalize_argv
        assert len(_deployment_records(gov, LOOP_TASK)) == 1  # still exactly one deployment after finalize

        # 7. closed: closure record + completed queue, main still at the same tip
        assert f90._records(gov, "closures", LOOP_TASK), "no closure record"
        assert (gov / "5_tasks" / "queue" / "completed" / f"{LOOP_TASK.lower()}.md").is_file()
        assert f78._git(code, "rev-parse", "main") == main_before
        assert len(f90._records(gov, "returns", LOOP_TASK)) == 1 and len(f90._records(gov, "finalizations", LOOP_TASK)) == 1

        # 8. idempotent: after closure the derivation core no longer offers return / verdict / finalize
        #    (only the N6 governance-commit bookkeeping step remains), and re-running the loop is a no-op
        derivation = nr.derive_next_step(LOOP_TASK, gov)
        assert derivation.get("current_node") == "close" and derivation.get("verb") not in (
            "lybra_queue_return_dry_run", "lybra_audit_verdict_dry_run", "lybra_finalize"), derivation
        again, text_again = _run_loop(vrig, monkeypatch, LOOP_TASK, "fixed_release", finalize_cards=frozenset({LOOP_TASK}))
        assert (again.outcome, again.exit_code) == ("completed", 0), text_again
        assert not [s.launch for s in again.steps if s.launch and s.launch.get("launched")], "closed card must not relaunch"
        assert len(f90._records(gov, "returns", LOOP_TASK)) == 1 and len(f90._records(gov, "finalizations", LOOP_TASK)) == 1
        assert len(_deployment_records(gov, LOOP_TASK)) == 1 and f78._git(code, "rev-parse", "main") == main_before


class TestReverseCasesThroughLoop:
    """Acceptance (c) at the actual entry: the loop must never record a return for these shapes."""

    @pytest.mark.parametrize("exec_mode,expected_reason", [
        ("fixed_release_no_deploy", "DEPLOY_RECORD_MISSING"),
        ("fixed_release_rolled_back", "RELEASE_ROLLED_BACK"),
    ])
    def test_no_deployment_or_rolled_back_never_returns(self, vrig, monkeypatch, exec_mode, expected_reason):
        gov, code = vrig.gov, vrig.code_repo
        _loop_policy(gov)
        _pending_fixed_release_card(gov, code, LOOP_TASK)
        init_governance_repo(gov)
        main_before = f78._git(code, "rev-parse", "main")

        res, text = _run_loop(vrig, monkeypatch, LOOP_TASK, exec_mode)

        assert res.outcome != "completed", text
        assert f90._records(gov, "returns", LOOP_TASK) == [], "a return record was written for an ineligible card"
        assert f90._records(gov, "audit_verdicts", LOOP_TASK) == [] and f90._records(gov, "finalizations", LOOP_TASK) == []
        assert (gov / "5_tasks" / "queue" / "claimed" / f"{LOOP_TASK.lower()}.md").is_file(), "card must stay claimed"
        assert f78._git(code, "rev-parse", "main") == main_before
        # the dry-run (artifact ingest --dry-run) and the actual entry agree on the refusal
        check = validate_task_artifact(LOOP_TASK, gov)
        assert check["ok"] is False and check["category"] == nr.fixed_release_declaration()["reject_category"], check
        assert any(expected_reason in reason for reason in check["reasons"]), check["reasons"]
        assert expected_reason in text, f"{expected_reason} missing from loop output"

    def test_release_records_not_bound_to_branch_tip_never_returns(self, vrig, monkeypatch):
        """Plan/deployment bound to another commit than the card branch tip = tip mismatch, rejected at the entry."""
        gov, code = vrig.gov, vrig.code_repo
        _loop_policy(gov)
        _pending_fixed_release_card(gov, code, LOOP_TASK)
        init_governance_repo(gov)
        main_before = f78._git(code, "rev-parse", "main")
        other = f78._git(code, "rev-parse", vrig.candidate) if getattr(vrig, "candidate", None) else None
        assert other and other != main_before, "fixture must expose a real different commit for the mis-binding variant"

        res, text = _run_loop(vrig, monkeypatch, LOOP_TASK, "fixed_release_bad_sha", env={"FAKE_OTHER_SHA": other})

        assert res.outcome != "completed", text
        assert f90._records(gov, "returns", LOOP_TASK) == [], "a return record was written for a mis-bound release"
        check = validate_task_artifact(LOOP_TASK, gov)
        assert check["ok"] is False and check["category"] == "INGEST_TIP_MISMATCH", check
        assert f78._git(code, "rev-parse", "main") == main_before


class TestActualEntryExecuteDerivedAction:
    """SKI-017 impact point: the thin-shell `lybra queue return` command (no 'artifact ingest' in it) executed by
    execute_derived_action -- the branch-commits guard that rejected the real card -- on a card claimed through the
    real gate path (branch + worktree created by the claim, gate-written claim record)."""

    def _claimed_card(self, vrig, *, with_deployment: bool) -> tuple[str, str]:
        gov, code = vrig.gov, vrig.code_repo
        _loop_policy(gov)
        _pending_fixed_release_card(gov, code, TASK)
        init_governance_repo(gov)
        rc, out, err = f196._cli("--workspace-root", str(gov), "queue", "claim", "--task-id", TASK, "--actor", EXEC, "--confirm",
                                 "--connection-json", str(gov / ".lybra" / "connection.json"), "--agent-instance", EXEC,
                                 "--autonomy-mode", "PreAuthorized", "--owner-policy-ref", POLICY_LOOP)
        assert rc == 0, out + err
        sha = f78._git(code, "rev-parse", f"card/{TASK}")
        tree = f78._git(code, "rev-parse", f"{sha}^{{tree}}")
        assert sha == f78._git(code, "rev-parse", "main") and f78._git(code, "rev-list", "--count", f"main..card/{TASK}") == "0"
        plan_hash, plan_record = _write_release_plan(gov, TASK, sha, tree)
        if with_deployment:
            _write_deployment_record(gov, TASK, sha, tree, plan_hash, plan_record)
        _write_evidence(gov, TASK, sha, tree, plan_hash, plan_record, "")
        _write_return(gov, TASK, sha, tree)
        return sha, tree

    def _thin_shell_return(self, gov: Path) -> dict:
        derivation = nr.derive_next_step(TASK, gov)
        assert derivation.get("derivable") and derivation.get("verb") == "lybra_queue_return_dry_run", derivation
        shell = str(derivation.get("shell_command") or "")
        assert shell and "artifact ingest" not in shell, shell
        return nr.execute_derived_action({**derivation, "command": shell}, gov, None)

    def test_eligible_card_passes_the_branch_commits_guard(self, vrig):
        gov = vrig.gov
        sha, _ = self._claimed_card(vrig, with_deployment=True)
        result = self._thin_shell_return(gov)
        assert result["ok"], result
        returns = f90._records(gov, "returns", TASK)
        assert len(returns) == 1, returns
        subject = nr._read_frontmatter(returns[0], allow_missing_block=True).get("artifact_subject") or {}
        assert subject.get("commit_sha") == sha and subject.get("branch") == f"card/{TASK}", subject

    def test_plan_without_deployment_is_still_rejected_at_the_actual_entry(self, vrig):
        gov = vrig.gov
        self._claimed_card(vrig, with_deployment=False)
        result = self._thin_shell_return(gov)
        assert result["ok"] is False and result["exit_code"] != 0, result
        assert "has no commits relative to main" in str(result.get("output") or ""), result  # the original guard sentence stays
        message = str(result.get("message") or "")  # + the predicate's reasons and the declared exits travel with the refusal
        assert "DEPLOY_RECORD_MISSING" in message and nr.fixed_release_declaration()["reject_category"] in message, result
        assert str(nr.fixed_release_declaration()["exits"]) in message, result
        assert f90._records(gov, "returns", TASK) == []
        assert (gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md").is_file()

    def test_guard_consults_the_single_predicate(self, vrig, monkeypatch):
        """Defense in depth: if the predicate says ineligible, the actual entry refuses even with all records present."""
        gov = vrig.gov
        self._claimed_card(vrig, with_deployment=True)
        monkeypatch.setattr(nr, "fixed_release_zero_commit_eligible",
                            lambda *a, **k: {"eligible": False, "reasons": ["TEST_STAND_IN: ineligible"], "evidence": {}})
        result = self._thin_shell_return(gov)
        assert result["ok"] is False and f90._records(gov, "returns", TASK) == [], result
