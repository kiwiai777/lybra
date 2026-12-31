"""AIPOS-F137 件③(gap #117/#101): 审计的长测试写法——被审侧只跑一次、tee 落日志、时限按项目声明、超时限走 run-long。

AIPOS-F335 起命令与时限只在开工材料出现(`lybra kickoff` 与工位 `/go` 同一组句子), 章程只留「自己完整跑一次」「单发运行要用工具等」。
命令式样与超时数值按项目声明渲染:
  - 命令 = 声明的测试清单位置拼 `bash <清单> 2>&1 | tee <日志>`(未声明 = 明确文字);
  - 时限 = test_contract.post_merge_regression.timeout_seconds(唯一读取口 workspace_config.project_test_contract, 未声明取 config.schema 缺省)。
靶场全部临时目录(复用 test_aipos_f99 靶场 helper); 不碰真实治理根与真实工位。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f99_audit_runall_baseline import (  # noqa: E402  — 靶场唯一来源
    AUDIT_SKILL,
    AUDITOR_MASTER,
    CHARTER_RENDER,
    _make_gov,
    _verify_lines,
)
from tools.schema_loader import load_schema  # noqa: E402


def _full_run_line(lines: str) -> str:
    [line] = [ln for ln in lines.splitlines() if ln.startswith("- 全量: ")]
    return line


def _schema_default_timeout() -> int:
    tc = load_schema("config")["configuration_sources"]["project_json"]["schema"]["test_contract"]
    return int(tc["schema"]["post_merge_regression"]["schema"]["timeout_seconds"]["default"])


def test_master_long_test_rule_content():
    """母本条文: 只补跑缺口和不放心的(AIPOS-F355) / 单发运行要用工具等 / 超时限走 run-long; 不写死清单名与秒数。"""
    text = AUDITOR_MASTER.read_text(encoding="utf-8")
    for needle in ("只补跑缺口和不放心的", "产品登记的结果可信就引用", "只发文字不调工具就等于结束", "超过单次工具时限的命令用 `lybra run-long`"):
        assert needle in text, needle
    assert "run-all" not in text and not re.search(r"\b1500\b", text)


def test_render_lybra_shape_contains_command_and_declared_timeout(tmp_path, monkeypatch):
    """lybra 形(声明清单 + post_merge_regression.timeout_seconds=1500): 含实际命令(不接 tee, 日志由 run-long 留, AIPOS-F355)、1500 秒, 超过单次工具时限 = run-long。"""
    gov = _make_gov(tmp_path, monkeypatch, project="lybra", test_contract={
        "runall_path": "tests/run-all.sh", "require_tests": True,
        "post_merge_regression": {"mode": "warn", "execution": "async", "timeout_seconds": 1500}})
    lines = _verify_lines(gov)
    line = _full_run_line(lines)
    print("\n----- F137 渲染样例: lybra 形·全量行 -----\n" + line)
    assert "`bash tests/run-all.sh`" in line and "tee" not in line
    assert "1500 秒" in line and "超过单次工具时限" in line and "用 run-long 跑" in line
    assert "run-long start" in lines and "run-long wait" in lines


def test_render_timeout_follows_declaration_and_schema_default(tmp_path, monkeypatch):
    """换项目/配置演进: 改声明值 → 渲染随之变; 未声明 timeout → 取 config.schema 缺省(行为不变), 不写死。"""
    gov = _make_gov(tmp_path, monkeypatch, project="otherproj", test_contract={
        "runall_path": "ci/full-suite.sh", "post_merge_regression": {"timeout_seconds": 2400}})
    line = _full_run_line(_verify_lines(gov))
    assert "`bash ci/full-suite.sh`" in line and "2400 秒" in line
    gov2 = _make_gov(tmp_path, monkeypatch, project="plainproj", test_contract={"runall_path": "ci/all.sh"})
    assert f"{_schema_default_timeout()} 秒" in _full_run_line(_verify_lines(gov2))


def test_render_undeclared_project_says_so(tmp_path, monkeypatch):
    gov = _make_gov(tmp_path, monkeypatch, project="rangeproj", test_contract=None)
    lines = _verify_lines(gov)
    assert "本项目未声明全量测试清单" in _full_run_line(lines) and "{" not in lines and "bash tests/run-all.sh" not in lines


def test_single_key_table_and_skill_only_references():
    """命令与时限只在 charter_render.runall_context 产出一次; 技能不复述命令/超时/计数式样。"""
    src = CHARTER_RENDER.read_text(encoding="utf-8")
    assert src.count('"runall_command":') == 1 and src.count('"runall_timeout_seconds":') == 1
    assert "1500" not in src
    skill = AUDIT_SKILL.read_text(encoding="utf-8")
    assert "tee" not in skill and "timeout" not in skill and "grep -c" not in skill and "1500" not in skill
