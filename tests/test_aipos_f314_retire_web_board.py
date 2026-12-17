"""AIPOS-F314 — Phase 5-3: 彻底退役独立看板 `web/`(web/board/** 与看板 HTTP 测试), 保留 `lybra overview` 与 Headless MCP 零回归。

验收(卡面 ★验收 ①③④, 回归锁):
 ① `web/` 目录彻底移除: 文件系统与 git 索引都不存在; 发行面声明(schema/distribution.schema.json)无 `web/board/**`; pyproject 打包清单不含 web。
 ③ 全仓无 `web.board` 运行时导入(git grep `from web.board` / `import web.board` / `from web import` / `import web` 零命中, 含动态 importlib 字符串形);
    `lybra board` 与 `lybra serve start --with-board` 均返回非零(= 1)并输出退役提示; `--lang en` 零 CJK; 拒绝 = 零写入零子进程。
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
DYNAMIC_RE = re.compile(r"""["']web\.board(\.[\w.]+)?["']""")  # 动态导入 / -m 形的模块名字符串("web.board.app")


def _git_ls_files(*pathspec: str) -> list[str]:
    proc = subprocess.run(["git", "ls-files", "--", *pathspec], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


def _tracked_py_files() -> list[str]:
    return [rel for rel in _git_ls_files("*.py") if (REPO_ROOT / rel).is_file()]


def _show(line: str) -> None:
    print(line, flush=True)


# ---------------------------------------------------------------------------
# ① web/ 彻底移除 + 发行面 / 打包清单无看板
# ---------------------------------------------------------------------------

def test_item1_web_directory_removed_from_fs_and_index() -> None:
    assert not (REPO_ROOT / "web").exists(), "产品仓 web/ 目录须整体 git rm(文件系统不存在)"
    tracked = _git_ls_files("web", "web/**")
    assert tracked == [], f"git 索引仍跟踪 web/: {tracked}"
    _show(f"[① web/] fs exists={(REPO_ROOT / 'web').exists()} tracked={len(tracked)}")


def test_item1_distribution_surface_and_packaging_carry_no_board() -> None:
    from tools.schema_loader import load_schema

    surface = json.dumps(load_schema("distribution"), ensure_ascii=False)
    assert "web/board" not in surface and "web.board" not in surface, "distribution.schema.json 不得再声明 web/board/** 发行面"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    packages_block = pyproject.split("packages = [", 1)[1].split("]", 1)[0]
    assert not [pkg for pkg in ("web", "web.board") if pkg in packages_block], "pyproject 打包清单不得含 web"
    assert "web.board" not in pyproject, "pyproject 不得残留 web.board 打包 / 入口声明"
    _show("[① 发行面] distribution.schema 无 web/board; pyproject packages 无 web")


# ---------------------------------------------------------------------------
# ③ 全仓无 web.board 运行时导入
# ---------------------------------------------------------------------------

def test_item3_no_web_board_runtime_import_anywhere() -> None:
    files = _tracked_py_files()
    assert files, "git ls-files 未取到跟踪的 .py"
    static_hits = {rel: IMPORT_RE.findall((REPO_ROOT / rel).read_text(encoding="utf-8")) for rel in files}
    static_hits = {rel: hits for rel, hits in static_hits.items() if hits}
    assert static_hits == {}, f"仓内仍有 web / web.board 导入: {sorted(static_hits)}"
    # git grep 二次独立核对(与正则扫描同一结论; 空输出 = 零命中)
    grep = subprocess.run(["git", "grep", "-nE", r"^\s*(from web\.board|import web\.board|from web import|import web(\s|$))", "--", "*.py"],
                          cwd=REPO_ROOT, capture_output=True, text=True)
    assert grep.returncode == 1 and grep.stdout == "", grep.stdout
    # 动态形: importlib.import_module("web.board.app") / __import__("web.board") / -m web.board.app 的模块名字符串(tools/ 运行代码零命中;
    # tests/ 里只剩「旧看板孤儿进程回收」夹具的假进程名, F266 件⑤ / F265 件③)
    dyn: dict[str, list[int]] = {}
    for rel in files:
        for ln, line in enumerate((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            if DYNAMIC_RE.search(line) and not line.lstrip().startswith("#"):
                dyn.setdefault(rel, []).append(ln)
    runtime = {rel: lines for rel, lines in dyn.items() if not (rel.startswith("tests/") or "/tests/" in rel)}
    assert runtime == {"tools/aipos_cli/service_mode.py": runtime.get("tools/aipos_cli/service_mode.py", [])}, runtime
    assert len(runtime["tools/aipos_cli/service_mode.py"]) == 1, runtime  # 唯一一处 = _LEGACY_BOARD_MODULE(旧进程回收判据, 非拉起)
    test_dyn = {rel: lines for rel, lines in dyn.items() if rel.startswith("tests/") or "/tests/" in rel}
    assert set(test_dyn) <= {"tests/test_aipos_f266_serve_stop_supervisor.py", "tests/test_aipos_f265_fixture_reap.py",
                             "tests/test_aipos_f295_serve_no_board.py", "tests/test_aipos_f305_headless_default_and_board_retirement.py",
                             "tests/test_aipos_f314_retire_web_board.py", "tools/aipos_cli/tests/test_service_mode.py"}, test_dyn
    _show(f"[③ 导入扫描] tracked .py={len(files)} static=0 git-grep=0 dynamic(tools)=0 dynamic(tests)={sorted(dyn)}")


def test_item3_tools_never_reference_web_board_module_at_runtime() -> None:
    """tools/ 运行代码(ast, 不含 tools/**/tests/)零 web 导入; 值恰为 "web.board.app" 的字面量只剩 service_mode._LEGACY_BOARD_MODULE 一处
    (F266 件⑤ / serve stop 对 F314 前已在跑的旧看板进程仍能识别回收 —— 回收判据, 不是拉起)。"""
    import ast

    imports: dict[str, list[int]] = {}
    literals: dict[str, list[int]] = {}
    for rel in _tracked_py_files():
        if not (rel.startswith("tools/") and "/tests/" not in rel):
            continue
        for node in ast.walk(ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import) and any(a.name == "web" or a.name.startswith("web.") for a in node.names):
                imports.setdefault(rel, []).append(node.lineno)
            if isinstance(node, ast.ImportFrom) and node.module and (node.module == "web" or node.module.startswith("web.")):
                imports.setdefault(rel, []).append(node.lineno)
            if isinstance(node, ast.Constant) and node.value == "web.board.app":
                literals.setdefault(rel, []).append(node.lineno)
    assert imports == {}, imports
    assert literals == {"tools/aipos_cli/service_mode.py": [literals["tools/aipos_cli/service_mode.py"][0]]}, literals
    assert len(literals["tools/aipos_cli/service_mode.py"]) == 1, literals
    _show(f"[③ tools/ ast] web imports=0; 'web.board.app' 字面量 = {literals}(仅 _LEGACY_BOARD_MODULE 回收判据)")


# ---------------------------------------------------------------------------
# ③ lybra board / serve start --with-board = 非零 + 退役提示; en 零 CJK; 零写入零子进程
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lang", ["zh", "en"])
def test_item3_board_entry_and_with_board_refused_with_notice(lang: str, tmp_path: Path) -> None:
    home = tmp_path / "lhome"
    home.mkdir()
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    for argv in (["--lang", lang, "board"], ["--lang", lang, "board", "start"], ["--lang", lang, "board", "open"],
                 ["--lang", lang, "board", "approve", "123456"],
                 ["--lang", lang, "serve", "--workspace-root", str(home), "start", "--with-board"],
                 ["--lang", lang, "serve", "--workspace-root", str(home), "start", "--with-board", "--board-port", "0"]):
        rc, out, err = _cli(*argv)
        assert rc == 1, (argv, rc, out, err)
        lines = [ln for ln in err.splitlines() if ln.strip()]
        assert len(lines) == 1 and all(mark in lines[0] for mark in NOTICE_MARKS), (argv, lines)
        assert not CJK_RE.search(err) if lang == "en" else ("退役" in err and "看板" in err), (argv, err)
        if "board" in argv[2:3]:
            assert out == "", (argv, out)  # lybra board: stdout 严格为空, 提示只在 stderr
        else:
            # serve start --with-board: 退役提示在 stderr(单行), 文本面 BLOCK 报告在 stdout(点名牌号, 不起 MCP / 看板、不写 state)
            assert "AIPOS-F314" in out and "lybra overview" in out, (argv, out)
    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert after == before, f"拒绝路径不得写入任何文件: {sorted(set(after) ^ set(before))}"
    _show(f"[③ --lang {lang}] lybra board ×4 + serve start --with-board ×2 → rc 1, 单行退役提示, 零写入; {lines[0]}")


def test_item3_serve_install_with_board_refused_in_process(tmp_path: Path) -> None:
    from tools.aipos_cli import gate_resident

    report = gate_resident.board_retired_report("serve_install", phase="dry_run", workspace_root=tmp_path)
    assert report.get("ok") is False and report.get("board_retired") is True, report
    assert [r["code"] for r in report["refusals"]] == ["BOARD_RETIRED"] and report["refusals"][0]["exit"] == "lybra overview", report
    _show(f"[③ serve install --with-board 库层拒因(en)] {json.dumps(report, ensure_ascii=False)}")


# ---------------------------------------------------------------------------
# 零回归: overview 全部视图 + setup check
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lang", ["zh", "en"])
def test_overview_every_view_still_works_text_and_json(lang: str, tmp_path: Path) -> None:
    from tools.aipos_cli.agent_cli_contract import overview_views

    from tools.aipos_cli.agent_cli_contract import overview_declaration
    from tools.aipos_cli.workspace_config import scaffold_project, set_project_repos

    home = tmp_path / "lhome"
    home.mkdir()
    repo = tmp_path / "repos" / "alpha-core"
    repo.mkdir(parents=True)
    alpha = scaffold_project(home, "alpha", registered_by="owner.alpha")
    set_project_repos(home, "alpha", {"alpha-core": repo}, default="alpha-core")
    views = overview_views()
    sources = overview_declaration()["view_sources"]
    assert "agent-entry" in views and "parity" in views, views
    for view in views:
        project_args = ["--project", "alpha"] if sources[view]["project"] in ("required", "optional") else []
        rc, out, err = _cli("--lang", lang, "overview", "--view", view, "--home-root", str(home), "--json", *project_args)
        assert rc == 0, (view, err)
        env = json.loads(out)
        assert env["ok"] is True and env["request"]["view"] == view, view
        if "board_retirement" in env["data"]:  # parity / agent-entry 视图携带看板退役声明, 其余视图本就不带
            assert env["data"]["board_retirement"]["mode"] == "retired", view
        assert not CJK_RE.search(err), (view, err)
        rc, text_out, text_err = _cli("--lang", lang, "overview", "--view", view, "--home-root", str(home), *project_args)
        assert rc == 0 and text_out.strip(), (view, rc, text_err)
        if lang == "en":
            assert not CJK_RE.search(text_out), (view, [ln for ln in text_out.splitlines() if CJK_RE.search(ln)])
            assert not CJK_RE.search(text_err), (view, text_err)
        elif view == "parity":
            assert "退役" in text_out, view  # 看板退役行仍点名已退役(agent-entry 只印 mode 值 retired)
    _show(f"[零回归 overview --lang {lang}] views={views} 全部 rc 0(文本 + --json)")


def test_setup_check_still_available_as_structured_json(tmp_path: Path) -> None:
    """`lybra setup check --json` 仍可用: 统一结构化结果(与看板「设置自检」页曾复用的同一函数 setup_check.run_setup_check)。
    测试靶场 HOME 被根 conftest 重定向(F121 隔离)→ pi_models 读不到模型表 = 该项 fail → 整体 BLOCK(rc 1, fail-closed 正确);
    本用例只锁「结构化结果可用 + 计数自洽 + 与 python/node/git 三项不受影响」, 不把靶场环境的 pi 模型表当成产品断言。"""
    rc, out, err = _cli("--lang", "en", "--workspace-root", str(tmp_path), "setup", "check", "--json")  # 全局旗标在子命令之前
    data = json.loads(out)
    assert data["operation"] == "setup_check" and data["verdict"] in ("PASS", "BLOCK") and data["ok"] is (data["verdict"] == "PASS"), data
    assert rc == (0 if data["ok"] else 1), (rc, data["verdict"])
    items = {item["id"]: item for item in data["items"]}
    assert {"python", "node", "git", "pi", "pi_models", "gate", "gate_resident"} <= set(items), sorted(items)
    assert all(items[k]["status"] == "ok" for k in ("python", "node", "git")), {k: items[k]["detail"] for k in ("python", "node", "git")}
    counts = data["counts"]
    assert counts["ok"] + counts["fail"] + counts["warn"] == len(items), (counts, len(items))
    assert data["blocking"] == [item["id"] for item in data["items"] if item["status"] == "fail"], data["blocking"]
    assert not CJK_RE.search(err), err
    _show(f"[零回归 setup check --json] rc={rc} verdict={data['verdict']} counts={counts} items={sorted(items)}")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
