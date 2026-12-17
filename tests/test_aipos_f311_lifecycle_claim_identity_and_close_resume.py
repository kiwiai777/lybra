"""AIPOS-F311 — 全生命周期认领身份补正统一收口 + next 本地 finalize 提示文案对齐。

实撞(SKI-001): F308/F310 后, 认领身份经补正(卡面 claimed_by=executor 裸角色名 → exec.<proj>.<host>)的卡走 kickoff → return → audit →
本地 finalize 全部通过, 但 `lybra queue close` 被「Task is claimed by another actor」拒。定因: queue_mutation 源卡校验(:1124)与预览校验(:1331)
调 validate_single_task 未传 claim_identity, 校验器回落卡面 claimed_by(历史错名)。

覆盖(对应卡面件①–③):
件① validator.validate_task 未传 claim_identity 时自动解析有效认领身份(本轮补正 / 本轮 claim 记录采用, 否则卡面历史口径; 无 repo_root 内存单测兼容);
    queue_mutation 源卡校验 / 预览校验 / block-complete 归属比对三处同一份推导(close / block 对补正实例放行, 旧错名与他人仍拒)
件② 生命周期余下入口统一接入 effective_claim_identity: mcp _check_actor_has_claim / session_control / audit_derivation(派审记录 + 独立性) /
    board_adapter(派审 + 裁决校验) / execution_division
件③ next_resolver N4→N5 suggested_action 与 finalize_publish_policy 对齐(本地合入不再提示「finalize 并部署」);
    close 失败后 next 直接续推 close(复用 finalize_commit_hash, 不重走 finalize), 重复 close 幂等
夹具复用 F308 env / F310 tenv + _prepare(禁第二份靶场)。
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f130_finalize_unlock import _git, _write  # noqa: E402  — 靶场唯一来源
from test_aipos_f308_claim_identity_correction import (  # noqa: E402  — F308 夹具唯一来源
    AUDIT_INST, BARE, DRIVER, EXEC_INST, EXEC_INST_2, _case, _fix, _run_cli, _write_card, _write_gate_claim,
    env,  # noqa: F401  — pytest fixture re-export
)
from test_aipos_f310_finalize_identity_and_local_publish_policy import (  # noqa: E402  — F310 夹具唯一来源
    _prepare, _record_text,
    tenv,  # noqa: F401  — pytest fixture re-export
)
from tools.aipos_cli import finalize as fz  # noqa: E402
from tools.aipos_cli import session_control as sc  # noqa: E402
from tools.aipos_cli.agent_profiles import load_agent_profiles  # noqa: E402
from tools.aipos_cli.board_adapter import close_task  # noqa: E402
from tools.aipos_cli.claim_identity import effective_claim_identity  # noqa: E402
from tools.aipos_cli.finalization_record import existing_finalization_records  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.next_resolver import (  # noqa: E402
    _build_finalize_command, _finalize_suggested_action, derive_next_step, kickoff_refusal,
)
from tools.aipos_cli.queue_mutation import mutate_queue_task  # noqa: E402
from tools.aipos_cli.validator import validate_task  # noqa: E402

TASK = "aipos-f311-t1"
OTHER = "Task is claimed by another actor"


def _as_loader_task(gov: Path, task_id: str, queue_state: str = "claimed") -> dict:
    """与 task_loader._normalize_task 同形的内存 task dict(带 repo_root = 真实卡路径; validate_task 自动解析的前提)。"""
    fm = require_frontmatter(gov / "5_tasks" / "queue" / queue_state / f"{task_id}.md")[0]
    return {"task_id": task_id, "queue_state": queue_state, "metadata": {**fm}, "parse_errors": [], "frontmatter_status": queue_state,
            "verdict": None, "authority_findings": [], "authority_verdict": None, "effective_truth": {}, "recommended_action": None,
            "repo_root": str(gov)}


def _evidence(task_id: str, merge_commit: str) -> dict:
    return {"finalize_commit_hash": merge_commit, "finalize_return_ref": f"return_{task_id}_x", "verdict_ref": f"verdict_{task_id}_x"}


def _role(gov: Path, instance: str = DRIVER) -> None:
    _write(gov / ".lybra" / "role", json.dumps({"role": "advisor", "instance": instance}))


# ---------------------------------------------------------------------------
# 件① validator / queue_mutation 根治
# ---------------------------------------------------------------------------

def test_item1_validate_task_auto_resolves_effective_identity_when_claim_identity_absent(env: dict) -> None:
    """有 repo_root 的真实卡: 未传 claim_identity → 自动采用本轮补正(basis=correction)→ 本人放行、旧错名与他人仍拒;
    无 repo_root 内存单测 = 卡面历史口径保留; 记录读不出 = 卡面口径 + stderr 出声(不静默); 显式 claim_identity 仍优先。"""
    gov = env["gov"]
    _case(env, TASK)
    _fix(gov, TASK, dry_run=False, request_id="req-v")
    task = _as_loader_task(gov, TASK)
    # 补正前口径(卡面 claimed_by=executor): F308 前的误拒形
    assert task["metadata"]["claimed_by"] == BARE
    auto = validate_task(task, current_actor=EXEC_INST)
    assert OTHER not in auto["blocking_reasons"] and auto["claimed_identity"] == EXEC_INST and auto["claimed_identity_basis"] == "correction", auto
    assert "claimed_by does not match assigned_to or agent_instance" not in auto["needs_owner_reasons"], auto
    for stranger in (BARE, EXEC_INST_2, AUDIT_INST):
        rejected = validate_task(task, current_actor=stranger)
        assert OTHER in rejected["blocking_reasons"], (stranger, rejected["blocking_reasons"])
    # 无补正、只有 claim 记录(canonical=executor 裸名)→ basis=claim_record 采用记录实例(与 F308 前 queue_mutation 归属比对同口径)
    _case(env, "aipos-f311-t2")
    rec_only = validate_task(_as_loader_task(gov, "aipos-f311-t2"), current_actor=BARE)
    assert rec_only["claimed_identity_basis"] == "claim_record" and rec_only["claimed_identity"] == BARE and OTHER not in rec_only["blocking_reasons"], rec_only
    # 无任何记录: basis=card(卡面 claimed_by 历史口径)
    _write_card(gov, "aipos-f311-t3", claimed_by=EXEC_INST_2)
    bare = validate_task(_as_loader_task(gov, "aipos-f311-t3"), current_actor=EXEC_INST_2)
    assert bare["claimed_identity_basis"] == "card" and OTHER not in bare["blocking_reasons"], bare
    # 无 repo_root 的内存单测: 历史行为保留(不读盘)
    in_memory = {**task, "repo_root": None}
    assert OTHER in validate_task(in_memory, current_actor=EXEC_INST)["blocking_reasons"]
    # 显式 claim_identity 优先于自动解析
    explicit = validate_task(task, current_actor=EXEC_INST, claim_identity=EXEC_INST)
    assert explicit["claimed_identity_basis"] == "explicit" and OTHER not in explicit["blocking_reasons"]
    # 记录读不出: 回落卡面口径(不放宽)并 stderr 出声
    from tools.aipos_cli import claim_identity as ci

    orig = ci.effective_claim_identity

    def _boom(*_a, **_k):
        raise ValueError("records dir unreadable (fixture)")

    ci.effective_claim_identity = _boom
    try:
        err = io.StringIO()
        with redirect_stderr(err):
            degraded = validate_task(task, current_actor=EXEC_INST)
    finally:
        ci.effective_claim_identity = orig
    assert degraded["claimed_identity_basis"] == "card" and OTHER in degraded["blocking_reasons"]
    assert "AIPOS-F311" in err.getvalue() and "records dir unreadable" in err.getvalue()


VALID_CLAIM_ID = f"claim_{TASK}_20261214_100000Z_executor"  # card.schema 合法运行时 id 形(非 dry-run 移动校验; F308 夹具默认形只够 dry-run)


def test_item1_queue_mutation_close_and_block_accept_corrected_identity_reject_old_and_stranger(env: dict) -> None:
    """根治点: mutate_queue_task(complete=close / block)源卡校验 + 预览校验 + 归属比对同一份有效身份。
    补正实例放行并落 completed / blocked; 旧错名 executor 与无关实例一律 BLOCK「claimed by another actor」且零移动。"""
    gov = env["gov"]
    profiles = load_agent_profiles(gov)
    _write_card(gov, TASK, extra={"claim_id": VALID_CLAIM_ID})
    _write_gate_claim(gov, TASK)
    _fix(gov, TASK, dry_run=False, request_id="req-q")
    card = gov / "5_tasks" / "queue" / "claimed" / f"{TASK}.md"
    # 旧错名 / 无关实例: 源卡校验即拒(零移动); 本人: dry-run 放行且零移动
    for stranger in (BARE, EXEC_INST_2):
        denied = mutate_queue_task(gov, "complete", task_id=TASK, actor=stranger, dry_run=True, profiles=profiles,
                                   report_link="task_cards/x/RETURN.md", with_records=False)
        assert denied["verdict"] == "BLOCK" and OTHER in denied["blocking_reasons"], (stranger, denied)
    ok_dry = mutate_queue_task(gov, "complete", task_id=TASK, actor=EXEC_INST, dry_run=True, profiles=profiles,
                               report_link="task_cards/x/RETURN.md", with_records=False)
    assert OTHER not in ok_dry["blocking_reasons"] and ok_dry["claim_identity_basis"] == "correction", ok_dry
    assert card.is_file() and not (gov / "5_tasks" / "queue" / "completed" / f"{TASK}.md").exists(), "dry-run 零移动"
    # block: 本人放行落 blocked; 他人拒且零移动
    denied_block = mutate_queue_task(gov, "block", task_id=TASK, actor=BARE, reason="env down", dry_run=False, profiles=profiles,
                                     owner_ruling_ref="ruling-f311")
    assert denied_block["verdict"] == "BLOCK" and OTHER in denied_block["blocking_reasons"] and card.is_file(), denied_block
    blocked = mutate_queue_task(gov, "block", task_id=TASK, actor=EXEC_INST, reason="env down", dry_run=False, profiles=profiles,
                                owner_ruling_ref="ruling-f311")
    assert blocked["verdict"] != "BLOCK" and blocked.get("moved") is True, blocked
    assert (gov / "5_tasks" / "queue" / "blocked" / f"{TASK}.md").is_file() and not card.exists()


# ---------------------------------------------------------------------------
# 件② 生命周期余下入口统一读有效认领身份
# ---------------------------------------------------------------------------

def _corrected_case(env: dict, task_id: str = TASK) -> Path:
    """实撞形卡(claimed_by=agent_instance=executor 裸名, assigned_to=具体实例)+ 门生 claim 记录 + 本轮补正 → EXEC_INST。"""
    card = _write_card(env["gov"], task_id)
    _write_gate_claim(env["gov"], task_id)
    fixed = _fix(env["gov"], task_id, dry_run=False, request_id=f"req-{task_id}")
    assert fixed["verdict"] == "PASS", fixed
    return card


def test_item2_mcp_check_actor_has_claim_trusts_correction_only_when_present(env: dict) -> None:
    """mcp_server.tools._check_actor_has_claim: 有本轮补正 → 只认补正目标实例(旧错名 executor 与无关实例拒, 本人放行);
    无补正记录 = 原行为(claim 记录迭代)不变。"""
    from tools.mcp_server.tools import _check_actor_has_claim

    gov = env["gov"]
    _corrected_case(env, TASK)
    assert _check_actor_has_claim(TASK, EXEC_INST, gov) is True
    assert _check_actor_has_claim(TASK, BARE, gov) is False, "补正后旧错名不得再凭旧 claim 记录通过"
    assert _check_actor_has_claim(TASK, EXEC_INST_2, gov) is False
    # 无补正: 原 claim 记录口径(canonical=executor)照旧
    _write_card(gov, "aipos-f311-t2")
    _write_gate_claim(gov, "aipos-f311-t2")
    assert _check_actor_has_claim("aipos-f311-t2", BARE, gov) is True
    assert _check_actor_has_claim("aipos-f311-t2", EXEC_INST, gov) is False
    assert _check_actor_has_claim("aipos-f311-t2", EXEC_INST_2, gov) is False


def test_item2_session_control_binding_instance_is_corrected(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """session_control.inspect_session: binding.instance = 补正后实例(旧口径读卡面 claimed_by=executor 裸名); 无记录 = 卡面口径。"""
    gov = env["gov"]
    _corrected_case(env, TASK)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    res = sc.inspect_session(gov, TASK, now=now)
    assert res["ok"] is True, res
    assert res["binding"]["instance"] == EXEC_INST, res["binding"]
    _write_card(gov, "aipos-f311-t2", extra={"claimed_by": EXEC_INST_2, "agent_instance": EXEC_INST_2})
    res2 = sc.inspect_session(gov, "aipos-f311-t2", now=now)
    assert res2["binding"]["instance"] == EXEC_INST_2, res2["binding"]


def test_item2_audit_dispatch_record_and_independence_use_corrected_identity(env: dict) -> None:
    """audit_derivation: 交回派审时 reviewed_executor_instance = 补正实例(卡面 executor_completed_by 旧错名不得覆盖);
    独立性判据(审计实例 ≠ 被审执行实例)同读有效身份; 派生审计卡 agent_instance = audit_by。"""
    from tools.aipos_cli import audit_derivation as AD
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    gov = env["gov"]
    _corrected_case(env, TASK)
    rel = f"5_tasks/queue/claimed/{TASK}.md"
    meta, _, _ = parse_markdown_frontmatter((gov / rel).read_text(encoding="utf-8"))
    r = AD.derive_audit_task_on_return(
        repo_root=gov, source_task_id=TASK, source_metadata={**meta, "executor_completed_by": BARE}, source_path=rel,
        return_record_ref=f"return_{TASK}_1", artifact_refs=[])
    assert r.get("derived") is True, r
    am, _, _ = parse_markdown_frontmatter((gov / r["audit_task_path"]).read_text(encoding="utf-8"))
    assert am["agent_instance"] == AUDIT_INST, am
    from tools.aipos_cli.record_writer import record_dir
    dispatches = sorted((record_dir(gov, "audit_dispatches") / r["audit_task_id"]).glob("dispatch_*.md"))
    assert len(dispatches) == 1, dispatches
    dm, _, _ = parse_markdown_frontmatter(dispatches[0].read_text(encoding="utf-8"))
    print("[件②·派审记录身份]", {k: dm.get(k) for k in ("reviewed_executor_instance", "audit_task_id", "reviewed_task_id")})
    assert dm["reviewed_executor_instance"] == EXEC_INST, dm
    assert effective_claim_identity(gov, TASK, meta)["instance"] == EXEC_INST
    # 审计实例 = 被审执行实例(补正后) → 独立性不成立(fail-closed), 而非按卡面 executor 裸名误判为独立
    refused = AD.derive_audit_task_on_return(
        repo_root=gov, source_task_id=TASK, source_metadata={**meta, "audit_by": EXEC_INST}, source_path=rel,
        return_record_ref=f"return_{TASK}_1", artifact_refs=[])
    assert refused.get("derived") is False and "独立性不成立" in refused.get("reason", ""), refused


def test_item2_execution_division_reads_corrected_identity(env: dict, capsys: pytest.CaptureFixture) -> None:
    """execution_division: 卡归属实例 = 补正实例(写面身份类别 / 过渡话术 / 盘点同读); 记录读不出 = 卡面口径 + stderr 出声; 无记录 = 卡面口径。"""
    from tools.aipos_cli import execution_division as ED
    from tools.aipos_cli import claim_identity as ci

    gov = env["gov"]
    card = _corrected_case(env, TASK)
    from tools.aipos_cli.next_resolver import _read_frontmatter
    meta = _read_frontmatter(card)
    assert meta["claimed_by"] == BARE and meta["agent_instance"] == BARE
    assert ED._effective_card_instance(gov, {**meta, "task_id": TASK}) == EXEC_INST
    assert effective_claim_identity(gov, TASK, meta, allow_card_fallback=True)["basis"] == "correction"
    # 写面身份类别(surface_class_problem)在 F308 夹具形(code 卡 + 实例兼 subagent_executor)下另受 F256 分工规则拒, 与身份无关:
    # 由 F256 / F284 / F301 既有套件回归覆盖; 本处只锁「写者 = 本卡认领者」的身份解析单入口。
    # 无记录: 卡面口径
    plain = _write_card(gov, "aipos-f311-t2", extra={"claimed_by": EXEC_INST_2, "agent_instance": EXEC_INST_2, "assigned_to": EXEC_INST_2})
    pm = _read_frontmatter(plain)
    assert ED._effective_card_instance(gov, {**pm, "task_id": "aipos-f311-t2"}) == EXEC_INST_2
    assert ED.claim_evidence(gov, {**pm, "task_id": "aipos-f311-t2"}) == f"卡面 claimed_by={EXEC_INST_2}"
    assert ED.claim_evidence(gov, {**meta, "task_id": TASK}) == "claim 记录 claim_20261214_100000_executor.md", "门生 claim 记录优先序不变"
    # 记录读不出: 卡面口径 + 出声(不静默)
    orig = ci.effective_claim_identity

    def _boom(*_a, **_k):
        raise OSError("disk unreachable (fixture)")

    ci.effective_claim_identity = _boom
    try:
        degraded = ED._effective_card_instance(gov, {**meta, "task_id": TASK})
    finally:
        ci.effective_claim_identity = orig
    err = capsys.readouterr().err
    assert degraded == BARE and "AIPOS-F311" in err and "disk unreachable" in err, (degraded, err)


# ---------------------------------------------------------------------------
# 件③ + 验收 (a)(b)(c)(d): 全链路(真实 CLI finalize → close)、next 文案对齐、close 失败续推幂等、旧身份全入口拒
# ---------------------------------------------------------------------------

def _returned(gov: Path, task: str, *, executor: str = EXEC_INST) -> None:
    """交回 + 派审齐(verdict 已由 _prepare 绑卡分支 tip 写就): return 记录 / RETURN.md / dispatch 记录(身份 = 补正实例)。"""
    from test_aipos_f73d_loop_driver import _fm, _substantive_return, _ts

    rec = gov / "5_tasks" / "records"
    _write(rec / "returns" / task / f"return_{task}_{_ts()}_{executor}.md",
           _fm({"record_type": "return", "task_id": task, "return_id": f"return_{task}_x", "agent_instance": executor, "actor": executor,
                "returned_at": "2026-12-14T13:00:00Z", "return_status": "returned"}))
    _write(gov / "task_cards" / task / "RETURN.md", _substantive_return(task))
    _write(rec / "audit_dispatches" / f"{task}R" / "dispatch_x.md",
           _fm({"record_type": "audit_dispatch", "dispatch_id": "d", "reviewed_task_id": task, "reviewed_executor_instance": executor,
                "audit_task_id": f"{task}R", "dispatched_at": "2026-12-14T13:30:00Z"}))


def _evidence_from(cmd: str) -> dict:
    return json.loads(cmd.split("--closure-evidence '", 1)[1].split("'", 1)[0])


def _frozen_records(gov: Path, task: str) -> tuple:
    """(claim 记录, 补正记录) 逐文件字节快照——全链路走完后必须一字不动。"""
    rec = gov / "5_tasks" / "records"
    claims = tuple(sorted((p.name, p.read_bytes()) for p in (rec / "claims" / task).iterdir())) if (rec / "claims" / task).is_dir() else ()
    corr = tuple(sorted((p.name, p.read_bytes()) for p in (rec / "claim_identity_corrections").rglob("*") if p.is_file())) \
        if (rec / "claim_identity_corrections").is_dir() else ()
    return claims, corr


def _prepared_corrected(tenv: dict, task: str) -> tuple[Path, Path, str]:
    """F310 _prepare(claimed_by=裸角色名 = 实撞形) → 卡面 claim_id 改写为 card.schema 合法运行时 id(真实 close 非 dry-run 校验; F308 夹具默认形
    CLAIM_<id>_aaaabbbb 只够 dry-run) → 本轮补正到 EXEC_INST。返回 (gov, repo, 卡分支 tip)。"""
    gov, repo, tip = _prepare(tenv, task, claimed_by=BARE)
    _write_card(gov, task, claimed_by=BARE, extra={"claim_id": f"claim_{task}_20261214_100000Z_executor"})
    assert _fix(gov, task, dry_run=False, request_id=f"req-{task}")["verdict"] == "PASS"
    return gov, repo, tip


def test_acceptance_a_b_full_lifecycle_corrected_identity_no_misrejection_local_finalize_hint(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """(a) 补正卡 kickoff → return → audit → 本地 finalize → queue close 全流程身份判定一致, 无「Task is claimed by another actor」;
    next 在 N4 派 finalize 时 --actor = 补正实例, 不派 --push/--deploy; N5 派 close --actor 同一实例; close 真实落 completed。
    (b) 本地合入(无 remote + no_deploy)→ suggested_action = finalize(本地合入), 不再提示「finalize 并部署」。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    gov, repo, tip = _prepared_corrected(tenv, TASK)  # 无 remote + repos.no_deploy = 本地合入形
    card = gov / "5_tasks" / "queue" / "claimed" / f"{TASK}.md"
    assert require_frontmatter(card)[0]["claim_id"] == f"claim_{TASK}_20261214_100000Z_executor"
    # kickoff: 本人放行, 旧错名 / 无关实例拒 NOT_MINE
    fm = require_frontmatter(card)[0]
    frozen = _frozen_records(gov, TASK)
    assert len(frozen[0]) == 1 and len(frozen[1]) == 1, frozen  # 原认领记录 + 本轮补正记录各一
    # validate_task / validate_tasks(未传 claim_identity): 本人放行(basis=correction), 他人拒
    from tools.aipos_cli.validator import validate_tasks

    task = _as_loader_task(gov, TASK)
    assert OTHER not in validate_task(task, current_actor=EXEC_INST)["blocking_reasons"]
    for stranger in (BARE, EXEC_INST_2):
        assert OTHER in validate_task(task, current_actor=stranger)["blocking_reasons"]
    vt = validate_tasks([task], current_actor=EXEC_INST)
    assert OTHER not in vt["tasks"][0]["blocking_reasons"] and vt["tasks"][0]["claimed_identity_basis"] == "correction", vt["tasks"][0]
    assert kickoff_refusal(gov, TASK, EXEC_INST, queue_state="claimed", card_frontmatter=fm) is None
    for stranger in (BARE, EXEC_INST_2):
        assert kickoff_refusal(gov, TASK, stranger, queue_state="claimed", card_frontmatter=fm)["code"] == "NOT_MINE"
    _returned(gov, TASK)
    # N4→N5: 派 finalize, --actor = 补正实例, 无 --push/--deploy, 文案与 policy 对齐
    d1 = derive_next_step(TASK, gov)
    print("[F311·N4→N5]", json.dumps({k: d1.get(k) for k in ("verb", "command", "suggested_action", "notes")}, ensure_ascii=False))
    assert d1["derivable"] and d1["verb"] == "lybra_finalize", d1
    assert f"--actor {EXEC_INST}" in d1["command"] and f"--actor {BARE}" not in d1["command"] and f"--actor {DRIVER}" not in d1["command"]
    assert "--push" not in d1["command"] and "--deploy" not in d1["command"]
    assert d1["suggested_action"] == "finalize(本地合入)" and "并部署" not in d1["suggested_action"] and "并推送" not in d1["suggested_action"]
    # 真实 CLI finalize(本地合入)——补正实例通过
    argv = ["finalize", "--task-id", TASK, "--actor", EXEC_INST, "--workspace-root", str(repo), "--governance-root", str(gov)]
    rc, out, err = _run_cli(argv)
    print(f"[lybra {' '.join(argv[1:])}] rc={rc}\n  stdout: {out.strip()[:600]}\n  stderr: {err.strip()[:400]}")
    assert rc == 0, out + err
    assert "ACTOR_MISMATCH" not in out + err and OTHER not in out + err
    merge_commit = _git(repo, "rev-parse", "HEAD")
    assert "push_status: not_applicable" in _record_text(gov, TASK) and "deploy_status: not_applicable" in _record_text(gov, TASK)
    # N5→N6: 派 close, --actor 同一补正实例; 真实 close(原 :1124 误拒点)
    d2 = derive_next_step(TASK, gov)
    print("[F311·N5→N6]", json.dumps({k: d2.get(k) for k in ("verb", "suggested_action")}, ensure_ascii=False), d2["command"][:160])
    assert d2["derivable"] and d2["verb"] == "lybra_queue_close_dry_run" and f"--actor {EXEC_INST}" in d2["command"], d2
    evidence = _evidence_from(d2["command"])
    assert evidence["finalize_commit_hash"] == merge_commit
    dry = close_task(task_id=TASK, actor=EXEC_INST, closure_evidence=evidence, dry_run=True, repo_root=gov)
    print("[F311·close dry-run]", json.dumps({k: dry.get(k) for k in ("verdict",)}, ensure_ascii=False, default=str),
          dry.get("data", {}).get("mutation_preview", {}).get("blocking_reasons"))
    assert dry.get("verdict") != "BLOCK" and OTHER not in json.dumps(dry, ensure_ascii=False, default=str), dry
    done = close_task(task_id=TASK, actor=EXEC_INST, closure_evidence=evidence, dry_run=False, repo_root=gov)
    print("[F311·close confirm]", json.dumps({k: done.get(k) for k in ("verdict", "category", "message", "moved")}, ensure_ascii=False, default=str))
    assert done.get("verdict") != "BLOCK" and OTHER not in json.dumps(done, ensure_ascii=False, default=str), done
    assert (gov / "5_tasks" / "queue" / "completed" / f"{TASK}.md").is_file() and not card.exists()
    assert sorted((gov / "5_tasks" / "records" / "closures" / TASK).glob("close_*.md")), "closure 记录已写"
    # 原认领记录与原补正记录完整未改(全链路只读它们)
    assert _frozen_records(gov, TASK) == frozen
    # 结案后 next 不再派 close(幂等)
    d3 = derive_next_step(TASK, gov)
    assert d3["verb"] != "lybra_queue_close_dry_run" and d3["verb"] != "lybra_queue_close", d3


def test_acceptance_d_close_fail_then_next_resumes_close_without_refinalize_idempotent(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """(d) finalize 成功后 close 失败(他人身份 → BLOCK)→ `lybra next` 直接续推 close(复用 finalization 记录的 merge_commit, 不重走 finalize);
    本人 close 成功; 重复 close = ALREADY_CLOSED 幂等(closure 记录只一笔); next 不再派 close。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    gov, repo, _tip = _prepared_corrected(tenv, TASK)
    _returned(gov, TASK)
    assert derive_next_step(TASK, gov)["verb"] == "lybra_finalize"
    argv = ["finalize", "--task-id", TASK, "--actor", EXEC_INST, "--workspace-root", str(repo), "--governance-root", str(gov)]
    rc, out, err = _run_cli(argv)
    print(f"[lybra {' '.join(argv[1:])}] rc={rc}\n  stdout: {out.strip()[:600]}\n  stderr: {err.strip()[:400]}")
    assert rc == 0, out + err
    merge_commit = _git(repo, "rev-parse", "HEAD")
    head0, finalizations0 = _git(repo, "rev-parse", "main"), existing_finalization_records(gov, TASK)
    # close 失败: 旧错名 / 无关实例 → BLOCK claimed by another actor, 卡留在 claimed, 零 closure 记录
    d_close = derive_next_step(TASK, gov)
    assert d_close["verb"] == "lybra_queue_close_dry_run"
    evidence = _evidence_from(d_close["command"])
    for stranger in (BARE, EXEC_INST_2):
        failed = close_task(task_id=TASK, actor=stranger, closure_evidence=evidence, dry_run=False, repo_root=gov)
        print(f"[F311·close 失败 actor={stranger}]", failed.get("verdict"), failed.get("category"), (failed.get("message") or "")[:160])
        assert failed.get("verdict") == "BLOCK" and OTHER in json.dumps(failed, ensure_ascii=False, default=str), failed
    assert (gov / "5_tasks" / "queue" / "claimed" / f"{TASK}.md").is_file()
    assert not (gov / "5_tasks" / "records" / "closures" / TASK).exists()
    # next 直接续推 close(不重走 finalize): 仍派 close, evidence 复用同一 merge_commit; finalize 记录与 main 不变
    d_resume = derive_next_step(TASK, gov)
    print("[F311·close 失败后 next]", d_resume["verb"], d_resume["suggested_action"], d_resume["command"][:200])
    assert d_resume["derivable"] and d_resume["verb"] == "lybra_queue_close_dry_run", d_resume
    assert f"--actor {EXEC_INST}" in d_resume["command"]
    resumed_ev = _evidence_from(d_resume["command"])
    print("[F311·close evidence 复用]", json.dumps(resumed_ev, ensure_ascii=False))
    assert resumed_ev == evidence, "续推 close 复用同一份 finalize_commit_hash / finalize_return_ref / verdict_ref"
    assert resumed_ev["finalize_commit_hash"] == merge_commit
    # 主分支无重复合入(finalize 记录与 main 一字不动)、无重审(verdict 记录数不变)、无重领(claim 记录不变)
    assert _git(repo, "rev-parse", "main") == head0 and existing_finalization_records(gov, TASK) == finalizations0
    verdicts = sorted((gov / "5_tasks" / "records" / "audit_verdicts" / TASK).glob("*.md"))
    assert len(verdicts) == 1 and len(_frozen_records(gov, TASK)[0]) == 1
    # 本人 close 成功 → completed; closure 记录一笔
    done = close_task(task_id=TASK, actor=EXEC_INST, closure_evidence=evidence, dry_run=False, repo_root=gov)
    print("[F311·close 成功]", done.get("verdict"), done.get("category"), (done.get("message") or "")[:160])
    assert done.get("verdict") != "BLOCK" and (gov / "5_tasks" / "queue" / "completed" / f"{TASK}.md").is_file()
    closures = sorted((gov / "5_tasks" / "records" / "closures" / TASK).glob("close_*.md"))
    assert len(closures) == 1, closures
    # 重复 close = 幂等拒绝(卡已在 completed: BLOCK 零写入; closure 记录不追加)
    # AIPOS-F312: 幂等判定先于队列态——completed 形也答 ALREADY_CLOSED(「already has a closure record」; 此前撞 INVALID_QUEUE_STATE
    # 「must be in claimed/」, 门 handler 的 ALREADY_CLOSED 分只在中断形可达, F312 卡面要求二次 close 幂等返回 ALREADY_CLOSED)
    again = close_task(task_id=TASK, actor=EXEC_INST, closure_evidence=evidence, dry_run=False, repo_root=gov)
    print("[F311·重复 close·completed]", again.get("verdict"), again.get("blocking_reasons"))
    assert again.get("verdict") == "BLOCK" and "already has a closure record" in " ".join(again.get("blocking_reasons") or []), again
    assert again.get("performed_moves") == [] and again.get("performed_writes") == []
    assert sorted((gov / "5_tasks" / "records" / "closures" / TASK).glob("close_*.md")) == closures
    # close 中断形(closure 记录已落、卡未移动 = 仍在 claimed)→ 重复 close = ALREADY_CLOSED, 不追加记录(fail-closed, 由 reopen 出口处理)
    interrupted = gov / "5_tasks" / "queue" / "claimed" / f"{TASK}.md"
    (gov / "5_tasks" / "queue" / "completed" / f"{TASK}.md").rename(interrupted)
    dup = close_task(task_id=TASK, actor=EXEC_INST, closure_evidence=evidence, dry_run=False, repo_root=gov)
    dup_text = json.dumps(dup, ensure_ascii=False, default=str)
    print("[F311·重复 close·中断形]", dup.get("verdict"), "already has a closure record" in dup_text, dup.get("blocking_reasons"))
    assert dup.get("verdict") == "BLOCK" and "already has a closure record" in dup_text, dup
    assert dup.get("performed_moves") == [] and sorted((gov / "5_tasks" / "records" / "closures" / TASK).glob("close_*.md")) == closures
    interrupted.rename(gov / "5_tasks" / "queue" / "completed" / f"{TASK}.md")
    d_after = derive_next_step(TASK, gov)
    print("[F311·结案后 next]", d_after["verb"], d_after["suggested_action"])
    assert d_after["verb"] not in ("lybra_queue_close_dry_run", "lybra_queue_close", "lybra_finalize"), d_after


def test_item3_suggested_action_follows_publish_policy_authorized_repo_unchanged(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """(b) 对已授权推送 / 部署的仓(有 remote + 部署机制, 未声明 no_push/no_deploy)= 「finalize 并部署」+ --push --deploy(行为不变);
    只有推送授权 = 「finalize 并推送」; 两者皆无 = 「finalize(本地合入)」; 文案单源 _finalize_suggested_action。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    origin = tenv["home"] / "origin.git"
    gov, repo, _tip = _prepare(tenv, "aipos-f311-p3", claimed_by=EXEC_INST, origin=origin, deploy_stub=True)
    pol = fz.finalize_publish_policy(gov, "aipos-f311-p3", {}, repo)
    print("[件③·授权仓 policy]", json.dumps({k: pol[k] for k in ("push_allowed", "deploy_allowed", "push_reason", "deploy_reason")}, ensure_ascii=False))
    assert pol["push_allowed"] is True and pol["deploy_allowed"] is True
    cmd = _build_finalize_command(task_id="aipos-f311-p3", actor=EXEC_INST, code_repo_root=repo, governance_root=gov)
    assert "--push" in cmd and "--deploy" in cmd
    assert _finalize_suggested_action(push_allowed=True, deploy_allowed=True) == "finalize 并部署"
    assert _finalize_suggested_action(push_allowed=True, deploy_allowed=False) == "finalize 并推送"
    assert _finalize_suggested_action(push_allowed=False, deploy_allowed=True) == "finalize 并部署"
    assert _finalize_suggested_action(push_allowed=False, deploy_allowed=False) == "finalize(本地合入)"
    # 真实 next 推导(N4→N5): 授权仓文案「finalize 并部署」+ --push --deploy(行为不变)
    _returned(gov, "aipos-f311-p3")
    d = derive_next_step("aipos-f311-p3", gov)
    print("[件③·授权仓 next]", d["verb"], d["suggested_action"], d["command"])
    assert d["derivable"] and d["verb"] == "lybra_finalize" and d["suggested_action"] == "finalize 并部署"
    assert "--push" in d["command"] and "--deploy" in d["command"]


def test_acceptance_c_old_wrong_identity_and_stranger_rejected_at_every_lifecycle_entry(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """(c) 同一张补正卡上, 旧错误身份(裸角色名 executor)与无关实例在各入口一律拒, 本人一律放行:
    kickoff / validate_task / queue close(dry-run+真实) / queue block / 真实 CLI finalize(零合入零写入) / mcp _check_actor_has_claim / 账务归属核验。"""
    from tools.mcp_server.tools import _check_actor_has_claim

    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    gov, repo, tip = _prepared_corrected(tenv, TASK)
    card = gov / "5_tasks" / "queue" / "claimed" / f"{TASK}.md"
    fm = require_frontmatter(card)[0]
    assert kickoff_refusal(gov, TASK, EXEC_INST, queue_state="claimed", card_frontmatter=fm) is None, "本人开工放行(交回前)"
    _returned(gov, TASK)
    head0 = _git(repo, "rev-parse", "main")
    for stranger in (BARE, EXEC_INST_2):
        # kickoff(归属核先于节点核: 他人 = NOT_MINE, 不是 NOT_YOUR_TURN)
        assert kickoff_refusal(gov, TASK, stranger, queue_state="claimed", card_frontmatter=fm)["code"] == "NOT_MINE"
        # validate_task(自动解析) / 显式 claim_identity
        task = _as_loader_task(gov, TASK)
        assert OTHER in validate_task(task, current_actor=stranger)["blocking_reasons"]
        assert OTHER in validate_task(task, current_actor=stranger, claim_identity=EXEC_INST)["blocking_reasons"]
        # mcp 侧
        assert _check_actor_has_claim(TASK, stranger, gov) is False
        # 真实 CLI finalize: ACTOR_MISMATCH, 零合入零写入
        rc, out, err = _run_cli(["finalize", "--task-id", TASK, "--actor", stranger, "--workspace-root", str(repo), "--governance-root", str(gov)])
        print(f"[lybra finalize --actor {stranger}] rc={rc}\n  stdout: {out.strip()[:400]}\n  stderr: {err.strip()[:300]}")
        assert rc != 0 and ("ACTOR_MISMATCH" in out + err or OTHER in out + err), out + err
        assert _git(repo, "rev-parse", "main") == head0 and existing_finalization_records(gov, TASK) == []
    assert _check_actor_has_claim(TASK, EXEC_INST, gov) is True
    # finalize 后: queue close / block 真实拒且零移动(本人已在验收 (a)(d) 验证放行)
    rc, out, err = _run_cli(["finalize", "--task-id", TASK, "--actor", EXEC_INST, "--workspace-root", str(repo), "--governance-root", str(gov)])
    assert rc == 0, out + err
    evidence = _evidence_from(derive_next_step(TASK, gov)["command"])
    for stranger in (BARE, EXEC_INST_2):
        denied = close_task(task_id=TASK, actor=stranger, closure_evidence=evidence, dry_run=False, repo_root=gov)
        assert denied.get("verdict") == "BLOCK" and OTHER in json.dumps(denied, ensure_ascii=False, default=str), denied
        assert card.is_file() and not (gov / "5_tasks" / "records" / "closures" / TASK).exists()
