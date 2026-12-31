"""AIPOS-F299 (P2-1, P0-A): Mechanical report header auto-binding, 9-key verdict provenance
contract, fixed-candidate target_branch binding, and controlled append-only target_binding recovery.

All tests execute strictly in isolated temporary governance roots and temporary Git repositories
under pytest `tmp_path` — zero reads/writes to any real project governance root or parked branch.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f78_engine_agnostic import strict_gate  # noqa: E402  — AIPOS-F333
from tools.aipos_cli import aipos_cli
from tools.aipos_cli import finalize as finalize_mod
from tools.aipos_cli.artifact_ingest import (
    BIND_HEADER_VERB,
    BIND_TARGET_VERB,
    auto_bind_report_header,
    bind_header_declaration,
    bind_target_declaration,
    bind_target_record,
    ingest_task_artifact,
    validate_task_artifact,
)
from tools.aipos_cli.deployment_authorization import find_gate_pass_verdict_for_task
from tools.aipos_cli.frontmatter import parse_markdown_frontmatter, require_frontmatter
from tools.aipos_cli.governance_commit import card_own_paths
from tools.aipos_cli.next_resolver import (
    derive_next_step,
    return_binding_subject,
    return_record_subject,
)
from tools.aipos_cli.record_writer import record_dir, render_markdown
from tools.aipos_cli.target_branch import (
    compute_target_binding_seal,
    inspect_target_bindings,
    verdict_target_problem,
    verified_target_binding,
)
from tools.schema_constants import RecordType, Verdict

EXPECTED_9_VERDICT_KEYS = {
    "found",
    "verdict",
    "verdict_id",
    "verdict_file",
    "verdict_at",
    "artifact_subject",
    "is_legacy_verdict",
    "reviewed_return_record_ref",
    "reason",
}

CJK_RE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")

PROJECT = "acmeproj"
REPO_NAME = "apprepo"
DRIVER = "advisor.acmeproj.devhost"
EXEC_INST = "exec.acmeproj.devhost"
AUDIT_INST = "audit.acmeproj.devhost"
UNAUTHORIZED_ACTOR = "intruder.acmeproj.devhost"
CROSS_PROJECT_ACTOR = "advisor.otherproj.devhost"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        try:
            rc = aipos_cli.main(argv)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
    return int(rc), out_buf.getvalue(), err_buf.getvalue()


def _assert_zero_cjk(text: str, *, context: str = "") -> None:
    hits = CJK_RE.findall(text)
    assert not hits, f"Expected zero CJK in {context or 'en output'}, found {hits!r} in:\n{text}"


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Build an isolated governance root + temporary Git repository with multiple branches/commits."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for env_key in ("LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_LANG", "LYBRA_ACTIVE_PROJECT"):
        monkeypatch.delenv(env_key, raising=False)

    repo = tmp_path / "apprepo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture Tester")
    _git(repo, "config", "user.email", "fixture@example.invalid")

    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "--", "src/app.py")
    _git(repo, "commit", "-qm", "initial main commit")

    # Integration target branch `release-line` diverges cleanly from `main`
    _git(repo, "branch", "release-line")

    (repo / "src" / "main_extra.py").write_text("MAIN_ONLY = True\n", encoding="utf-8")
    _git(repo, "add", "--", "src/main_extra.py")
    _git(repo, "commit", "-qm", "another real commit on main")

    gov = tmp_path / "gov"
    for qstate in ("pending", "claimed", "blocked", "completed"):
        (gov / "5_tasks" / "queue" / qstate).mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records" / "loop_runs").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "authorizations").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "policies").mkdir(parents=True, exist_ok=True)
    (gov / "task_cards").mkdir(parents=True, exist_ok=True)

    project_cfg = {
        "project": PROJECT,
        "schema_version": "1.0",
        "code_repo": str(repo),
        "repos": {
            "default": REPO_NAME,
            "items": {REPO_NAME: str(repo)},
            "no_deploy": [REPO_NAME],
        },
        "paths": {
            "queue_root": "5_tasks/queue",
            "records_root": "5_tasks/records",
            "task_cards_root": "task_cards",
            "return_root": "task_cards",
            "verdict_root": "task_cards",
            "loop_runs_root": "5_tasks/records/loop_runs",
            "authorizations_root": "5_tasks/authorizations",
            "policies_root": "5_tasks/policies",
        },
        "execution": {
            "default_mode": "subagent",
            "subagent_executor": EXEC_INST,
            "pi_executor": EXEC_INST,
            "auditor": AUDIT_INST,
        },
    }
    (gov / "project.json").write_text(
        json.dumps(project_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _write_project_grant(gov)
    return {"gov": gov, "repo": repo, "home": home}


def _write_project_grant(
    gov: Path,
    *,
    auth_id: str = "auth-acmeproj",
    revision: int = 1,
    drivers: list[str] | None = None,
    task_modes: list[str] | None = None,
) -> Path:
    adir = gov / "5_tasks" / "authorizations" / auth_id
    adir.mkdir(parents=True, exist_ok=True)
    fm = {
        "record_type": "project_authorization",
        "authorization_id": auth_id,
        "revision": revision,
        "project": PROJECT,
        "status": "active",
        "approved_by_owner": True,
        "owner_approval_ref": "Owner-approved-fixture",
        "action": "grant",
        "revised_at": "2026-12-10T00:00:00Z",
        "active_from": "2026-01-01T00:00:00Z",
        "expires_at": "",
        "quota_mode": "observe",
        "max_tasks": 0,
        "lanes": [
            {
                "repo": REPO_NAME,
                "task_modes": task_modes or ["code", "validation", "docs", "governance"],
                "drivers": drivers if drivers is not None else [DRIVER],
            }
        ],
        "hosts": ["devhost"],
        "launch_harnesses": ["pi", "claude-code"],
        "zones_open": [],
        "supersedes_policies": [],
        "previous_revision": None,
        "notes": "fixture project authorization",
    }
    path = adir / f"r{revision:04d}.md"
    path.write_text(render_markdown(fm, "# Fixture Authorization\n"), encoding="utf-8")
    return path


def _write_card(
    gov: Path,
    task_id: str,
    *,
    queue_state: str = "claimed",
    task_mode: str = "code",
    instance: str = EXEC_INST,
    harness: str = "pi",
    extra: dict[str, Any] | None = None,
) -> Path:
    fm: dict[str, Any] = {
        "task_id": task_id,
        "title": f"Task {task_id}",
        "project": PROJECT,
        "task_mode": task_mode,
        "task_class": "standard",
        "priority": "high",
        "status": queue_state,
        "assigned_to": instance,
        "agent_instance": instance,
        "context_bundle": instance,
        "claimed_by": instance,
        "created_by": DRIVER,
        "needs_owner": False,
        "output_target": "src/",
        "artifact_policy": "formal_write",
        "harness": harness,
        "audit": "required",
        "audit_by": AUDIT_INST,
        "lane": {"repo": REPO_NAME, "paths": ["src/"], "roles": ["executor"]},
    }
    if extra:
        fm.update(extra)
    card_path = gov / "5_tasks" / "queue" / queue_state / f"{task_id.lower()}.md"
    card_path.write_text(render_markdown(fm, f"# {task_id}\n"), encoding="utf-8")
    return card_path


def _write_gate_claim(
    gov: Path,
    task_id: str,
    *,
    claim_id: str,
    actor: str = EXEC_INST,
    target_branch: str | None = None,
    claimed_at: str = "2026-12-10T10:00:00Z",
) -> Path:
    cdir = record_dir(gov, "claims", task_id)
    cdir.mkdir(parents=True, exist_ok=True)
    fm: dict[str, Any] = {
        "record_type": RecordType.CLAIM_LOG,
        "claim_id": claim_id,
        "task_id": task_id,
        "actor": actor,
        "agent_instance": actor,
        "claimed_by": actor,
        "claimed_at": claimed_at,
    }
    if target_branch is not None:
        fm["target_branch"] = target_branch
    cpath = cdir / f"{claim_id}.md"
    cpath.write_text(render_markdown(fm, f"# Claim {claim_id}\n"), encoding="utf-8")
    return cpath


def _write_gate_return(
    gov: Path,
    task_id: str,
    *,
    return_id: str,
    artifact_subject: dict[str, Any],
    actor: str = EXEC_INST,
    returned_at: str = "2026-12-10T10:20:00Z",
) -> Path:
    rdir = record_dir(gov, "returns", task_id)
    rdir.mkdir(parents=True, exist_ok=True)
    fm: dict[str, Any] = {
        "record_type": RecordType.RETURN_RECORD,
        "return_id": return_id,
        "task_id": task_id,
        "actor": actor,
        "agent_instance": actor,
        "returned_at": returned_at,
        "result_summary": "Completed task verification",
        "artifact_subject": artifact_subject,
    }
    rpath = rdir / f"{return_id}.md"
    rpath.write_text(render_markdown(fm, f"# Return {return_id}\n"), encoding="utf-8")
    return rpath


def _write_gate_verdict(
    gov: Path,
    task_id: str,
    *,
    verdict_id: str,
    verdict_value: str = Verdict.PASS,
    return_ref: str = "",
    artifact_subject: dict[str, Any] | None = None,
    verdict_at: str = "2026-12-10T10:30:00Z",
) -> Path:
    vdir = record_dir(gov, "audit_verdicts", task_id)
    vdir.mkdir(parents=True, exist_ok=True)
    fm: dict[str, Any] = {
        "record_type": RecordType.AUDIT_VERDICT_RECORD,
        "verdict_id": verdict_id,
        "reviewed_task_id": task_id,
        "audit_task_id": f"{task_id}R",
        "actor": AUDIT_INST,
        "agent_instance": AUDIT_INST,
        "verdict": verdict_value,
        "verdict_at": verdict_at,
        "findings_summary": "Independent audit verdict",
    }
    if return_ref:
        fm["reviewed_return_record_ref"] = return_ref
    if artifact_subject is not None:
        fm["artifact_subject"] = artifact_subject
    vpath = vdir / f"{verdict_id}.md"
    vpath.write_text(render_markdown(fm, f"# Verdict {verdict_id}\n"), encoding="utf-8")
    return vpath


# ===========================================================================
# (a) Mechanical report header auto-binding + other_commit safety redline
# ===========================================================================


def test_a_branch_return_and_verdict_autobind_preserves_body_verbatim_and_pure_validator(
    isolated_env: dict[str, Path],
) -> None:
    gov, repo = isolated_env["gov"], isolated_env["repo"]
    strict_gate(gov)
    task_id = "ACME-101"
    audit_id = "ACME-101R"

    # Create card branch `card/ACME-101` with a real code change on top of `release-line`
    base_sha = _git(repo, "rev-parse", "release-line")
    _git(repo, "checkout", "-q", "-b", f"card/{task_id}", "release-line")
    (repo / "src" / "feature101.py").write_text("FEATURE = 101\n", encoding="utf-8")
    _git(repo, "add", "--", "src/feature101.py")
    _git(repo, "commit", "-qm", "implement ACME-101")
    tip_sha = _git(repo, "rev-parse", f"card/{task_id}")
    tip_tree = _git(repo, "rev-parse", f"{tip_sha}^{{tree}}")
    _git(repo, "checkout", "-q", "main")

    claim_id = f"claim_{task_id}_20261210_100000_exec"
    _write_card(
        gov,
        task_id,
        harness="claude-code",
        extra={
            "claim_id": claim_id,
            "target_branch": "release-line",
            "claimed_target_branch": "release-line",
            "claimed_base_commit": base_sha,
        },
    )
    _write_gate_claim(gov, task_id, claim_id=claim_id, target_branch="release-line")

    # Body intentionally contains leading blank line, internal `---` divider, code block, and NO trailing newline
    verbatim_body = (
        "\n# ACME-101 Return Report\n\n"
        "## 一句话结论\n"
        "ACME-101 功能实现并验证通过。\n\n"
        "---\n\n"
        "```python\n"
        "assert FEATURE == 101\n"
        "```\n"
        "Trailing line without newline"
    )
    slot = gov / "task_cards" / task_id
    slot.mkdir(parents=True, exist_ok=True)
    return_file = slot / "RETURN.md"
    # Truncated prefix commit_sha + wrong same-commit tree_hash + missing branch
    raw_initial = (
        "---\n"
        f"commit_sha: {tip_sha[:10]}\n"
        f"tree_hash: {'0' * 40}\n"
        'notes: "executor note: keep intact"\n'
        "---\n"
        + verbatim_body
    )
    return_file.write_text(raw_initial, encoding="utf-8")
    before_bytes = return_file.read_bytes()

    # Pure `validate_task_artifact` MUST keep original F180B/F204 behavior (rejects missing branch)
    pure_before = validate_task_artifact(task_id, gov)
    assert not pure_before["ok"]
    assert pure_before["category"] == "INGEST_FRONTMATTER_MISSING"

    # Dry-run preview returns exact 3 bound fields with ZERO disk writes
    preview = auto_bind_report_header(gov, task_id, kind="return", dry_run=True)
    assert preview["ok"] is True
    assert preview["wrote"] is False
    assert preview["contract"] == "branch"
    assert preview["auto_bound_fields"] == {
        "commit_sha": tip_sha,
        "tree_hash": tip_tree,
        "branch": f"card/{task_id}",
    }
    assert return_file.read_bytes() == before_bytes

    # CLI `--confirm` atomically binds mechanical header while keeping body byte-for-byte identical
    rc, out, err = _run_cli(
        ["artifact", "bind-header", "--workspace-root", str(gov), "--task-id", task_id, "--confirm", "--json"]
    )
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True and payload["wrote"] is True
    assert payload["auto_bound_fields"]["commit_sha"] == tip_sha
    assert payload["auto_bound_fields"]["tree_hash"] == tip_tree
    assert payload["auto_bound_fields"]["branch"] == f"card/{task_id}"

    after_text = return_file.read_text(encoding="utf-8")
    lines_after = after_text.splitlines(keepends=True)
    fence_end = next(i for i in range(1, len(lines_after)) if lines_after[i].strip() == "---")
    extracted_raw_body = "".join(lines_after[fence_end + 1 :])
    assert extracted_raw_body == verbatim_body
    fm_after, _ = require_frontmatter(return_file)
    assert fm_after["notes"] == "executor note: keep intact"

    # Now pure `validate_task_artifact` passes!
    pure_after = validate_task_artifact(task_id, gov)
    assert pure_after["ok"] is True, pure_after

    # Audit card verdict header auto-bind (missing commit_sha and reviewed_task_id, non-mechanical verdict=PASS filled)
    audit_claim_id = f"claim_{audit_id}_20261210_103000_audit"
    _write_card(
        gov,
        audit_id,
        task_mode="audit",
        instance=AUDIT_INST,
        extra={
            "reviewed_task_id": task_id,
            "claim_id": audit_claim_id,
            "target_branch": "release-line",
        },
    )
    _write_gate_claim(gov, audit_id, claim_id=audit_claim_id, actor=AUDIT_INST)
    _write_gate_return(
        gov,
        task_id,
        return_id=f"return_{task_id}_20261210_102000_exec",
        artifact_subject={
            "repository": REPO_NAME,
            "branch": f"card/{task_id}",
            "commit_sha": tip_sha,
            "tree_hash": tip_tree,
            "target_branch": "release-line",
        },
    )

    audit_slot = gov / "task_cards" / audit_id
    audit_slot.mkdir(parents=True, exist_ok=True)
    verdict_file = audit_slot / "RETURN.md"

    # Untouched audit template without non-mechanical `verdict` MUST be refused (never fabricate PASS)
    verdict_file.write_text("---\nverdict: (待填写 PASS | FAIL)\n---\n\n## 一句话结论\n(待填写)\n", encoding="utf-8")
    untouched = auto_bind_report_header(gov, audit_id, kind="verdict", dry_run=False)
    assert untouched["ok"] is False
    assert untouched["category"] == "INGEST_VERDICT_MISSING"

    # Auditor fills `verdict: PASS` and body summary, omitting `commit_sha` and `reviewed_task_id`
    verdict_body = "\n# Audit Report\n\n## 一句话结论\n独立审计通过。\n"
    verdict_file.write_text("---\nverdict: PASS\n---\n" + verdict_body, encoding="utf-8")
    vres = auto_bind_report_header(gov, audit_id, kind="verdict", dry_run=False)
    assert vres["ok"] is True and vres["wrote"] is True
    assert vres["auto_bound_fields"] == {
        "reviewed_task_id": task_id,
        "commit_sha": tip_sha,
    }
    assert validate_task_artifact(audit_id, gov)["ok"] is True


def test_a_ingest_auto_bind_and_project_json_flag_and_other_commit_redline(
    isolated_env: dict[str, Path],
) -> None:
    gov, repo = isolated_env["gov"], isolated_env["repo"]
    strict_gate(gov)
    task_id = "ACME-102"
    other_sha = _git(repo, "rev-parse", "main")  # Distinct real commit in repo!
    base_sha = _git(repo, "rev-parse", "release-line")

    _git(repo, "checkout", "-q", "-b", f"card/{task_id}", "release-line")
    (repo / "src" / "feature102.py").write_text("FEATURE = 102\n", encoding="utf-8")
    _git(repo, "add", "--", "src/feature102.py")
    _git(repo, "commit", "-qm", "implement ACME-102")
    tip_sha = _git(repo, "rev-parse", f"card/{task_id}")
    tip_tree = _git(repo, "rev-parse", f"{tip_sha}^{{tree}}")
    _git(repo, "checkout", "-q", "main")
    assert other_sha != tip_sha

    claim_id = f"claim_{task_id}_20261210_110000_exec"
    _write_card(
        gov,
        task_id,
        harness="claude-code",
        extra={
            "claim_id": claim_id,
            "target_branch": "release-line",
            "claimed_target_branch": "release-line",
            "claimed_base_commit": base_sha,
        },
    )
    _write_gate_claim(gov, task_id, claim_id=claim_id, target_branch="release-line")

    slot = gov / "task_cards" / task_id
    slot.mkdir(parents=True, exist_ok=True)
    return_file = slot / "RETURN.md"

    # 1. commit_sha pointing to ANOTHER real commit (`other_sha`): without auto-binding (strict profile) the return is refused;
    #    with auto-binding the card branch tip is what was delivered, so it is bound and named in a notice (AIPOS-F351).
    #    Audit reports naming another commit stay refused (below).
    for reported_other in (other_sha, other_sha[:9]):
        return_file.write_text(
            f"---\ncommit_sha: {reported_other}\ntree_hash: {tip_tree}\nbranch: card/{task_id}\n---\n\n"
            "## 一句话结论\n提交了错误基准上的报告。\n",
            encoding="utf-8",
        )
        snap = return_file.read_bytes()

        refused = ingest_task_artifact(task_id, gov, dry_run=True, auto_bind=False)
        assert refused["ok"] is False and refused["category"] == "INGEST_TIP_MISMATCH"

        res_direct = auto_bind_report_header(gov, task_id, kind="return", dry_run=True)
        assert res_direct["ok"] is True and res_direct["auto_bound_fields"] == {"commit_sha": tip_sha}
        assert len(res_direct["notices"]) == 1 and reported_other in res_direct["notices"][0] and tip_sha in res_direct["notices"][0]

        res_ingest = ingest_task_artifact(task_id, gov, dry_run=True, auto_bind=True)
        assert res_ingest["ok"] is True and any(tip_sha in w for w in res_ingest["gate_warnings"])
        assert return_file.read_bytes() == snap

    # 2. Missing frontmatter fields + `artifact ingest --auto-bind`:
    #    --dry-run previews PASS with zero writes; real ingest with injected runner binds & executes!
    return_file.write_text(
        "# ACME-102\n\n## 一句话结论\n完全省略机械头也能由门自动采集绑定。\n",
        encoding="utf-8",
    )
    no_fm_bytes = return_file.read_bytes()

    # Default (auto_bind=False, project.json auto_bind_report_headers absent=False) -> rejected
    default_ingest = ingest_task_artifact(task_id, gov, dry_run=True, auto_bind=False)
    assert default_ingest["ok"] is False
    assert default_ingest["category"] == "INGEST_FRONTMATTER_MISSING"

    # `--auto-bind --dry-run` -> ok=True, zero writes on disk!
    rc_dry, out_dry, err_dry = _run_cli(
        [
            "artifact",
            "ingest",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--auto-bind",
            "--dry-run",
            "--json",
        ]
    )
    assert rc_dry == 0, err_dry
    dry_payload = json.loads(out_dry)
    assert dry_payload["ok"] is True
    assert dry_payload["auto_bound_fields"] == {
        "commit_sha": tip_sha,
        "tree_hash": tip_tree,
        "branch": f"card/{task_id}",
    }
    assert return_file.read_bytes() == no_fm_bytes

    # Enable `project.json` `auto_bind_report_headers: true` -> `derive_next_step` & `ingest_task_artifact` auto-bind!
    pj_path = gov / "project.json"
    pj_data = json.loads(pj_path.read_text(encoding="utf-8"))
    pj_data["auto_bind_report_headers"] = "invalid-string"
    pj_path.write_text(json.dumps(pj_data, indent=2) + "\n", encoding="utf-8")
    bad_cfg = ingest_task_artifact(task_id, gov, dry_run=True)
    assert bad_cfg["ok"] is False and bad_cfg["category"] == "INGEST_CONFIG_INVALID"

    pj_data["auto_bind_report_headers"] = True
    pj_path.write_text(json.dumps(pj_data, indent=2) + "\n", encoding="utf-8")

    derived = derive_next_step(task_id, gov)
    assert derived["derivable"] is True, derived
    assert derived["verb"] == "lybra_queue_return_dry_run"
    assert return_file.read_bytes() == no_fm_bytes  # derive_next_step is strictly read-only

    executed_cmds: list[str] = []

    def fake_runner(step: dict[str, Any], _ws: Path, _conn: str | None) -> dict[str, Any]:
        executed_cmds.append(str(step.get("command") or ""))
        return {"ok": True, "exit_code": 0, "output": "recorded", "message": "ok"}

    live_ingest = ingest_task_artifact(task_id, gov, dry_run=False, execute=fake_runner)
    assert live_ingest["ok"] is True, live_ingest
    assert len(executed_cmds) == 1
    fm_bound, body_bound, warnings = parse_markdown_frontmatter(return_file.read_text(encoding="utf-8"))
    assert not warnings
    assert fm_bound["commit_sha"] == tip_sha
    assert fm_bound["tree_hash"] == tip_tree
    assert fm_bound["branch"] == f"card/{task_id}"
    assert "完全省略机械头也能由门自动采集绑定。" in body_bound


def test_a_governance_verdict_outputs_digest_autobind_and_conflict_refusal(
    isolated_env: dict[str, Path],
) -> None:
    gov = isolated_env["gov"]
    task_id = "ACME-GOV1"
    audit_id = "ACME-GOV1R"

    _write_card(
        gov,
        task_id,
        task_mode="docs",
        instance=EXEC_INST,
        harness="pi",
        extra={
            "output_target": f"task_cards/{task_id}/artifacts/",
            "lane": {"repo": "governance_root", "paths": [f"task_cards/{task_id}/artifacts/"], "roles": ["executor"]},
        },
    )
    art_dir = gov / "task_cards" / task_id / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    out_doc = art_dir / "spec.md"
    out_doc.write_text("# Governance Spec\nVerified content.\n", encoding="utf-8")
    rel_out = f"task_cards/{task_id}/artifacts/spec.md"

    ret_file = gov / "task_cards" / task_id / "RETURN.md"
    ret_file.write_text(
        render_markdown({"outputs": [rel_out]}, "# Gov Return\n\n## 一句话结论\n治理规范已产出。\n"),
        encoding="utf-8",
    )
    ret_check = validate_task_artifact(task_id, gov)
    assert ret_check["ok"] is True, ret_check
    manifest = ret_check["outputs_manifest"]
    expected_digest = str(manifest["outputs_digest"])

    _write_gate_return(
        gov,
        task_id,
        return_id=f"return_{task_id}_20261210_113000_exec",
        artifact_subject=manifest,
    )
    audit_claim = f"claim_{audit_id}_20261210_113500_audit"
    _write_card(
        gov,
        audit_id,
        task_mode="audit",
        instance=AUDIT_INST,
        extra={
            "reviewed_task_id": task_id,
            "claim_id": audit_claim,
            "lane": {"repo": "governance_root", "paths": [f"task_cards/{audit_id}/"], "roles": ["auditor"]},
        },
    )
    _write_gate_claim(gov, audit_id, claim_id=audit_claim, actor=AUDIT_INST)

    vslot = gov / "task_cards" / audit_id
    vslot.mkdir(parents=True, exist_ok=True)
    vfile = vslot / "RETURN.md"

    # Conflicting full 64-hex outputs_digest MUST be refused fail-closed
    wrong_digest = ("a" if expected_digest[0] != "a" else "b") * 64
    vfile.write_text(
        render_markdown(
            {"verdict": "PASS", "reviewed_task_id": task_id, "outputs_digest": wrong_digest},
            "# Verdict\n\n## 一句话结论\n审计结论。\n",
        ),
        encoding="utf-8",
    )
    conflict = auto_bind_report_header(gov, audit_id, kind="verdict", dry_run=False)
    assert conflict["ok"] is False
    assert conflict["category"] == "INGEST_OUTPUTS_CHANGED"

    # Missing / truncated outputs_digest is auto-bound cleanly
    vfile.write_text(
        render_markdown(
            {"verdict": "PASS", "outputs_digest": expected_digest[:12]},
            "# Verdict\n\n## 一句话结论\n审计结论。\n",
        ),
        encoding="utf-8",
    )
    bound = auto_bind_report_header(gov, audit_id, kind="verdict", dry_run=False)
    assert bound["ok"] is True and bound["wrote"] is True
    assert bound["contract"] == "governance"
    assert bound["auto_bound_fields"] == {
        "reviewed_task_id": task_id,
        "outputs_digest": expected_digest,
    }
    assert validate_task_artifact(audit_id, gov)["ok"] is True


# ===========================================================================
# (b) 9-key stable return contract across ALL branches of find_gate_pass_verdict_for_task
# ===========================================================================


def test_b_find_gate_pass_verdict_9_key_contract_and_zero_keyerror(
    isolated_env: dict[str, Path],
) -> None:
    gov, repo = isolated_env["gov"], isolated_env["repo"]
    sha_a = _git(repo, "rev-parse", "release-line")
    tree_a = _git(repo, "rev-parse", f"{sha_a}^{{tree}}")
    sha_b = _git(repo, "rev-parse", "main")
    tree_b = _git(repo, "rev-parse", f"{sha_b}^{{tree}}")

    def assert_nine_keys(res: dict[str, Any], *, expect_found: bool, expect_file: bool) -> None:
        assert set(res.keys()) == EXPECTED_9_VERDICT_KEYS
        assert res["found"] is expect_found
        if expect_file:
            assert isinstance(res["verdict_file"], str) and res["verdict_file"].endswith(".md")
            assert isinstance(res["verdict_at"], str) and len(res["verdict_at"]) > 0
        else:
            assert res["verdict_file"] is None
            assert res["verdict_at"] is None

    # 1. No verdict directory
    t_nodir = "ACME-B0"
    _write_card(gov, t_nodir)
    r_nodir = find_gate_pass_verdict_for_task(t_nodir, gov, required_commit_sha=sha_a)
    assert_nine_keys(r_nodir, expect_found=False, expect_file=False)
    chk_nodir = finalize_mod.check_task_can_finalize(t_nodir, gov, commit_sha=sha_a)
    assert chk_nodir["can_finalize"] is False and chk_nodir["verdict_record_path"] is None

    # Helper to set up an explicit target_branch card with claim + return + PASS verdict
    def setup_target_case(
        tid: str,
        *,
        return_target: str | None,
        return_sha: str = sha_a,
        return_tree: str = tree_a,
        verdict_sha: str = sha_a,
        verdict_val: str = Verdict.PASS,
        legacy: bool = False,
    ) -> Path:
        cid = f"claim_{tid}_20261210_120000_exec"
        rid = f"return_{tid}_20261210_121000_exec"
        vid = f"verdict_{tid}_20261210_122000_audit"
        _write_card(
            gov,
            tid,
            extra={
                "claim_id": cid,
                "target_branch": "release-line",
                "claimed_target_branch": "release-line",
            },
        )
        _write_gate_claim(gov, tid, claim_id=cid, target_branch="release-line")
        r_subj: dict[str, Any] = {
            "repository": REPO_NAME,
            "branch": f"card/{tid}",
            "commit_sha": return_sha,
            "tree_hash": return_tree,
        }
        if return_target is not None:
            r_subj["target_branch"] = return_target
        _write_gate_return(gov, tid, return_id=rid, artifact_subject=r_subj)
        v_subj = None if legacy else {"repository": REPO_NAME, "commit_sha": verdict_sha, "tree_hash": return_tree}
        return _write_gate_verdict(
            gov,
            tid,
            verdict_id=vid,
            verdict_value=verdict_val,
            return_ref=rid,
            artifact_subject=v_subj,
        )

    # 2. missing_target (exact KeyError crash branch of the source incident)
    vp_missing = setup_target_case("ACME-B1", return_target=None)
    r_missing = find_gate_pass_verdict_for_task("ACME-B1", gov, required_commit_sha=sha_a)
    assert_nine_keys(r_missing, expect_found=False, expect_file=True)
    assert r_missing["verdict_file"] == str(vp_missing)
    assert "TARGET_BRANCH_VERDICT_MISMATCH" in r_missing["reason"]
    chk_missing = finalize_mod.check_task_can_finalize("ACME-B1", gov, commit_sha=sha_a)
    assert chk_missing["can_finalize"] is False
    assert chk_missing["verdict_record_path"] == str(vp_missing)

    # 3. wrong_target
    vp_wrong_tgt = setup_target_case("ACME-B2", return_target="main")
    r_wrong_tgt = find_gate_pass_verdict_for_task("ACME-B2", gov, required_commit_sha=sha_a)
    assert_nine_keys(r_wrong_tgt, expect_found=False, expect_file=True)
    assert r_wrong_tgt["verdict_file"] == str(vp_wrong_tgt)
    assert "TARGET_BRANCH_VERDICT_MISMATCH" in r_wrong_tgt["reason"]
    assert finalize_mod.check_task_can_finalize("ACME-B2", gov, commit_sha=sha_a)["can_finalize"] is False

    # 4. wrong_candidate (return commit_sha != verdict commit_sha)
    vp_wrong_cand = setup_target_case("ACME-B3", return_target="release-line", return_sha=sha_a, verdict_sha=sha_b)
    r_wrong_cand = find_gate_pass_verdict_for_task("ACME-B3", gov, required_commit_sha=sha_b)
    assert_nine_keys(r_wrong_cand, expect_found=False, expect_file=True)
    assert r_wrong_cand["verdict_file"] == str(vp_wrong_cand)
    assert "same candidate" in r_wrong_cand["reason"]
    assert finalize_mod.check_task_can_finalize("ACME-B3", gov, commit_sha=sha_b)["can_finalize"] is False

    # 5. wrong_sha (verdict & return match sha_a, but caller requires sha_b)
    vp_wrong_sha = setup_target_case("ACME-B4", return_target="release-line", return_sha=sha_a, verdict_sha=sha_a)
    r_wrong_sha = find_gate_pass_verdict_for_task("ACME-B4", gov, required_commit_sha=sha_b)
    assert_nine_keys(r_wrong_sha, expect_found=False, expect_file=True)
    assert r_wrong_sha["verdict_file"] == str(vp_wrong_sha)
    assert "commit_sha 不匹配" in r_wrong_sha["reason"]
    assert finalize_mod.check_task_can_finalize("ACME-B4", gov, commit_sha=sha_b)["can_finalize"] is False

    # 6. pass (both with required_commit_sha and without required_commit_sha) + non-PASS FAIL verdict
    r_pass_exact = find_gate_pass_verdict_for_task("ACME-B4", gov, required_commit_sha=sha_a)
    assert_nine_keys(r_pass_exact, expect_found=True, expect_file=True)
    assert r_pass_exact["verdict_file"] == str(vp_wrong_sha)
    assert finalize_mod.check_task_can_finalize("ACME-B4", gov, commit_sha=sha_a)["can_finalize"] is True

    r_pass_unconstrained = find_gate_pass_verdict_for_task("ACME-B4", gov)
    assert_nine_keys(r_pass_unconstrained, expect_found=True, expect_file=True)

    vp_fail = setup_target_case("ACME-B5", return_target="release-line", verdict_val=Verdict.FAIL)
    r_fail = find_gate_pass_verdict_for_task("ACME-B5", gov, required_commit_sha=sha_a)
    assert_nine_keys(r_fail, expect_found=False, expect_file=True)
    assert r_fail["verdict_file"] == str(vp_fail)


# ===========================================================================
# (c) Fixed-candidate new return explicitly binds separate `branch` and `target_branch`
# ===========================================================================


def test_c_fixed_candidate_new_return_binds_source_branch_and_target_branch_separately(
    isolated_env: dict[str, Path],
) -> None:
    gov, repo = isolated_env["gov"], isolated_env["repo"]
    src_task = "ACME-SRC208"
    val_task = "ACME-VAL209"

    _git(repo, "checkout", "-q", "-b", f"card/{src_task}", "release-line")
    (repo / "src" / "candidate208.py").write_text("CANDIDATE = 208\n", encoding="utf-8")
    _git(repo, "add", "--", "src/candidate208.py")
    _git(repo, "commit", "-qm", "candidate build commit")
    cand_sha = _git(repo, "rev-parse", f"card/{src_task}")
    cand_tree = _git(repo, "rev-parse", f"{cand_sha}^{{tree}}")
    _git(repo, "checkout", "-q", "main")

    _write_card(
        gov,
        src_task,
        queue_state="completed",
        extra={"target_branch": "release-line", "claimed_target_branch": "release-line"},
    )
    val_claim = f"claim_{val_task}_20261210_130000_exec"
    val_card_path = _write_card(
        gov,
        val_task,
        task_mode="validation",
        extra={
            "claim_id": val_claim,
            "target_branch": "release-line",
            "claimed_target_branch": "release-line",
            "validation_source_task": src_task,
            "validation_candidate": cand_sha,
        },
    )
    _write_gate_claim(gov, val_task, claim_id=val_claim, target_branch="release-line")

    # Executor omits mechanical candidate fields; auto_bind_report_header fills source candidate triple
    vslot = gov / "task_cards" / val_task
    vslot.mkdir(parents=True, exist_ok=True)
    (vslot / "RETURN.md").write_text(
        "---\n---\n# Validation Return\n\n## 一句话结论\n候选版本真机与回归验证通过。\n",
        encoding="utf-8",
    )
    ab = auto_bind_report_header(gov, val_task, kind="return", dry_run=False)
    assert ab["ok"] is True
    assert ab["contract"] == "candidate"
    assert ab["auto_bound_fields"] == {
        "commit_sha": cand_sha,
        "tree_hash": cand_tree,
        "branch": f"card/{src_task}",
    }

    val_fm, _ = require_frontmatter(val_card_path)
    bound_subj = return_binding_subject(gov, val_task, val_fm)
    assert bound_subj is not None
    assert bound_subj["kind"] == "candidate"
    assert bound_subj["branch"] == f"card/{src_task}"
    assert bound_subj["target_branch"] == "release-line"
    assert bound_subj["branch"] != bound_subj["target_branch"]

    # Minting return + PASS verdict immediately satisfies finalize without needing historical recovery!
    rid = f"return_{val_task}_20261210_131000_exec"
    vid = f"verdict_{val_task}_20261210_132000_audit"
    _write_gate_return(gov, val_task, return_id=rid, artifact_subject=bound_subj)
    _write_gate_verdict(
        gov,
        val_task,
        verdict_id=vid,
        return_ref=rid,
        artifact_subject={"repository": REPO_NAME, "commit_sha": cand_sha, "tree_hash": cand_tree},
    )
    chk = finalize_mod.check_task_can_finalize(val_task, gov, commit_sha=cand_sha)
    assert chk["can_finalize"] is True, chk


# ===========================================================================
# (d) & (e) isomorphic recovery + full anti-forgery negative suite
# ===========================================================================


def _setup_historical_missing_target_case(
    isolated_env: dict[str, Path],
    *,
    src_task: str = "ACME-HIST208",
    val_task: str = "ACME-HIST209",
    target: str = "release-line",
) -> dict[str, Any]:
    gov, repo = isolated_env["gov"], isolated_env["repo"]
    _git(repo, "checkout", "-q", "-b", f"card/{src_task}", target)
    (repo / "src" / f"{src_task.lower()}.py").write_text("BUILD = True\n", encoding="utf-8")
    _git(repo, "add", "--", f"src/{src_task.lower()}.py")
    _git(repo, "commit", "-qm", f"build candidate for {src_task}")
    cand_sha = _git(repo, "rev-parse", f"card/{src_task}")
    cand_tree = _git(repo, "rev-parse", f"{cand_sha}^{{tree}}")
    _git(repo, "checkout", "-q", "main")

    _write_card(
        gov,
        src_task,
        queue_state="completed",
        extra={"target_branch": target, "claimed_target_branch": target},
    )
    claim_id = f"claim_{val_task}_20261118_171133_exec"
    return_id = f"return_{val_task}_20261118_171935_exec"
    verdict_id = f"verdict_{val_task}_20261118_172610_audit"

    card_path = _write_card(
        gov,
        val_task,
        task_mode="validation",
        extra={
            "claim_id": claim_id,
            "target_branch": target,
            "claimed_target_branch": target,
            "validation_source_task": src_task,
            "validation_candidate": cand_sha,
        },
    )
    claim_path = _write_gate_claim(gov, val_task, claim_id=claim_id, target_branch=target)
    # Historical fixed-candidate return_record: has source branch, lacks `target_branch`!
    return_path = _write_gate_return(
        gov,
        val_task,
        return_id=return_id,
        artifact_subject={
            "kind": "candidate",
            "repository": REPO_NAME,
            "branch": f"card/{src_task}",
            "commit_sha": cand_sha,
            "tree_hash": cand_tree,
        },
    )
    verdict_path = _write_gate_verdict(
        gov,
        val_task,
        verdict_id=verdict_id,
        return_ref=return_id,
        artifact_subject={
            "repository": REPO_NAME,
            "commit_sha": cand_sha,
            "tree_hash": cand_tree,
        },
    )
    return {
        "gov": gov,
        "repo": repo,
        "task_id": val_task,
        "target": target,
        "cand_sha": cand_sha,
        "cand_tree": cand_tree,
        "card_path": card_path,
        "claim_id": claim_id,
        "claim_path": claim_path,
        "return_id": return_id,
        "return_path": return_path,
        "verdict_id": verdict_id,
        "verdict_path": verdict_path,
    }


def test_d_historical_missing_target_recovery_dry_run_confirm_idempotent_and_finalize(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _setup_historical_missing_target_case(isolated_env)
    gov, repo, task_id = ctx["gov"], ctx["repo"], ctx["task_id"]
    cand_sha = ctx["cand_sha"]

    orig_card_sha = _sha256(ctx["card_path"])
    orig_claim_sha = _sha256(ctx["claim_path"])
    orig_return_sha = _sha256(ctx["return_path"])
    orig_verdict_sha = _sha256(ctx["verdict_path"])

    # 1. Before recovery: finalize check fails with TARGET_BRANCH_VERDICT_MISMATCH and ZERO KeyError
    pre_check = finalize_mod.check_task_can_finalize(task_id, gov, commit_sha=cand_sha)
    assert pre_check["can_finalize"] is False
    assert "TARGET_BRANCH_VERDICT_MISMATCH" in pre_check["reason"]
    assert pre_check["verdict_record_path"] == str(ctx["verdict_path"])

    # 2. CLI `artifact bind-target` default `--dry-run`: PASS with ZERO files written
    bindings_dir = record_dir(gov, "target_bindings", task_id)
    rc_dry, out_dry, err_dry = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--actor",
            DRIVER,
            "--json",
        ]
    )
    assert rc_dry == 0, err_dry
    dry_res = json.loads(out_dry)
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["wrote"] is False
    assert dry_res["target_branch"] == "release-line"
    assert not bindings_dir.exists()

    # 3. CLI `artifact bind-target --confirm`: appends immutable target_binding record; originals untouched!
    rc_cf, out_cf, err_cf = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--actor",
            DRIVER,
            "--confirm",
            "--json",
        ]
    )
    assert rc_cf == 0, err_cf
    cf_res = json.loads(out_cf)
    assert cf_res["ok"] is True
    assert cf_res["dry_run"] is False
    assert cf_res["wrote"] is True
    assert cf_res["idempotent_replay"] is False
    rec_path = Path(cf_res["record_path"])
    assert rec_path.is_file()
    assert rec_path.parent == bindings_dir
    assert len(list(bindings_dir.glob("bind_*.md"))) == 1

    # Byte-for-byte immutability of original card, claim, return, and verdict records
    assert _sha256(ctx["card_path"]) == orig_card_sha
    assert _sha256(ctx["claim_path"]) == orig_claim_sha
    assert _sha256(ctx["return_path"]) == orig_return_sha
    assert _sha256(ctx["verdict_path"]) == orig_verdict_sha

    # Included in `governance_commit.card_own_paths` automatically
    own_paths = card_own_paths(gov, task_id)
    assert f"5_tasks/records/target_bindings/{task_id}" in own_paths

    # 4. Idempotent replay on second `--confirm`: reuses exact same record, writes zero new files
    rc_rep, out_rep, err_rep = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--actor",
            DRIVER,
            "--confirm",
            "--json",
        ]
    )
    assert rc_rep == 0, err_rep
    rep_res = json.loads(out_rep)
    assert rep_res["ok"] is True
    assert rep_res["wrote"] is False
    assert rep_res["idempotent_replay"] is True
    assert rep_res["binding_id"] == cf_res["binding_id"]
    assert rep_res["record_path"] == cf_res["record_path"]
    assert len(list(bindings_dir.glob("bind_*.md"))) == 1

    # 5. Consumers (`return_record_subject`, `check_task_can_finalize`, `finalize_task`) now PASS!
    subj_after = return_record_subject(gov, task_id, ctx["return_id"])
    assert subj_after is not None and subj_after["target_branch"] == "release-line"

    post_check = finalize_mod.check_task_can_finalize(task_id, gov, commit_sha=cand_sha)
    assert post_check["can_finalize"] is True, post_check

    monkeypatch.setattr(
        finalize_mod,
        "check_stage_archive_gate",
        lambda *a, **k: {"passed": True, "message": "fixture stage archive"},
    )
    fin_res = finalize_mod.finalize_task(
        task_id=task_id,
        actor=EXEC_INST,
        workspace_root=repo,
        governance_root=gov,
        dry_run=False,
        push=False,
        deploy=False,
    )
    assert fin_res["verdict"] == Verdict.PASS, fin_res


def test_e_negative_anti_forgery_and_conflict_refusals(
    isolated_env: dict[str, Path],
) -> None:
    ctx = _setup_historical_missing_target_case(
        isolated_env,
        src_task="ACME-NEG208",
        val_task="ACME-NEG209",
    )
    gov, repo, task_id = ctx["gov"], ctx["repo"], ctx["task_id"]
    cand_sha = ctx["cand_sha"]
    bindings_dir = record_dir(gov, "target_bindings", task_id)

    # 1. Missing --actor (exit 2), unauthorized actor (exit 6), cross-project actor (exit 6), spoofed "owner" (exit 6)
    rc_empty, _, _ = _run_cli(["artifact", "bind-target", "--workspace-root", str(gov), "--task-id", task_id])
    assert rc_empty == 2

    for bad_actor in (UNAUTHORIZED_ACTOR, CROSS_PROJECT_ACTOR, "owner"):
        rc_unauth, out_unauth, _ = _run_cli(
            [
                "artifact",
                "bind-target",
                "--workspace-root",
                str(gov),
                "--task-id",
                task_id,
                "--actor",
                bad_actor,
                "--confirm",
                "--json",
            ]
        )
        assert rc_unauth == 6, out_unauth
        unauth_data = json.loads(out_unauth)
        assert unauth_data["ok"] is False
        assert unauth_data["error_code"] == "TARGET_BINDING_UNAUTHORIZED"
        assert not bindings_dir.exists()

    # 2. Hand-written forged `target_binding` YAML in `5_tasks/records/target_bindings/<ID>/`
    bindings_dir.mkdir(parents=True, exist_ok=True)
    forged_file = bindings_dir / "bind_20261210_120000_deadbeef.md"
    forged_file.write_text(
        render_markdown(
            {
                "record_type": "target_binding",
                "binding_id": "bind_20261210_120000_deadbeef",
                "task_id": task_id,
                "target_branch": "release-line",
                "return_record_ref": ctx["return_id"],
                "commit_sha": cand_sha,
                "tree_hash": ctx["cand_tree"],
            },
            "# Hand-written forged binding\n",
        ),
        encoding="utf-8",
    )
    assert verified_target_binding(gov, task_id, ctx["return_id"]) is None
    inspected = inspect_target_bindings(gov, task_id, ctx["return_id"])
    assert inspected["ok"] is False and "forged" in str(inspected["problem"])
    assert finalize_mod.check_task_can_finalize(task_id, gov, commit_sha=cand_sha)["can_finalize"] is False

    forged_attempt = bind_target_record(gov, task_id, actor=DRIVER, dry_run=False)
    assert forged_attempt["ok"] is False
    assert forged_attempt["error_code"] == "TARGET_BINDING_FORGED_OR_CORRUPT"
    forged_file.unlink()

    # 3. Original return_record ALREADY carries a conflicting `target_branch` -> refused!
    orig_return_bytes = ctx["return_path"].read_bytes()
    ret_fm, ret_body = require_frontmatter(ctx["return_path"])
    ret_fm["artifact_subject"]["target_branch"] = "main"
    ctx["return_path"].write_text(render_markdown(ret_fm, ret_body), encoding="utf-8")
    conflict_res = bind_target_record(gov, task_id, actor=DRIVER, dry_run=False)
    assert conflict_res["ok"] is False
    assert conflict_res["error_code"] == "TARGET_BINDING_CONFLICT"
    ctx["return_path"].write_bytes(orig_return_bytes)

    # 4. claim_record did NOT bind `release-line` -> refused!
    orig_claim_bytes = ctx["claim_path"].read_bytes()
    cl_fm, cl_body = require_frontmatter(ctx["claim_path"])
    cl_fm["target_branch"] = "main"
    ctx["claim_path"].write_text(render_markdown(cl_fm, cl_body), encoding="utf-8")
    claim_bad = bind_target_record(gov, task_id, actor=DRIVER, dry_run=False)
    assert claim_bad["ok"] is False
    assert claim_bad["error_code"] == "TARGET_BINDING_CLAIM_INVALID"
    ctx["claim_path"].write_bytes(orig_claim_bytes)

    # 5. Local Git repository lacks `refs/heads/<target_branch>` -> refused!
    saved_release_sha = _git(repo, "rev-parse", "release-line")
    _git(repo, "branch", "-D", "release-line")
    no_local_branch = bind_target_record(gov, task_id, actor=DRIVER, dry_run=False)
    assert no_local_branch["ok"] is False
    assert no_local_branch["error_code"] == "TARGET_BINDING_TARGET_INVALID"
    _git(repo, "branch", "release-line", saved_release_sha)

    # 6. Tamper detection: write valid target_binding, then tamper with return_record bytes -> fingerprint mismatch!
    valid_res = bind_target_record(gov, task_id, actor=DRIVER, dry_run=False)
    assert valid_res["ok"] is True and valid_res["wrote"] is True
    assert finalize_mod.check_task_can_finalize(task_id, gov, commit_sha=cand_sha)["can_finalize"] is True

    # Append a single whitespace byte to return_record -> SHA-256 fingerprint breaks -> fail-closed!
    ctx["return_path"].write_bytes(orig_return_bytes + b"\n")
    assert verified_target_binding(gov, task_id, ctx["return_id"]) is None
    tamper_check = finalize_mod.check_task_can_finalize(task_id, gov, commit_sha=cand_sha)
    assert tamper_check["can_finalize"] is False
    assert "sha256 fingerprint mismatch" in tamper_check["reason"]

    # Even if an attacker recomputes `compute_target_binding_seal` pointing `authorization_path` to a non-grant file
    ctx["return_path"].write_bytes(orig_return_bytes)
    binding_file = Path(valid_res["record_path"])
    bfm, bbody = require_frontmatter(binding_file)
    bfm["authorization_path"] = "project.json"
    bfm["authorization_sha256"] = _sha256(gov / "project.json")
    bfm["evidence_chain_seal"] = compute_target_binding_seal(bfm)
    binding_file.write_text(render_markdown(bfm, bbody), encoding="utf-8")
    assert verified_target_binding(gov, task_id, ctx["return_id"]) is None
    verdict_fm, _ = require_frontmatter(ctx["verdict_path"])
    prob = verdict_target_problem(gov, task_id, verdict_fm)
    assert prob is not None and "authorization_path escapes" in prob


# ===========================================================================
# (f) `--lang en` and schema `texts.en` strictly zero CJK
# ===========================================================================


def test_f_schema_texts_en_and_cli_lang_en_zero_cjk(
    isolated_env: dict[str, Path],
    tmp_path: Path,
) -> None:
    # 1. Schema `texts.en` for both new verbs must contain zero CJK characters
    for verb_name, decl in (
        (BIND_HEADER_VERB, bind_header_declaration()),
        (BIND_TARGET_VERB, bind_target_declaration()),
    ):
        en_texts = decl["texts"]["en"]
        assert isinstance(en_texts, dict) and en_texts
        for key, val in en_texts.items():
            _assert_zero_cjk(str(val), context=f"{verb_name}.texts.en.{key}")

    gov, repo = isolated_env["gov"], isolated_env["repo"]
    ctx = _setup_historical_missing_target_case(
        isolated_env,
        src_task="ACME-EN208",
        val_task="ACME-EN209",
    )
    task_id = ctx["task_id"]

    # 2. `bind-header --lang en` (missing report refusal, dry-run preview, confirm, other_commit refusal)
    rc1, out1, err1 = _run_cli(
        ["artifact", "bind-header", "--workspace-root", str(gov), "--task-id", task_id, "--lang", "en"]
    )
    assert rc1 == 4
    _assert_zero_cjk(out1 + err1, context="bind-header missing report --lang en")

    slot = gov / "task_cards" / task_id
    slot.mkdir(parents=True, exist_ok=True)
    ret_file = slot / "RETURN.md"
    other_sha = _git(repo, "rev-parse", "main")
    ret_file.write_text(f"---\ncommit_sha: {other_sha}\n---\n# EN Body\n", encoding="utf-8")
    rc2, out2, err2 = _run_cli(
        ["artifact", "bind-header", "--workspace-root", str(gov), "--task-id", task_id, "--confirm", "--lang", "en"]
    )
    assert rc2 == 4
    _assert_zero_cjk(out2 + err2, context="bind-header other_commit --lang en")

    ret_file.write_text("---\n---\n# EN Body\n", encoding="utf-8")
    rc3, out3, err3 = _run_cli(
        ["artifact", "bind-header", "--workspace-root", str(gov), "--task-id", task_id, "--lang", "en"]
    )
    assert rc3 == 0
    _assert_zero_cjk(out3 + err3, context="bind-header dry-run --lang en")

    rc4, out4, err4 = _run_cli(
        ["artifact", "bind-header", "--workspace-root", str(gov), "--task-id", task_id, "--confirm", "--lang", "en"]
    )
    assert rc4 == 0
    _assert_zero_cjk(out4 + err4, context="bind-header confirm --lang en")

    # 3. `bind-target --lang en` (unauthorized refusal, dry-run, confirm, idempotent replay, unresolved root)
    rc5, out5, err5 = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--actor",
            UNAUTHORIZED_ACTOR,
            "--lang",
            "en",
        ]
    )
    assert rc5 == 6
    _assert_zero_cjk(out5 + err5, context="bind-target unauthorized --lang en")

    rc6, out6, err6 = _run_cli(
        ["artifact", "bind-target", "--workspace-root", str(gov), "--task-id", task_id, "--actor", DRIVER, "--lang", "en"]
    )
    assert rc6 == 0
    _assert_zero_cjk(out6 + err6, context="bind-target dry-run --lang en")

    rc7, out7, err7 = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--actor",
            DRIVER,
            "--confirm",
            "--lang",
            "en",
        ]
    )
    assert rc7 == 0
    _assert_zero_cjk(out7 + err7, context="bind-target confirm --lang en")

    rc8, out8, err8 = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(gov),
            "--task-id",
            task_id,
            "--actor",
            DRIVER,
            "--confirm",
            "--lang",
            "en",
        ]
    )
    assert rc8 == 0
    _assert_zero_cjk(out8 + err8, context="bind-target replay --lang en")

    non_gov = tmp_path / "empty_not_gov"
    non_gov.mkdir(parents=True, exist_ok=True)
    rc9, out9, err9 = _run_cli(
        ["artifact", "bind-header", "--workspace-root", str(non_gov), "--task-id", task_id, "--lang", "en"]
    )
    assert rc9 == 4
    _assert_zero_cjk(out9 + err9, context="bind-header unresolved root --lang en")

    rc10, out10, err10 = _run_cli(
        [
            "artifact",
            "bind-target",
            "--workspace-root",
            str(non_gov),
            "--task-id",
            task_id,
            "--actor",
            DRIVER,
            "--lang",
            "en",
        ]
    )
    assert rc10 == 1
    _assert_zero_cjk(out10 + err10, context="bind-target unresolved root --lang en")
