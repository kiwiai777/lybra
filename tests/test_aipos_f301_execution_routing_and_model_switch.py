"""AIPOS-F301 — P2-3 策略化执行路由与引擎/Pi 模型切换(P0-A/P0-B)。

件① Schema 与单源校验读取: config.schema execution.routing + reject_codes; workspace_config._execution_routing_problems /
    project_execution_routing(保持 project_execution 返回 5 键视图不变); execution_wants_pi / card_execution_mode 向后兼容扩展。
件② 策略化分工判定与 5 处调用链贯通: execution_division._strict_refusal / surface_class_problem / division_summary +
    draft_writer / next_resolver / workstation_plan / loop_driver / loop_run_record 全部 5 处传入 routing。
件③ CLI 写入口与模型清除控制: `lybra project set-execution --route / --clear-routing --owner-ref`(含已声明项目省略
    --subagent-executor/--auditor 的简写形式)与 `lybra project set-model --clear [--role] --owner-ref`(不调 pi --list-models)。

靶场: 全在临时治理根运行(复用 F78 / F143 / F169 / F256 靶场构件), 绝不碰真实项目与真实凭据, 不起真实 pi。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f143_execution_mode import AUDITOR, DRIVER, PIX, SUB, _cli, _land, _meta, _registry  # noqa: E402
from test_aipos_f169_pi_model_declaration import CATALOG, install_fake_pi  # noqa: E402


def _make_gov(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, pi_executor: str | None = PIX, git: bool = False) -> Path:
    from tools.aipos_cli.enrollment import set_project_execution

    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra")
    _registry(gov)
    set_project_execution(gov, subagent_executor=SUB, auditor=AUDITOR, pi_executor=pi_executor, dry_run=False)
    if git:
        init_governance_repo(gov)
    return gov


def _read_proj(gov: Path) -> dict:
    return json.loads((gov / "project.json").read_text(encoding="utf-8"))


# ===========================================================================
# (a) 未声明 execution.routing 时默认行为与 F256 100% 一致
# ===========================================================================

def test_default_without_routing_matches_f256(tmp_path, monkeypatch):
    from tools.aipos_cli.draft_writer import apply_execution_defaults
    from tools.aipos_cli.execution_division import division_refusal, division_summary
    from tools.aipos_cli.workspace_config import (
        card_execution_mode,
        execution_wants_pi,
        project_execution,
        project_execution_routing,
    )

    gov = _make_gov(tmp_path, monkeypatch)
    execution = project_execution(gov)
    assert set(execution.keys()) == {"default_mode", "subagent_executor", "pi_allowed_task_modes", "pi_executor", "auditor"}
    assert project_execution_routing(gov) is None

    # 向后兼容 2 参调用
    assert execution_wants_pi(execution, {"task_mode": "docs"}) is True
    assert execution_wants_pi(execution, {"task_mode": "code"}) is False
    assert card_execution_mode(execution, {"task_mode": "docs"}) == "pi"
    assert card_execution_mode(execution, {"task_mode": "code"}) == "subagent"
    assert card_execution_mode(execution, {"task_mode": "code"}, audit_card=True) == "pi"

    # 默认分工: docs -> pi, code -> subagent
    docs_meta = _meta("T-DEF-DOC", task_mode="docs")
    assert apply_execution_defaults(docs_meta, gov) == []
    assert docs_meta["assigned_to"] == PIX and docs_meta["harness"] == "pi"

    code_meta = _meta("T-DEF-CODE", task_mode="code")
    assert apply_execution_defaults(code_meta, gov) == []
    assert code_meta["assigned_to"] == SUB and code_meta["harness"] == "claude-code"

    ref = division_refusal(gov, {"task_id": "T-1", "task_mode": "docs", "harness": "claude-code", "assigned_to": SUB},
                           stage="draft", execution=execution)
    assert ref is not None and ref["code"] == "EXECUTOR_DIVISION_REFUSED"

    summary = division_summary(gov)
    assert summary["ok"] is True and summary["routing"] is None
    assert not any("execution.routing" in line for line in summary["lines"])


# ===========================================================================
# (b) set-execution --route docs=subagent 预演/确认(含简写省略 --subagent-executor/--auditor)
#     与全链路(apply_execution_defaults / 五处 division_refusal / 5 调用点 / surface_class_problem / division_summary)
# ===========================================================================

def test_route_docs_to_subagent_full_chain_and_shorthand(tmp_path, monkeypatch):
    from tools.aipos_cli.draft_writer import apply_execution_defaults
    from tools.aipos_cli.execution_division import division_refusal, division_summary, surface_class_problem
    from tools.aipos_cli.loop_driver import card_harness, executor_mode_facts
    from tools.aipos_cli.loop_run_record import card_wait_execution_mode
    from tools.aipos_cli.next_resolver import card_harness_mismatch
    from tools.aipos_cli.workspace_config import (
        card_execution_mode,
        execution_wants_pi,
        project_execution,
        project_execution_routing,
    )
    from tools.aipos_cli.workstation_plan import collect_status

    gov = _make_gov(tmp_path, monkeypatch, git=True)
    # 1. 简写预演: 省略 --subagent-executor 与 --auditor, 自动沿用既有 execution 声明
    rc, out, err = _cli(
        "project", "set-execution", "--workspace-root", str(gov),
        "--route", "docs=subagent", "--owner-ref", "Owner 2026-12-10 ruling #4: docs via subagent",
        "--dry-run",
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert "execution.routing" in out and "docs" in out
    assert project_execution_routing(gov) is None  # dry-run 零写入

    # 2. 确认写入并落账
    rc, out, err = _cli(
        "project", "set-execution", "--workspace-root", str(gov),
        "--route", "docs=subagent", "--owner-ref", "Owner 2026-12-10 ruling #4: docs via subagent",
        "--confirm",
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    execution = project_execution(gov)
    assert set(execution.keys()) == {"default_mode", "subagent_executor", "pi_allowed_task_modes", "pi_executor", "auditor"}
    assert execution["subagent_executor"] == SUB and execution["auditor"] == AUDITOR and execution["pi_executor"] == PIX
    routing = project_execution_routing(gov)
    assert routing == {"by_task_mode": {"docs": "subagent"}, "owner_ref": "Owner 2026-12-10 ruling #4: docs via subagent"}

    # 3. execution_wants_pi / card_execution_mode 判定
    assert execution_wants_pi(execution, {"task_mode": "docs"}, routing=routing) is False
    assert execution_wants_pi(execution, {"task_mode": "docs", "harness": "pi"}, routing=routing) is True  # 显式优先
    assert card_execution_mode(execution, {"task_mode": "docs"}, routing=routing) == "subagent"
    assert card_execution_mode(execution, {"task_mode": "docs"}, audit_card=True, routing=routing) == "pi"
    assert card_execution_mode(execution, {"task_mode": "governance"}, routing=routing) == "pi"  # 未覆盖仍按缺省

    # 4. apply_execution_defaults: docs 卡自动补 subagent_executor + 顾问 harness
    docs_meta = _meta("T-DOC-DEF", task_mode="docs")
    assert apply_execution_defaults(docs_meta, gov) == []
    assert docs_meta["assigned_to"] == SUB and docs_meta["harness"] == "claude-code"

    # 5. 五处 division_refusal: docs 接受 subagent 和 pi; audit 仍只接受 pi
    for stage in ("draft", "publish", "claim", "kickoff", "return"):
        assert division_refusal(gov, {"task_id": "T-DOC", "task_mode": "docs", "harness": "claude-code", "assigned_to": SUB},
                                stage=stage, actor=SUB, execution=execution) is None
        assert division_refusal(gov, {"task_id": "T-DOC", "task_mode": "docs", "harness": "pi", "assigned_to": PIX},
                                stage=stage, actor=PIX, execution=execution) is None
        audit_ref = division_refusal(gov, {"task_id": "T-DOCR", "task_mode": "audit", "harness": "claude-code", "assigned_to": SUB},
                                     stage=stage, actor=SUB, execution=execution)
        assert audit_ref is not None and audit_ref["code"] == "EXECUTOR_DIVISION_REFUSED"

    # 6. 5 处调用点贯通验证
    # 6a. next_resolver.card_harness_mismatch: docs 卡路由到 subagent 后按 subagent 判 harness 不符
    _land(gov, DRIVER, "advisor", "host=advhost harness=claude-code mode=advisor")
    mismatch = card_harness_mismatch(gov, "T-DOC", {"task_id": "T-DOC", "task_mode": "docs", "harness": "codex", "created_by": DRIVER},
                                     claimed=False)
    assert mismatch is not None and mismatch["face"] == "codex" and mismatch["registered"] == "claude-code"
    assert card_harness_mismatch(gov, "T-GOV", {"task_id": "T-GOV", "task_mode": "governance", "harness": "pi", "created_by": DRIVER},
                                 claimed=False) is None

    # 6b. workstation_plan.collect_status: docs 行路由为 subagent
    ws_status = collect_status(gov, project="lybra")
    docs_row = next(r for r in ws_status["routing"] if r["mode"] == "docs")
    gov_row = next(r for r in ws_status["routing"] if r["mode"] == "governance")
    assert docs_row["kind"] == "subagent" and docs_row["instance"] == SUB
    assert gov_row["kind"] == "pi" and gov_row["instance"] == PIX

    # 6c. loop_driver.card_harness & executor_mode_facts
    assert card_harness({"task_id": "T-DOC", "task_mode": "docs", "created_by": DRIVER}, gov, task_id="T-DOC") == "claude-code"
    facts = executor_mode_facts(gov, "T-DOC", {"task_id": "T-DOC", "task_mode": "docs", "created_by": DRIVER})
    assert facts["by_declaration"] is True and facts["harness"] == "claude-code"

    # 6d. loop_run_record.card_wait_execution_mode
    assert card_wait_execution_mode(gov, "T-DOC", {"task_id": "T-DOC", "task_mode": "docs"}) == "subagent"
    assert card_wait_execution_mode(gov, "T-DOCR", {"task_id": "T-DOCR", "task_mode": "audit"}) == "pi"

    # 7. surface_class_problem: 写面放行路由到 subagent 的非审计卡, 审计卡与未路由模式不放行
    claimed_dir = gov / "5_tasks" / "queue" / "claimed"
    claimed_dir.mkdir(parents=True, exist_ok=True)
    (claimed_dir / "t-doc.md").write_text(
        f"---\ntask_id: T-DOC\ntask_mode: docs\nassigned_to: {SUB}\n---\n# T-DOC\n", encoding="utf-8")
    (claimed_dir / "t-gov.md").write_text(
        f"---\ntask_id: T-GOV\ntask_mode: governance\nassigned_to: {PIX}\n---\n# T-GOV\n", encoding="utf-8")
    (claimed_dir / "t-audr.md").write_text(
        f"---\ntask_id: T-AUDR\ntask_mode: audit\nassigned_to: {AUDITOR}\n---\n# T-AUDR\n", encoding="utf-8")
    assert surface_class_problem(gov, surface="validation_root", instance=SUB, task_id="T-DOC") is None
    assert surface_class_problem(gov, surface="validation_root", instance=SUB, task_id="T-GOV") is not None
    assert surface_class_problem(gov, surface="validation_root", instance=SUB, task_id="T-AUDR") is not None

    # 8. division_summary 输出生效路由覆盖与 owner_ref
    summary = division_summary(gov)
    assert summary["ok"] is True and summary["routing"] == routing
    assert any("docs=subagent" in line and "Owner 2026-12-10 ruling #4: docs via subagent" in line for line in summary["lines"])


# ===========================================================================
# (c) code=pi 路由切换与拒绝 subagent
# ===========================================================================

def test_route_code_to_pi_and_refuse_subagent(tmp_path, monkeypatch):
    from tools.aipos_cli.draft_writer import apply_execution_defaults
    from tools.aipos_cli.enrollment import set_project_execution
    from tools.aipos_cli.execution_division import division_refusal
    from tools.aipos_cli.workspace_config import card_execution_mode, project_execution, project_execution_routing

    gov = _make_gov(tmp_path, monkeypatch)
    set_project_execution(gov, routes=["code=pi"], owner_ref="Owner: run code via pi", dry_run=False)
    execution = project_execution(gov)
    routing = project_execution_routing(gov)
    assert routing == {"by_task_mode": {"code": "pi"}, "owner_ref": "Owner: run code via pi"}
    assert card_execution_mode(execution, {"task_mode": "code"}, routing=routing) == "pi"

    # 缺省起草 code 卡 -> 补 pi_executor + harness=pi
    code_meta = _meta("T-CODE-PI", task_mode="code")
    assert apply_execution_defaults(code_meta, gov) == []
    assert code_meta["assigned_to"] == PIX and code_meta["harness"] == "pi"

    # 显式指派 subagent -> 拒收 EXECUTOR_DIVISION_REFUSED
    for stage in ("draft", "publish", "claim"):
        ref = division_refusal(gov, {"task_id": "T-CODE", "task_mode": "code", "harness": "claude-code", "assigned_to": SUB},
                               stage=stage, actor=SUB, execution=execution)
        assert ref is not None and ref["code"] == "EXECUTOR_DIVISION_REFUSED"
        assert division_refusal(gov, {"task_id": "T-CODE", "task_mode": "code", "harness": "pi", "assigned_to": PIX},
                                stage=stage, actor=PIX, execution=execution) is None


# ===========================================================================
# (d) --route docs= 删除单条覆盖与 --clear-routing 恢复缺省; 普通 set-execution 保留已有 routing
# ===========================================================================

def test_remove_single_route_clear_routing_and_preserve_on_redeclare(tmp_path, monkeypatch):
    from tools.aipos_cli.enrollment import set_project_execution
    from tools.aipos_cli.workspace_config import project_execution_routing

    gov = _make_gov(tmp_path, monkeypatch, git=True)
    set_project_execution(gov, routes=["docs=subagent", "governance=subagent"], owner_ref="Owner: batch switch", dry_run=False)
    assert project_execution_routing(gov)["by_task_mode"] == {"docs": "subagent", "governance": "subagent"}

    # 未传 --route/--clear-routing 时普通 set-execution 原样保留 execution.routing
    set_project_execution(gov, subagent_executor=SUB, auditor=AUDITOR, pi_executor=PIX, dry_run=False)
    assert project_execution_routing(gov)["by_task_mode"] == {"docs": "subagent", "governance": "subagent"}

    # --route docs= 只删 docs 覆盖, 保留 governance
    rc, out, err = _cli(
        "project", "set-execution", "--workspace-root", str(gov),
        "--route", "docs=", "--owner-ref", "Owner: restore docs default", "--confirm",
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert project_execution_routing(gov) == {"by_task_mode": {"governance": "subagent"}, "owner_ref": "Owner: restore docs default"}

    # --clear-routing 清空全部覆盖恢复缺省
    rc, out, err = _cli(
        "project", "set-execution", "--workspace-root", str(gov),
        "--clear-routing", "--owner-ref", "Owner: restore all defaults", "--confirm",
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert project_execution_routing(gov) is None
    assert "routing" not in _read_proj(gov)["execution"]


# ===========================================================================
# (e) fail-closed 负例
# ===========================================================================

def test_routing_fail_closed_negatives(tmp_path, monkeypatch):
    from tools.aipos_cli.enrollment import set_project_execution
    from tools.aipos_cli.workspace_config import ExecutionDeclarationError, project_execution, project_execution_routing

    gov = _make_gov(tmp_path, monkeypatch)

    # 1. audit=subagent -> EXECUTION_ROUTING_AUDIT_FORBIDDEN
    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_execution(gov, routes=["audit=subagent"], owner_ref="Owner: try audit", dry_run=False)
    assert exc.value.code == "EXECUTION_ROUTING_AUDIT_FORBIDDEN"
    assert project_execution_routing(gov) is None

    # CLI 层同样拒
    rc, _out, err = _cli("project", "set-execution", "--workspace-root", str(gov),
                         "--route", "audit=subagent", "--owner-ref", "Owner: try audit", "--confirm")
    assert rc == 1 and "EXECUTION_ROUTING_AUDIT_FORBIDDEN" in err

    # 2. 缺 --owner-ref -> EXECUTION_ROUTING_OWNER_REF_REQUIRED
    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_execution(gov, routes=["docs=subagent"], owner_ref=None, dry_run=False)
    assert exc.value.code == "EXECUTION_ROUTING_OWNER_REF_REQUIRED"

    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_execution(gov, clear_routing=True, owner_ref="  ", dry_run=False)
    assert exc.value.code == "EXECUTION_ROUTING_OWNER_REF_REQUIRED"

    # 3. 含凭据 owner_ref -> 拒
    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_execution(gov, routes=["docs=subagent"], owner_ref="Bearer sk-secret1234567890", dry_run=False)
    assert exc.value.code == "EXECUTION_ROUTING_OWNER_REF_REQUIRED"

    # 4. 非法 task_mode / 非法类别 / 格式非法 / 互斥 -> EXECUTION_ROUTING_INVALID
    for bad_spec in ("unknown_mode=subagent", "docs=robot", "docs_no_equals"):
        with pytest.raises(ExecutionDeclarationError) as exc:
            set_project_execution(gov, routes=[bad_spec], owner_ref="Owner: test", dry_run=False)
        assert exc.value.code == "EXECUTION_ROUTING_INVALID", bad_spec

    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_execution(gov, routes=["docs=subagent"], clear_routing=True, owner_ref="Owner: test", dry_run=False)
    assert exc.value.code == "EXECUTION_ROUTING_INVALID"

    # 5. 无 pi_executor 时路由到 pi -> EXECUTION_ROUTING_INVALID
    gov_no_pi = _make_gov(tmp_path / "no_pi", monkeypatch, pi_executor=None)
    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_execution(gov_no_pi, routes=["code=pi"], owner_ref="Owner: try pi", dry_run=False)
    assert exc.value.code == "EXECUTION_ROUTING_INVALID"
    assert project_execution_routing(gov_no_pi) is None

    # 6. 手改 project.json 塞入非法 routing -> project_execution fail-closed
    raw = _read_proj(gov)
    raw["execution"]["routing"] = {"by_task_mode": {"audit": "subagent"}, "owner_ref": "hand edit"}
    with pytest.raises(ExecutionDeclarationError) as exc:
        project_execution(gov, project=raw)
    assert exc.value.code == "EXECUTION_DECLARATION_INVALID"
    assert any("EXECUTION_ROUTING_AUDIT_FORBIDDEN" in p for p in exc.value.problems)


# ===========================================================================
# (f) 在途已认领卡不受路由切换中断
# ===========================================================================

def test_in_flight_claimed_cards_unaffected_by_routing_switch(tmp_path, monkeypatch):
    from tools.aipos_cli.enrollment import set_project_execution
    from tools.aipos_cli.execution_division import division_refusal, surface_class_problem
    from tools.aipos_cli.workspace_config import project_execution

    gov = _make_gov(tmp_path, monkeypatch)
    # 1. code 卡已由 subagent 认领, 随后切换 code=pi -> kickoff / return 仍放行
    claimed_dir = gov / "5_tasks" / "queue" / "claimed"
    claimed_dir.mkdir(parents=True, exist_ok=True)
    code_card = {"task_id": "T-INFLIGHT-CODE", "task_mode": "code", "harness": "claude-code",
                 "assigned_to": SUB, "claimed_by": SUB}
    (claimed_dir / "t-inflight-code.md").write_text(
        f"---\ntask_id: T-INFLIGHT-CODE\ntask_mode: code\nharness: claude-code\nassigned_to: {SUB}\nclaimed_by: {SUB}\n---\n",
        encoding="utf-8",
    )
    set_project_execution(gov, routes=["code=pi"], owner_ref="Owner: switch code to pi", dry_run=False)
    execution = project_execution(gov)
    for stage in ("kickoff", "return"):
        assert division_refusal(gov, code_card, stage=stage, actor=SUB, execution=execution) is None

    # 2. docs 卡在 docs=subagent 下已由 subagent 认领, 随后 --clear-routing -> kickoff / return / surface 仍放行
    set_project_execution(gov, routes=["docs=subagent"], owner_ref="Owner: docs subagent", dry_run=False)
    docs_card = {"task_id": "T-INFLIGHT-DOC", "task_mode": "docs", "harness": "claude-code",
                 "assigned_to": SUB, "claimed_by": SUB}
    (claimed_dir / "t-inflight-doc.md").write_text(
        f"---\ntask_id: T-INFLIGHT-DOC\ntask_mode: docs\nharness: claude-code\nassigned_to: {SUB}\nclaimed_by: {SUB}\n---\n",
        encoding="utf-8",
    )
    set_project_execution(gov, clear_routing=True, owner_ref="Owner: restore defaults", dry_run=False)
    execution = project_execution(gov)
    for stage in ("kickoff", "return"):
        assert division_refusal(gov, docs_card, stage=stage, actor=SUB, execution=execution) is None
    assert surface_class_problem(gov, surface="validation_root", instance=SUB, task_id="T-INFLIGHT-DOC") is None


# ===========================================================================
# (g) set-model --clear [--role executor|auditor] --owner-ref --dry-run/--confirm
#     不调 pi --list-models, 经两阶段写入与自动落账
# ===========================================================================

def test_set_model_clear_skips_catalog_and_lands(tmp_path, monkeypatch):
    from tools.aipos_cli import harness_launch
    from tools.aipos_cli.enrollment import set_project_pi_model
    from tools.aipos_cli.workspace_config import ExecutionDeclarationError, pi_model_for_role, project_pi_models

    gov = _make_gov(tmp_path, monkeypatch, git=True)
    install_fake_pi(tmp_path / "bin", monkeypatch, models=CATALOG)

    # 先设置 default 与 by_role.auditor
    base = ["project", "set-model", gov.name, "--home-root", str(gov.parent)]
    rc, out, err = _cli(*base, "--model", CATALOG[0], "--owner-ref", "Owner: set default model", "--confirm")
    assert rc == 0, f"stdout={out}\nstderr={err}"
    rc, out, err = _cli(*base, "--role", "auditor", "--model", CATALOG[2], "--owner-ref", "Owner: set auditor model", "--confirm")
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert project_pi_models(gov)["default"] == CATALOG[0]
    assert project_pi_models(gov)["by_role"] == {"auditor": CATALOG[2]}

    # 断掉 pi --list-models(若调用则立即抛 AssertionError), 验证 --clear 完全不调用它
    def _forbid_catalog(*_args, **_kwargs):
        raise AssertionError("set-model --clear must not call harness_model_catalog / pi --list-models")

    monkeypatch.setattr(harness_launch, "harness_model_catalog", _forbid_catalog)

    # 1. --clear --role auditor 预演零写入
    rc, out, err = _cli(*base, "--clear", "--role", "auditor", "--owner-ref", "Owner: clear auditor override", "--dry-run")
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert "预览(未写" in out
    assert project_pi_models(gov)["by_role"] == {"auditor": CATALOG[2]}

    # 2. --clear --role auditor --confirm 写入并落账, 保留 default
    rc, out, err = _cli(*base, "--clear", "--role", "auditor", "--owner-ref", "Owner: clear auditor override", "--confirm")
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert "已写入" in out and "落账" in out
    pm = project_pi_models(gov)
    assert pm["default"] == CATALOG[0] and pm["by_role"] == {} and pm["owner_ref"] == "Owner: clear auditor override"
    assert pi_model_for_role(gov, "auditor")["model"] == CATALOG[0]  # 回落 default

    # 3. --clear(不带 --role)--confirm 清除 default; default 与 by_role 皆空则移除 pi_models 键
    rc, out, err = _cli(*base, "--clear", "--owner-ref", "Owner: restore pi default", "--confirm")
    assert rc == 0, f"stdout={out}\nstderr={err}"
    assert project_pi_models(gov) is None
    assert "pi_models" not in _read_proj(gov)["execution"]
    assert pi_model_for_role(gov, "executor")["model"] is None
    assert pi_model_for_role(gov, "auditor")["model"] is None

    # 验证 git 落账记录存在
    log = subprocess.run(["git", "-C", str(gov), "log", "-n", "1", "--format=%B"], capture_output=True, text=True, check=True).stdout
    assert f"chore(governance): 项目配置落账 set-model {gov.name}" in log

    # 4. 负例: --clear 与 --model 互斥 / 缺 owner_ref / 含凭据 owner_ref
    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_pi_model(gov, model=CATALOG[0], clear=True, owner_ref="Owner: bad combo", dry_run=True)
    assert exc.value.code == "EXECUTION_DECLARATION_INVALID"

    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_pi_model(gov, clear=True, owner_ref="", dry_run=True)
    assert exc.value.code == "PI_MODEL_OWNER_REF_REQUIRED"

    with pytest.raises(ExecutionDeclarationError) as exc:
        set_project_pi_model(gov, clear=True, owner_ref="token=ghp_1234567890abcdef", dry_run=True)
    assert exc.value.code == "EXECUTION_DECLARATION_INVALID"
