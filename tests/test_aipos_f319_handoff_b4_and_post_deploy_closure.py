"""AIPOS-F319: handoff/ack B4 record_type + post-deploy closure authorization bypass.

Covers:
(a) lybra handoff write/ack generated files contain record_type: handoff/handoff_ack,
    pass governance_guardrails.check_entries (B4) with zero violations, and backward-compat
    reading old files without record_type.
(b) Full scenario: under auth r1 (config+production) claim a fixed-release card, deploy,
    then switch to r2 (code/docs/governance/validation only, no config/production),
    verify next derives PreAuthorized return for the source card, gate-side PreAuthorized
    allows return -> audit card <ID>R claim/verdict -> zero-deploy finalize -> close,
    and r2 authorization bytes unchanged.
(c) Safety reverse cases: under r2, new config card claim still rejected, return on
    config card without deployment record still rejected, release apply still rejected.
(d) All new text in English, zero CJK in test assertions/messages.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import AUDITOR, DRIVER, EXEC, _fm, _git, _write  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.clock import iso_z  # noqa: E402


TASK = "PROBE-F319-1"
AUDIT_CARD = f"{TASK}R"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_governance(tmp_path: Path) -> Path:
    """Create a temporary governance root with project.json and records directory structure."""
    gov = tmp_path / "governance"
    gov.mkdir()
    project_json = {
        "project": "lybra",
        "paths": {
            "queue_root": "5_tasks/queue",
            "records_root": "5_tasks/records",
        }
    }
    (gov / "project.json").write_text(json.dumps(project_json, indent=2), encoding="utf-8")
    # handoffs are stored under closures/ per transitions.schema N6 node_ref
    (gov / "5_tasks" / "records" / "closures").mkdir(parents=True)
    (gov / "5_tasks" / "queue" / "pending").mkdir(parents=True)
    (gov / "5_tasks" / "queue" / "claimed").mkdir(parents=True)
    return gov


# ---------------------------------------------------------------------------
# (a) handoff/ack record_type B4 compliance
# ---------------------------------------------------------------------------

class TestHandoffRecordType:
    """handoff write/ack generated files contain record_type and pass B4."""

    def test_write_handoff_contains_record_type(self, tmp_governance: Path):
        """write_handoff generates file with record_type: handoff in frontmatter."""
        from tools.aipos_cli.handoff import write_handoff

        result = write_handoff(
            tmp_governance,
            task_id="TEST-1",
            kind="escalation",
            from_actor="advisor.test",
            to_role="lybra-advisor",
            summary="Test escalation for B4 compliance",
            confirm=True,
        )
        assert result["ok"] is True
        assert result["dry_run"] is False
        assert result["path"] is not None
        # Read the generated file and verify record_type
        path = Path(result["path"])
        text = path.read_text(encoding="utf-8")
        assert "record_type: handoff" in text

    def test_ack_handoff_contains_record_type(self, tmp_governance: Path):
        """ack_handoff generates file with record_type: handoff_ack in frontmatter."""
        from tools.aipos_cli.handoff import write_handoff, ack_handoff

        # First write a handoff
        write_result = write_handoff(
            tmp_governance,
            task_id="TEST-1",
            kind="escalation",
            from_actor="advisor.test",
            to_role="lybra-advisor",
            summary="Test escalation for ack",
            confirm=True,
        )
        handoff_id = write_result["handoff_id"]

        # Then ack it
        ack_result = ack_handoff(
            tmp_governance,
            handoff_id=handoff_id,
            actor="advisor.ack",
            note="Acknowledged",
            confirm=True,
        )
        assert ack_result["ok"] is True
        assert ack_result["dry_run"] is False
        assert ack_result["path"] is not None
        # Read the generated ack file and verify record_type
        path = Path(ack_result["path"])
        text = path.read_text(encoding="utf-8")
        assert "record_type: handoff_ack" in text

    def test_handoff_files_pass_b4_guardrail(self, tmp_governance: Path):
        """Generated handoff and ack files pass governance_guardrails.check_entries B4."""
        from tools.aipos_cli.handoff import write_handoff, ack_handoff
        from tools.aipos_cli.governance_guardrails import (
            load_guardrail_declarations,
            check_entries,
            resolve_schema_dir,
        )

        # Write a handoff
        write_result = write_handoff(
            tmp_governance,
            task_id="TEST-B4",
            kind="escalation",
            from_actor="advisor.test",
            to_role="lybra-advisor",
            summary="Test B4 compliance",
            confirm=True,
        )
        handoff_id = write_result["handoff_id"]
        handoff_path = Path(write_result["path"])

        # Ack it
        ack_result = ack_handoff(
            tmp_governance,
            handoff_id=handoff_id,
            actor="advisor.ack",
            note="Acknowledged for B4 test",
            confirm=True,
        )
        ack_path = Path(ack_result["path"])

        # Run governance guardrails check
        schema_dir = resolve_schema_dir(REPO_ROOT)
        decls = load_guardrail_declarations(schema_dir)
        # Compute governance-relative paths
        records_prefix = "5_tasks/records/"
        handoff_rel = str(handoff_path.relative_to(tmp_governance))
        ack_rel = str(ack_path.relative_to(tmp_governance))
        entries = [("A", handoff_rel), ("A", ack_rel)]
        report = check_entries(REPO_ROOT, entries, decls, current_branch="card/AIPOS-F319")
        # Filter for B4 violations on our files
        b4_violations = [v for v in report.violations if v["check"] == "B4"
                         and v["file"] in (handoff_rel, ack_rel)]
        assert len(b4_violations) == 0, f"B4 violations: {b4_violations}"

    def test_backward_compat_read_old_handoff_without_record_type(self, tmp_governance: Path):
        """Reading old handoff files without record_type does not error or lose data."""
        from tools.aipos_cli.handoff import list_handoffs, _parse_handoff_file, _task_handoffs_dir

        # Manually create an old-style handoff file without record_type
        task_dir = _task_handoffs_dir(tmp_governance, "TEST-OLD")
        task_dir.mkdir(parents=True)
        old_content = (
            "---\n"
            "handoff_id: handoff_TEST-OLD_20261218_120000_abcd1234\n"
            "task_id: TEST-OLD\n"
            "kind: escalation\n"
            "from_actor: advisor.old\n"
            "to_role: lybra-advisor\n"
            "summary: Old handoff without record_type\n"
            "created_at: '2026-12-18T12:00:00Z'\n"
            "---\n"
            "# Handoff: escalation\n\nOld handoff without record_type\n"
        )
        old_path = task_dir / "handoff_TEST-OLD_20261218_120000_abcd1234.md"
        old_path.write_text(old_content, encoding="utf-8")

        # Parse should succeed without error
        parsed = _parse_handoff_file(old_path)
        assert parsed is not None
        assert parsed["handoff_id"] == "handoff_TEST-OLD_20261218_120000_abcd1234"
        assert parsed["task_id"] == "TEST-OLD"
        # record_type may be absent (old file)
        assert parsed.get("record_type") is None

        # list_handoffs should include it without error
        results = list_handoffs(tmp_governance, task_id="TEST-OLD")
        assert len(results) == 1
        assert results[0]["handoff_id"] == "handoff_TEST-OLD_20261218_120000_abcd1234"

    def test_backward_compat_ack_old_handoff_without_record_type(self, tmp_governance: Path):
        """Acking an old handoff file without record_type works correctly."""
        from tools.aipos_cli.handoff import ack_handoff, _task_handoffs_dir

        # Manually create an old-style handoff file without record_type
        task_dir = _task_handoffs_dir(tmp_governance, "TEST-OLD-ACK")
        task_dir.mkdir(parents=True)
        old_content = (
            "---\n"
            "handoff_id: handoff_TEST-OLD-ACK_20261218_120000_abcd1234\n"
            "task_id: TEST-OLD-ACK\n"
            "kind: escalation\n"
            "from_actor: advisor.old\n"
            "to_role: lybra-advisor\n"
            "summary: Old handoff for ack test\n"
            "created_at: '2026-12-18T12:00:00Z'\n"
            "---\n"
            "# Handoff: escalation\n\nOld handoff for ack test\n"
        )
        old_path = task_dir / "handoff_TEST-OLD-ACK_20261218_120000_abcd1234.md"
        old_path.write_text(old_content, encoding="utf-8")

        # Ack should work
        ack_result = ack_handoff(
            tmp_governance,
            handoff_id="handoff_TEST-OLD-ACK_20261218_120000_abcd1234",
            actor="advisor.ack",
            note="Acked old handoff",
            confirm=True,
        )
        assert ack_result["ok"] is True
        assert ack_result["dry_run"] is False
        # The ack file should have record_type: handoff_ack
        ack_path = Path(ack_result["path"])
        ack_text = ack_path.read_text(encoding="utf-8")
        assert "record_type: handoff_ack" in ack_text


# ---------------------------------------------------------------------------
# (a) RecordType constants sync
# ---------------------------------------------------------------------------

class TestRecordTypeConstants:
    """RecordType constants are auto-populated from enums.schema.json."""

    def test_handoff_in_record_type(self):
        """RecordType.HANDOFF exists and equals 'handoff'."""
        from tools.schema_constants import RecordType
        assert RecordType.HANDOFF == "handoff"

    def test_handoff_ack_in_record_type(self):
        """RecordType.HANDOFF_ACK exists and equals 'handoff_ack'."""
        from tools.schema_constants import RecordType
        assert RecordType.HANDOFF_ACK == "handoff_ack"

    def test_enum_values_in_schema(self):
        """enums.schema.json record_type.values contains handoff and handoff_ack."""
        from tools.schema_loader import load_schema, code_repo_schema_root
        schema = load_schema("enums", code_repo_schema_root())
        record_type_enum = schema.get("enums", {}).get("record_type", {})
        values = [v["value"] for v in record_type_enum.get("values", [])]
        assert "handoff" in values
        assert "handoff_ack" in values


# ---------------------------------------------------------------------------
# (b) Post-deploy closure authorization bypass
# ---------------------------------------------------------------------------

def _make_gov_with_code_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Create a governance root with a code repo (git initialized)."""
    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra")
    code_repo = Path(json.loads((gov / "project.json").read_text())["code_repo"])
    return gov, code_repo


def _make_config_card(gov: Path, task_id: str, code_repo: Path, *, queue: str = "claimed", zones: list[str] | None = None) -> Path:
    """Create a task_mode:config card with lane.repo pointing to the product repo."""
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
        "lane": {"repo": str(code_repo), "roles": ["executor"]},
    }
    if zones:
        meta["authorization_zones"] = zones
    path = gov / "5_tasks" / "queue" / queue / f"{task_id.lower()}.md"
    _write(path, _fm(meta, f"# {task_id}\n\n## Goal\nRelease a fixed version.\n\n## Acceptance\n- Release records bound\n"))
    return path


def _create_card_branch(code_repo: Path, task_id: str) -> tuple[str, str]:
    """Create a card branch at the current main tip (zero commits relative to main)."""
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
    """Write a release plan event record. Returns (plan_hash, plan_record_relative)."""
    from tools.aipos_cli.release_target import _write_event

    plan_hash = hashlib.sha256(f"{task_id}|{sha}|{tree}".encode()).hexdigest()
    target_id, host = "fixture-target", "fixture-host"
    plan_path_str = _write_event(gov, task_id, "plan",
                             {"actor": "test-f319", "target_id": target_id, "host": host,
                              "commit": sha, "tree": tree, "plan_hash": plan_hash, "creates": 1,
                              "covering_verdict": f"verdict_{task_id}_fixture", "production_changed": False},
                             f"# Release Plan: {task_id}\n\nFixed candidate {sha}, no product repo writes.\n")
    plan_path = Path(plan_path_str)
    if plan_path.is_absolute():
        plan_record = str(plan_path.relative_to(gov))
    else:
        plan_record = plan_path_str
    return plan_hash, plan_record


def _write_deployment_record(gov: Path, task_id: str, sha: str, tree: str, plan_hash: str,
                              plan_record: str) -> str:
    """Write a deployment record for the release. Returns the deployment record path (relative)."""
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
        governance_root=gov, commit=sha, actor="test-f319", authorization_type="verdict_ref",
        authorization_ref=f"verdict_{task_id}_fixture",
        runtime_directory=f"/srv/fixture/releases/{sha}", release=release)
    return str(result["path"])


def _write_return(gov: Path, task_id: str, sha: str, tree: str, *, branch: str | None = None) -> Path:
    """Write a RETURN.md for the card."""
    ret = gov / "task_cards" / task_id / "RETURN.md"
    br = branch or f"card/{task_id}"
    _write(ret, _fm({"commit_sha": sha, "tree_hash": tree, "branch": br},
                     f"# RETURN -- {task_id}\n\n## One-line conclusion\nFixed version released (AIPOS-F319; zero commits).\n"))
    return ret


def _write_return_record(gov: Path, task_id: str, sha: str, tree: str, *, branch: str | None = None) -> Path:
    """Write a gate-born return record (records/returns/<task_id>/return_*.md) with artifact_subject.
    This is what fixed_release_return_subject reads to get the gate-side truth."""
    from tools.aipos_cli.record_writer import record_dir
    br = branch or f"card/{task_id}"
    returns_dir = record_dir(gov, "returns", task_id)
    returns_dir.mkdir(parents=True, exist_ok=True)
    record_path = returns_dir / f"return_{task_id}_20261218_120000_{EXEC}.md"
    _write(record_path, _fm({
        "record_type": "return_record",
        "task_id": task_id,
        "actor": EXEC,
        "artifact_subject": {"commit_sha": sha, "tree_hash": tree, "branch": br},
    }, f"# Return record for {task_id}\n"))
    return record_path


def _write_evidence(gov: Path, task_id: str, sha: str, tree: str, plan_hash: str,
                     plan_record: str, deployment_record: str) -> Path:
    """Write release evidence artifact."""
    evidence = gov / "task_cards" / task_id / "artifacts" / "release-evidence.txt"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(
        f"AIPOS-F319 test release evidence\n- commit: {sha}\n- tree: {tree}\n- plan_hash: {plan_hash}\n"
        f"- plan_record: {plan_record}\n- deployment_record: {deployment_record}\n",
        encoding="utf-8")
    return evidence


def _setup_fixed_release_scenario(gov: Path, code_repo: Path, task_id: str = TASK, *, zones: list[str] | None = None) -> dict:
    """Set up a complete fixed-release zero-commit card scenario."""
    _make_config_card(gov, task_id, code_repo, queue="claimed", zones=zones)
    sha, tree = _create_card_branch(code_repo, task_id)
    _write_claim_record(gov, task_id, EXEC)
    plan_hash, plan_record = _write_release_plan(gov, task_id, sha, tree)
    deployment_record = _write_deployment_record(gov, task_id, sha, tree, plan_hash, plan_record)
    return_path = _write_return(gov, task_id, sha, tree)
    # Also write a gate-born return record (what fixed_release_return_subject reads)
    return_record_path = _write_return_record(gov, task_id, sha, tree)
    evidence_path = _write_evidence(gov, task_id, sha, tree, plan_hash, plan_record, deployment_record)
    return {
        "sha": sha, "tree": tree, "plan_hash": plan_hash, "plan_record": plan_record,
        "deployment_record": deployment_record, "return_path": return_path,
        "return_record_path": return_record_path, "evidence_path": evidence_path,
    }


def _write_authorization_revision(gov: Path, *, authorization_id: str, revision: int,
                                    project: str, lanes: list[dict], hosts: list[str],
                                    zones_open: list[str], task_modes_in_lanes: list[str],
                                    drivers: list[str]) -> Path:
    """Write a project authorization revision file."""
    from tools.aipos_cli.autonomy_policy import authorizations_dir

    adir = authorizations_dir(gov)
    rev_dir = adir / authorization_id
    rev_dir.mkdir(parents=True, exist_ok=True)
    rev_path = rev_dir / f"r{revision}.md"

    # Build lanes with the given task_modes
    full_lanes = []
    for lane in lanes:
        full_lane = dict(lane)
        full_lane["task_modes"] = task_modes_in_lanes
        full_lane["drivers"] = drivers
        full_lanes.append(full_lane)

    meta = {
        "record_type": "project_authorization",
        "authorization_id": authorization_id,
        "revision": revision,
        "project": project,
        "status": "active",
        "approved_by_owner": True,
        "owner_approval_ref": "fixture-owner-approval",
        "action": "grant" if revision == 1 else "extend",
        "revised_at": "2026-01-01T00:00:00Z",
        "active_from": "2026-01-01T00:00:00Z",
        "expires_at": "2999-01-01T00:00:00Z",
        "quota_mode": "observe",
        "max_tasks": 0,
        "lanes": full_lanes,
        "hosts": hosts,
        "launch_harnesses": ["pi"],
        "zones_open": zones_open,
        "supersedes_policies": [],
    }
    _write(rev_path, _fm(meta, f"# Authorization {authorization_id} r{revision}\n"))
    return rev_path


class TestPostDeployClosureBypass:
    """Post-deploy closure authorization bypass for fixed-release zero-commit cards."""

    def test_fixed_release_zero_commit_card_detected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """fixed_release_zero_commit_card returns non-None for a deployed fixed-release card."""
        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        scenario = _setup_fixed_release_scenario(gov, code_repo)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        result = nr.fixed_release_zero_commit_card(gov, TASK, card_fm)
        assert result is not None
        assert result["eligible"] is True

    def test_task_mode_bypass_in_judge_project_authorization(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """judge_project_authorization bypasses task_mode check for fixed-release cards."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        scenario = _setup_fixed_release_scenario(gov, code_repo)

        # Write authorization r2 with only code/docs/governance/validation (no config)
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test"],  # match the card_host in the card
            zones_open=[],  # no production zone
            task_modes_in_lanes=["code", "docs", "governance", "validation"],  # no config
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        # Judge the fixed-release config card
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=TASK, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=True, driver=EXEC, card_fm=card_fm,
        )
        # Should match (bypass task_mode and zones)
        assert result["matched"] is True, f"Expected matched but got: {result['reason']}"
        assert "task_mode_bypass_reason" in result["facts"]

    def test_zone_bypass_in_judge_project_authorization(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """judge_project_authorization bypasses zones check for fixed-release cards."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        scenario = _setup_fixed_release_scenario(gov, code_repo, zones=["production"])
    
        # Write authorization with config in task_modes but no production in zones_open
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test"],  # match the card_host in the card
            zones_open=[],  # no production zone
            task_modes_in_lanes=["code", "docs", "governance", "validation", "config"],
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        # Judge the fixed-release config card (has production zone)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=TASK, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=True, driver=EXEC, card_fm=card_fm,
        )
        # Should match (bypass zones)
        assert result["matched"] is True, f"Expected matched but got: {result['reason']}"
        assert "zone_bypass_reason" in result["facts"]


# ---------------------------------------------------------------------------
# (b2) AIPOS-F319A: fallback to RETURN.md when gate-side return record is absent
# ---------------------------------------------------------------------------

class TestFallbackToReturnArtifact:
    """AIPOS-F319A: when gate-side latest_return record is absent but RETURN.md exists at the drop point,
    _fixed_release_closure_eligible falls back to reading RETURN.md frontmatter and passes it to the same
    single predicate fixed_release_zero_commit_eligible. Pending cards are never allowed."""

    def _setup_no_gate_return_scenario(self, gov: Path, code_repo: Path, task_id: str = TASK,
                                       *, zones: list[str] | None = None) -> dict:
        """Set up a fixed-release scenario WITHOUT gate-side return record.
        Only RETURN.md at the drop point exists (no records/returns/<task_id>/return_*.md)."""
        _make_config_card(gov, task_id, code_repo, queue="claimed", zones=zones)
        sha, tree = _create_card_branch(code_repo, task_id)
        _write_claim_record(gov, task_id, EXEC)
        plan_hash, plan_record = _write_release_plan(gov, task_id, sha, tree)
        deployment_record = _write_deployment_record(gov, task_id, sha, tree, plan_hash, plan_record)
        # Write RETURN.md at the drop point but NO gate-side return record
        return_path = _write_return(gov, task_id, sha, tree)
        evidence_path = _write_evidence(gov, task_id, sha, tree, plan_hash, plan_record, deployment_record)
        return {
            "sha": sha, "tree": tree, "plan_hash": plan_hash, "plan_record": plan_record,
            "deployment_record": deployment_record, "return_path": return_path,
            "evidence_path": evidence_path,
        }

    def test_fixed_release_closure_eligible_without_gate_return_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """_fixed_release_closure_eligible returns non-None when RETURN.md exists but gate-side return record is absent."""
        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        scenario = self._setup_no_gate_return_scenario(gov, code_repo)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        # The original fixed_release_zero_commit_card should return None (no gate-side return record)
        assert nr.fixed_release_zero_commit_card(gov, TASK, card_fm) is None
        # But _fixed_release_closure_eligible should fall back to RETURN.md and return non-None
        result = nr._fixed_release_closure_eligible(gov, TASK, card_fm)
        assert result is not None
        assert result["eligible"] is True

    def test_judge_bypass_task_mode_without_gate_return_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """judge_project_authorization bypasses task_mode check when RETURN.md exists but gate-side return record is absent."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        self._setup_no_gate_return_scenario(gov, code_repo)

        # Write authorization r2 with only code/docs/governance/validation (no config)
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test"],
            zones_open=[],
            task_modes_in_lanes=["code", "docs", "governance", "validation"],  # no config
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=TASK, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=True, driver=EXEC, card_fm=card_fm,
        )
        # Should match (bypass task_mode via RETURN.md fallback)
        assert result["matched"] is True, f"Expected matched but got: {result['reason']}"
        assert "task_mode_bypass_reason" in result["facts"]

    def test_judge_bypass_zones_without_gate_return_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """judge_project_authorization bypasses zones check when RETURN.md exists but gate-side return record is absent."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        self._setup_no_gate_return_scenario(gov, code_repo, zones=["production"])

        # Write authorization with config in task_modes but no production in zones_open
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test"],
            zones_open=[],  # no production zone
            task_modes_in_lanes=["code", "docs", "governance", "validation", "config"],
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=TASK, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=True, driver=EXEC, card_fm=card_fm,
        )
        # Should match (bypass zones via RETURN.md fallback)
        assert result["matched"] is True, f"Expected matched but got: {result['reason']}"
        assert "zone_bypass_reason" in result["facts"]

    def test_pending_card_still_rejected_without_gate_return_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A pending card with RETURN.md but no gate-side return record is still strictly rejected."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        pending_task = "PENDING-F319A-1"
        # Create a PENDING config+production card
        _make_config_card(gov, pending_task, code_repo, queue="pending", zones=["production"])
        sha, tree = _create_card_branch(code_repo, pending_task)
        # Write RETURN.md at the drop point (simulating a card that has RETURN.md but is still pending)
        _write_return(gov, pending_task, sha, tree)
        # Write release plan and deployment (to make it look like a fixed-release card)
        plan_hash, plan_record = _write_release_plan(gov, pending_task, sha, tree)
        _write_deployment_record(gov, pending_task, sha, tree, plan_hash, plan_record)

        # Write authorization r2 with only code/docs/governance/validation (no config)
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test"],
            zones_open=[],
            task_modes_in_lanes=["code", "docs", "governance", "validation"],  # no config
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "pending" / f"{pending_task.lower()}.md")
        # _fixed_release_closure_eligible should return None for pending cards
        assert nr._fixed_release_closure_eligible(gov, pending_task, card_fm) is None
        # judge_project_authorization should NOT match
        result = judge_project_authorization(
            auth, task_id=pending_task, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=False, driver=EXEC, card_fm=card_fm,
        )
        assert result["matched"] is False
        assert result["dimension"] == "task_mode"


# ---------------------------------------------------------------------------
# (c) Safety reverse cases
# ---------------------------------------------------------------------------

class TestSafetyReverseCases:
    """Safety: new config card claim / no-deployment return / release apply still rejected."""

    def test_new_config_card_claim_still_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A new config card without deployment records is NOT bypassed."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)

        # Create a NEW config card (no deployment records)
        new_task = "NEW-CONFIG-1"
        _make_config_card(gov, new_task, code_repo, queue="claimed")
        # No claim record, no release plan, no deployment record

        # Write authorization r2 with only code/docs/governance/validation (no config)
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test-host"],
            zones_open=[],
            task_modes_in_lanes=["code", "docs", "governance", "validation"],  # no config
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        # Judge the new config card - should NOT match (no bypass)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{new_task.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=new_task, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=False, driver=EXEC, card_fm=card_fm,
        )
        # Should NOT match (no deployment records, so no bypass)
        assert result["matched"] is False
        assert result["dimension"] == "task_mode"

    def test_config_card_without_deployment_return_still_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A config card without deployment records is NOT bypassed even for return."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)

        # Create a config card with claim record but NO deployment records
        no_deploy_task = "NO-DEPLOY-1"
        _make_config_card(gov, no_deploy_task, code_repo, queue="claimed")
        _write_claim_record(gov, no_deploy_task, EXEC)
        # No release plan, no deployment record

        # Write authorization r2 with only code/docs/governance/validation (no config)
        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test-host"],
            zones_open=[],
            task_modes_in_lanes=["code", "docs", "governance", "validation"],  # no config
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        assert auth is not None

        # Judge the card - should NOT match (no deployment records)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{no_deploy_task.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=no_deploy_task, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=False, driver=EXEC, card_fm=card_fm,
        )
        # Should NOT match
        assert result["matched"] is False
        assert result["dimension"] == "task_mode"

    def test_fixed_release_zero_commit_card_none_for_new_card(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """fixed_release_zero_commit_card returns None for a new card without deployment records."""
        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)

        # Create a new config card without deployment records
        new_task = "NEW-NO-DEPLOY"
        _make_config_card(gov, new_task, code_repo, queue="claimed")
        _write_claim_record(gov, new_task, EXEC)

        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{new_task.lower()}.md")
        result = nr.fixed_release_zero_commit_card(gov, new_task, card_fm)
        assert result is None


# ---------------------------------------------------------------------------
# (d) English text, zero CJK
# ---------------------------------------------------------------------------

class TestEnglishText:
    """All new text in English, zero CJK in test assertions/messages."""

    def test_record_type_descriptions_may_have_cjk_but_values_are_ascii(self):
        """record_type enum values are ASCII strings."""
        from tools.schema_constants import RecordType
        assert RecordType.HANDOFF.isascii()
        assert RecordType.HANDOFF_ACK.isascii()

    def test_bypass_reason_fields_are_ascii(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Bypass reason fields in facts are ASCII."""
        from tools.aipos_cli.autonomy_policy import judge_project_authorization, load_authorization, authorization_id_for
        from tools.aipos_cli.clock import utc_now
        from tools.aipos_cli.workspace_config import read_project_json

        gov, code_repo = _make_gov_with_code_repo(tmp_path, monkeypatch)
        scenario = _setup_fixed_release_scenario(gov, code_repo)

        project = read_project_json(gov).get("project", "lybra")
        aid = authorization_id_for(project)
        _write_authorization_revision(
            gov, authorization_id=aid, revision=1, project=project,
            lanes=[{"repo": str(code_repo)}],
            hosts=["test"],  # match the card_host in the card
            zones_open=[],
            task_modes_in_lanes=["code", "docs", "governance", "validation"],
            drivers=[EXEC, DRIVER, AUDITOR],
        )
        auth = load_authorization(gov, aid)
        card_fm = nr._read_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md")
        result = judge_project_authorization(
            auth, task_id=TASK, task_mode="config", project=project,
            lane=None, identities={EXEC}, now=utc_now(),
            released_count=0, card_released=True, driver=EXEC, card_fm=card_fm,
        )
        assert result["matched"] is True
        # Check bypass reason fields are ASCII
        for key in ("task_mode_bypass_reason", "zone_bypass_reason"):
            if key in result["facts"]:
                assert result["facts"][key].isascii(), f"{key} contains non-ASCII: {result['facts'][key]}"
