"""AIPOS-F99: 「独立全量基线」——测试清单位置由产品按项目声明渲染

AIPOS-F335 起章程只留原则(审计自己完整跑一次全量, 目标分支一侧先用已记录基线), 命令 / 时限 / 基线查询命令是本卡实值,
只在开工材料出现一次(`lybra kickoff` 与工位 `/go` 同一组句子, subagent_kickoff._station_values)。本文件的取值断言随之改看开工材料:
声明的清单 = 实值命令; 未声明 = 明确「本项目未声明全量测试清单」; 声明形坏 = ValueError fail-closed。

靶场全部临时目录; 不碰真实治理根与真实工位。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli.charter_render import (  # noqa: E402
    charter_render_context,
    render_charter,
)

AUDITOR_MASTER = REPO_ROOT / "agents" / "roles" / "auditor" / "AGENTS.md"
AUDIT_SKILL = REPO_ROOT / "agents" / "skills" / "audit-independent-evidence" / "SKILL.md"
CHARTER_RENDER = REPO_ROOT / "tools" / "aipos_cli" / "charter_render.py"
UNDECLARED_TEXT = "本项目未声明全量测试清单"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_gov(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, project: str, test_contract: dict | None) -> Path:
    """靶场治理根: project.json(code_repo 指临时 git 仓)+ 可选 test_contract 声明。"""
    monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
    monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
    root = tmp_path / f"gov-{project}"
    for sub in ("pending", "claimed", "completed", "blocked", "withdrawn"):
        (root / "5_tasks" / "queue" / sub).mkdir(parents=True)
    (root / "task_cards").mkdir()
    code_repo = tmp_path / f"product-{project}"
    code_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(code_repo), check=True, capture_output=True)
    decl: dict = {
        "project": project,
        "code_repo": str(code_repo),
        "config_version": 1,
        "paths": {"manual_gate_mode": False, "return_root": "task_cards", "verdict_root": "task_cards",
                  "queue_root": "5_tasks/queue", "task_cards_root": "task_cards"},
    }
    if test_contract is not None:
        decl["test_contract"] = test_contract
    _write(root / "project.json", json.dumps(decl))
    return root


def _auditor_ctx(tmp_path: Path, gov: Path, project: str) -> dict:
    harness = tmp_path / f"pi-{project}" / f"{project}-auditor"
    harness.mkdir(parents=True, exist_ok=True)
    identity = {"harness_root": str(harness), "role": "auditor", "instance": f"audit.{project}.hostx", "project": project,
                "owner_policy_ref": None, "governance_root_declared": None, "token_projects": [], "gate_url": None}
    return charter_render_context(gov, identity=identity, product_commit="deadbeef")


def _verify_lines(gov: Path, task_id: str = "X-1R", *, harness: str = "claude-code", role: str = "auditor") -> str:
    """开工材料里本卡的验证 / 交回实值行(`lybra kickoff` 与 `/go` 同一组句子)。卡面取空 = 只看项目声明渲染出什么。"""
    from tools.aipos_cli import subagent_kickoff as sk
    from tools.aipos_cli.workspace_config import project_repos

    contract = sk.kickoff_contract()
    repos = project_repos(gov)
    code_repo = repos["items"][repos["default"]] if repos["declared"] else repos["code_repo"]
    return sk._render(contract, sk.STATION_LAYOUT, sk._station_values(
        gov, task_id, {"task_id": task_id}, role=role, harness=harness, code_repo=code_repo, worktree=gov / "wt", base="main",
        report_path=gov / "task_cards" / task_id / "RETURN.md", reviewed_card=None, contract=contract))


# ===========================================================================
# 件④ 两种渲染
# ===========================================================================

def test_render_lybra_declared_runall_path(tmp_path, monkeypatch):
    """lybra 形(声明 tests/run-all.sh): 开工材料含实值命令; 审计章程无残留占位, 只留原则。"""
    gov = _make_gov(tmp_path, monkeypatch, project="lybra", test_contract={"runall_path": "tests/run-all.sh", "require_tests": True})
    lines = _verify_lines(gov)
    assert "bash tests/run-all.sh" in lines and UNDECLARED_TEXT not in lines
    rendered = render_charter(AUDITOR_MASTER.read_text(encoding="utf-8"), _auditor_ctx(tmp_path, gov, "lybra"))
    assert "{{" not in rendered and "}}" not in rendered and "run-all" not in rendered
    print("\n----- F99 渲染样例: lybra 形(声明 tests/run-all.sh)·开工材料验证行 -----\n" + lines)


def test_render_undeclared_project_has_explicit_text(tmp_path, monkeypatch):
    """未声明 test_contract 的靶场项目: 明确「未声明」并要求写明, 不留空占位, 不出现任何写死的清单名。"""
    gov = _make_gov(tmp_path, monkeypatch, project="rangeproj", test_contract=None)
    lines = _verify_lines(gov)
    assert UNDECLARED_TEXT in lines and "按卡面验收跑, 并写明" in lines and "run-all.sh" not in lines and "{" not in lines
    print("\n----- F99 渲染样例: 未声明 test_contract 靶场·开工材料验证行 -----\n" + lines)


def test_render_runall_path_follows_declaration_rename(tmp_path, monkeypatch):
    """配置演进: 清单改名只改 project.json → 开工材料跟随。"""
    gov = _make_gov(tmp_path, monkeypatch, project="lybra", test_contract={"runall_path": "tests/run-all.sh"})
    assert "bash tests/run-all.sh" in _verify_lines(gov)
    decl = json.loads((gov / "project.json").read_text())
    decl["test_contract"]["runall_path"] = "ci/full-suite.sh"
    (gov / "project.json").write_text(json.dumps(decl))
    lines = _verify_lines(gov)
    assert "bash ci/full-suite.sh" in lines and "run-all.sh" not in lines


def test_render_repo_override_applies_to_default_repo(tmp_path, monkeypatch):
    """test_contract.repos 对缺省产品仓的覆盖经同一读取口生效(卡仓 = 缺省产品仓)。"""
    gov = _make_gov(tmp_path, monkeypatch, project="multi", test_contract=None)
    decl = json.loads((gov / "project.json").read_text())
    code_repo = decl.pop("code_repo")
    decl["repos"] = {"default": "app", "items": {"app": code_repo}}
    decl["test_contract"] = {"runall_path": "tests/run-all.sh", "repos": {"app": {"runall_path": "scripts/all-tests.sh"}}}
    (gov / "project.json").write_text(json.dumps(decl))
    lines = _verify_lines(gov)
    assert "bash scripts/all-tests.sh" in lines and "run-all.sh" not in lines


@pytest.mark.parametrize("bad", [{"runall_path": "/abs/run-all.sh"}, {"runall_path": "../x.sh"}, {"runall_path": ""}, "tests/run-all.sh"])
def test_invalid_test_contract_fails_closed(tmp_path, monkeypatch, bad):
    """声明形坏 = 拒渲染(ValueError TEST_CONTRACT_INVALID 原样抛), 不降级为「未声明」。"""
    gov = _make_gov(tmp_path, monkeypatch, project="lybra", test_contract=None)
    decl = json.loads((gov / "project.json").read_text())
    decl["test_contract"] = bad
    (gov / "project.json").write_text(json.dumps(decl))
    with pytest.raises(ValueError, match="TEST_CONTRACT_INVALID"):
        _verify_lines(gov)


# ===========================================================================
# 件① 母本硬规矩条文 / 件② 唯一读取口
# ===========================================================================

def test_master_baseline_rule_content():
    """母本条文(AIPOS-F335 短版; AIPOS-F355 起): 只补跑缺口、目标分支一侧先用已记录基线、新增失败判 FAIL、存量只记录; 不写死清单名。"""
    text = AUDITOR_MASTER.read_text(encoding="utf-8")
    [rule] = [ln for ln in text.splitlines() if "基线" in ln]
    for needle in ("只补跑缺口和不放心的", "目标分支一侧先用已记录的基线", "新增失败判 FAIL", "两边同红只记录"):
        assert needle in rule, needle
    assert "run-all" not in text  # 禁写死清单名(位置只读声明)


def test_runall_path_single_key_table_and_single_reader():
    """清单位置只经 charter_render.runall_context → workspace_config.project_test_contract 读取;
    charter_render.py 不直接读 project.json test_contract、不写死清单名。"""
    src = CHARTER_RENDER.read_text(encoding="utf-8")
    assert src.count("def runall_context(") == 1 and "project_test_contract(gov" in src
    assert 'get("test_contract")' not in src and "['test_contract']" not in src and '["test_contract"]' not in src
    assert "run-all.sh" not in src
    # 键表之外别处不得再定义 runall_path 渲染键(禁第二份键表)
    others = [p for p in (REPO_ROOT / "tools").rglob("*.py")
              if p != CHARTER_RENDER and re.search(r"""["']runall_path["']\s*:\s*f?["']`""", p.read_text(encoding="utf-8", errors="ignore"))]
    assert others == [], others


# ===========================================================================
# 件③ 审计技能不复述
# ===========================================================================

def test_skill_references_charter_without_duplicating_details():
    text = AUDIT_SKILL.read_text(encoding="utf-8")
    assert "开工材料给出的执行行" in text and "核对产品登记" in text and "自己重跑" not in text
    # 不复述细则(防两处漂移)
    assert 'grep -c' not in text and "串行重跑" not in text and "run-all" not in text
