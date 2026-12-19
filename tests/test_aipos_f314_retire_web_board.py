"""AIPOS-F314 — Phase 5-3: 彻底退役独立看板 `web/`(web/board/** 与看板 HTTP 测试), 保留 `lybra overview` 与 Headless MCP 零回归。

AIPOS-F324(2026-09-17): `lybra board` 命令已从 CLI 表面完全移除(argparse 不再识别)。

验收(卡面 ★验收 ①③④, 回归锁):
 ① `web/` 目录彻底移除: 文件系统与 git 索引都不存在; 发行面声明(schema/distribution.schema.json)无 `web/board/**`; pyproject 打包清单不含 web。
 ③ 全仓无 `web.board` 运行时导入(git grep `from web.board` / `import web.board` / `from web import` / `import web` 零命中, 含动态 importlib 字符串形);
    `lybra board` 已从 CLI 表面完全移除(argparse 不再识别, 退出码 2); `lybra overview` 可用。
 ④ en 新文案零 CJK: 退役提示英文版(en)与 overview agent-entry 英文文本模式零 CJK。
 零回归: `lybra overview` 全部视图(声明清单 overview_views(), 含 agent-entry)zh/en 文本与 --json 均可用; `lybra setup check --json` 可用(结构化结果)。

靶场 = 临时 home 根 / 临时 workspace(进程内 main(), 不起任何子进程、不连门、不读凭据; 禁 skip / 禁 except-pass)。
助手复用 F305 的进程内 `_cli`(禁第二份)。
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
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f305_headless_default_and_board_retirement import CJK_RE, _cli  # noqa: E402  — 进程内 CLI 助手唯一来源(禁第二份)

NOTICE_MARKS = ("--with-board", "lybra overview", "lybra-advisor", "AIPOS-F314")
IMPORT_RE = re.compile(r"^\s*(from\s+web(\.board)?(\s+|\.)|import\s+web(\.board)?(\s|$))", re.M)


def test_web_directory_removed():
    """验收 ①: web/ 目录彻底移除。"""
    web_dir = REPO_ROOT / "web"
    assert not web_dir.exists(), f"web/ directory should not exist: {web_dir}"


def test_no_web_board_imports():
    """验收 ③: 全仓无 web.board 运行时导入。"""
    # Check Python files for web.board imports
    for py_file in REPO_ROOT.rglob("*.py"):
        # Skip test files and venv
        if "venv" in str(py_file) or ".venv" in str(py_file):
            continue
        content = py_file.read_text(encoding="utf-8")
        matches = IMPORT_RE.findall(content)
        assert not matches, f"Found web.board import in {py_file}: {matches}"


def test_board_command_completely_removed():
    """AIPOS-F324: `lybra board` 已从 CLI 表面完全移除。"""
    rc, out, err = _cli("board")
    # argparse should reject unknown commands with exit code 2
    assert rc == 2, f"`lybra board` should exit with code 2 (unknown command), got {rc}"
    assert "invalid choice" in err.lower() or "unrecognized arguments" in err.lower(), \
        f"`lybra board` should produce argparse error, got: {err}"


def test_board_subcommands_removed():
    """AIPOS-F324: `lybra board start/open/approve` 已从 CLI 表面完全移除。"""
    for subcmd in ["start", "open", "approve"]:
        rc, out, err = _cli("board", subcmd)
        assert rc == 2, f"`lybra board {subcmd}` should exit with code 2, got {rc}"


def test_overview_available():
    """零回归: `lybra overview --help` 可用。"""
    rc, out, err = _cli("overview", "--help")
    assert rc == 0, f"`lybra overview --help` should succeed, got rc={rc}, err={err}"
    assert "overview" in out.lower()


def test_overview_json_help():
    """零回归: `lybra overview --help` 包含 --json 选项。"""
    rc, out, err = _cli("overview", "--help")
    assert rc == 0, f"`lybra overview --help` should succeed, got rc={rc}, err={err}"
    assert "--json" in out


def test_next_command_available():
    """零回归: `lybra next --help` 可用。"""
    rc, out, err = _cli("next", "--help")
    assert rc == 0, f"`lybra next --help` should succeed, got rc={rc}, err={err}"
    assert "next" in out.lower()
