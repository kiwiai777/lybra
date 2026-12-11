"""AIPOS-F300 (P2-2, P0-A): Tests for traceable evidence ledger and external evidence admission.

All tests run strictly inside temporary governance roots and temporary Git repositories.
Covers:
  (a) `evidence record`: dry-run zero writes -> `--confirm` immutable record -> `request_id` idempotent replay & conflict.
  (b) `evidence query`: exact PASS match, scope-disjoint incremental match, tampered/deleted file -> `stale` (`reusable=False`),
      `FAIL` and `NOT_RUN` never marked reusable.
  (c) `evidence admit`: authorized external evidence package dry-run -> `--confirm` `source_kind=external_admitted` ->
      discoverable by `evidence query` -> `request_id` idempotent replay, plus enrolled Owner authorization.
  (d) Negative anti-forgery & safety redlines: unauthorized actor, cross-project actor, manifest project mismatch,
      self-audit (`executor_identity == auditor_identity`), non-existent `commit_sha`, wrong `tree_hash`,
      log/artifact SHA-256 mismatch, missing file, plaintext credential in log or manifest -> all fail-closed, zero writes.
  (e) `--lang en` CLI output and `verbs.schema.json` `verbs.lybra_evidence.texts.en` contain zero CJK characters.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from tools.aipos_cli import aipos_cli
from tools.aipos_cli.evidence_ledger import (
    admit_external_evidence,
    evidence_declaration,
    query_reusable_evidence,
    record_evidence,
)
from tools.aipos_cli.frontmatter import require_frontmatter
from tools.aipos_cli.record_writer import render_markdown
from tools.schema_constants import RecordType
from tools.schema_loader import code_repo_schema_root, load_schema

PROJECT = "acmeproj"
REPO_NAME = "apprepo"
DRIVER = "advisor.acmeproj.devhost"
EXEC_INST = "exec.acmeproj.devhost"
AUDIT_INST = "audit.acmeproj.devhost"
OWNER_INST = "owner.acmeproj.ownerbox"

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _sha256_file(path: Path) -> str:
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


def _write_project_grant(
    gov: Path,
    *,
    auth_id: str = "auth-acmeproj",
    revision: int = 1,
    drivers: list[str] | None = None,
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
                "task_modes": ["code", "validation", "docs", "governance"],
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


def _enroll_owner_session(gov: Path, instance: str = OWNER_INST) -> Path:
    lybra_dir = gov / ".lybra"
    lybra_dir.mkdir(parents=True, exist_ok=True)
    role_file = lybra_dir / "role"
    role_file.write_text(
        json.dumps(
            {
                "schema_version": "2.0",
                "instances": {
                    instance: {
                        "role": "owner",
                        "instance": instance,
                        "project": PROJECT,
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return role_file


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Create an isolated temporary governance root and temporary Git repo with two commits."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for env_key in ("LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_LANG", "LYBRA_ACTIVE_PROJECT"):
        monkeypatch.delenv(env_key, raising=False)

    repo = tmp_path / REPO_NAME
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture Tester")
    _git(repo, "config", "user.email", "fixture@example.invalid")

    (repo / "services" / "api").mkdir(parents=True, exist_ok=True)
    (repo / "services" / "api" / "handler.py").write_text("STATUS = 'ok'\n", encoding="utf-8")
    _git(repo, "add", "--", "services/api/handler.py")
    _git(repo, "commit", "-qm", "initial api commit")
    commit1 = _git(repo, "rev-parse", "HEAD")
    tree1 = _git(repo, "rev-parse", "HEAD^{tree}")

    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "readme.md").write_text("# Docs\n", encoding="utf-8")
    _git(repo, "add", "--", "docs/readme.md")
    _git(repo, "commit", "-qm", "docs only change")
    commit2 = _git(repo, "rev-parse", "HEAD")
    tree2 = _git(repo, "rev-parse", "HEAD^{tree}")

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
    }
    (gov / "project.json").write_text(json.dumps(project_cfg, indent=2) + "\n", encoding="utf-8")
    _write_project_grant(gov)

    ev_files = tmp_path / "evidence_files"
    ev_files.mkdir(parents=True, exist_ok=True)
    log_file = ev_files / "pytest.log"
    log_file.write_text("2 passed in 0.12s\n", encoding="utf-8")
    art_file = ev_files / "junit.xml"
    art_file.write_text("<testsuite tests='2' failures='0'/>\n", encoding="utf-8")

    return {
        "gov": gov,
        "repo": repo,
        "ev_files": ev_files,
        "log_file": log_file,
        "art_file": art_file,
        "commit1": commit1,
        "tree1": tree1,
        "commit2": commit2,
        "tree2": tree2,
    }


def _ledger_files(gov: Path, task_id: str) -> list[Path]:
    d = gov / "5_tasks" / "records" / "evidence_ledger" / task_id
    return sorted(d.glob("ev_*.md")) if d.is_dir() else []


# ---------------------------------------------------------------------------
# (a) evidence record: dry-run -> confirm -> idempotent replay & conflict
# ---------------------------------------------------------------------------


def test_a_evidence_record_dry_run_confirm_and_idempotent_replay(isolated_env: dict[str, Any]) -> None:
    gov = isolated_env["gov"]
    log_file = isolated_env["log_file"]
    art_file = isolated_env["art_file"]
    log_sha = _sha256_file(log_file)
    art_sha = _sha256_file(art_file)

    # 1. Dry-run: zero writes
    dry = record_evidence(
        gov,
        task_id="TASK-101",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="linux-x86_64-py312",
        command_signature="pytest services/api",
        outcome="PASS",
        log_path=str(log_file),
        log_sha256=log_sha,
        artifacts=[{"path": str(art_file), "sha256": art_sha}],
        scope_paths=["services/api"],
        actor=DRIVER,
        executor_identity=EXEC_INST,
        provenance_ref="run:local-1",
        request_id="req-rec-001",
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["wrote"] is False
    assert dry["exit_code"] == 0
    assert _ledger_files(gov, "TASK-101") == []

    # 2. Confirm: writes immutable evidence_record with all required fields
    confirmed = record_evidence(
        gov,
        task_id="TASK-101",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="linux-x86_64-py312",
        command_signature="pytest services/api",
        outcome="PASS",
        log_path=str(log_file),
        log_sha256=log_sha,
        artifacts=[{"path": str(art_file), "sha256": art_sha}],
        scope_paths=["services/api"],
        actor=DRIVER,
        executor_identity=EXEC_INST,
        provenance_ref="run:local-1",
        request_id="req-rec-001",
        dry_run=False,
    )
    assert confirmed["ok"] is True
    assert confirmed["wrote"] is True
    assert confirmed["idempotent_replay"] is False
    files = _ledger_files(gov, "TASK-101")
    assert len(files) == 1
    assert Path(confirmed["record_path"]) == files[0]

    fm, _body = require_frontmatter(files[0])
    required_keys = {
        "evidence_id",
        "record_type",
        "project",
        "task_id",
        "repo",
        "commit_sha",
        "tree_hash",
        "env_fingerprint",
        "command_signature",
        "outcome",
        "scope_paths",
        "source_kind",
        "actor",
        "executor_identity",
        "auditor_identity",
        "log_path",
        "log_sha256",
        "artifacts",
        "provenance_ref",
        "request_id",
        "recorded_at",
    }
    assert required_keys.issubset(fm.keys())
    assert fm["record_type"] == RecordType.EVIDENCE_RECORD
    assert fm["source_kind"] == "internal_run"
    assert fm["log_sha256"] == log_sha
    assert fm["artifacts"] == [{"path": str(art_file), "sha256": art_sha}]

    # 3. Same request_id -> idempotent replay, zero extra files
    replay = record_evidence(
        gov,
        task_id="TASK-101",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="linux-x86_64-py312",
        command_signature="pytest services/api",
        outcome="PASS",
        log_path=str(log_file),
        log_sha256=log_sha,
        artifacts=[{"path": str(art_file), "sha256": art_sha}],
        scope_paths=["services/api"],
        actor=DRIVER,
        executor_identity=EXEC_INST,
        provenance_ref="run:local-1",
        request_id="req-rec-001",
        dry_run=False,
    )
    assert replay["ok"] is True
    assert replay["wrote"] is False
    assert replay["idempotent_replay"] is True
    assert replay["evidence_id"] == confirmed["evidence_id"]
    assert len(_ledger_files(gov, "TASK-101")) == 1

    # 4. Same request_id with conflicting payload -> fail-closed
    conflict = record_evidence(
        gov,
        task_id="TASK-101",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit2"],
        tree_hash=isolated_env["tree2"],
        env_fingerprint="linux-x86_64-py312",
        command_signature="pytest services/api",
        outcome="PASS",
        log_path=str(log_file),
        log_sha256=log_sha,
        request_id="req-rec-001",
        dry_run=False,
    )
    assert conflict["ok"] is False
    assert conflict["error_code"] == "EVIDENCE_REQUEST_CONFLICT"
    assert conflict["exit_code"] == 4
    assert len(_ledger_files(gov, "TASK-101")) == 1


def test_a_cli_evidence_record_and_query_roundtrip(isolated_env: dict[str, Any]) -> None:
    gov = isolated_env["gov"]
    log_file = isolated_env["log_file"]
    art_file = isolated_env["art_file"]
    art_sha = _sha256_file(art_file)

    rc, out, err = _run_cli([
        "evidence", "record",
        "--workspace-root", str(gov),
        "--task-id", "TASK-CLI-1",
        "--repo", REPO_NAME,
        "--commit-sha", isolated_env["commit1"],
        "--tree-hash", isolated_env["tree1"],
        "--env-fingerprint", "linux-py312",
        "--command", "pytest -q",
        "--outcome", "PASS",
        "--log-path", str(log_file),
        "--artifact", f"{art_file}={art_sha}",
        "--scope-path", "services/api",
        "--request-id", "cli-req-1",
        "--confirm",
        "--json",
    ])
    assert rc == 0, f"stderr={err}"
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["wrote"] is True

    rc_q, out_q, err_q = _run_cli([
        "evidence", "query",
        "--workspace-root", str(gov),
        "--repo", REPO_NAME,
        "--commit-sha", isolated_env["commit1"],
        "--command", "pytest -q",
        "--env-fingerprint", "linux-py312",
        "--json",
    ])
    assert rc_q == 0, f"stderr={err_q}"
    q_payload = json.loads(out_q)
    assert q_payload["reusable"] is True
    assert len(q_payload["matched"]) == 1
    assert q_payload["matched"][0]["evidence_id"] == payload["evidence_id"]


# ---------------------------------------------------------------------------
# (b) evidence query: exact, disjoint incremental, tampered/deleted stale, FAIL/NOT_RUN
# ---------------------------------------------------------------------------


def test_b_evidence_query_exact_disjoint_stale_and_non_pass(isolated_env: dict[str, Any]) -> None:
    gov = isolated_env["gov"]
    log_file = isolated_env["log_file"]
    art_file = isolated_env["art_file"]

    # Record PASS, FAIL, and NOT_RUN entries
    rec_pass = record_evidence(
        gov,
        task_id="TASK-201",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="env-v1",
        command_signature="pytest services/api",
        outcome="PASS",
        log_path=str(log_file),
        artifacts=[{"path": str(art_file)}],
        scope_paths=["services/api"],
        dry_run=False,
    )
    assert rec_pass["ok"] is True

    rec_fail = record_evidence(
        gov,
        task_id="TASK-202",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="env-v1",
        command_signature="pytest services/fail",
        outcome="FAIL",
        log_path=str(log_file),
        dry_run=False,
    )
    assert rec_fail["ok"] is True

    rec_not_run = record_evidence(
        gov,
        task_id="TASK-203",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="env-v1",
        command_signature="pytest services/skip",
        outcome="NOT_RUN",
        log_path=str(log_file),
        dry_run=False,
    )
    assert rec_not_run["ok"] is True

    # 1. Exact PASS match
    q_exact = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        command_signature="pytest services/api",
        env_fingerprint="env-v1",
    )
    assert q_exact["reusable"] is True
    assert len(q_exact["matched"]) == 1
    assert q_exact["matched"][0]["match_kind"] == "exact"
    assert q_exact["stale"] == []

    # 2. Incremental disjoint reuse on new commit2 when only docs/ changed
    q_disjoint = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit2"],
        tree_hash=isolated_env["tree2"],
        command_signature="pytest services/api",
        env_fingerprint="env-v1",
        changed_paths=["docs/readme.md"],
    )
    assert q_disjoint["reusable"] is True
    assert len(q_disjoint["matched"]) == 1
    assert q_disjoint["matched"][0]["match_kind"] == "scope_disjoint"
    assert q_disjoint["matched"][0]["scope_disjoint_reusable"] is True

    # 3. Overlapping changed_paths on new commit2 -> NOT reusable
    q_overlap = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit2"],
        command_signature="pytest services/api",
        env_fingerprint="env-v1",
        changed_paths=["services/api/handler.py"],
    )
    assert q_overlap["reusable"] is False
    assert q_overlap["matched"] == []

    # 4. FAIL and NOT_RUN are NEVER reusable
    q_fail = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        command_signature="pytest services/fail",
        env_fingerprint="env-v1",
    )
    assert q_fail["reusable"] is False
    assert q_fail["matched"] == []

    q_not_run = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        command_signature="pytest services/skip",
        env_fingerprint="env-v1",
    )
    assert q_not_run["reusable"] is False
    assert q_not_run["matched"] == []

    # 5. Tamper artifact file -> detected as stale, reusable=False
    art_file.write_text("<testsuite tests='2' failures='1'/>\n", encoding="utf-8")
    q_tampered = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        command_signature="pytest services/api",
        env_fingerprint="env-v1",
    )
    assert q_tampered["reusable"] is False
    assert q_tampered["matched"] == []
    assert len(q_tampered["stale"]) == 1
    assert any("artifact_sha256_mismatch" in r for r in q_tampered["stale"][0]["stale_reasons"])

    # 6. Delete log file -> detected as stale, reusable=False
    log_file.unlink()
    q_deleted = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        command_signature="pytest services/api",
        env_fingerprint="env-v1",
    )
    assert q_deleted["reusable"] is False
    assert q_deleted["matched"] == []
    assert len(q_deleted["stale"]) == 1
    assert any("log_missing" in r for r in q_deleted["stale"][0]["stale_reasons"])


# ---------------------------------------------------------------------------
# (c) evidence admit: valid external package -> queryable -> idempotent replay
# ---------------------------------------------------------------------------


def _write_manifest(
    path: Path,
    isolated_env: dict[str, Any],
    *,
    overrides: dict[str, Any] | None = None,
) -> Path:
    data: dict[str, Any] = {
        "project": PROJECT,
        "task_id": "TASK-EXT-1",
        "repo": REPO_NAME,
        "commit_sha": isolated_env["commit1"],
        "tree_hash": isolated_env["tree1"],
        "env_fingerprint": "ext-ci-linux-py312",
        "command_signature": "pytest --full",
        "outcome": "PASS",
        "scope_paths": ["services/api"],
        "evidence_kind": "audit",
        "executor_identity": EXEC_INST,
        "auditor_identity": AUDIT_INST,
        "log_path": str(isolated_env["log_file"]),
        "log_sha256": _sha256_file(isolated_env["log_file"]),
        "artifacts": [
            {
                "path": str(isolated_env["art_file"]),
                "sha256": _sha256_file(isolated_env["art_file"]),
            }
        ],
        "provenance_ref": "external-ci:job-42",
        "request_id": "ext-req-001",
    }
    if overrides:
        data.update(overrides)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def test_c_evidence_admit_dry_run_confirm_query_and_replay(isolated_env: dict[str, Any]) -> None:
    gov = isolated_env["gov"]
    manifest = _write_manifest(isolated_env["ev_files"] / "manifest.json", isolated_env)

    # 1. Dry-run: zero writes
    dry = admit_external_evidence(gov, manifest_path=manifest, actor=DRIVER, dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["wrote"] is False
    assert dry["source_kind"] == "external_admitted"
    assert _ledger_files(gov, "TASK-EXT-1") == []

    # 2. Confirm via CLI: writes external_admitted record
    rc, out, err = _run_cli([
        "evidence", "admit",
        "--workspace-root", str(gov),
        "--manifest", str(manifest),
        "--actor", DRIVER,
        "--confirm",
        "--json",
    ])
    assert rc == 0, f"stderr={err}"
    confirmed = json.loads(out)
    assert confirmed["ok"] is True
    assert confirmed["wrote"] is True
    assert confirmed["source_kind"] == "external_admitted"
    files = _ledger_files(gov, "TASK-EXT-1")
    assert len(files) == 1

    fm, _body = require_frontmatter(files[0])
    assert fm["source_kind"] == "external_admitted"
    assert fm["authorization_kind"] == "project_authorization"
    assert fm["executor_identity"] == EXEC_INST
    assert fm["auditor_identity"] == AUDIT_INST

    # 3. Queryable and reusable via `evidence query`
    q = query_reusable_evidence(
        gov,
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        command_signature="pytest --full",
        env_fingerprint="ext-ci-linux-py312",
    )
    assert q["reusable"] is True
    assert len(q["matched"]) == 1
    assert q["matched"][0]["source_kind"] == "external_admitted"
    assert q["matched"][0]["evidence_id"] == confirmed["evidence_id"]

    # 4. Same request_id -> idempotent replay
    replay = admit_external_evidence(gov, manifest_path=manifest, actor=DRIVER, dry_run=False)
    assert replay["ok"] is True
    assert replay["wrote"] is False
    assert replay["idempotent_replay"] is True
    assert replay["evidence_id"] == confirmed["evidence_id"]
    assert len(_ledger_files(gov, "TASK-EXT-1")) == 1

    # 5. Enrolled Owner is also authorized to admit external evidence
    _enroll_owner_session(gov, OWNER_INST)
    manifest_owner = _write_manifest(
        isolated_env["ev_files"] / "manifest_owner.json",
        isolated_env,
        overrides={"task_id": "TASK-EXT-OWNER", "request_id": "ext-req-owner-1"},
    )
    owner_res = admit_external_evidence(gov, manifest_path=manifest_owner, actor=OWNER_INST, dry_run=False)
    assert owner_res["ok"] is True
    assert owner_res["wrote"] is True
    assert owner_res["record"]["authorization_kind"] == "owner_role"


# ---------------------------------------------------------------------------
# (d) Negative anti-forgery & safety redlines: all fail-closed, zero writes
# ---------------------------------------------------------------------------


def test_d_negative_unauthorized_cross_project_self_audit_git_hash_and_credentials(
    isolated_env: dict[str, Any],
) -> None:
    gov = isolated_env["gov"]
    ev_files = isolated_env["ev_files"]

    # 1. Unauthorized actor
    m_unauth = _write_manifest(ev_files / "m_unauth.json", isolated_env, overrides={"task_id": "NEG-1"})
    r_unauth = admit_external_evidence(gov, manifest_path=m_unauth, actor="advisor.acmeproj.unknown", dry_run=False)
    assert r_unauth["ok"] is False
    assert r_unauth["error_code"] == "EVIDENCE_UNAUTHORIZED"
    assert r_unauth["exit_code"] == 6
    assert _ledger_files(gov, "NEG-1") == []

    # 2. Cross-project actor
    r_cross = admit_external_evidence(gov, manifest_path=m_unauth, actor="advisor.otherproj.devhost", dry_run=False)
    assert r_cross["ok"] is False
    assert r_cross["error_code"] == "EVIDENCE_UNAUTHORIZED"
    assert r_cross["exit_code"] == 6
    assert _ledger_files(gov, "NEG-1") == []

    # 3. Manifest project mismatch
    m_proj = _write_manifest(
        ev_files / "m_proj.json",
        isolated_env,
        overrides={"task_id": "NEG-2", "project": "otherproj"},
    )
    r_proj = admit_external_evidence(gov, manifest_path=m_proj, actor=DRIVER, dry_run=False)
    assert r_proj["ok"] is False
    assert r_proj["error_code"] == "EVIDENCE_UNAUTHORIZED"
    assert r_proj["exit_code"] == 6
    assert _ledger_files(gov, "NEG-2") == []

    # 4. Self-audit forbidden (executor_identity == auditor_identity)
    m_self = _write_manifest(
        ev_files / "m_self.json",
        isolated_env,
        overrides={"task_id": "NEG-3", "executor_identity": EXEC_INST, "auditor_identity": EXEC_INST},
    )
    r_self = admit_external_evidence(gov, manifest_path=m_self, actor=DRIVER, dry_run=False)
    assert r_self["ok"] is False
    assert r_self["error_code"] == "EVIDENCE_SELF_AUDIT_FORBIDDEN"
    assert r_self["exit_code"] == 4
    assert _ledger_files(gov, "NEG-3") == []

    # 5. Non-existent commit_sha in repository
    fake_commit = "a" * 40
    r_nocommit = record_evidence(
        gov,
        task_id="NEG-4",
        repo=REPO_NAME,
        commit_sha=fake_commit,
        tree_hash=isolated_env["tree1"],
        env_fingerprint="env-1",
        command_signature="pytest",
        outcome="PASS",
        log_path=str(isolated_env["log_file"]),
        dry_run=False,
    )
    assert r_nocommit["ok"] is False
    assert r_nocommit["error_code"] == "EVIDENCE_GIT_OBJECT_MISMATCH"
    assert r_nocommit["exit_code"] == 4
    assert _ledger_files(gov, "NEG-4") == []

    # 6. Wrong tree_hash for existing commit_sha
    r_badtree = record_evidence(
        gov,
        task_id="NEG-5",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree2"],
        env_fingerprint="env-1",
        command_signature="pytest",
        outcome="PASS",
        log_path=str(isolated_env["log_file"]),
        dry_run=False,
    )
    assert r_badtree["ok"] is False
    assert r_badtree["error_code"] == "EVIDENCE_GIT_OBJECT_MISMATCH"
    assert r_badtree["exit_code"] == 4
    assert _ledger_files(gov, "NEG-5") == []

    # 7. Log SHA-256 mismatch
    r_badlogsha = record_evidence(
        gov,
        task_id="NEG-6",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="env-1",
        command_signature="pytest",
        outcome="PASS",
        log_path=str(isolated_env["log_file"]),
        log_sha256="0" * 64,
        dry_run=False,
    )
    assert r_badlogsha["ok"] is False
    assert r_badlogsha["error_code"] == "EVIDENCE_HASH_MISMATCH"
    assert r_badlogsha["exit_code"] == 4
    assert _ledger_files(gov, "NEG-6") == []

    # 8. Artifact SHA-256 mismatch
    m_badart = _write_manifest(
        ev_files / "m_badart.json",
        isolated_env,
        overrides={
            "task_id": "NEG-7",
            "artifacts": [{"path": str(isolated_env["art_file"]), "sha256": "f" * 64}],
        },
    )
    r_badart = admit_external_evidence(gov, manifest_path=m_badart, actor=DRIVER, dry_run=False)
    assert r_badart["ok"] is False
    assert r_badart["error_code"] == "EVIDENCE_HASH_MISMATCH"
    assert r_badart["exit_code"] == 4
    assert _ledger_files(gov, "NEG-7") == []

    # 9. Plaintext credential in log file -> refused by credential_guard
    secret_log = ev_files / "secret.log"
    secret_log.write_text("Authorization: Bearer sk-live-9876543210abcdef1234567890\n", encoding="utf-8")
    r_cred_log = record_evidence(
        gov,
        task_id="NEG-8",
        repo=REPO_NAME,
        commit_sha=isolated_env["commit1"],
        tree_hash=isolated_env["tree1"],
        env_fingerprint="env-1",
        command_signature="pytest",
        outcome="PASS",
        log_path=str(secret_log),
        dry_run=False,
    )
    assert r_cred_log["ok"] is False
    assert r_cred_log["error_code"] == "EVIDENCE_CREDENTIAL_DETECTED"
    assert r_cred_log["exit_code"] == 4
    assert "sk-live-9876543210" not in str(r_cred_log)
    assert _ledger_files(gov, "NEG-8") == []

    # 10. Plaintext credential inside external manifest JSON -> refused by credential_guard
    m_cred = _write_manifest(
        ev_files / "m_cred.json",
        isolated_env,
        overrides={
            "task_id": "NEG-9",
            "provenance_ref": "api_key=sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        },
    )
    r_cred_manifest = admit_external_evidence(gov, manifest_path=m_cred, actor=DRIVER, dry_run=False)
    assert r_cred_manifest["ok"] is False
    assert r_cred_manifest["error_code"] == "EVIDENCE_CREDENTIAL_DETECTED"
    assert r_cred_manifest["exit_code"] == 4
    assert "sk-proj-abcdef" not in str(r_cred_manifest)
    assert _ledger_files(gov, "NEG-9") == []


# ---------------------------------------------------------------------------
# (e) Bilingual `--lang en` & schema `texts.en` zero CJK
# ---------------------------------------------------------------------------


def test_e_schema_texts_en_and_cli_lang_en_zero_cjk(isolated_env: dict[str, Any]) -> None:
    decl = evidence_declaration()
    texts = decl["texts"]
    assert set(texts["zh"].keys()) == set(texts["en"].keys())
    for key, val in texts["en"].items():
        _assert_zero_cjk(str(val), context=f"verbs.lybra_evidence.texts.en.{key}")

    # Verify schema registration in enums, transitions, and governance_root_resolution
    enums_schema = load_schema("enums", code_repo_schema_root())
    rec_values = {item["value"] for item in enums_schema["enums"]["record_type"]["values"]}
    assert "evidence_record" in rec_values

    trans_schema = load_schema("transitions", code_repo_schema_root())
    assert "evidence_ledger" in trans_schema["record_locations"]["kinds"]
    assert (
        trans_schema["record_locations"]["kinds"]["evidence_ledger"]["location"]
        == "5_tasks/records/evidence_ledger/{task_id}/ev_{timestamp}_{short}.md"
    )

    verbs_schema = load_schema("verbs", code_repo_schema_root())
    grr_cmds = set(verbs_schema["governance_root_resolution"]["commands"])
    assert {"evidence record", "evidence query", "evidence admit"}.issubset(grr_cmds)

    gov = isolated_env["gov"]
    log_file = isolated_env["log_file"]

    # CLI --lang en: record success
    rc, out, err = _run_cli([
        "evidence", "record",
        "--workspace-root", str(gov),
        "--task-id", "TASK-EN-1",
        "--repo", REPO_NAME,
        "--commit-sha", isolated_env["commit1"],
        "--tree-hash", isolated_env["tree1"],
        "--env-fingerprint", "linux-py312",
        "--command", "pytest -q",
        "--outcome", "PASS",
        "--log-path", str(log_file),
        "--confirm",
        "--lang", "en",
    ])
    assert rc == 0, f"stderr={err}"
    _assert_zero_cjk(out + err, context="CLI evidence record --lang en")

    # CLI --lang en: query
    rc_q, out_q, err_q = _run_cli([
        "evidence", "query",
        "--workspace-root", str(gov),
        "--repo", REPO_NAME,
        "--commit-sha", isolated_env["commit1"],
        "--lang", "en",
    ])
    assert rc_q == 0, f"stderr={err_q}"
    _assert_zero_cjk(out_q + err_q, context="CLI evidence query --lang en")

    # CLI --lang en: admit refusal (unauthorized)
    manifest = _write_manifest(isolated_env["ev_files"] / "m_en.json", isolated_env, overrides={"task_id": "TASK-EN-2"})
    rc_a, out_a, err_a = _run_cli([
        "evidence", "admit",
        "--workspace-root", str(gov),
        "--manifest", str(manifest),
        "--actor", "advisor.acmeproj.nobody",
        "--lang", "en",
    ])
    assert rc_a == 6
    _assert_zero_cjk(out_a + err_a, context="CLI evidence admit refusal --lang en")
