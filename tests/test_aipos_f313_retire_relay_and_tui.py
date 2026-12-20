"""AIPOS-F313 — 阶段 5-2: 做减法, 剥离历史冗余面(relay/ 与 tools/lybra_tui/ 退役)回归门。

件① relay/ 退役: 目录与其专属测试(tests/relay_probe_fixtures.py + tests/test_aipos_f290_relay_*.py 5 份)删除, 受版本管理的 .py 零 `relay` 导入;
    owner_inbox 的 relay_fields / relay_lines(Owner 收件箱 relay 概念, 与 relay/ 包无关)与 tests/test_aipos_f201_owner_relay.py 原样保留且可用。
件② tools/lybra_tui/ 退役: 目录删除; pyproject 包清单与 `tui` 可选依赖移除; `lybra tui` 子命令移除(--help 不再暴露, 调用 = 退出码 2);
    零死引用(AST 导入 / 包清单 / gate_drift CLI 侧路径 / run-all 已知失败行 / 棘轮基线 / finalize 预载闭包);
    核心 CLI / MCP / owner_inbox 不受影响: --help 仍列核心子命令、MCP tools/list 进程内可取、子进程导入 CLI 不牵入 textual 与退役模块。
靶场: 只读本仓工作树 + 进程内调用; 子进程仅一条 python -c(CLI 导入闭包), 不连门、不读凭据、不碰 web/board/ 源码(阶段 5-3, AIPOS-F314)。
"""
from __future__ import annotations

import ast
import contextlib
import importlib.machinery
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

RETIRED_DIRS = ("relay", "tools/lybra_tui")
RETIRED_TESTS = ("tests/relay_probe_fixtures.py", "tests/test_aipos_f290_relay_aes.py", "tests/test_aipos_f290_relay_boundary.py",
                 "tests/test_aipos_f290_relay_clawbot_probe.py", "tests/test_aipos_f290_relay_config_lock.py",
                 "tests/test_aipos_f290_relay_wecom_probe.py")
RETIRED_MODULES = ("relay", "tools.lybra_tui")
RUNALL_STALE_MARKS = ("lybra_tui", "test_aipos_f290", "relay_probe")
CORE_SUBCOMMANDS = ("overview", "loop", "next", "finalize", "serve")


def _tracked(*globs: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--", *globs], check=True, capture_output=True, text=True,
                         timeout=120).stdout
    return [p for p in out.split("\0") if p]


def _retired(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in RETIRED_MODULES)


# ---------------------------------------------------------------------------
# 件① / 件② ③: 目录与专属测试已删, 受版本管理的 .py 零死导入
# ---------------------------------------------------------------------------

def test_retired_paths_and_dedicated_tests_absent():
    for rel in (*RETIRED_DIRS, *RETIRED_TESTS):
        assert not (REPO_ROOT / rel).exists(), f"{rel}/ 仍存在"
        assert _tracked(rel) == [], f"git 仍跟踪 {rel} 下文件"


def _imported_modules(src: str, filename: str) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(src, filename=filename)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
            names.extend(f"{node.module}.{alias.name}" for alias in node.names)  # from pkg import submodule
    return names


def test_zero_relay_or_tui_imports_in_tracked_python():
    offenders = [f"{rel}: {name}" for rel in _tracked("*.py")
                 for name in _imported_modules((REPO_ROOT / rel).read_text(encoding="utf-8"), rel) if _retired(name)]
    assert offenders == [], f"受版本管理的 .py 仍导入退役模块: {offenders}"
    # 只在本仓工作树的搜索路径上判定(不用 importlib.util.find_spec: 用户站点里的旧 editable 安装会把 tools.lybra_tui 映射到主检出)
    assert importlib.machinery.PathFinder.find_spec("relay", [str(REPO_ROOT)]) is None
    assert importlib.machinery.PathFinder.find_spec("lybra_tui", [str(REPO_ROOT / "tools")]) is None


# ---------------------------------------------------------------------------
# 件② ③: pyproject 包清单 / `tui` 可选依赖
# ---------------------------------------------------------------------------

def _toml_table_value(lines: list[str], table: str, key: str) -> object | None:
    """pyproject.toml 表内 `key = <字面量>`(Python 3.10 无 tomllib, 与 package_check 同式只认一种写法)。"""
    current = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped.strip("[]").strip()
            continue
        if current == table and re.match(rf"{re.escape(key)}\s*=", stripped):
            return ast.literal_eval(stripped.split("=", 1)[1].split("#", 1)[0].strip())
    return None


def test_pyproject_drops_tui_package_and_optional_extra():
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    packages = _toml_table_value(text.splitlines(), "tool.setuptools", "packages")
    assert isinstance(packages, list) and {"tools", "tools.aipos_cli", "tools.mcp_server"} <= set(packages), packages
    assert not [p for p in packages if _retired(str(p))], packages
    assert "[project.optional-dependencies]" not in text and not re.search(r"^\s*tui\s*=", text, re.M)
    assert "textual" not in text.lower()


# ---------------------------------------------------------------------------
# 件② ③: CLI `lybra tui` 不再暴露; 核心子命令仍在; 导入闭包不牵入 textual / 退役模块
# ---------------------------------------------------------------------------

def _cli(*argv: str) -> tuple[int, str, str]:
    """进程内 main(): 返回 (rc, stdout, stderr)(argparse 的 --help / 无效选择 = SystemExit)。"""
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return int(rc or 0), out.getvalue(), err.getvalue()


def test_cli_help_has_no_tui_and_keeps_core_subcommands():
    rc, out, _ = _cli("--help")
    assert rc == 0, out[-500:]
    # AIPOS-F326: metavar='<command>' replaced the old {cmd1,cmd2,...} usage line.
    # Parse visible sub-commands from the "positional arguments:" section instead.
    choices = [m.group(1) for m in re.finditer(r"^\s{4}(\S+)\s+\S", out, re.MULTILINE)]
    assert "tui" not in choices and "textual" not in out.lower()
    assert [cmd for cmd in CORE_SUBCOMMANDS if cmd not in choices] == []
    rc, _, err = _cli("tui")
    assert rc == 2 and "invalid choice: 'tui'" in err, err[-300:]


def test_cli_import_closure_pulls_neither_textual_nor_retired_modules():
    code = ("import json, sys\n"
            "import tools.aipos_cli.aipos_cli\n"
            "bad = ('textual', 'relay', 'tools.lybra_tui')\n"
            "mods = sorted(m for m in sys.modules if any(m == b or m.startswith(b + '.') for b in bad))\n"
            "print(json.dumps(mods))\n")
    p = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
    assert p.returncode == 0, p.stderr[-2000:]
    assert json.loads(p.stdout.strip().splitlines()[-1]) == [], "CLI 导入闭包牵入 textual / 退役模块"


# ---------------------------------------------------------------------------
# 件② ④: 核心 MCP / owner_inbox(Owner 收件箱 relay 概念)照常可用; F201 专属测试保留
# ---------------------------------------------------------------------------

def test_mcp_tools_list_and_owner_inbox_relay_still_work():
    from tools.aipos_cli import owner_inbox
    from tools.mcp_server.server import handle_request

    names = [t["name"] for t in handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]]
    assert {"lybra_queue_list", "lybra_gate_version"} <= set(names), names
    assert callable(owner_inbox.relay_fields) and callable(owner_inbox.relay_lines)
    assert owner_inbox.relay_fields(" advisor.x@host ", " owner words ") == ("advisor.x@host", "owner words")
    with pytest.raises(owner_inbox.InboxUsageError):
        owner_inbox.relay_fields(None, "owner words")
    assert (REPO_ROOT / "tests/test_aipos_f201_owner_relay.py").is_file()


# ---------------------------------------------------------------------------
# 件② ④: 零死引用 — gate_drift CLI 侧路径 / run-all 已知失败行 / 棘轮基线 / finalize 预载闭包
# ---------------------------------------------------------------------------

def test_no_dead_references_in_gate_drift_runall_and_baselines():
    from tools.aipos_cli import gate_drift

    assert not [p for p in gate_drift.CLI_SIDE_PATHS if "lybra_tui" in p or p.rstrip("/") == "relay"], gate_drift.CLI_SIDE_PATHS
    stale = [l for l in (REPO_ROOT / "tests/run-all.sh").read_text(encoding="utf-8").splitlines() if any(m in l for m in RUNALL_STALE_MARKS)]
    assert stale == [], stale
    for base in sorted((REPO_ROOT / "tests").glob("*_baseline.jsonl")):
        files = [str(json.loads(line).get("file") or "") for line in base.read_text(encoding="utf-8").splitlines() if line.strip()]
        retired = [f"{base.name}: {f}" for f in files if f.startswith(("relay/", "tools/lybra_tui/"))]
        assert retired == [], retired


def test_finalize_preload_closure_has_no_retired_module():
    from tools.aipos_cli.finalize import _post_merge_import_closure

    closure = _post_merge_import_closure()
    bad = sorted(m for m in closure if _retired(m))
    assert closure and bad == [], bad
