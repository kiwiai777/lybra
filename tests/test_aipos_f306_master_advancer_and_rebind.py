"""AIPOS-F306: lybra-advisor master-advancer boundary — delegated drive (session continue / loop), Owner-only rebind.

靶场: 临时治理根 / 临时 home root(LYBRA_HOME_ROOT)/ 临时 fake pi / 进程内真门动词(F303 _FakeGateClient 同法); 无真实凭据、不连真实门。

覆盖(卡面验收):
- (a) 项目顾问直驱 driver_mode=project_advisor: session continue 报告 / 回执 / 文本输出逐字不变(不出现 driver_mode / delegation_id 键);
      loop_run 记录同样不写 trace 键。
- (b) 受托代位(lybra-advisor + 有效 Owner 委托 project_advance): session continue 成功, 回执 frontmatter 写
      driver_mode=delegated_master_advancer + delegation_id, authorization_ref = 委托 ID; 非抢占锁与审计只读边界壳照旧; loop 同链路
      loop_run 记录写 trace。
- (c) 撤销 / 过期 / 项目不覆盖 / 缺 op / 不存在: resolve_driver_delegation 与 session continue / loop 一律 fail-closed, 零写入零拉起。
- 件③ rebind: Owner-only(顾问自改绑 REBIND_REQUIRES_OWNER, 门侧同拒), 同实例 REBIND_SAME_INSTANCE, 预演零写入, 确认 = 撤旧 + 签新
      (rebound_from, 继承范围), 薄壳 --confirm 只经门两跳。
- 凭据层(件②前提): 驱动方角色类下无条目、但持 fallback 角色类条目 + 有效委托 → 代位凭据放行; 无委托 = 原拒因不变。
- 单源: roles.schema driver.fallback_driver_roles / verbs.schema ops.tier1_2 += project_advance / 新拒码 / 文案 en 零 CJK。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f298_session_continue as f298  # noqa: E402  — session continue 靶场骨架唯一来源(禁第二份)
import test_aipos_f303_lybra_advisor_delegation as f303  # noqa: E402  — Owner 委托靶场 / 进程内假门(禁第二份)
import test_aipos_f134_multi_advisor_lane_envelope as f134  # noqa: E402  — loop 多顾问靶场
from test_aipos_f134_multi_advisor_lane_envelope import _lane_card, _stop_watch, two  # noqa: E402,F401  — pytest 夹具复用
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401  — pytest 夹具复用(two 的依赖)
from tools.aipos_cli import owner_delegation as od  # noqa: E402
from tools.aipos_cli import session_control as sc  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.loop_driver import exit_code_for, load_loop_contract, run_loop  # noqa: E402
from tools.schema_loader import load_schema  # noqa: E402

CJK_RE = f303.CJK_RE
PROJECT = f298.PROJECT
TASK = f298.TASK
AUDIT = f298.AUDIT
ADVISOR_INSTANCE = f298.ADVISOR_INSTANCE
AUDIT_INSTANCE = f298.AUDIT_INSTANCE
MASTER = f"lybra-advisor.{PROJECT}.{f298.HOST}"
MASTER2 = f"lybra-advisor.{PROJECT}.host2"
OWNER_CAP = f303.OWNER_CAP
ADVISOR_CAP = f303.ADVISOR_CAP


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F298 靶场 + 隔离 home root(委托档落点)。"""
    e = f298._init_env(tmp_path, monkeypatch)
    home_root = tmp_path / "home_root"
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(home_root))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(e["gov"]))
    e["home_root"] = home_root
    return e


def _waiting_input_scene(env: dict, *, sid: str, card: str = TASK, role: str = "executor", run_id: str = "looprun_f306_0001") -> None:
    """waiting_input 形状的已绑定会话(F298 (a) 同形): 卡 + 会话 jsonl + 带 launch 的 loop_run 记录 + fake pi。"""
    gov, ws, sessions_dir = env["gov"], env["ws"], env["sessions_dir"]
    f298._write_card(gov, card, "claimed")
    if role == "auditor":
        f298._write_card(gov, AUDIT, "claimed", task_mode="audit", instance=AUDIT_INSTANCE, extra={"reviewed_task_id": card, "audit_round": 1})
    launch_card = AUDIT if role == "auditor" else card
    sess_file = f298._write_session_jsonl(sessions_dir, sid, [{"type": "compaction", "summary": "context compacted"}])
    f298._write_run_record(
        gov,
        card,
        run_id=run_id,
        launches=[{
            "card": launch_card, "harness": "pi", "session_id": sid, "workstation": str(ws), "host": socket.gethostname(),
            "transport": "local", "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )
    f298._install_fake_pi(env["bin"], log_file=env["log_file"], session_file=sess_file, exit_code=0, emit_events=True)


def _issue(env: dict, delegate: str = MASTER, *, projects: list[str] | None = None, ops: list[str] | None = None,
           expires_at: str | None = None, intent: str = "F306 master advancer supplement 2026-12-14") -> str:
    res = od.issue_delegation(
        env["home_root"], delegate_instance=delegate, projects=projects if projects is not None else [PROJECT],
        owner_intent_ref=intent, allowed_ops=ops, expires_at=expires_at, issuer_capability=OWNER_CAP, dry_run=False,
    )
    assert res["ok"], res
    return str(res["delegation_id"])


def _fm(path: Path) -> tuple[dict[str, Any], str]:
    return require_frontmatter(Path(path))


# ---------------------------------------------------------------------------
# 单源声明
# ---------------------------------------------------------------------------


def test_schema_single_source_declarations():
    roles = load_schema("roles")
    assert roles["driver"]["fallback_driver_roles"] == ["lybra-advisor"]
    assert "lybra-advisor" not in {roles["driver"]["role_class"]}
    verbs = load_schema("verbs")
    od_decl = verbs["verbs"]["lybra_owner_delegation"]
    assert "project_advance" in od_decl["ops"]["tier1_2"] and "project_advance" not in od_decl["ops"]["tier3"]
    for code in ("REBIND_REQUIRES_OWNER", "REBIND_SAME_INSTANCE"):
        assert code in od_decl["error_codes"], code
        assert code in od_decl["texts"]["zh"] and code in od_decl["texts"]["en"], code
    for key in ("REBIND_REQUIRES_OWNER", "REBIND_SAME_INSTANCE", "rebind_preview", "rebind_confirmed", "rebind_handoff",
                "rebind_revoke_note", "rebind_keep_note", "rebind_old_revoked", "rebind_old_kept"):
        assert key in od_decl["texts"]["en"] and not CJK_RE.search(od_decl["texts"]["en"][key]), key
    assert od_decl["driver_delegation"]["op"] == "project_advance"
    assert od_decl["driver_delegation"]["modes"] == ["project_advisor", "delegated_master_advancer"]
    assert od_decl["driver_delegation"]["single_implementation"].endswith("owner_delegation.resolve_driver_delegation")
    assert od_decl["rebind"]["single_implementation"].endswith("owner_delegation.rebind_delegation")
    assert od_decl["rebind"]["record_link_field"] == "rebound_from"
    assert od_decl["rebind"]["inherits_from_old"] == ["projects", "allowed_ops", "expires_at"]
    assert "project_advance" in od_decl["enforcement"]
    for verb in ("lybra_owner_delegation_rebind_dry_run", "lybra_owner_delegation_rebind_confirm"):
        decl = verbs["verbs"][verb]
        assert decl["required_scope"] == "owner_confirm" and decl["visibility"] == "hidden" and "mcp" in decl["surface"], verb
        assert "delegated_scope" not in decl, verb  # Owner-only 动词不声明 delegated_scope(F303A 返工 F-5)
    assert {"lybra_owner_delegation_rebind_dry_run", "lybra_owner_delegation_rebind_confirm"} <= set(od_decl["gate_verbs"])
    assert "owner delegate rebind" in verbs["governance_root_resolution"]["commands"]
    cont = verbs["verbs"]["lybra_session_continue"]
    assert cont["driver_delegation"]["trace_fields"] == ["driver_mode", "delegation_id"]
    assert cont["driver_delegation"]["single_implementation"].endswith("resolve_driver_delegation")
    assert "driver_line" in cont["texts"]["zh"] and not CJK_RE.search(cont["texts"]["en"]["driver_line"])
    assert "SESSION_CONTINUE_UNAUTHORIZED" in cont["texts"]["en"]["errors"] and "SESSION_CONTINUE_UNAUTHORIZED" in cont["exit_codes"]["unauthorized"]["meaning"]
    loop_rr = verbs["verbs"]["lybra_loop"]["run_record"]["driver_delegation"]
    assert "driver_mode" in str(loop_rr) and "delegation_id" in str(loop_rr) and "resolve_driver_delegation" in str(loop_rr)


def test_resolve_driver_delegation_modes_and_fail_closed_matrix(env):
    home, gov = env["home_root"], env["gov"]
    # 项目顾问 / 执行体 / 空串 / 解析不到 = project_advisor(不读委托)
    for actor in (ADVISOR_INSTANCE, f298.EXEC_INSTANCE, "", "bogus"):
        v = od.resolve_driver_delegation(home, gov, actor)
        assert v["allowed"] is True and v["driver_mode"] == "project_advisor" and v["delegation_id"] is None, actor
    # 受托类无委托 = DELEGATION_NOT_FOUND
    v = od.resolve_driver_delegation(home, gov, MASTER)
    assert v["allowed"] is False and v["code"] == "DELEGATION_NOT_FOUND" and v["driver_mode"] is None
    # 有效委托(含 project_advance)= delegated_master_advancer
    did = _issue(env)
    v = od.resolve_driver_delegation(home, gov, MASTER)
    assert v["allowed"] is True and v["driver_mode"] == "delegated_master_advancer" and v["delegation_id"] == did
    assert v["trace"]["owner_intent_ref"] and v["trace"]["delegation_id"] == did
    # 缺 op(project_advance 不在 allowed_ops)
    did_noop = _issue(env, MASTER2, ops=["project_new"])
    v = od.resolve_driver_delegation(home, gov, MASTER2)
    assert v["allowed"] is False and v["code"] == "DELEGATION_OP_NOT_ALLOWED"
    # 项目不覆盖
    m3 = f"lybra-advisor.{PROJECT}.host3"
    did_other = _issue(env, m3, projects=["other-proj"])
    assert od.resolve_driver_delegation(home, gov, m3)["code"] == "DELEGATION_PROJECT_NOT_COVERED"
    # 过期
    m4 = f"lybra-advisor.{PROJECT}.host4"
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    did_exp = _issue(env, m4, expires_at=past)
    assert od.resolve_driver_delegation(home, gov, m4)["code"] == "DELEGATION_EXPIRED"
    # 撤销(MASTER 名下那张)
    assert od.revoke_delegation(home, delegation_id=did, reason="Owner revoked", revoked_by="owner")["ok"]
    v = od.resolve_driver_delegation(home, gov, MASTER)
    assert v["allowed"] is False and v["code"] == "DELEGATION_REVOKED"
    # 通配覆盖
    did_star = _issue(env, MASTER, projects=["*"])
    assert od.resolve_driver_delegation(home, gov, MASTER)["delegation_id"] == did_star
    assert did_noop and did_other and did_exp


# ---------------------------------------------------------------------------
# (a) 项目顾问直驱: 报告 / 回执 / 授权引用逐字不变(不出现 trace 键)
# ---------------------------------------------------------------------------

DIRECT_RECEIPT_KEYS = frozenset({
    "actor", "authorization_ref", "boundary_shell_applied", "card_id", "continuation_id", "delivery_status", "dispatched_at",
    "error_summary", "harness", "host", "instance", "message_sha256", "mode", "pid", "post_activity_verified", "pre_state",
    "project", "record_type", "request_id", "returncode", "role", "round", "run_id", "session_id", "task_id", "workstation",
    "continuation_run_id", "report_ready",  # AIPOS-F348: the run record of the continued session / report state at that moment
})
DIRECT_REPORT_KEYS = frozenset({
    "actor", "argv_preview", "authorization", "binding", "boundary_shell_applied", "delivery_status", "dispatched_at",
    "dispatched_prompt", "error_code", "evidence", "exit_key", "idempotent_replay", "message_preview", "message_sha256", "mode",
    "ok", "phase", "pid", "post_activity_verified", "post_evidence", "pre_state", "reason", "receipt_path", "request_id",
    "returncode", "verdict",
})
CONFIRMED_REPORT_KEYS = DIRECT_REPORT_KEYS | {"session_run"}  # AIPOS-F348: the continued session as it is now (previews have none)


def test_a_project_advisor_direct_drive_unchanged_no_trace_keys(env):
    gov, log_file = env["gov"], env["log_file"]
    sid = "lybra-lapis-f306-direct-0001"
    f298._write_project_grant(gov, launch_harnesses=["pi"])
    _waiting_input_scene(env, sid=sid)
    msg = "Direct project advisor keeps driving exactly as before."
    preview = sc.continue_session(gov, TASK, message=msg, actor=ADVISOR_INSTANCE, confirm=False)
    assert preview["ok"] is True and set(preview) == DIRECT_REPORT_KEYS
    assert preview["authorization"] == {"policy_id": f"auth-{PROJECT}", "grant_kind": "project_authorization", "revision": 1, "launch_harnesses": ["pi"]}
    assert "driver_mode" not in json.dumps(preview, ensure_ascii=False)
    res = sc.continue_session(gov, TASK, message=msg, actor=ADVISOR_INSTANCE, confirm=True, wait_seconds=5, request_id="req-f306-direct")
    assert res["ok"] is True and set(res) == CONFIRMED_REPORT_KEYS
    rmeta, rbody = _fm(res["receipt_path"])
    assert set(rmeta) == DIRECT_RECEIPT_KEYS and rmeta["authorization_ref"] == f"auth-{PROJECT}"
    assert "driver_mode" not in rbody and "delegation" not in rbody
    replay = sc.continue_session(gov, TASK, message=msg, actor=ADVISOR_INSTANCE, confirm=True, wait_seconds=5, request_id="req-f306-direct")
    assert replay["idempotent_replay"] is True and set(replay) == CONFIRMED_REPORT_KEYS
    # 直驱未经授权 = 原拒因(不因 F306 多出 trace 键)
    rc_un, out_un, _ = f298._cli(["session", "continue", "--workspace-root", str(gov), "--task-id", TASK, "--actor", f298.OTHER_PROJ_ADVISOR,
                                  "--message", "x", "--confirm", "--json"])
    data_un = json.loads(out_un)
    assert rc_un == 6 and data_un["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED" and "driver_mode" not in data_un


# ---------------------------------------------------------------------------
# (b) 受托代位: continue 成功 + 回执追溯; 锁与审计边界壳照旧
# ---------------------------------------------------------------------------


def test_b_delegated_continue_succeeds_with_receipt_trace(env):
    gov, log_file = env["gov"], env["log_file"]
    sid = "lybra-lapis-f306-delegated-0001"
    _waiting_input_scene(env, sid=sid)  # 无项目授权 / 无信封: 直驱顾问必拒, 代位以委托为授权
    assert sc.continue_session(gov, TASK, message="x", actor=ADVISOR_INSTANCE, confirm=True)["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED"
    did = _issue(env)
    msg = "Master advisor advances the in-flight Pi session under Owner delegation."
    snap = f298._dir_snapshot(gov)
    preview = sc.continue_session(gov, TASK, message=msg, actor=MASTER, confirm=False)
    assert preview["ok"] is True and preview["phase"] == "dry_run" and preview["pre_state"] == "waiting_input"
    assert preview["driver_mode"] == "delegated_master_advancer" and preview["delegation_id"] == did
    assert preview["authorization"]["policy_id"] == did and preview["authorization"]["grant_kind"] == "owner_delegation"
    assert preview["authorization"]["delegate_instance"] == MASTER and preview["authorization"]["projects"] == [PROJECT]
    assert f298._dir_snapshot(gov) == snap and f298._read_invocations(log_file) == []
    res = sc.continue_session(gov, TASK, message=msg, actor=MASTER, confirm=True, wait_seconds=5, request_id="req-f306-delegated")
    assert res["ok"] is True and res["delivery_status"] == "delivered_completed", res
    assert res["driver_mode"] == "delegated_master_advancer" and res["delegation_id"] == did
    assert set(res) == CONFIRMED_REPORT_KEYS | {"driver_mode", "delegation_id"}
    rmeta, rbody = _fm(res["receipt_path"])
    assert set(rmeta) == DIRECT_RECEIPT_KEYS | {"driver_mode", "delegation_id"}
    assert rmeta["driver_mode"] == "delegated_master_advancer" and rmeta["delegation_id"] == did and rmeta["authorization_ref"] == did
    assert rmeta["actor"] == MASTER and "delegated_master_advancer" in rbody and did in rbody
    invocations = f298._read_invocations(log_file)
    assert len(invocations) == 1 and sid in invocations[0]["argv"] and msg in invocations[0]["argv"]
    replay = sc.continue_session(gov, TASK, message=msg, actor=MASTER, confirm=True, wait_seconds=5, request_id="req-f306-delegated")
    assert replay["idempotent_replay"] is True and replay["delegation_id"] == did and len(f298._read_invocations(log_file)) == 1
    # CLI --json(含 --lang en 零 CJK)
    rc, out, err = f298._cli(["session", "continue", "--workspace-root", str(gov), "--task-id", TASK, "--actor", MASTER, "--message", msg,
                              "--lang", "en", "--json"])
    data = json.loads(out)
    assert rc == 0 and data["driver_mode"] == "delegated_master_advancer" and not CJK_RE.search(out + err)


def test_b_delegated_lock_and_auditor_readonly_shell_preserved(env):
    gov, log_file = env["gov"], env["log_file"]
    sid = "lybra-lapis-f306-lock-0001"
    _waiting_input_scene(env, sid=sid)
    did = _issue(env)
    lock_path = sc.session_continue_lock_path(gov, TASK, sid)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with f298.fixture_procs.running([sys.executable, "-c", "import time; time.sleep(60)"]) as holder:
        lock_path.write_text(json.dumps({
            "token": "live-holder", "pid": holder.pid, "process_fingerprint": f298.lrr.process_fingerprint(holder.pid),
            "host": socket.gethostname(), "card_id": TASK, "session_id": sid, "actor": MASTER, "acquired_at": "2026-12-14T10:00:00Z",
        }), encoding="utf-8")
        snap = f298._dir_snapshot(gov)
        for confirm in (False, True):
            r = sc.continue_session(gov, TASK, message="locked?", actor=MASTER, confirm=confirm)
            assert r["ok"] is False and r["error_code"] == "SESSION_CONTINUE_LOCKED" and r.get("driver_mode") == "delegated_master_advancer"
        assert f298._dir_snapshot(gov) == snap and f298._read_invocations(log_file) == []
    lock_path.unlink()
    # 审计只读边界壳: 代位续接审计会话 = 预演 / 投递 / 回执同一壳, 追溯键照写
    audit_sid = "lybra-lapis-f306-audit-0001"
    _waiting_input_scene(env, sid=audit_sid, role="auditor", run_id="looprun_f306_audit")
    note = "Evidence log is located at artifacts/run-01.txt."
    preview = sc.continue_session(gov, TASK, role="auditor", message=note, actor=MASTER, confirm=False, lang="zh")
    assert preview["ok"] is True and preview["boundary_shell_applied"] is True and preview["binding"]["card_id"] == AUDIT
    assert "不得更改原验收标准" in preview["dispatched_prompt"] and preview["delegation_id"] == did
    confirmed = sc.continue_session(gov, TASK, role="auditor", message=note, actor=MASTER, confirm=True, wait_seconds=5, lang="zh")
    assert confirmed["ok"] is True and confirmed["dispatched_prompt"] == preview["dispatched_prompt"]
    rmeta, rbody = _fm(confirmed["receipt_path"])
    assert rmeta["role"] == "auditor" and rmeta["card_id"] == AUDIT and rmeta["boundary_shell_applied"] is True
    assert rmeta["driver_mode"] == "delegated_master_advancer" and rmeta["delegation_id"] == did and preview["dispatched_prompt"] in rbody
    assert not lock_path.exists()


# ---------------------------------------------------------------------------
# (c) fail-closed 矩阵: 撤销 / 过期 / 不覆盖 / 缺 op / 不存在 → continue 零写入零拉起
# ---------------------------------------------------------------------------


def test_c_fail_closed_matrix_zero_writes_zero_launch(env):
    gov, log_file, home = env["gov"], env["log_file"], env["home_root"]
    sid = "lybra-lapis-f306-failclosed-0001"
    _waiting_input_scene(env, sid=sid)
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    did_rev = _issue(env, MASTER, intent="will be revoked")
    m_exp, m_proj, m_op = (f"lybra-advisor.{PROJECT}.{h}" for h in ("exp", "proj", "op"))
    _issue(env, m_exp, expires_at=past)
    _issue(env, m_proj, projects=["other-proj"])
    _issue(env, m_op, ops=["project_new"])
    actors_codes = [(f"lybra-advisor.{PROJECT}.none", "DELEGATION_NOT_FOUND"), (MASTER, "DELEGATION_REVOKED"),
                    (m_exp, "DELEGATION_EXPIRED"), (m_proj, "DELEGATION_PROJECT_NOT_COVERED"), (m_op, "DELEGATION_OP_NOT_ALLOWED")]
    # 撤销在快照之后发生: 快照取撤销之后的治理根状态(委托档在 home root, 不在治理根)
    assert od.revoke_delegation(home, delegation_id=did_rev, reason="Owner revoked", revoked_by="owner")["ok"]
    snap_gov, snap_home = f298._dir_snapshot(gov), f298._dir_snapshot(home)
    for actor, code in actors_codes:
        verdict = od.resolve_driver_delegation(home, gov, actor)
        assert verdict["allowed"] is False and verdict["code"] == code and verdict["driver_mode"] is None, (actor, verdict)
        for confirm in (False, True):
            r = sc.continue_session(gov, TASK, message="try", actor=actor, confirm=confirm)
            assert r["ok"] is False and r["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED", (actor, confirm, r)
            assert code in r["reason"] and "driver_mode" not in r
        rc, out, _ = f298._cli(["session", "continue", "--workspace-root", str(gov), "--task-id", TASK, "--actor", actor,
                                "--message", "try", "--confirm", "--lang", "en", "--json"])
        data = json.loads(out)
        assert rc == 6 and data["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED" and code in data["reason"] and not CJK_RE.search(out)
    assert f298._dir_snapshot(gov) == snap_gov and f298._dir_snapshot(home) == snap_home
    assert f298._read_invocations(log_file) == []
    assert not sc.session_continue_lock_path(gov, TASK, sid).exists()


# ---------------------------------------------------------------------------
# 件② loop: 起跑前核(拒 = exit 4 未建运行记录), 通过 = loop_run 记录写 trace; 项目顾问直驱不写
# ---------------------------------------------------------------------------

MASTER_LOOP = "lybra-advisor.f134probe.h1"
TOK_MASTER = "fixture-master-advisor"


def _loop_env(two, monkeypatch: pytest.MonkeyPatch, *, token_role_class: str) -> str:
    """连接文件加一条主顾问实例的 token(角色类可控: lybra-advisor = 走凭据层回退; advisor = 过凭据核、只核委托)。"""
    home_root = Path(str(two.gov)).parent / "f306_home"
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(home_root))
    conn = json.loads(Path(two.conn).read_text(encoding="utf-8"))
    conn["tokens"].append({"role": "lybra-advisor", "role_class": token_role_class, "agent_instance": MASTER_LOOP, "token": TOK_MASTER, "scopes": []})
    f134._write(Path(two.conn), json.dumps(conn))
    f134.CAPS[TOK_MASTER] = {"role": "lybra-advisor", "role_class": "lybra-advisor", "agent_instance": MASTER_LOOP}
    return str(home_root)


def _loop_records(gov: Path, card: str) -> list[Path]:
    return sorted((gov / "5_tasks" / "records" / "loop_runs").glob(f"{card}/*.md"))


def test_loop_delegated_gate_and_trace(two, monkeypatch: pytest.MonkeyPatch):
    gov = Path(two.gov)
    project = json.loads((gov / "project.json").read_text(encoding="utf-8"))["project"]
    home_root = _loop_env(two, monkeypatch, token_role_class="advisor")
    _lane_card(gov, f134.OAK_CARD, "oak")
    not_derivable = exit_code_for(load_loop_contract(), "not_derivable")
    assert not _loop_records(gov, f134.OAK_CARD)
    # 1) 无委托 = exit 4, 未建运行记录(零写入)
    out = io.StringIO()
    res = run_loop(f134.OAK_CARD, two.gov, actor=MASTER_LOOP, out=out, watch=_stop_watch, max_wait=1, interval=0.05)
    assert res.exit_code == not_derivable and "[DELEGATION_NOT_FOUND]" in res.message and "代位委托不成立" in res.message
    assert not _loop_records(gov, f134.OAK_CARD)
    # 2) 缺 op / 不覆盖项目 同拒
    did_op = od.issue_delegation(home_root, delegate_instance=MASTER_LOOP, projects=[project], owner_intent_ref="f306-op",
                                 allowed_ops=["project_new"], issuer_capability=OWNER_CAP, dry_run=False)["delegation_id"]
    res = run_loop(f134.OAK_CARD, two.gov, actor=MASTER_LOOP, out=io.StringIO(), watch=_stop_watch, max_wait=1, interval=0.05)
    assert res.exit_code == not_derivable and "[DELEGATION_OP_NOT_ALLOWED]" in res.message
    assert od.revoke_delegation(home_root, delegation_id=str(did_op), reason="revoke", revoked_by="owner")["ok"]
    did_proj = od.issue_delegation(home_root, delegate_instance=MASTER_LOOP, projects=["other-proj"], owner_intent_ref="f306-proj",
                                   issuer_capability=OWNER_CAP, dry_run=False)["delegation_id"]
    res = run_loop(f134.OAK_CARD, two.gov, actor=MASTER_LOOP, out=io.StringIO(), watch=_stop_watch, max_wait=1, interval=0.05)
    assert res.exit_code == not_derivable and "[DELEGATION_PROJECT_NOT_COVERED]" in res.message
    assert not _loop_records(gov, f134.OAK_CARD)
    assert od.revoke_delegation(home_root, delegation_id=str(did_proj), reason="revoke", revoked_by="owner")["ok"]
    # 3) 有效委托 = 起跑, loop_run 记录写 driver_mode + delegation_id
    did = od.issue_delegation(home_root, delegate_instance=MASTER_LOOP, projects=[project], owner_intent_ref="f306-loop",
                              issuer_capability=OWNER_CAP, dry_run=False)["delegation_id"]
    res = run_loop(f134.OAK_CARD, two.gov, actor=MASTER_LOOP, out=io.StringIO(), watch=_stop_watch, max_wait=1, interval=0.05)
    records = _loop_records(gov, f134.OAK_CARD)
    assert records, res.message
    meta = _fm(records[-1])[0]
    assert meta["driver_mode"] == "delegated_master_advancer" and meta["delegation_id"] == str(did)
    assert meta["driver"] == MASTER_LOOP
    # 4) 撤销后 = 再拒, 无新记录
    assert od.revoke_delegation(home_root, delegation_id=str(did), reason="Owner revoked", revoked_by="owner")["ok"]
    res = run_loop(f134.OAK_CARD, two.gov, actor=MASTER_LOOP, out=io.StringIO(), watch=_stop_watch, max_wait=1, interval=0.05)
    assert res.exit_code == not_derivable and "[DELEGATION_REVOKED]" in res.message
    assert len(_loop_records(gov, f134.OAK_CARD)) == 1


def test_loop_project_advisor_direct_drive_record_unchanged(two, monkeypatch: pytest.MonkeyPatch):
    _loop_env(two, monkeypatch, token_role_class="lybra-advisor")
    _lane_card(two.gov, f134.OAK_CARD, "oak")
    from test_aipos_f73d_loop_driver import init_governance_repo

    init_governance_repo(two.gov)
    res = run_loop(f134.OAK_CARD, two.gov, actor=f134.ADV_OAK, out=io.StringIO(), watch=_stop_watch, max_wait=1, interval=0.05)
    records = _loop_records(Path(two.gov), f134.OAK_CARD)
    assert records, res.message
    raw = records[-1].read_text(encoding="utf-8")
    assert "driver_mode" not in raw and "delegation_id" not in raw


def test_loop_credential_layer_fallback_requires_delegation(two, monkeypatch: pytest.MonkeyPatch):
    """凭据层(件②前提): 驱动方角色类下无该实例条目、但持 fallback 角色类条目 + 有效委托 → 放行; 无委托 = 原拒因不变。"""
    from tools.aipos_cli import next_resolver as nr
    from tools.aipos_cli import two_phase_shell_factory as tpsf

    gov = Path(two.gov)
    project = json.loads((gov / "project.json").read_text(encoding="utf-8"))["project"]
    home_root = _loop_env(two, monkeypatch, token_role_class="lybra-advisor")
    # 无委托: 主顾问实例无驱动方角色类条目 → 原拒因
    refusal = nr.driver_token_refusal(gov, MASTER_LOOP, two.conn)
    assert refusal and "凭据" in refusal
    with pytest.raises(tpsf.DriverTokenError):
        tpsf.driver_token_entry(connection_json_path=two.conn, agent_instance=MASTER_LOOP, governance_root=gov)
    # 有效委托 → 回退到 lybra-advisor 条目
    did = od.issue_delegation(home_root, delegate_instance=MASTER_LOOP, projects=[project], owner_intent_ref="f306-cred",
                              issuer_capability=OWNER_CAP, dry_run=False)["delegation_id"]
    assert nr.driver_token_refusal(gov, MASTER_LOOP, two.conn) == ""
    entry = tpsf.driver_token_entry(connection_json_path=two.conn, agent_instance=MASTER_LOOP, governance_root=gov)
    assert entry and entry.get("token") == TOK_MASTER and entry.get("agent_instance") == MASTER_LOOP
    # 项目顾问凭据路径不受影响; 撤销后回退失效
    assert nr.driver_token_refusal(gov, f134.ADV_MAIN, two.conn) == ""
    assert od.revoke_delegation(home_root, delegation_id=str(did), reason="Owner revoked", revoked_by="owner")["ok"]
    assert nr.driver_token_refusal(gov, MASTER_LOOP, two.conn)


# ---------------------------------------------------------------------------
# 件③ rebind: 核心实现(本地) + 薄壳只经门两跳
# ---------------------------------------------------------------------------


def _rebind(home, old: str, to: str = MASTER2, **kw) -> dict[str, Any]:
    base = dict(from_delegation=old, to_instance=to, owner_intent_ref="Owner moves master advisor to new host 2026-12-14",
                issuer_capability=OWNER_CAP)
    base.update(kw)
    if "ops" in base:
        base["allowed_ops"] = base.pop("ops")
    return od.rebind_delegation(home, **base)


def test_rebind_core_owner_only_same_instance_not_found_zero_write(env):
    home, gov = env["home_root"], env["home_root"]
    old = _issue(env)
    snap = f298._dir_snapshot(home)
    # 非 Owner(顾问自改绑)= REBIND_REQUIRES_OWNER, 预演与确认都拒, 零写入零撤销
    for dry in (True, False):
        r = _rebind(home, old, issuer_capability=ADVISOR_CAP, dry_run=dry)
        assert r["ok"] is False and r["code"] == "REBIND_REQUIRES_OWNER" and r.get("wrote") is not True, r
        r2 = _rebind(home, old, issuer_capability=None, issuer_role="lybra-advisor", dry_run=dry)
        assert r2["ok"] is False and r2["code"] == "REBIND_REQUIRES_OWNER"
    # 同实例 / 不存在 / 目标非 lybra-advisor / 缺意图 / 意图含凭据
    assert _rebind(home, old, to=MASTER)["code"] == "REBIND_SAME_INSTANCE"
    assert _rebind(home, "deleg_does_not_exist")["code"] == "DELEGATION_NOT_FOUND"
    assert _rebind(home, old, to="advisor.lapis-demo.h9")["code"] == "DELEGATION_TARGET_ROLE_INVALID"
    assert _rebind(home, old, owner_intent_ref="")["code"] == "OWNER_INTENT_REF_REQUIRED"
    assert _rebind(home, old, owner_intent_ref="token ghp_abcdefghijklmnopqrstuvwxyz0123456789")["code"] == "CREDENTIAL_LEAK_REFUSED"
    assert f298._dir_snapshot(home) == snap, "refusals must be zero-write / zero-revoke"
    assert od.show_delegation(home, old)["status"] == "active"
    # 预演(Owner): 零写入, 带继承说明与接入指引
    preview = _rebind(home, old, dry_run=True)
    assert preview["ok"] is True and preview["dry_run"] is True and preview.get("wrote") is False
    assert preview["from_delegation"] == old and preview["to_instance"] == MASTER2 and preview["delegation_id"] is None
    pv = preview["preview"]
    assert pv["revoke_old"] is True and pv["rebound_from"] == old and pv["old_status"] == "active" and pv["old_delegate_instance"] == MASTER
    assert pv["projects"] == [PROJECT] and "project_advance" in (pv["allowed_ops"] or []) and pv["expires_at"] is None
    assert "<new delegation_id>" in preview["handoff"] and "fake-owner-token" not in json.dumps(preview)
    assert f298._dir_snapshot(home) == snap


def test_rebind_core_confirm_revokes_old_issues_new_with_rebound_from(env):
    home, gov = env["home_root"], env["gov"]
    future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = _issue(env, ops=["project_advance", "project_new"], expires_at=future)
    res = _rebind(home, old, dry_run=False)
    assert res["ok"] is True and res["dry_run"] is False and res.get("wrote") is True, res
    new = str(res["delegation_id"])
    assert new != old and res["old_revoked"] is True and res["from_delegation"] == old and res["old_revision"]
    assert new in res["message"] and old in res["message"] and new in res["handoff"]
    new_rec, old_rec = od.show_delegation(home, new), od.show_delegation(home, old)
    assert new_rec["status"] == "active" and new_rec["delegate_instance"] == MASTER2 and new_rec["rebound_from"] == old
    assert new_rec["projects"] == [PROJECT] and new_rec["allowed_ops"] == ["project_advance", "project_new"]
    assert new_rec["expires_at"] == old_rec["expires_at"] == future and new_rec["owner_intent_ref"]
    assert old_rec["status"] == "revoked" and old_rec["revocation_reason"] == f"rebound to {new}" and old_rec["revoked_by"] == "owner"
    body = "\n".join(p.read_text(encoding="utf-8") for p in (home / "_lybra" / "delegations").rglob("*.md") if new in p.read_text(encoding="utf-8"))
    assert f"rebound_from: {old}" in body and "- rebound_from:" in body
    # 代位驱动: 旧实例失效, 新实例成立
    assert od.resolve_driver_delegation(home, gov, MASTER)["code"] == "DELEGATION_REVOKED"
    v = od.resolve_driver_delegation(home, gov, MASTER2)
    assert v["allowed"] is True and v["delegation_id"] == new
    # 显式覆盖 + --no-revoke-old
    old2 = _issue(env, MASTER2, ops=["project_advance"], intent="second")
    res2 = _rebind(home, str(old2), to=f"lybra-advisor.{PROJECT}.host3", projects=["alpha", "beta"], ops=["project_advance"],
                   expires_at="", no_revoke_old=True, dry_run=False)
    assert res2["ok"] is True and res2["old_revoked"] is False
    rec2 = od.show_delegation(home, str(res2["delegation_id"]))
    assert rec2["projects"] == ["alpha", "beta"] and rec2["allowed_ops"] == ["project_advance"] and rec2["expires_at"] in ("", None)
    assert od.show_delegation(home, str(old2))["status"] == "active"


def test_rebind_cli_parser_and_gate_two_hop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli.aipos_cli import build_parser

    parser = build_parser()
    ns = parser.parse_args(["owner", "delegate", "rebind", "--from-delegation", "del-1", "--to-instance", "lybra-advisor.alpha.h2",
                            "--owner-intent-ref", "why", "--projects", "alpha", "--projects", "beta", "--ops", "project_advance",
                            "--expires-at", "2030-01-01T00:00:00Z", "--no-revoke-old", "--json"])
    assert ns.delegate_action == "rebind" and ns.from_delegation == "del-1" and ns.projects == ["alpha", "beta"]
    assert ns.ops == ["project_advance"] and ns.no_revoke_old is True and getattr(ns, "workspace_root", None) is None
    with pytest.raises(SystemExit):
        parser.parse_args(["owner", "delegate", "rebind", "--to-instance", "lybra-advisor.alpha.h2", "--owner-intent-ref", "why"])
    with pytest.raises(SystemExit):
        parser.parse_args(["owner", "delegate", "rebind", "--from-delegation", "d", "--to-instance", "x", "--owner-intent-ref", "w", "--dry-run", "--confirm"])
    help_text = io.StringIO()
    with contextlib.redirect_stdout(help_text), pytest.raises(SystemExit):
        parser.parse_args(["owner", "delegate", "--help"])
    assert "rebind" in help_text.getvalue()

    # 门两跳: 进程内假门(F303 _FakeGateClient)→ 真门动词; Owner 凭据两跳同身份
    f303._init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tmp_path / "alpha"))
    conn = f303._install_fake_gate(monkeypatch, tmp_path)
    home = tmp_path
    master_a = "lybra-advisor.alpha.testbox"
    rc, out = f303._cli_in_process(["owner", "delegate", "issue", "--delegate", master_a, "--projects", "alpha", "--ops", "project_advance",
                                    "--owner-intent-ref", "first", "--home-root", str(home), "--confirm", "--json", "--lang", "en",
                                    "--connection-json", str(conn)])
    assert rc == 0, out
    old = json.loads(out)["result"]["delegation_id"]
    new_inst = "lybra-advisor.alpha.host2"
    snap = f298._dir_snapshot(home)
    # 预演 = 本地零写入
    rc, out = f303._cli_in_process(["owner", "delegate", "rebind", "--from-delegation", str(old), "--to-instance", new_inst,
                                    "--owner-intent-ref", "Owner moved advisor", "--home-root", str(home), "--json", "--lang", "en"])
    assert rc == 0 and json.loads(out)["dry_run"] is True and f298._dir_snapshot(home) == snap and not CJK_RE.search(out)
    # 顾问(假门能力 = ADVISOR_CAP)自改绑: 门侧拒, 不进确认跳, 零写入
    f303._FakeGateClient.cap = dict(ADVISOR_CAP)  # type: ignore[attr-defined]
    f303._FakeGateClient.calls = []
    rc, out = f303._cli_in_process(["owner", "delegate", "rebind", "--from-delegation", str(old), "--to-instance", new_inst,
                                    "--owner-intent-ref", "Owner moved advisor", "--home-root", str(home), "--confirm", "--json",
                                    "--lang", "en", "--connection-json", str(conn)])
    assert rc == 3 and json.loads(out)["error_code"] == "REBIND_REQUIRES_OWNER", out
    assert [n for n, _ in f303._FakeGateClient.calls] == ["lybra_owner_delegation_rebind_dry_run"]
    assert f298._dir_snapshot(home) == snap
    # 顾问经薄壳 --token-role lybra-advisor 预演也拒
    rc, out = f303._cli_in_process(["owner", "delegate", "rebind", "--from-delegation", str(old), "--to-instance", new_inst,
                                    "--owner-intent-ref", "Owner moved advisor", "--token-role", "lybra-advisor", "--home-root", str(home),
                                    "--json", "--lang", "en"])
    assert rc == 3 and json.loads(out)["code"] == "REBIND_REQUIRES_OWNER" and f298._dir_snapshot(home) == snap
    # Owner --confirm: 两跳 = rebind_dry_run → rebind_confirm, 撤旧签新, token 值不上屏
    f303._FakeGateClient.cap = dict(OWNER_CAP)  # type: ignore[attr-defined]
    rc, out = f303._cli_in_process(["owner", "delegate", "rebind", "--from-delegation", str(old), "--to-instance", new_inst,
                                    "--owner-intent-ref", "Owner moved advisor", "--home-root", str(home), "--confirm", "--json",
                                    "--lang", "en", "--connection-json", str(conn)])
    assert rc == 0, out
    rep = json.loads(out)
    assert rep["via"] == "gate" and rep["ok"] and rep["credential_role"] == "owner" and rep["credential_fingerprint"]
    assert rep["result"]["old_revoked"] is True and rep["result"]["delegation_id"] != old and rep["result"]["from_delegation"] == str(old)
    assert [n for n, _ in f303._FakeGateClient.calls[-2:]] == ["lybra_owner_delegation_rebind_dry_run", "lybra_owner_delegation_rebind_confirm"]
    assert "fake-owner-token" not in out and not CJK_RE.search(out)
    assert od.show_delegation(home, str(old))["status"] == "revoked"
    new_rec = od.show_delegation(home, str(rep["result"]["delegation_id"]))
    assert new_rec["delegate_instance"] == new_inst and new_rec["rebound_from"] == old and new_rec["allowed_ops"] == ["project_advance"]
    assert new_rec["owner_intent_ref"] == "Owner moved advisor"
    cmds = rep["result"]["handoff_commands"]
    assert len(cmds) == 4 and cmds[0].startswith("lybra roles enroll-deliver --role lybra-advisor") and " --project " in cmds[0]
    assert new_inst in cmds[1] and new_inst in cmds[2] and cmds[3].startswith("lybra overview --json")
    assert str(rep["result"]["delegation_id"]) in cmds[3] and str(rep["result"]["delegation_id"]) in cmds[1]
    assert "fake-owner-token" not in "\n".join(cmds)


def test_rebind_core_supersedes_old_challenges_and_accepts_card_signature(env):
    """件③ (d): --confirm 后旧总顾问名下 pending / confirmed 挑战同步失效; 卡面签名(from_delegation_id / caller_role /
    caller_instance / revoke_old)与内部参数名同一实现。"""
    home = env["home_root"]
    now = datetime.now(timezone.utc)
    old = _issue(env, ops=["project_advance"])
    expand = dict(delegate_instance=MASTER, projects=[PROJECT, "beta"], owner_intent_ref="expand request",
                  issuer_role="lybra-advisor", issuer_instance=MASTER, delegation_id=old, allowed_ops=["project_advance"])
    req = od.issue_delegation(home, dry_run=False, **expand)
    assert req["code"] == "TIER3_CHALLENGE_REQUIRED", req
    cid_confirmed = str(req["challenge_id"])
    assert od.confirm_challenge(home, challenge_id=cid_confirmed, confirmer_role="owner", dry_run=False, now=now)["ok"]
    cid_pending = str(od.issue_delegation(home, dry_run=False, **{**expand, "projects": [PROJECT, "gamma"]})["challenge_id"])
    assert f303._challenge_rec(home, cid_pending)["status"] == "pending"
    # 预演零写入: 挑战原样
    pv = od.rebind_delegation(home, from_delegation_id=old, to_instance=MASTER2, owner_intent_ref="card signature", dry_run=True,
                              caller_role="owner", revoke_old=True)
    assert pv["ok"] and pv["dry_run"] and f303._challenge_rec(home, cid_confirmed)["status"] == "confirmed"
    assert len(pv["handoff_commands"]) == 4 and "<new delegation_id>" in pv["handoff_commands"][1]
    # 确认(卡面签名): 撤旧 → 两个挑战 superseded(delegation_revoked), 新委托立即生效
    res = od.rebind_delegation(home, from_delegation_id=old, to_instance=MASTER2, owner_intent_ref="card signature", dry_run=False,
                               caller_role="owner", caller_instance="owner.lapis-demo.h0", revoke_old=True)
    assert res["ok"] and res["wrote"] and sorted(res["superseded_challenges"]) == sorted([cid_confirmed, cid_pending]), res
    for cid in (cid_confirmed, cid_pending):
        rec = f303._challenge_rec(home, cid)
        assert rec["status"] == "superseded" and rec["superseded_reason"] == "delegation_revoked"
    assert od.show_delegation(home, old)["revoked_by"] == "owner.lapis-demo.h0"
    # 旧挑战不能复活旧委托(F303A 返工 F-1 同款), 新实例凭新委托成立
    assert od.resolve_driver_delegation(home, env["gov"], MASTER)["code"] == "DELEGATION_REVOKED"
    assert od.resolve_driver_delegation(home, env["gov"], MASTER2)["allowed"] is True
    # revoke_old=False 等价 no_revoke_old
    old3 = _issue(env, MASTER2, intent="third")
    res3 = od.rebind_delegation(home, from_delegation=old3, to_instance="lybra-advisor.lapis-demo.host4", owner_intent_ref="keep old",
                                issuer_capability=OWNER_CAP, dry_run=False, revoke_old=False)
    assert res3["ok"] and res3["old_revoked"] is False and od.show_delegation(home, old3)["status"] == "active"


def test_rebind_and_continue_texts_en_zero_cjk_and_schema_codes():
    from tools.aipos_cli.owner_delegation import delegation_declaration

    en = delegation_declaration()["texts"]["en"]
    for key, val in en.items():
        assert not CJK_RE.search(str(val)), key
    cont = load_schema("verbs")["verbs"]["lybra_session_continue"]["texts"]["en"]
    for key, val in cont.items():
        assert not CJK_RE.search(str(val)), key
    codes = delegation_declaration()["error_codes"]
    assert {"REBIND_REQUIRES_OWNER", "REBIND_SAME_INSTANCE", "DELEGATION_ISSUE_REQUIRES_OWNER"} <= set(codes)
    assert delegation_declaration()["exit_codes"]["refused"] == 3
