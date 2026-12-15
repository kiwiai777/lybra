"""AIPOS-F308: 已认领任务认领身份补正(claim_identity_correction, 只追加)+ 有效认领身份单源 + 裸角色名拦截。

件① `lybra queue fix-claim-identity`: 预演零写入 / 确认只追加不可变记录(原认领记录、卡面一字节不动)/ 幂等重放 / 同 request_id 不同目标冲突 /
      目标已生效零写入 / 未授权拒 / 伪造记录拒 / 各门禁错误码 / Owner 凭据路径与项目授权信封路径。
件② effective_claim_identity 三优先级(correction > claim_record > card), kickoff / 交回归属比对(valuator claim_identity)按有效身份。
件③ 裸角色名(executor)发卡拒 / 起草自动对齐 / 认领入口拒; `exec` 之类非角色夹具不误伤。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli import aipos_cli  # noqa: E402
from tools.aipos_cli.claim_identity import (  # noqa: E402
    RECORD_KIND,
    VERB,
    bare_role_name,
    claim_instance_refusal,
    compute_correction_seal,
    effective_claim_identity,
    fix_claim_identity,
    fix_claim_identity_declaration,
    fix_claim_identity_texts,
    read_claim_identity_corrections,
)
from tools.aipos_cli.draft_writer import apply_execution_defaults, publish_identity_refusals  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.next_resolver import _claimer_instance, _read_task_records, derive_next_step, kickoff_refusal  # noqa: E402
from tools.aipos_cli.queue_mutation import mutate_queue_task  # noqa: E402
from tools.aipos_cli.record_writer import record_dir, render_markdown  # noqa: E402
from tools.aipos_cli.validator import validate_task  # noqa: E402
from tools.schema_constants import RecordType  # noqa: E402
from tools.schema_loader import load_schema  # noqa: E402

CJK_RE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
PROJECT = "acmeproj"
REPO_NAME = "apprepo"
DRIVER = "advisor.acmeproj.devhost"
EXEC_INST = "exec.acmeproj.devhost"
EXEC_INST_2 = "exec.acmeproj.otherhost"
AUDIT_INST = "audit.acmeproj.devhost"
OWNER = "owner.acmeproj.devhost"
BARE = "executor"
NOW = datetime(2026, 12, 14, 12, 2, 39, tzinfo=timezone.utc)


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.invalid", "GIT_COMMITTER_NAME": "Fixture",
           "GIT_COMMITTER_EMAIL": "f@example.invalid"}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        try:
            rc = aipos_cli.main(argv)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
    return int(rc), out_buf.getvalue(), err_buf.getvalue()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """隔离治理根(含 .lybra/connection.json: Owner 与执行者凭据条目, 只按名引用)+ 临时 git 仓。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key in ("LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_LANG", "LYBRA_ACTIVE_PROJECT", "LYBRA_CONNECTION_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = tmp_path / "apprepo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "--", "src/app.py")
    _git(repo, "commit", "-qm", "init")
    gov = tmp_path / "gov"
    for qstate in ("pending", "claimed", "blocked", "completed"):
        (gov / "5_tasks" / "queue" / qstate).mkdir(parents=True, exist_ok=True)
    for sub in ("records/loop_runs", "authorizations", "policies"):
        (gov / "5_tasks" / sub).mkdir(parents=True, exist_ok=True)
    (gov / "task_cards").mkdir(parents=True, exist_ok=True)
    (gov / "project.json").write_text(json.dumps({
        "project": PROJECT, "schema_version": "1.0", "code_repo": str(repo),
        "repos": {"default": REPO_NAME, "items": {REPO_NAME: str(repo)}, "no_deploy": [REPO_NAME]},
        "paths": {"queue_root": "5_tasks/queue", "records_root": "5_tasks/records", "task_cards_root": "task_cards",
                  "return_root": "task_cards", "verdict_root": "task_cards", "loop_runs_root": "5_tasks/records/loop_runs",
                  "authorizations_root": "5_tasks/authorizations", "policies_root": "5_tasks/policies"},
        "execution": {"default_mode": "subagent", "subagent_executor": EXEC_INST, "pi_executor": EXEC_INST, "auditor": AUDIT_INST},
    }, indent=2) + "\n", encoding="utf-8")
    (gov / ".lybra").mkdir(parents=True, exist_ok=True)
    (gov / ".lybra" / "connection.json").write_text(json.dumps({"tokens": [
        {"role": role, "agent_instance": inst, "token_ref": ref, "token": "fixture-placeholder", "fingerprint": "sha256:fixture"}
        for role, inst, ref in (("owner", OWNER, "svc-owner"), ("executor", EXEC_INST, "svc-exec"), ("executor", EXEC_INST_2, "svc-exec-other"))
    ]}), encoding="utf-8")
    _write_project_grant(gov)
    for inst, role in ((EXEC_INST, "executor"), (EXEC_INST_2, "executor"), (AUDIT_INST, "auditor"), (OWNER, "owner")):
        _land(gov, inst, role)
    return {"gov": gov, "repo": repo, "home": home}


def _land(gov: Path, instance: str, role: str, *, harness: str = "pi") -> None:
    """接入日志 land 行(产品唯一渲染 _trail_line + 唯一写口 _write_trail_line; 含 workstation= 工位位置)。"""
    from tools.aipos_cli.enrollment import _trail_line, _write_trail_line, enrollment_trail_path

    host = instance.rsplit(".", 1)[-1]
    _write_trail_line(enrollment_trail_path(gov), _trail_line(action="land", code_id="enroll_fixture", role=role, instance=instance, project=PROJECT,
                                                              by="(agent-enroll)", reason=f"fixture land harness={harness} host={host} workstation=/workstations/{instance}"))


def _write_project_grant(gov: Path, *, drivers: list[str] | None = None, auth_id: str = "auth-acmeproj") -> Path:
    adir = gov / "5_tasks" / "authorizations" / auth_id
    adir.mkdir(parents=True, exist_ok=True)
    fm = {
        "record_type": "project_authorization", "authorization_id": auth_id, "revision": 1, "project": PROJECT, "status": "active",
        "approved_by_owner": True, "owner_approval_ref": "Owner-approved-fixture", "action": "grant", "revised_at": "2026-12-10T00:00:00Z",
        "active_from": "2026-01-01T00:00:00Z", "expires_at": "", "quota_mode": "observe", "max_tasks": 0,
        "lanes": [{"repo": REPO_NAME, "task_modes": ["code", "validation", "docs", "governance"], "drivers": drivers or [DRIVER]}],
        "hosts": ["devhost"], "launch_harnesses": ["pi", "claude-code"], "zones_open": [], "supersedes_policies": [], "previous_revision": None,
        "notes": "fixture project authorization",
    }
    path = adir / "r0001.md"
    path.write_text(render_markdown(fm, "# Fixture Authorization\n"), encoding="utf-8")
    return path


def _grant_fm(*, drivers: list[str] | None = None, auth_id: str = "auth-acmeproj") -> dict[str, Any]:
    """项目授权 r0001 的 frontmatter(与 _write_project_grant 同一形; 修订夹具据此叠加改动)。"""
    return {
        "record_type": "project_authorization", "authorization_id": auth_id, "revision": 1, "project": PROJECT, "status": "active",
        "approved_by_owner": True, "owner_approval_ref": "Owner-approved-fixture", "action": "grant", "revised_at": "2026-12-10T00:00:00Z",
        "active_from": "2026-01-01T00:00:00Z", "expires_at": "", "quota_mode": "observe", "max_tasks": 0,
        "lanes": [{"repo": REPO_NAME, "task_modes": ["code", "validation", "docs", "governance"], "drivers": drivers or [DRIVER]}],
        "hosts": ["devhost"], "launch_harnesses": ["pi", "claude-code"], "zones_open": [], "supersedes_policies": [], "previous_revision": None,
        "notes": "fixture project authorization",
    }


def _revise_grant(gov: Path, changes: dict[str, Any], *, revision: int = 2, auth_id: str = "auth-acmeproj") -> Path:
    """项目授权追加修订 r000N(覆盖 r0001; 维度改动 = changes)。"""
    fm = {**_grant_fm(auth_id=auth_id), **changes, "revision": revision, "previous_revision": revision - 1, "action": "revise",
          "revised_at": "2026-12-12T00:00:00Z"}
    path = gov / "5_tasks" / "authorizations" / auth_id / f"r{revision:04d}.md"
    path.write_text(render_markdown(fm, f"# Fixture Authorization r{revision}\n"), encoding="utf-8")
    return path


def _write_card(gov: Path, task_id: str, *, queue_state: str = "claimed", claimed_by: str = BARE, extra: dict[str, Any] | None = None) -> Path:
    """实撞形: 卡面 claimed_by / agent_instance 被写成裸角色名 executor, assigned_to 才是具体实例。"""
    fm: dict[str, Any] = {
        "task_id": task_id, "title": f"Task {task_id}", "project": PROJECT, "task_mode": "code", "task_class": "standard", "priority": "high",
        "status": queue_state, "assigned_to": EXEC_INST, "agent_instance": claimed_by, "context_bundle": "t", "claimed_by": claimed_by,
        "claimed_at": "2026-12-10T10:00:00Z", "claim_id": f"CLAIM_{task_id}_aaaabbbb", "active_session_id": f"session_{task_id}_ccccdddd",
        "created_by": DRIVER, "needs_owner": False, "output_target": "src/", "artifact_policy": "formal_write", "harness": "pi",
        "audit": "required", "audit_by": AUDIT_INST, "lane": {"repo": REPO_NAME, "paths": ["src/"], "roles": ["executor"]},
    }
    if queue_state != "claimed":
        fm["status"] = queue_state
        for key in ("claimed_by", "claimed_at", "claim_id", "active_session_id"):
            fm.pop(key, None)
    if extra:
        fm.update(extra)
    card_path = gov / "5_tasks" / "queue" / queue_state / f"{task_id.lower()}.md"
    card_path.write_text(render_markdown(fm, f"# {task_id}\n"), encoding="utf-8")
    return card_path


def _write_gate_claim(gov: Path, task_id: str, *, claim_id: str = "claim_20261214_100000_executor", canonical: str = BARE,
                      actor: str = BARE, owner_policy_ref: str = "", submitted_by: str = "") -> Path:
    """实撞形 claim 记录: 只有 canonical_agent_instance(裸角色名), 无 agent_instance; owner_policy_ref / submitted_by 默认同真实记录(空)。"""
    cdir = record_dir(gov, "claims", task_id)
    cdir.mkdir(parents=True, exist_ok=True)
    fm = {"record_type": RecordType.CLAIM_LOG, "claim_id": claim_id, "task_id": task_id, "actor": actor, "canonical_agent_instance": canonical,
          "claim_policy": "actor_canonical", "owner_policy_ref": owner_policy_ref, "claimed_at": "2026-12-14T10:00:00Z", "session_id": f"session_{task_id}_ccccdddd",
          "submitted_by": submitted_by}
    cpath = cdir / f"{claim_id}.md"
    cpath.write_text(render_markdown(fm, f"# Claim {claim_id}\n"), encoding="utf-8")
    return cpath


def _write_forbidden_record(gov: Path, task_id: str, name: str) -> Path:
    """人肉写入的 corr_ 文件(无门生标记 / 封印)= 伪造记录。"""
    cdir = record_dir(gov, RECORD_KIND, task_id)
    cdir.mkdir(parents=True, exist_ok=True)
    path = cdir / name
    path.write_text(render_markdown({"record_type": "claim_identity_correction", "task_id": task_id, "target_instance": EXEC_INST_2,
                                     "correction_id": "corr_20261214_110000_dead", "corrected_at": "2026-12-14T11:00:00Z"}, "# forged\n"), encoding="utf-8")
    return path


def _case(env: dict[str, Any], task_id: str = "aipos-f308-t1") -> tuple[Path, Path]:
    card = _write_card(env["gov"], task_id)
    claim = _write_gate_claim(env["gov"], task_id)
    return card, claim


def _fix(gov: Path, task_id: str = "aipos-f308-t1", **kw: Any) -> dict[str, Any]:
    kw.setdefault("actor", DRIVER)
    kw.setdefault("reason", "卡面 claimed_by 误写裸角色名 executor, 实际认领实例为 exec.acmeproj.devhost")
    return fix_claim_identity(gov, task_id=task_id, target_instance=kw.pop("target_instance", EXEC_INST), now=NOW, **kw)


# ---------------------------------------------------------------------------
# 件① fix-claim-identity: 只追加补正
# ---------------------------------------------------------------------------

def test_item1_dry_run_zero_writes_then_confirm_appends_immutable_record_only(env: dict[str, Any]) -> None:
    gov = env["gov"]
    card, claim = _case(env)
    card_sha, claim_sha = _sha256(card), _sha256(claim)
    preview = _fix(gov, dry_run=True)
    assert preview["ok"] and preview["verdict"] == "PASS" and preview["wrote"] is False
    assert preview["original"]["instance"] == BARE and preview["original"]["claim_id"] == "claim_20261214_100000_executor"
    assert preview["effective"]["basis"] == "claim_record" and preview["effective"]["instance"] == BARE
    assert preview["target_instance"] == EXEC_INST and preview["authorization"]["authorization_kind"] == "project_authorization"
    assert preview["worktree"]["path"] and preview["worktree"]["state"] in {"missing", "branch_mismatch", "branch_match", "detached"}
    assert not (record_dir(gov, RECORD_KIND, "aipos-f308-t1")).exists(), "预演零写入"
    written = _fix(gov, dry_run=False, request_id="req-1")
    assert written["ok"] and written["wrote"] is True and written["seal"], written
    assert _sha256(card) == card_sha and _sha256(claim) == claim_sha, "原卡与原认领记录一字节不动"
    path = Path(written["record_path"])
    assert path.is_file() and path.parent == record_dir(gov, RECORD_KIND, "aipos-f308-t1") and path.name.startswith("corr_20261214_120239_")
    fm, body = require_frontmatter(path)
    assert fm["record_type"] == "claim_identity_correction" and fm["event_type"] == "cli_queue_fix_claim_identity"
    assert fm["correction_id"] == path.stem and fm["corrected_at"] == "2026-12-14T12:02:39Z"
    assert fm["original_instance"] == BARE and fm["target_instance"] == EXEC_INST and fm["request_id"] == "req-1" and fm["actor"] == DRIVER
    assert fm["project"] == PROJECT and fm["role_class"] == "executor" and fm["worktree_branch"] == "card/aipos-f308-t1"
    assert fm["evidence_chain_seal"] == compute_correction_seal({k: fm[k] for k in (
        "correction_id", "task_id", "original_claim_id", "original_instance", "target_instance", "actor", "request_id", "reason", "corrected_at",
        "project", "authorization_kind", "authorization_path", "authorization_ref", "authorization_sha256", "worktree_path", "worktree_branch")})
    assert "executor" in body and EXEC_INST in body
    # 幂等重放: 同 request_id 同目标 = idempotent_replay, 目录仍只有一个文件, 字节不变
    before = sorted(p.name for p in path.parent.iterdir())
    replay = _fix(gov, dry_run=False, request_id="req-1")
    assert replay["ok"] and replay["idempotent_replay"] is True and replay["wrote"] is False and replay["record_path"] == str(path)
    assert sorted(p.name for p in path.parent.iterdir()) == before
    # 同 request_id 不同目标 = 冲突
    conflict = _fix(gov, dry_run=False, request_id="req-1", target_instance=EXEC_INST_2)
    assert conflict["verdict"] == "BLOCK" and conflict["error_code"] == "CLAIM_IDENTITY_REQUEST_CONFLICT" and conflict["wrote"] is False
    # 目标已是当前有效身份 = already_effective 零写入
    again = _fix(gov, dry_run=False, request_id="req-2")
    assert again["ok"] and again["already_effective"] is True and again["wrote"] is False
    assert sorted(p.name for p in path.parent.iterdir()) == before
    # 有效身份: 本轮补正优先于 claim 记录, 卡面仍是裸角色名(只留档)
    eff = effective_claim_identity(gov, "aipos-f308-t1", require_frontmatter(card)[0])
    assert eff["instance"] == EXEC_INST and eff["basis"] == "correction" and eff["correction_id"] == written["correction_id"]
    assert require_frontmatter(card)[0]["claimed_by"] == BARE


def test_item1_unauthorized_actor_refused_with_zero_writes(env: dict[str, Any]) -> None:
    gov = env["gov"]
    _case(env)
    res = _fix(gov, dry_run=False, actor="intruder.acmeproj.devhost")
    assert res["verdict"] == "BLOCK" and res["error_code"] == "CLAIM_IDENTITY_UNAUTHORIZED" and res["wrote"] is False
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-t1").exists()


def test_item1_owner_credential_path_and_actor_cross_project(env: dict[str, Any]) -> None:
    gov = env["gov"]
    _case(env)
    conn = gov / ".lybra" / "connection.json"
    no_role = _fix(gov, actor=OWNER, token_role=None, connection_json=conn)
    assert no_role["verdict"] == "BLOCK" and no_role["error_code"] == "CLAIM_IDENTITY_UNAUTHORIZED", "无 --token-role owner 不走 Owner 路径"
    owner = _fix(gov, dry_run=False, actor=OWNER, token_role="owner", connection_json=conn, request_id="req-owner")
    assert owner["ok"] and owner["wrote"] is True and owner["authorization"]["authorization_kind"] == "owner_credential"
    assert "fixture-placeholder" not in json.dumps(owner) and "token" not in json.dumps(owner).replace("token_role", ""), "凭据值不上结果面"
    cross = _fix(gov, dry_run=False, actor="advisor.otherproj.devhost")
    assert cross["verdict"] == "BLOCK" and cross["error_code"] == "CLAIM_IDENTITY_UNAUTHORIZED" and cross["wrote"] is False


def test_item1_forged_record_is_ignored_by_derivation_and_refuses_fix(env: dict[str, Any]) -> None:
    gov = env["gov"]
    card, _claim = _case(env)
    forged = _write_forbidden_record(gov, "aipos-f308-t1", "corr_20261214_110000_dead.md")
    eff = effective_claim_identity(gov, "aipos-f308-t1", require_frontmatter(card)[0])
    assert eff["instance"] == BARE and eff["basis"] == "claim_record" and [Path(p).name for p in eff["forged"]] == [forged.name], "伪造记录不参与有效身份"
    items = read_claim_identity_corrections(gov, "aipos-f308-t1")
    assert len(items) == 1 and items[0]["_forged"] is True and items[0]["_problem"]
    res = _fix(gov, dry_run=False, request_id="req-f")
    assert res["verdict"] == "BLOCK" and res["error_code"] == "CLAIM_IDENTITY_FORGED_RECORD" and str(forged) in res["reason"]
    assert [p.name for p in forged.parent.iterdir()] == [forged.name], "伪造记录拒后零写入"


def test_item1_gate_refusals(env: dict[str, Any]) -> None:
    gov = env["gov"]
    card, _claim = _case(env)
    cases = {
        "CLAIM_IDENTITY_REASON_REQUIRED": _fix(gov, reason=""),
        "CLAIM_INSTANCE_INVALID": _fix(gov, target_instance="executor"),
        "CLAIM_IDENTITY_TARGET_INVALID": _fix(gov, target_instance="not an instance"),
        "CLAIM_IDENTITY_INSTANCE_NOT_ENROLLED": _fix(gov, target_instance="exec.unknown.devhost"),
        "CLAIM_IDENTITY_ROLE_MISMATCH": _fix(gov, target_instance=AUDIT_INST),
        "CLAIM_IDENTITY_CARD_NOT_CLAIMED": _fix(gov, task_id="aipos-f308-t2", dry_run=True),
    }
    _write_card(gov, "aipos-f308-t2", queue_state="pending")
    for code, res in cases.items():
        assert res["verdict"] == "BLOCK" and res["error_code"] == code and res["wrote"] is False, (code, res)
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-t1").exists()
    cross = _write_card(gov, "aipos-f308-t3", extra={"project": "otherproj"})
    res = _fix(gov, task_id="aipos-f308-t3")
    assert res["error_code"] == "CLAIM_IDENTITY_CROSS_PROJECT" and cross.is_file()
    tampered = _write_forbidden_record(gov, "aipos-f308-t4", "not_corr.md")
    assert effective_claim_identity(gov, "aipos-f308-t4", None)["instance"] == "" and tampered.is_file()


def test_item2_effective_identity_priorities_and_kickoff_single_source(env: dict[str, Any]) -> None:
    gov = env["gov"]
    card, _claim = _case(env)
    fm = require_frontmatter(card)[0]
    assert effective_claim_identity(gov, "aipos-f308-t1", fm)["basis"] == "claim_record", "claim 记录 > 卡面"
    assert effective_claim_identity(gov, "aipos-f308-t1", None)["basis"] == "claim_record"
    assert _claimer_instance(_read_task_records(gov, "aipos-f308-t1")) == BARE, "kickoff 取 claim 记录实例(不回落卡面)"
    _fix(gov, dry_run=False, request_id="req-p")
    assert effective_claim_identity(gov, "aipos-f308-t1", fm)["basis"] == "correction", "补正 > claim 记录"
    assert _claimer_instance(_read_task_records(gov, "aipos-f308-t1")) == EXEC_INST
    # 无任何记录: 缺省禁回落卡面; 只读派生允许回落
    bare_card = _write_card(gov, "aipos-f308-t5", claimed_by=EXEC_INST_2)
    assert effective_claim_identity(gov, "aipos-f308-t5", require_frontmatter(bare_card)[0])["instance"] == ""
    fallback = effective_claim_identity(gov, "aipos-f308-t5", require_frontmatter(bare_card)[0], allow_card_fallback=True)
    assert fallback["instance"] == EXEC_INST_2 and fallback["basis"] == "card"
    # 交回归属比对按有效身份: 卡面 claimed_by=executor(历史错名), 有效身份=EXEC_INST → 本人交回不拦, 他人仍拦
    task = {"task_id": "aipos-f308-t1", "queue_state": "claimed", "metadata": {**fm}, "parse_errors": [], "frontmatter_status": "ok",
            "verdict": None, "authority_findings": [], "authority_verdict": None, "effective_truth": {}, "recommended_action": None, "repo_root": str(gov)}
    # AIPOS-F311 件①: 带 repo_root 的真实卡未显式传入时自动解析有效认领身份(本轮补正 → EXEC_INST): 本人放行、他人仍拦(根治 queue close 误拒)
    auto = validate_task(task, current_actor=EXEC_INST)
    assert "Task is claimed by another actor" not in auto["blocking_reasons"] and auto["claimed_identity"] == EXEC_INST \
        and auto["claimed_identity_basis"] == "correction"
    assert "Task is claimed by another actor" in validate_task(task, current_actor=EXEC_INST_2)["blocking_reasons"]
    # 无 repo_root 的内存单测 = 历史行为保留(比对卡面 claimed_by)
    in_memory = {**task, "repo_root": None}
    assert "Task is claimed by another actor" in validate_task(in_memory, current_actor=EXEC_INST)["blocking_reasons"], "历史行为保留(无 repo_root 未传有效身份)"
    assert "Task is claimed by another actor" not in validate_task(task, current_actor=EXEC_INST, claim_identity=EXEC_INST)["blocking_reasons"]
    assert "Task is claimed by another actor" in validate_task(task, current_actor=EXEC_INST_2, claim_identity=EXEC_INST)["blocking_reasons"]


# ---------------------------------------------------------------------------
# 件③ 裸角色名: 发卡拒 / 起草对齐 / 认领拒
# ---------------------------------------------------------------------------

def test_item3_bare_role_name_predicate() -> None:
    assert bare_role_name("executor", REPO_ROOT) == (True, "executor")
    assert bare_role_name("auditor", REPO_ROOT) == (True, "auditor")
    assert bare_role_name("owner-dispatch", REPO_ROOT) == (True, "owner-dispatch")
    assert bare_role_name("exec", REPO_ROOT) == (False, ""), "非角色短名不是裸角色名(夹具 exec 不误伤)"
    assert bare_role_name(EXEC_INST, REPO_ROOT) == (False, "") and bare_role_name("", REPO_ROOT) == (False, "")


def test_item3_publish_refuses_bare_role_and_draft_aligns(env: dict[str, Any]) -> None:
    gov = env["gov"]
    base = {"task_id": "aipos-f308-p1", "title": "t", "project": PROJECT, "task_mode": "code", "priority": "high", "status": "pending",
            "created_by": DRIVER, "needs_owner": False, "output_target": "src/", "artifact_policy": "formal_write", "harness": "pi", "audit": "required"}
    bare = publish_identity_refusals(gov, {**base, "assigned_to": BARE, "agent_instance": BARE, "audit_by": AUDIT_INST})
    assert bare[1]["bare_role_name"] is True and any("PUBLISH_AGENT_INSTANCE_INVALID" in r and "assigned_to=executor" in r for r in bare[0])
    audit_bare = publish_identity_refusals(gov, {**base, "assigned_to": EXEC_INST, "audit_by": "auditor"})
    assert any("PUBLISH_AGENT_INSTANCE_INVALID" in r and "audit_by=auditor" in r for r in audit_bare[0])
    conflict = publish_identity_refusals(gov, {**base, "assigned_to": EXEC_INST, "agent_instance": EXEC_INST_2, "audit_by": AUDIT_INST})
    assert any("矛盾" in r for r in conflict[0])
    ok = publish_identity_refusals(gov, {**base, "assigned_to": EXEC_INST, "agent_instance": EXEC_INST, "audit_by": AUDIT_INST})
    assert ok[0] == [] and ok[1]["instances"]["assigned_to"]["enrolled"] is True
    # 起草自动对齐: agent_instance 裸角色名 + assigned_to 具体实例 → agent_instance = assigned_to; 两者皆裸留给发卡拒
    meta = {**base, "assigned_to": EXEC_INST, "agent_instance": BARE, "audit_by": AUDIT_INST}
    assert apply_execution_defaults(meta, gov) == [] and meta["agent_instance"] == EXEC_INST
    both = {**base, "assigned_to": BARE, "agent_instance": BARE, "audit_by": AUDIT_INST}
    assert apply_execution_defaults(both, gov) == [] and both["agent_instance"] == BARE, "不在起草里猜具体实例"
    # 裸治理根(无接入登记、未声明 execution)也拒裸角色名
    bare_gov = env["home"] / "bare_gov"
    bare_gov.mkdir()
    refusals, view = publish_identity_refusals(bare_gov, {**base, "assigned_to": BARE, "audit_by": AUDIT_INST})
    assert view["bare_role_name"] is True and any("PUBLISH_AGENT_INSTANCE_INVALID" in r for r in refusals)
    assert publish_identity_refusals(bare_gov, {**base, "assigned_to": "exec.probe", "audit_by": AUDIT_INST})[0] == []


def test_item3_claim_gate_refuses_bare_role_but_not_instance(env: dict[str, Any]) -> None:
    from tools.aipos_cli.agent_profiles import load_agent_profiles

    gov = env["gov"]
    _write_card(gov, "aipos-f308-c1", queue_state="pending")
    profiles = load_agent_profiles(gov)
    refused = mutate_queue_task(gov, "claim", task_id="aipos-f308-c1", actor=BARE, dry_run=False, profiles=profiles, with_records=True)
    assert refused.get("wrote") is not True and refused["error_code"] == "CLAIM_INSTANCE_INVALID"
    assert any("AIPOS-F308" in r and BARE in r for r in refused["blocking_reasons"])
    assert (gov / "5_tasks" / "queue" / "pending" / "aipos-f308-c1.md").is_file()
    _write_card(gov, "aipos-f308-c2", queue_state="pending")
    # 未接入但形合的实例名: 不在 F308 裸角色名判据内(接入核验归 AIPOS-F143 接入门, 本处零回归)
    unknown = mutate_queue_task(gov, "claim", task_id="aipos-f308-c2", actor="exec.unknown.devhost", dry_run=False, profiles=profiles, with_records=True)
    assert not any("AIPOS-F308" in r and "裸角色名" in r for r in (unknown.get("blocking_reasons") or [])), unknown.get("blocking_reasons")
    assert claim_instance_refusal(gov, "exec.unknown.devhost") is None
    step = derive_next_step("aipos-f308-c1", gov)
    assert step["derivable"] is False and "CLAIM_INSTANCE_INVALID" in json.dumps(step, ensure_ascii=False), "推导不派生裸角色名认领"


# ---------------------------------------------------------------------------
# CLI 薄壳 + 声明
# ---------------------------------------------------------------------------

def test_cli_dry_run_confirm_json_landing_and_lang_en_zero_cjk(env: dict[str, Any]) -> None:
    gov = env["gov"]
    _case(env)
    from test_aipos_f73d_loop_driver import init_governance_repo

    init_governance_repo(gov)  # 治理仓 + 临时远端裸仓(落账 = 提交并推送)
    common = ["queue", "fix-claim-identity", "--workspace-root", str(gov), "--task-id", "aipos-f308-t1", "--target-instance", EXEC_INST,
              "--reason", "claimed_by written as bare role name", "--actor", DRIVER, "--connection-json", str(gov / ".lybra" / "connection.json")]
    rc, out, err = _run_cli([*common, "--dry-run", "--json", "--lang", "en"])
    preview = json.loads(out)
    assert rc == 0 and preview["ok"] and preview["wrote"] is False and preview["dry_run"] is True and not CJK_RE.search(out)
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-t1").exists()
    rc, out, err = _run_cli([*common, "--confirm", "--json", "--lang", "en", "--request-id", "req-cli"])
    written = json.loads(out)
    assert rc == 0 and written["wrote"] is True and written["landing"]["landed"] is True, (rc, out, err)
    # 动词自身文案 en 零 CJK(落账 operations 行来自 governance_commit, 不在本动词文案面)
    assert not CJK_RE.search(json.dumps({k: v for k, v in written.items() if k != "landing"}, ensure_ascii=False))
    record_rel = Path(written["record_path"]).relative_to(gov).as_posix()
    committed = _git(gov, "log", "-1", "--name-only", "--format=%s")
    assert record_rel in committed.splitlines() and "fix-claim-identity" in committed, "补正记录经 governance_commit 落账"
    assert written["landing"]["committed"] is True and written["landing"]["pushed"] is True
    rc, out, err = _run_cli([*common, "--confirm", "--json", "--request-id", "req-cli"])
    assert rc == 0 and json.loads(out)["idempotent_replay"] is True
    rc, out, err = _run_cli([*common, "--confirm", "--lang", "zh", "--request-id", "req-cli-2"])
    assert rc == 0 and "目标已是当前有效认领身份" in (out + err) and "原认领" in out, (out, err)
    rc, out, err = _run_cli([*common, "--confirm", "--actor", "intruder.acmeproj.devhost", "--json"])
    assert rc != 0 and json.loads(out)["error_code"] == "CLAIM_IDENTITY_UNAUTHORIZED"
    rc, out, err = _run_cli([*common, "--confirm", "--actor", "intruder.acmeproj.devhost", "--lang", "en"])
    assert rc != 0 and "CLAIM_IDENTITY_UNAUTHORIZED" in err and not CJK_RE.search(err), err
    rc, out, err = _run_cli(["queue", "fix-claim-identity", "--workspace-root", str(gov), "--task-id", "aipos-f308-t1", "--actor", DRIVER])
    assert rc != 0 and "usage" in (out + err).lower()


def test_schema_declarations() -> None:
    decl = fix_claim_identity_declaration()
    assert decl["cli_command"] == "lybra queue fix-claim-identity" and decl["single_implementation"] == "tools/aipos_cli/claim_identity.fix_claim_identity"
    assert decl["phase"] == "owner" and {"task_id", "target_instance", "reason", "actor"} <= set(decl["parameters"]["required"]) and {"dry_run", "confirm"} <= set(decl["parameters"]["properties"])
    for code in ("CLAIM_IDENTITY_CARD_NOT_CLAIMED", "CLAIM_IDENTITY_LOOP_ACTIVE", "CLAIM_IDENTITY_INSTANCE_NOT_ENROLLED", "CLAIM_IDENTITY_ROLE_MISMATCH",
                 "CLAIM_IDENTITY_EXECUTION_MODE_MISMATCH", "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE", "CLAIM_IDENTITY_CROSS_PROJECT", "CLAIM_IDENTITY_UNAUTHORIZED",
                 "CLAIM_IDENTITY_REASON_REQUIRED", "CLAIM_IDENTITY_REQUEST_CONFLICT", "CLAIM_IDENTITY_TARGET_INVALID", "CLAIM_IDENTITY_GOVERNANCE_UNRESOLVED",
                 "CLAIM_IDENTITY_FORGED_RECORD", "CLAIM_INSTANCE_INVALID", "PUBLISH_AGENT_INSTANCE_INVALID"):
        assert code in decl["error_codes"], code
    enums = load_schema("enums")
    kinds = load_schema("transitions")["record_locations"]["kinds"]
    assert VERB in load_schema("verbs")["verbs"] and "corr_" in kinds["claim_identity_corrections"]["location"], "记录位置声明"
    record_types = [item["value"] for item in enums["enums"]["record_type"]["values"]]
    assert "claim_identity_correction" in record_types, "记录类型登记"
    en = fix_claim_identity_texts("en")
    assert en and not any(CJK_RE.search(str(v)) for v in en.values()), "en 文案零 CJK"
    assert load_schema("enums")["claim_identity"]["basis"] == ["correction", "claim_record", "card"]
    assert load_schema("transitions")["record_authenticity"]["submission_identity"]["effective_identity_rule"], "transitions 声明有效身份规则"


# ---------------------------------------------------------------------------
# 件① 原认领授权范围 — AIPOS-F308R P0 回归: 项目授权按驱动方身份判 + 目标主机核验
# ---------------------------------------------------------------------------

def test_item1_project_authorization_scope_judged_by_driver_identity_and_target_host(env: dict[str, Any]) -> None:
    """实撞形: claim 记录 owner_policy_ref 指向项目授权(车道 drivers = 派发顾问, hosts = [devhost]), 执行实例不是 drivers。
    按驱动方身份(claim.submitted_by → 卡面 created_by)判授权有效 + 车道 / 任务类型覆盖, 另核目标实例主机 ∈ hosts。"""
    gov = env["gov"]
    _case(env)
    _write_gate_claim(gov, "aipos-f308-t1", owner_policy_ref="auth-acmeproj")  # 覆盖夹具 claim(真实记录 submitted_by 为空)
    preview = _fix(gov, dry_run=True)
    assert preview["ok"] and preview["verdict"] == "PASS", preview
    assert preview["auth_scope"] == {"policy_ref": "auth-acmeproj", "applicable": True, "driver": DRIVER, "ref_kind": "project_authorization",
                                     "judged_by": "driver", "policy_id": "auth-acmeproj", "hosts": ["devhost"], "target_host": "devhost"}
    written = _fix(gov, dry_run=False, request_id="req-auth")
    assert written["ok"] and written["wrote"] is True and written["authorization"]["authorization_kind"] == "project_authorization"
    assert effective_claim_identity(gov, "aipos-f308-t1")["instance"] == EXEC_INST
    # claim 记录带 submitted_by(门生记录的提交身份)= 驱动方第一来源, 优先于卡面 created_by
    _write_card(gov, "aipos-f308-a1", extra={"created_by": "advisor.acmeproj.otherhost"})
    _write_gate_claim(gov, "aipos-f308-a1", owner_policy_ref="auth-acmeproj", submitted_by=DRIVER)
    assert _fix(gov, task_id="aipos-f308-a1", dry_run=True)["auth_scope"]["driver"] == DRIVER
    # 目标主机越界: exec.acmeproj.otherhost 不在 hosts=[devhost] → 拒, 零写入, 已落补正记录不变
    out = _fix(gov, target_instance=EXEC_INST_2, dry_run=False, request_id="req-host")
    assert out["verdict"] == "BLOCK" and out["error_code"] == "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE" and out["wrote"] is False, out
    assert "otherhost" in out["reason"] and "devhost" in out["reason"]
    assert sorted(p.name for p in record_dir(gov, RECORD_KIND, "aipos-f308-t1").iterdir()) == [Path(written["record_path"]).name]


def test_item1_project_authorization_revoked_expired_or_uncovered_refused_zero_writes(env: dict[str, Any]) -> None:
    """授权被撤销 / 到期 / 车道任务类型不覆盖 / 驱动方不在车道 → 全部拒 CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE, 零写入, 原卡与 claim 记录不动。"""
    gov = env["gov"]
    card, claim = _case(env)
    _write_gate_claim(gov, "aipos-f308-t1", owner_policy_ref="auth-acmeproj")
    shas = (_sha256(card), _sha256(claim))
    cases = {
        "revoked": dict(status="revoked"),
        "expired": dict(expires_at="2026-12-01T00:00:00Z"),
        "lane_task_mode_uncovered": dict(lanes=[{"repo": REPO_NAME, "task_modes": ["docs"], "drivers": [DRIVER]}]),
        "driver_not_in_lane": dict(lanes=[{"repo": REPO_NAME, "task_modes": ["code", "docs"], "drivers": [AUDIT_INST]}]),
    }
    for label, changes in cases.items():
        _revise_grant(gov, changes)
        res = _fix(gov, dry_run=False, request_id=f"req-{label}")
        assert res["verdict"] == "BLOCK" and res["error_code"] == "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE" and res["wrote"] is False, (label, res)
        assert res["auth_scope"]["judged_by"] == "driver" and res["auth_scope"]["reasons"], label
        assert not record_dir(gov, RECORD_KIND, "aipos-f308-t1").exists(), label
    assert (_sha256(card), _sha256(claim)) == shas
    # 驱动方身份不可推导(claim 无 submitted_by 且卡面无 created_by / draft_created_by)= 拒(fail-closed)
    _write_card(gov, "aipos-f308-n1", extra={"created_by": None})
    _write_gate_claim(gov, "aipos-f308-n1", owner_policy_ref="auth-acmeproj")
    nodriver = _fix(gov, task_id="aipos-f308-n1", dry_run=True)
    assert nodriver["verdict"] == "BLOCK" and nodriver["error_code"] == "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE" and "驱动方身份不可推导" in nodriver["reason"]
    # 驱动方身份不可判(卡面 created_by 不是本项目已登记角色的实例)= 拒(fail-closed)
    _write_card(gov, "aipos-f308-n2", extra={"created_by": "somebody.example.org"})
    _write_gate_claim(gov, "aipos-f308-n2", owner_policy_ref="auth-acmeproj")
    unknown = _fix(gov, task_id="aipos-f308-n2", dry_run=True)
    assert unknown["verdict"] == "BLOCK" and unknown["error_code"] == "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE" and "身份不可判" in unknown["reason"]


def test_item1_legacy_envelope_accepts_driver_or_target(env: dict[str, Any]) -> None:
    """旧 owner_autonomy_policy 信封(agent_or_role 写驱动方): 目标实例或驱动方被覆盖即可; 两者都不覆盖 = 拒。"""
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    gov = env["gov"]
    pol_dir = gov / "5_tasks" / "policies"
    pol_dir.mkdir(parents=True, exist_ok=True)
    (pol_dir / "pol_driver.md").write_text(build_autonomy_policy_markdown(
        policy_id="pol_driver", agent_or_role=DRIVER, active_from="2026-01-01T00:00:00Z", expires_at="2999-01-01T00:00:00Z",
        max_tasks=20, owner_approval_ref="test-envelope", task_selector_task_mode="code"), encoding="utf-8")
    (pol_dir / "pol_other.md").write_text(build_autonomy_policy_markdown(
        policy_id="pol_other", agent_or_role="advisor.acmeproj.otherhost", active_from="2026-01-01T00:00:00Z", expires_at="2999-01-01T00:00:00Z",
        max_tasks=20, owner_approval_ref="test-envelope", task_selector_task_mode="code"), encoding="utf-8")
    _case(env)
    _write_gate_claim(gov, "aipos-f308-t1", owner_policy_ref="pol_driver")
    preview = _fix(gov, dry_run=True)
    assert preview["ok"] and preview["auth_scope"]["ref_kind"] == "owner_autonomy_policy" and preview["auth_scope"]["policy_id"] == "pol_driver"
    assert _fix(gov, dry_run=False, request_id="req-pol")["wrote"] is True
    _write_card(gov, "aipos-f308-p1")
    _write_gate_claim(gov, "aipos-f308-p1", owner_policy_ref="pol_other")
    other = _fix(gov, task_id="aipos-f308-p1", dry_run=False, request_id="req-pol2")
    assert other["verdict"] == "BLOCK" and other["error_code"] == "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE" and other["wrote"] is False, other
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-p1").exists()


# ---------------------------------------------------------------------------
# ★验收 行为: (a) 补正前拒 (b) 原分支 / 工作树完好 (c) 补正后全链指向目标实例 (e) 三门禁负例零写入
# ---------------------------------------------------------------------------

def _kickoff(gov: Path, task_id: str, actor: str) -> tuple[dict[str, str] | None, dict[str, Any]]:
    """kickoff_refusal 全参形 + render_kickoff_brief 实跑 → (refusal | None, {ok, instance} | {ok: False, code, message})。"""
    from tools.aipos_cli.subagent_kickoff import KickoffRefused, render_kickoff_brief

    fm = require_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{task_id}.md")[0]
    refusal = kickoff_refusal(gov, task_id, actor, queue_state="claimed", card_frontmatter=fm)
    try:
        brief = render_kickoff_brief(gov, task_id, role="executor")
        return refusal, {"ok": True, "instance": brief["instance"]}
    except KickoffRefused as exc:
        return refusal, {"ok": False, "code": exc.code, "message": str(exc)}


def _ownership_blocked(gov: Path, task_id: str, actor: str) -> bool:
    """门侧账务动词(return / finalize / close)加载卡时的归属核验入口。"""
    from tools.aipos_cli.board_adapter import _load_validated_task

    return "Task is claimed by another actor" in _load_validated_task(repo_root=gov, task_id=task_id, path=None, actor=actor)[0]["blocking_reasons"]


def _n5_records(gov: Path, task_id: str) -> None:
    """执行卡推到 finalize 之后(N5): return / dispatch / verdict(PASS) / finalization 记录齐(式样同 test_aipos_f73e._n5_records,
    但不另写 claim 记录——本卡 claim 记录已由夹具给出且补正记录绑定其 claim_id)。"""
    from test_aipos_f73d_loop_driver import _fm, _ts, _write

    rec = gov / "5_tasks" / "records"
    _write(rec / "returns" / task_id / f"return_{task_id}_{_ts()}_{EXEC_INST}.md",
           _fm({"record_type": "return", "task_id": task_id, "return_id": f"return_{task_id}_x", "agent_instance": EXEC_INST,
                "returned_at": "2026-12-14T13:00:00Z", "return_status": "returned"}))
    _write(rec / "audit_dispatches" / f"{task_id}R" / "dispatch_x.md",
           _fm({"record_type": "audit_dispatch", "dispatch_id": "d", "reviewed_task_id": task_id, "dispatched_at": "2026-12-14T13:30:00Z"}))
    _write(rec / "audit_verdicts" / task_id / "verdict_x.md",
           _fm({"record_type": "audit_verdict_record", "verdict_id": f"verdict_{task_id}_x", "verdict": "PASS",
                "reviewed_task_id": task_id, "auditor_instance": AUDIT_INST, "verdict_at": "2026-12-14T14:00:00Z"}))
    _write(rec / "finalizations" / task_id / "finalization_20261214_150000.md",
           _fm({"record_type": "finalization_record", "task_id": task_id, "finalized_at": "2026-12-14T15:00:00Z",
                "deploy_status": "deployed", "commit": "c" * 40, "merge_commit": "c" * 40}))


def test_acceptance_a_b_before_correction_kickoff_refused_and_branch_worktree_preserved(env: dict[str, Any]) -> None:
    gov, repo = env["gov"], env["repo"]
    card, claim = _case(env)
    card_sha, claim_sha = _sha256(card), _sha256(claim)
    # (a) 补正前: 有效身份 = claim 记录里的裸角色名 → 目标实例 kickoff 拒 NOT_MINE; 开工稿以裸角色名拉章程必拒(KICKOFF_CHARTER_REFUSED)
    refusal, brief = _kickoff(gov, "aipos-f308-t1", EXEC_INST)
    assert refusal and refusal["code"] == "NOT_MINE" and f"认领实例={BARE}" in refusal["reason"] and f"本实例={EXEC_INST}" in refusal["reason"]
    assert brief["ok"] is False and brief["code"] == "KICKOFF_CHARTER_REFUSED" and f"实例 {BARE} 的章程不可取" in brief["message"], brief
    bare_refusal, bare_brief = _kickoff(gov, "aipos-f308-t1", BARE)
    assert bare_refusal is None and bare_brief["ok"] is False and bare_brief["code"] == "KICKOFF_CHARTER_REFUSED", "裸角色名自己也开不了工"
    assert _ownership_blocked(gov, "aipos-f308-t1", EXEC_INST), "补正前账务归属核验把目标实例当他人"
    # (b) 既有 card/<id> 分支 + 干净工作树: 预演 branch_match, 确认后分支 sha / 工作树 HEAD / status --porcelain / worktree 列表一字不动
    _git(repo, "branch", "card/aipos-f308-t1", "main")
    wt = repo / ".worktrees" / "aipos-f308-t1"
    _git(repo, "worktree", "add", str(wt), "card/aipos-f308-t1")
    before = {"branch": _git(repo, "rev-parse", "card/aipos-f308-t1"), "head": _git(wt, "rev-parse", "HEAD"), "list": _git(repo, "worktree", "list", "--porcelain")}
    preview = _fix(gov, dry_run=True)
    assert preview["ok"] and preview["worktree"]["state"] == "branch_match", preview["worktree"]
    assert Path(preview["worktree"]["path"]) == wt and preview["worktree"]["branch"] == "card/aipos-f308-t1" and preview["worktree"]["head"] == before["head"]
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-t1").exists()
    written = _fix(gov, dry_run=False, request_id="req-wt")
    assert written["ok"] and written["wrote"] is True and written["worktree"]["state"] == "branch_match"
    assert _git(repo, "rev-parse", "card/aipos-f308-t1") == before["branch"] and _git(wt, "rev-parse", "HEAD") == before["head"]
    assert subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, text=True, check=True).stdout == ""
    assert _git(repo, "worktree", "list", "--porcelain") == before["list"] and (wt / "src" / "app.py").is_file()
    assert (_sha256(card), _sha256(claim)) == (card_sha, claim_sha)
    _git(repo, "worktree", "remove", str(wt))


def test_acceptance_c_after_correction_kickoff_and_ledger_derivations_point_to_target(env: dict[str, Any]) -> None:
    from test_aipos_f73d_loop_driver import _substantive_return, _write

    gov = env["gov"]
    card, _claim = _case(env)
    assert _fix(gov, dry_run=False, request_id="req-c")["wrote"] is True
    fm = require_frontmatter(card)[0]
    # kickoff: 目标实例本人可开工; 他人拒 NOT_MINE 且指名目标实例; 开工稿实例单源 = 目标实例
    assert kickoff_refusal(gov, "aipos-f308-t1", EXEC_INST, queue_state="claimed", card_frontmatter=fm) is None
    other = kickoff_refusal(gov, "aipos-f308-t1", EXEC_INST_2, queue_state="claimed", card_frontmatter=fm)
    assert other and other["code"] == "NOT_MINE" and f"认领实例={EXEC_INST}" in other["reason"] and f"本实例={EXEC_INST_2}" in other["reason"]
    assert effective_claim_identity(gov, "aipos-f308-t1", fm, allow_card_fallback=True)["instance"] == EXEC_INST
    _refusal, brief = _kickoff(gov, "aipos-f308-t1", EXEC_INST)
    assert (brief["ok"] is True and brief["instance"] == EXEC_INST) or \
           (brief["ok"] is False and brief["code"] == "KICKOFF_CHARTER_REFUSED" and brief["message"].startswith(f"实例 {EXEC_INST} 的章程不可取")), brief
    assert f"实例 {BARE} 的" not in brief.get("message", "")
    # 账务归属核验(门侧 return / finalize / close 加载入口): 目标实例本人放行, 他人仍拦; 认领实例单源 = 目标实例
    assert not _ownership_blocked(gov, "aipos-f308-t1", EXEC_INST) and _ownership_blocked(gov, "aipos-f308-t1", EXEC_INST_2)
    assert _claimer_instance(_read_task_records(gov, "aipos-f308-t1")) == EXEC_INST
    # return(N2): 交回薄壳命令 actor / agent_instance = 目标实例
    _write(gov / "task_cards" / "aipos-f308-t1" / "RETURN.md", _substantive_return("aipos-f308-t1"))
    ret = derive_next_step("aipos-f308-t1", gov)
    assert ret["derivable"] and ret["verb"] == "lybra_queue_return_dry_run", ret
    assert f"--actor {EXEC_INST}" in ret["shell_command"] and f"--agent-instance {EXEC_INST}" in ret["shell_command"], ret["shell_command"]
    # close(N5→N6) / finalize(N4→N5): actor = 目标实例; 驱动方 / 裸角色名 / 他人都不进账务命令
    _n5_records(gov, "aipos-f308-t1")
    close = derive_next_step("aipos-f308-t1", gov)
    assert close["derivable"] and close["verb"] == "lybra_queue_close_dry_run" and f"--actor {EXEC_INST}" in close["command"], close
    for path in (gov / "5_tasks" / "records" / "finalizations" / "aipos-f308-t1").glob("*.md"):
        path.unlink()
    fin = derive_next_step("aipos-f308-t1", gov)
    assert fin["derivable"] and fin["verb"] == "lybra_finalize" and f"--actor {EXEC_INST}" in fin["command"], fin
    for step in (ret, close, fin):
        cmd = step.get("shell_command") or step["command"]
        assert all(f"--actor {who}" not in cmd for who in (DRIVER, BARE, EXEC_INST_2, AUDIT_INST)), cmd


def test_acceptance_e_loop_active_refused_zero_writes(env: dict[str, Any]) -> None:
    from test_aipos_f234_in_transit_truth import _run_record
    from tools.aipos_cli import loop_run_record as lrr

    gov = env["gov"]
    card, claim = _case(env)
    shas = (_sha256(card), _sha256(claim))
    _run_record(gov, "aipos-f308-t1", status="running", pid=os.getpid(), fingerprint=lrr.process_fingerprint(os.getpid()))
    for dry in (True, False):
        res = _fix(gov, dry_run=dry, request_id="req-loop")
        assert res["verdict"] == "BLOCK" and res["error_code"] == "CLAIM_IDENTITY_LOOP_ACTIVE" and res["wrote"] is False, res
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-t1").exists() and (_sha256(card), _sha256(claim)) == shas


def test_acceptance_e_execution_mode_mismatch_refused_zero_writes(env: dict[str, Any]) -> None:
    gov = env["gov"]
    sub = "exec.acmeproj.subhost"
    _land(gov, sub, "executor", harness="claude-code")  # 以子 agent 拉起方式接入 = 子 agent 类
    card = _write_card(gov, "aipos-f308-m1", extra={"task_mode": "docs", "lane": {"repo": REPO_NAME, "paths": ["docs/"], "roles": ["executor"]}})
    claim = _write_gate_claim(gov, "aipos-f308-m1")
    shas = (_sha256(card), _sha256(claim))
    for dry in (True, False):
        res = _fix(gov, task_id="aipos-f308-m1", target_instance=sub, dry_run=dry, request_id="req-mode")
        assert res["verdict"] == "BLOCK" and res["error_code"] == "CLAIM_IDENTITY_EXECUTION_MODE_MISMATCH" and res["wrote"] is False, res
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-m1").exists() and (_sha256(card), _sha256(claim)) == shas


def test_acceptance_e_out_of_auth_scope_refused_zero_writes(env: dict[str, Any]) -> None:
    gov = env["gov"]
    card = _write_card(gov, "aipos-f308-o1")
    claim = _write_gate_claim(gov, "aipos-f308-o1", owner_policy_ref="auth-acmeproj")  # hosts = [devhost]
    shas = (_sha256(card), _sha256(claim))
    for dry in (True, False):
        res = _fix(gov, task_id="aipos-f308-o1", target_instance=EXEC_INST_2, dry_run=dry, request_id="req-scope")
        assert res["verdict"] == "BLOCK" and res["error_code"] == "CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE" and res["wrote"] is False, res
    assert not record_dir(gov, RECORD_KIND, "aipos-f308-o1").exists() and (_sha256(card), _sha256(claim)) == shas
