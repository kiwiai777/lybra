"""AIPOS-F321 -- Fixed-release finalize with separated governance root and product repo.

Verifies that _finalize_fixed_release correctly passes governance_root (not workspace_root)
to _card_repo_root, so that multi-repo projects with separated governance root and product
repo can finalize fixed-release zero-commit cards without LANE_REPO_UNDECLARED errors.

Test scenarios:
  (a) dry_run=True: PASS verdict, no LANE_REPO_UNDECLARED, no finalization file written.
  (b) dry_run=False: PASS verdict, zero merge/push/deploy, product repo main HEAD unchanged,
      finalization record bound to fixed candidate C0.
  (c) queue close after finalize: normal closure.
  (d) fail-closed: wrong --workspace-root or undeclared lane.repo is strictly rejected.

All tests run exclusively inside pytest tmp_path. Never touches real governance roots,
real product repos, real gate sockets, or real credentials.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
from test_aipos_f78_engine_agnostic import AUDITOR, DRIVER, EXEC, _fm, _git, _write  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.clock import iso_z  # noqa: E402

TASK = "PROBE-F321-1"


# ---------------------------------------------------------------------------
# Helpers: separated governance root + product repo fixture
# ---------------------------------------------------------------------------

def _init_gov_with_repos(tmp_path: Path, product_repo: Path) -> Path:
    """Create a governance root with repos declaration pointing to a separate product repo.

    The governance root contains project.json with repos: {default: 'app', items: {app: <product_repo>}}.
    The product repo does NOT contain project.json (it's a pure code repo).
    """
    gov = tmp_path / "gov"
    for sub in ("pending", "claimed", "completed", "blocked", "withdrawn"):
        (gov / "5_tasks" / "queue" / sub).mkdir(parents=True)
    for sub in ("claims", "returns", "audit_dispatches", "audit_verdicts", "finalizations", "closures", "events", "owner_decisions"):
        (gov / "5_tasks" / "records" / sub).mkdir(parents=True)
    (gov / "5_tasks" / "policies").mkdir(parents=True)
    (gov / "task_cards").mkdir(parents=True)
    (gov / ".lybra").mkdir(parents=True)
    # project.json with repos declaration (multi-repo project)
    decl = {
        "project": "lybra",
        "code_repo": str(product_repo),
        "config_version": 1,
        "repos": {
            "default": "app",
            "items": {"app": str(product_repo)},
        },
    }
    _write(gov / "project.json", json.dumps(decl))
    _write(gov / ".lybra" / "role", json.dumps({"role": "advisor", "instance": DRIVER}))
    return gov


def _init_product_repo(tmp_path: Path) -> Path:
    """Create a product repo WITHOUT project.json (pure code repo)."""
    repo = tmp_path / "product"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _write(repo / "README.md", "# product\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _make_config_card(gov: Path, task_id: str, lane_repo_name: str = "app", *, queue: str = "claimed") -> Path:
    """Create a task_mode:config card with lane.repo pointing to a named repo."""
    meta = {
        "task_id": task_id,
        "title": f"{task_id} fixed release separated repos test",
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
        "lane": {"repo": lane_repo_name, "roles": ["executor"]},
        "claim_id": f"claim_{task_id}_20261219_{EXEC}",
        "claimed_by": EXEC,
        "claimed_at": "2026-12-19T10:00:00Z",
        "active_session_id": f"session_{task_id}_20261219",
    }
    path = gov / "5_tasks" / "queue" / queue / f"{task_id.lower()}.md"
    _write(path, _fm(meta, f"# {task_id}\n\n## Goal\nRelease a fixed version.\n\n## Acceptance\n- Release records bound\n"))
    return path


def _create_card_branch(code_repo: Path, task_id: str) -> tuple[str, str]:
    """Create a card branch at the current main tip (zero commits relative to main).
    Returns (sha, tree) of the branch tip."""
    _git(code_repo, "checkout", "-q", "-b", f"card/{task_id}")
    sha = _git(code_repo, "rev-parse", "HEAD")
    tree = _git(code_repo, "rev-parse", "HEAD^{tree}")
    _git(code_repo, "checkout", "-q", "main")
    return sha, tree


def _advance_main(code_repo: Path, n: int = 2) -> None:
    """Advance main by n commits (simulating post-release development)."""
    for i in range(n):
        _write(code_repo / f"post_release_{i}.txt", f"post-release change {i}\n")
        _git(code_repo, "add", f"post_release_{i}.txt")
        _git(code_repo, "commit", "-q", "-m", f"post-release change {i}")


def _write_claim_record(gov: Path, task_id: str, agent: str) -> None:
    _write(gov / "5_tasks" / "records" / "claims" / task_id / f"claim_{task_id}_x_{agent}.md",
           _fm({"record_type": "claim_record", "event_type": "claim", "claim_id": f"claim_{task_id}_x",
                "task_id": task_id, "agent_instance": agent, "actor": agent,
                "owner_policy_ref": "test-envelope", "claimed_at": "2026-12-19T00:00:00Z"}))


def _write_release_plan(gov: Path, task_id: str, sha: str, tree: str) -> tuple[str, str]:
    from tools.aipos_cli.release_target import _write_event

    plan_hash = hashlib.sha256(f"{task_id}|{sha}|{tree}".encode()).hexdigest()
    target_id, host = "fixture-target", "fixture-host"
    plan_path_str = _write_event(gov, task_id, "plan",
                             {"actor": "test-f321", "target_id": target_id, "host": host,
                              "commit": sha, "tree": tree, "plan_hash": plan_hash, "creates": 1,
                              "covering_verdict": f"verdict_{task_id}_fixture", "production_changed": False},
                             f"# Release Plan: {task_id}\n\nFixed candidate {sha}.\n")
    plan_path = Path(plan_path_str)
    if plan_path.is_absolute():
        plan_record = str(plan_path.relative_to(gov))
    else:
        plan_record = plan_path_str
    return plan_hash, plan_record


def _write_deployment_record(gov: Path, task_id: str, sha: str, tree: str, plan_hash: str,
                              plan_record: str) -> str:
    from tools.aipos_cli.deployment_record import write_deployment_record

    created = [f"/srv/fixture/releases/{sha}/index.html"]
    release = {
        "operation": "release", "release_task_id": task_id, "release_target": "fixture-target",
        "host": "fixture-host", "repo": "app", "source_tree": tree, "plan_hash": plan_hash,
        "plan_record": plan_record, "production_changed": True, "created": created, "exit_code": 0,
        "host_result": "OK", "host_reason": "", "failed": [], "started_at": iso_z(),
        "finished_at": iso_z(), "authorization": f"auth_{task_id}_fixture@r1",
        "helper_sha256": "0" * 64, "baseline_added": created, "baseline_unexpected": [],
    }
    result = write_deployment_record(
        governance_root=gov, commit=sha, actor="test-f321", authorization_type="verdict_ref",
        authorization_ref=f"verdict_{task_id}_fixture",
        runtime_directory=f"/srv/fixture/releases/{sha}", release=release)
    return str(result["path"])


def _write_return(gov: Path, task_id: str, sha: str, tree: str) -> Path:
    ret = gov / "task_cards" / task_id / "RETURN.md"
    _write(ret, _fm({"commit_sha": sha, "tree_hash": tree, "branch": f"card/{task_id}"},
                     f"# RETURN -- {task_id}\n\n## 一句话结论\nFixed version released (AIPOS-F321; zero commits).\n\n"
                     f"## Release evidence\n- artifacts/release-evidence.txt\n"))
    return ret


def _write_evidence(gov: Path, task_id: str, sha: str, tree: str, plan_hash: str,
                     plan_record: str, deployment_record: str) -> Path:
    evidence = gov / "task_cards" / task_id / "artifacts" / "release-evidence.txt"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(
        f"AIPOS-F321 test release evidence\n- commit: {sha}\n- tree: {tree}\n- plan_hash: {plan_hash}\n"
        f"- plan_record: {plan_record}\n- deployment_record: {deployment_record}\n",
        encoding="utf-8")
    return evidence


def _write_return_record(gov: Path, task_id: str, sha: str, tree: str) -> Path:
    """Write a gate-born return record in 5_tasks/records/returns/<task_id>/.
    This is what fixed_release_return_subject reads (not task_cards/RETURN.md)."""
    returns_dir = gov / "5_tasks" / "records" / "returns" / task_id
    returns_dir.mkdir(parents=True, exist_ok=True)
    return_id = f"return_{task_id}_20261219_110000_{EXEC}"
    meta = {
        "record_type": "return_record",
        "event_type": "mcp_queue_return",
        "return_id": return_id,
        "task_id": task_id,
        "actor": EXEC,
        "canonical_agent_instance": EXEC,
        "owner_policy_ref": "test-envelope",
        "artifact_subject": {
            "commit_sha": sha,
            "tree_hash": tree,
            "branch": f"card/{task_id}",
        },
    }
    path = returns_dir / f"{return_id}.md"
    _write(path, _fm(meta, f"# Return: {task_id}\n\nDone.\n"))
    return path


def _write_audit_verdict(gov: Path, task_id: str, sha: str, tree: str) -> Path:
    """Write a gate-born audit verdict record (PASS) for the task."""
    verdict_dir = gov / "5_tasks" / "records" / "audit_verdicts" / task_id
    verdict_dir.mkdir(parents=True, exist_ok=True)
    verdict_id = f"verdict_{task_id}_20261219_120000_{AUDITOR}"
    meta = {
        "record_type": "audit_verdict_record",
        "verdict_id": verdict_id,
        "verdict_at": "2026-12-19T12:00:00Z",
        "verdict": "PASS",
        "task_id": task_id,
        "auditor_instance": AUDITOR,
        "reviewed_executor_instance": EXEC,
        "independence_distinct_instance": True,
        "audit_provenance_type": "derivation",
        "artifact_subject": {
            "commit_sha": sha,
            "tree_hash": tree,
            "branch": f"card/{task_id}",
        },
        "reviewed_return_record_ref": f"return_{task_id}_x",
    }
    path = verdict_dir / f"{verdict_id}.md"
    _write(path, _fm(meta, f"# Audit Verdict: {task_id}\n\nPASS. All checks passed.\n"))
    return path


def _setup_separated_scenario(tmp_path: Path, *, advance: bool = True) -> dict:
    """Set up a complete fixed-release scenario with separated governance root and product repo.

    Returns dict with all scenario data needed for tests.
    """
    product_repo = _init_product_repo(tmp_path)
    gov = _init_gov_with_repos(tmp_path, product_repo)
    # Create the card
    _make_config_card(gov, TASK, "app", queue="claimed")
    # Create card branch at main tip (this is the fixed candidate C0)
    c0_sha, c0_tree = _create_card_branch(product_repo, TASK)
    # Advance main by 2 commits (post-release development)
    if advance:
        _advance_main(product_repo, 2)
    # Write records
    _write_claim_record(gov, TASK, EXEC)
    plan_hash, plan_record = _write_release_plan(gov, TASK, c0_sha, c0_tree)
    deployment_record = _write_deployment_record(gov, TASK, c0_sha, c0_tree, plan_hash, plan_record)
    _write_return(gov, TASK, c0_sha, c0_tree)
    _write_return_record(gov, TASK, c0_sha, c0_tree)
    _write_evidence(gov, TASK, c0_sha, c0_tree, plan_hash, plan_record, deployment_record)
    _write_audit_verdict(gov, TASK, c0_sha, c0_tree)
    return {
        "gov": gov,
        "product_repo": product_repo,
        "c0_sha": c0_sha,
        "c0_tree": c0_tree,
        "plan_hash": plan_hash,
        "plan_record": plan_record,
        "deployment_record": deployment_record,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestFixedReleaseSeparatedGovernanceRoot:
    """AIPOS-F321: _finalize_fixed_release uses governance_root for _card_repo_root."""

    def test_dry_run_pass_no_lan_repo_undeclared(self, tmp_path, monkeypatch):
        """(a) dry_run=True: PASS verdict, no LANE_REPO_UNDECLARED, no finalization file."""
        monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
        monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
        scenario = _setup_separated_scenario(tmp_path)
        gov = scenario["gov"]
        product_repo = scenario["product_repo"]

        from tools.aipos_cli.finalize import _finalize_fixed_release

        operations: list[str] = []
        result = _finalize_fixed_release(
            TASK, EXEC, product_repo, gov, dry_run=True, operations=operations)

        assert result is not None, "Expected _finalize_fixed_release to handle this card"
        assert result["verdict"] == "PASS", f"Expected PASS, got {result}"
        # No LANE_REPO_UNDECLARED in operations
        for op in operations:
            assert "LANE_REPO_UNDECLARED" not in op, f"LANE_REPO_UNDECLARED should not appear: {op}"
        # dry_run: no finalization file written
        fin_dir = gov / "5_tasks" / "records" / "finalizations" / TASK
        if fin_dir.is_dir():
            assert list(fin_dir.glob("*.md")) == [], f"dry_run should not write finalization records, found: {list(fin_dir.glob('*.md'))}"
        # Message should indicate dry-run
        assert "DRY-RUN" in result.get("message", ""), result.get("message")

    def test_actual_finalize_pass_zero_merge_zero_push(self, tmp_path, monkeypatch):
        """(b) dry_run=False: PASS, zero merge/push/deploy, main HEAD unchanged, finalization record bound to C0."""
        monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
        monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
        scenario = _setup_separated_scenario(tmp_path)
        gov = scenario["gov"]
        product_repo = scenario["product_repo"]
        c0_sha = scenario["c0_sha"]

        # Record main HEAD before finalize
        main_before = _git(product_repo, "rev-parse", "main")

        from tools.aipos_cli.finalize import _finalize_fixed_release

        operations: list[str] = []
        result = _finalize_fixed_release(
            TASK, EXEC, product_repo, gov, dry_run=False, operations=operations)

        assert result is not None, "Expected _finalize_fixed_release to handle this card"
        assert result["verdict"] == "PASS", f"Expected PASS, got {result}"
        # Zero merge / zero push / zero deploy
        assert result.get("deployment_skipped") is True
        assert result.get("push_status") == "not_applicable"
        bi = result.get("branch_integration") or {}
        assert bi.get("action") == "skipped_no_integration", bi
        # commit_hash = the fixed candidate C0, not a new merge commit
        assert result.get("commit_hash") == c0_sha, f"commit_hash should be C0={c0_sha}, got {result.get('commit_hash')}"
        # main HEAD unchanged
        main_after = _git(product_repo, "rev-parse", "main")
        assert main_before == main_after, f"main HEAD changed: {main_before} -> {main_after}"
        # Finalization record written
        fin_dir = gov / "5_tasks" / "records" / "finalizations" / TASK
        assert fin_dir.is_dir(), "finalizations directory should exist"
        fin_files = list(fin_dir.glob("*.md"))
        assert len(fin_files) == 1, f"Expected 1 finalization record, found {len(fin_files)}"
        # Finalization record bound to C0
        fin_fm = nr._read_frontmatter(fin_files[0], allow_missing_block=True)
        assert fin_fm.get("commit") == c0_sha, f"finalization commit should be C0={c0_sha}, got {fin_fm.get('commit')}"
        assert fin_fm.get("merge_commit") == c0_sha, f"finalization merge_commit should be C0={c0_sha}"
        assert fin_fm.get("deploy_status") == "not_applicable"
        assert fin_fm.get("push_status") == "not_applicable"

    def test_queue_close_after_finalize(self, tmp_path, monkeypatch):
        """(c) After finalize, queue close should work normally."""
        monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
        monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
        scenario = _setup_separated_scenario(tmp_path)
        gov = scenario["gov"]
        product_repo = scenario["product_repo"]

        from tools.aipos_cli.finalize import _finalize_fixed_release

        operations: list[str] = []
        result = _finalize_fixed_release(
            TASK, EXEC, product_repo, gov, dry_run=False, operations=operations)
        assert result is not None and result["verdict"] == "PASS", result

        # Verify queue close can proceed via board_adapter.close_task
        from tools.aipos_cli.board_adapter import close_task
        fin_ref = str(result.get("finalization_record") or "")
        close_result = close_task(
            task_id=TASK,
            actor=EXEC,
            closure_evidence={"finalize_return_ref": fin_ref},
            dry_run=False,
            repo_root=gov,
        )
        assert close_result.get("ok") is True or close_result.get("moved") is True, (
            f"Expected queue close to succeed, got: {close_result}"
        )
        # Verify card moved to completed
        completed_card = gov / "5_tasks" / "queue" / "completed" / f"{TASK.lower()}.md"
        assert completed_card.is_file(), f"Card should be in completed/ after close, not found at {completed_card}"

    def test_fail_closed_wrong_workspace_root(self, tmp_path, monkeypatch):
        """(d) Wrong --workspace-root (another unrelated git repo) -> BLOCK."""
        monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
        monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
        scenario = _setup_separated_scenario(tmp_path)
        gov = scenario["gov"]

        # Create an unrelated git repo as the wrong workspace_root
        wrong_repo = tmp_path / "wrong_repo"
        wrong_repo.mkdir()
        _git(wrong_repo, "init", "-q", "-b", "main")
        _write(wrong_repo / "dummy.txt", "dummy\n")
        _git(wrong_repo, "add", "dummy.txt")
        _git(wrong_repo, "commit", "-q", "-m", "dummy")

        from tools.aipos_cli.finalize import _finalize_fixed_release

        operations: list[str] = []
        result = _finalize_fixed_release(
            TASK, EXEC, wrong_repo, gov, dry_run=False, operations=operations)

        # Should BLOCK due to TARGET_BRANCH_REPOSITORY_MISMATCH
        assert result is not None, "Expected a result (BLOCK), got None"
        assert result["verdict"] == "BLOCK", f"Expected BLOCK for wrong workspace_root, got {result}"
        assert "TARGET_BRANCH_REPOSITORY_MISMATCH" in result.get("message", ""), result.get("message")

    def test_fail_closed_undeclared_lane_repo(self, tmp_path, monkeypatch):
        """(d) Undeclared lane.repo -> rejected (CardRepoUnresolved / LANE_REPO_UNDECLARED)."""
        monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
        monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
        product_repo = _init_product_repo(tmp_path)
        gov = _init_gov_with_repos(tmp_path, product_repo)
        # Create card with undeclared lane.repo name
        _make_config_card(gov, TASK, "nonexistent_repo", queue="claimed")
        c0_sha, c0_tree = _create_card_branch(product_repo, TASK)
        _advance_main(product_repo, 2)
        _write_claim_record(gov, TASK, EXEC)
        plan_hash, plan_record = _write_release_plan(gov, TASK, c0_sha, c0_tree)
        deployment_record = _write_deployment_record(gov, TASK, c0_sha, c0_tree, plan_hash, plan_record)
        _write_return(gov, TASK, c0_sha, c0_tree)
        _write_audit_verdict(gov, TASK, c0_sha, c0_tree)

        from tools.aipos_cli.finalize import _finalize_fixed_release

        operations: list[str] = []
        result = _finalize_fixed_release(
            TASK, EXEC, product_repo, gov, dry_run=False, operations=operations)

        # Should return None (CardRepoUnresolved caught -> not applicable, falls through)
        # The caller (_finalize_task_impl) would then hit the existing path which also fails
        assert result is None, f"Expected None (fall-through) for undeclared lane.repo, got {result}"
        # Operations should mention the resolution failure
        assert any("固定发布零提交卡判定不可用" in op for op in operations), operations
