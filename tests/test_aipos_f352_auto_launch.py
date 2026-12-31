"""AIPOS-F352: 项目声明哪个命令行工具自动拉起代码卡的子 agent(缺省关)。只用 PATH 里的假工具, 不起任何模型。"""
from __future__ import annotations

import json
import os

import pytest

import milestone_rig as mr
from test_aipos_f73d_loop_driver import init_governance_repo
from tools.aipos_cli.autonomy_policy import grantable_harnesses, launchable_harnesses, subagent_launch_templates
from tools.aipos_cli.enrollment import set_project_execution
from tools.aipos_cli.loop_driver import load_loop_contract
from tools.aipos_cli.workspace_config import ExecutionDeclarationError, project_milestone_parallel, project_subagent_launch

REF = "Owner 12-31 同意(夹具)"
CODES = {k: v["code"] for k, v in load_loop_contract()["exit_codes"].items()}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    rig = mr.build(tmp_path, monkeypatch)
    mr.code_card(rig, "PROBE-A", "a")
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    mr.fake_tool(rig, monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    return rig


def _declare(rig, harness: str = "claude-code", args: tuple[str, ...] = ("--permission-mode", "acceptEdits"), ref: str | None = REF) -> dict:
    return set_project_execution(rig.gov, subagent_launch=harness, subagent_launch_args=list(args), owner_ref=ref, dry_run=False)


def _agent_runs(rig) -> list[dict]:
    log = rig.tmp / "agent.log"
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_declared_and_authorized_tool_does_the_card(rig, monkeypatch):
    mr.policy(rig.gov, mr.CODE_POLICY, "code", harnesses=["claude-code"])
    _declare(rig)
    init_governance_repo(rig.gov)
    mr.set_plan(rig, {"agent": "work"})
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == 0, "\n".join(lines)
    (run,) = _agent_runs(rig)
    assert run["argv"][:2] == ["claude", "-p"] and "PROBE-A" in run["argv"][2] and run["argv"][-2:] == ["--permission-mode", "acceptEdits"]
    assert "PROBE-A" in run["cwd"] and run["nested"] is False
    assert not any("派子 agent" in x for x in lines)


@pytest.mark.parametrize("how,word", [("quota", "usage limit reached"), ("hang", "等到上限")])
def test_a_tool_that_does_not_return_stops_once_for_the_advisor(rig, monkeypatch, how, word):
    mr.policy(rig.gov, mr.CODE_POLICY, "code", harnesses=["claude-code"])
    _declare(rig)
    init_governance_repo(rig.gov)
    mr.set_plan(rig, {"agent": how})
    result, lines = mr.drive(rig, monkeypatch, max_wait=3 if how == "hang" else 60)
    text = "\n".join(lines)
    assert result.exit_code == CODES["milestone_stopped"] and len(_agent_runs(rig)) == 1, text
    stop = result.stops[0]
    assert stop.who == "顾问" and word in stop.why and "lybra kickoff --task-id PROBE-A" in stop.todo, text
    with pytest.raises(ProcessLookupError):
        os.kill(_agent_runs(rig)[0]["pid"], 0)
    mr.set_plan(rig, {"agent": "work"})  # 恢复后重跑: 再拉起一次, 走完
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == 0 and len(mr.records(rig, "claims", "PROBE-A")) == 1, "\n".join(lines)


def test_undeclared_project_never_starts_a_tool(rig, monkeypatch):
    mr.policy(rig.gov, mr.CODE_POLICY, "code", harnesses=["claude-code"])  # 只有授权没有声明
    init_governance_repo(rig.gov)
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == 0 and not _agent_runs(rig) and any("派子 agent" in x for x in lines), "\n".join(lines)


def test_declared_without_a_grant_falls_back_and_says_how_to_grant(rig, monkeypatch):
    _declare(rig)
    init_governance_repo(rig.gov)
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    assert result.exit_code == 0 and not _agent_runs(rig), text
    assert "现有授权不含它" in text and "--launch-harness claude-code" in text


def test_declaration_needs_the_owner_and_refuses_dropping_the_tools_own_guard(rig):
    assert project_subagent_launch(rig.gov) is None and project_milestone_parallel(rig.gov) == 2
    with pytest.raises(ExecutionDeclarationError, match="OWNER_REF_REQUIRED"):
        _declare(rig, ref=None)
    for args in (("--dangerously-skip-permissions",), ("--permission-mode=bypassPermissions",), ("--yolo",), ("--sandbox", "danger-full-access")):
        with pytest.raises(ExecutionDeclarationError):
            _declare(rig, args=args)
    with pytest.raises(ExecutionDeclarationError):
        _declare(rig, "pi")
    _declare(rig)
    set_project_execution(rig.gov, milestone_parallel=3, dry_run=False)  # 单独改一项, 其余不变
    assert project_milestone_parallel(rig.gov) == 3 and project_subagent_launch(rig.gov)["harness"] == "claude-code"
    execution = json.loads((rig.gov / "project.json").read_text(encoding="utf-8"))["execution"]
    assert execution["pi_executor"] == mr.PI and execution["subagent_executor"] == mr.EXEC
    _declare(rig, "none", ())
    assert project_subagent_launch(rig.gov) is None
    with pytest.raises(ExecutionDeclarationError):
        set_project_execution(rig.gov, milestone_parallel=0, dry_run=False)


def test_grant_values_include_both_kinds_but_workstation_launch_is_unchanged():
    assert set(launchable_harnesses()) == {"pi"}
    assert set(subagent_launch_templates()) == {"codex", "claude-code"} and grantable_harnesses() == {"pi", "codex", "claude-code"}
