"""AIPOS-F305 (P3-3 默认无看板 + 看板退役声明, P0-B) → AIPOS-F314 (Phase 5-3 彻底退役): serve start / install 缺省无看板(MCP 门 only), 看板 web.board.app
退役声明单源。F314 起 mode=retired: 产品仓 web/ 目录已删除, --with-board 不再拉起看板 —— 先出单源退役提示(stderr), 再 fail-closed 退出码 1(零进程零写入)。

件① verbs.schema verbs.lybra_overview.board_retirement(mode=retired / default_no_board / legacy_opt_in_flag=--with-board / compat_flag=--no-board /
   replacement_entry=lybra overview / replacement_agent=lybra-advisor / deprecation_notice 中英)经 agent_cli_contract.board_retirement 唯一读取口,
   parity 视图输出 data.board_retirement; 件② serve start|install 缺省 no_board=True, --no-board 兼容, --with-board = 退役提示 + rc 1(serve start 由库层
   start_report(no_board=False) BLOCK, serve install 由 board_retired_report 拒, 两路都不渲染不写入), 两旗同传 rc=2, lybra board 顶层子命令同一提示 + rc 1;
   件③ 本文件。
靶场: 全部在 pytest tmp_path(临时 HOME / 临时治理根 / 临时端口), 子进程经 fixture_procs 登记并回收; 不连门、不读真实凭据、不碰 web/board/ 源码(已不存在)。
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f295_serve_no_board import (  # noqa: E402  — serve 靶场助手唯一来源(禁第二份)
    _clean_env, _free_port, _probe_mcp_root, _read_state, _run_cli, _wait_port, _workspace,
)
from tools.aipos_cli.tests import fixture_procs  # noqa: E402

CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
NOTICE_MARKS = ("--with-board", "lybra overview", "lybra-advisor", "AIPOS-F305")
RETIRED_MARKS = ("AIPOS-F314",)  # AIPOS-F314: 提示须点名彻底退役卡
VIEWS = ["home", "projects", "onboarding", "project", "envelopes", "setup", "parity"]


def _show(line: str) -> None:
    print(line, flush=True)


def _cli(*argv: str) -> tuple[int, str, str]:
    """进程内 main(): 返回 (rc, stdout, stderr)。"""
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return int(rc or 0), out.getvalue(), err.getvalue()


def _spawn(root: Path, conn: Path, board_port: int, mcp_port: int, *, extra_args: list[str], env: dict[str, str], stderr_path: Path,
            global_args: list[str] | None = None):
    """serve start 子进程(stderr 落文件, 便于进程在跑时读提示); 旗标位原样来自调用方(缺省 = 不带任何看板旗标); global_args = 全局旗标(--lang)。"""
    argv = [sys.executable, "-m", "tools.aipos_cli.aipos_cli", *(global_args or []), "--workspace-root", str(root), "serve",
            "--connection-json", str(conn), "start", "--board-port", str(board_port), "--mcp-port", str(mcp_port), *extra_args]
    handle = stderr_path.open("w")
    proc = fixture_procs.spawn(argv, cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=handle, text=True)
    proc.f305_err = handle  # type: ignore[attr-defined]  — stderr 落文件时 Popen.stderr 为 None, 自留句柄
    return proc


def _port_bound(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _stop_and_assert_clean(proc, conn: Path, env: dict[str, str]) -> str:
    stop = _run_cli(["serve", "--connection-json", str(conn), "stop", "--json"], env=env)
    assert stop.returncode == 0, stop.stderr
    assert json.loads(stop.stdout)["verdict"] == "PASS"
    assert proc.wait(timeout=30) == 0
    assert fixture_procs.tagged(proc) == [], "stop 后夹具进程组零残留"
    proc.f305_err.close()
    return Path(proc.f305_err.name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 件② (a)(b) 缺省 = 无看板; --no-board 兼容
# ---------------------------------------------------------------------------

def _assert_headless(root: Path, conn: Path, board_port: int, mcp_port: int, proc, env: dict[str, str]) -> None:
    _wait_port(mcp_port, 30)
    code, payload = _probe_mcp_root(mcp_port)
    assert code == 404 and payload.get("error_code") == "NOT_FOUND", payload
    state = _read_state(conn)
    assert state["board_enabled"] is False
    assert [p["name"] for p in state["processes"]] == ["mcp"]
    assert not any("web.board.app" in cmd for _pid, cmd in fixture_procs.tagged(proc))
    assert not _port_bound(board_port), "缺省无看板: 看板端口不得被占"
    # AIPOS-F329: `serve status` resolves the governance root fail-closed (cwd / env / station declaration);
    # name this fixture's root explicitly so the check never depends on where the checkout lives.
    status = _run_cli(["serve", "--workspace-root", str(root), "--connection-json", str(conn), "status"], env=env)
    assert status.returncode == 0 and "mcp pid" in status.stdout and "board pid" not in status.stdout, status.stdout


@pytest.mark.parametrize("flags", [[], ["--no-board"]], ids=["default", "--no-board"])
def test_serve_start_default_and_no_board_flag_are_headless_mcp_only(tmp_path: Path, flags: list[str]) -> None:
    root, conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    board_port, mcp_port = _free_port(), _free_port()
    proc = _spawn(root, conn, board_port, mcp_port, extra_args=flags, env=env, stderr_path=tmp_path / "serve.err")
    try:
        _assert_headless(root, conn, board_port, mcp_port, proc, env)
        err_text = _stop_and_assert_clean(proc, conn, env)
    finally:
        fixture_procs.reap(proc, settle=2)
    assert "AIPOS-F305" not in err_text and "deprecated" not in err_text and "废弃" not in err_text, "无看板模式不出废弃提示"
    _show(f"[serve start {' '.join(flags) or '(default)'}] board_enabled=False processes=[mcp] board port {board_port} unbound; stderr:\n{err_text}")


def test_serve_install_default_unit_carries_no_board_and_matches_explicit_flag(tmp_path: Path) -> None:
    """install 缺省单元 ExecStart 显式带 --no-board(自描述), 与 --no-board 逐字相同; 不带 --with-board; dry-run 零写入; 无废弃提示。"""
    root, _conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    outs = {}
    for label, extra in (("default", []), ("no_board", ["--no-board"])):
        res = _run_cli(["serve", "--workspace-root", str(root), "install", "--dry-run", "--json", *extra], env=env)
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        assert data["ok"] is True and data["phase"] == "dry_run" and not Path(data["unit_path"]).exists()
        outs[label] = (data["unit_text"], res.stderr)
    _show(f"[install default] {(outs['default'][0].splitlines() or [''])[-1][-120:]}")
    assert outs["default"][0] == outs["no_board"][0]
    assert "--no-board" in outs["default"][0] and "--with-board" not in outs["default"][0]
    assert "AIPOS-F305" not in outs["default"][1]
# ---------------------------------------------------------------------------
# 件② (c) AIPOS-F314: --with-board = 看板已退役 —— 单源退役提示(stderr, 双语) + fail-closed rc 1, 零进程零写入
# ---------------------------------------------------------------------------

def _assert_refused_zero_side_effects(conn: Path, board_port: int, mcp_port: int, proc) -> str:
    """--with-board 子进程: rc 1, 不起 MCP / 看板, 不写 state, 夹具进程组零残留; 返回 stderr 全文。"""
    rc = proc.wait(timeout=60)
    stdout = proc.stdout.read() if proc.stdout is not None else ""
    err_text = Path(proc.f305_err.name).read_text(encoding="utf-8")  # type: ignore[attr-defined]
    proc.f305_err.close()  # type: ignore[attr-defined]
    assert rc == 1, (rc, stdout, err_text)
    assert "AIPOS-F314" in stdout and "web.board.app" not in " ".join(cmd for _pid, cmd in fixture_procs.tagged(proc))  # 文本面 BLOCK 报告在 stdout
    assert fixture_procs.tagged(proc) == [] and not _port_bound(mcp_port) and not _port_bound(board_port)
    assert not (conn.parent / "service_state.json").exists()
    return err_text


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_serve_start_with_board_is_refused_retired_and_prints_notice(tmp_path: Path, lang: str) -> None:
    root, conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    board_port, mcp_port = _free_port(), _free_port()
    proc = _spawn(root, conn, board_port, mcp_port, extra_args=["--with-board"], env=env, stderr_path=tmp_path / "serve.err",
                  global_args=["--lang", lang])
    try:
        err_text = _assert_refused_zero_side_effects(conn, board_port, mcp_port, proc)
    finally:
        fixture_procs.reap(proc, settle=2)
    notice = [ln for ln in err_text.splitlines() if ln.startswith("lybra serve start: ")]
    assert len(notice) == 1, err_text
    assert all(mark in notice[0] for mark in NOTICE_MARKS + RETIRED_MARKS), notice[0]
    if lang == "en":
        assert not CJK_RE.search(err_text), f"--lang en stderr 零 CJK:\n{err_text}"
        assert "retired" in notice[0]
    else:
        assert "退役" in notice[0] and "看板" in notice[0]
    _show(f"[serve start --with-board --lang {lang}] rc=1 zero children, no state file, board/mcp ports unbound\n{notice[0]}")


@pytest.mark.parametrize("phase", ["dry_run", "confirm"], ids=["dry-run", "confirm"])
def test_serve_install_with_board_is_refused_retired_and_prints_same_notice(tmp_path: Path, phase: str) -> None:
    from tools.aipos_cli.agent_cli_contract import board_deprecation_notice

    root, _conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    tail = ["--dry-run"] if phase == "dry_run" else ["--confirm"]
    res = _run_cli(["--lang", "en", "serve", "--workspace-root", str(root), "install", *tail, "--with-board", "--json"], env=env)
    assert res.returncode == 1, (res.returncode, res.stdout, res.stderr)
    data = json.loads(res.stdout)
    assert data["ok"] is False and data["board_retired"] is True and data["phase"] == phase and data["operation"] == "serve_install"
    assert [r["code"] for r in data["refusals"]] == ["BOARD_RETIRED"] and data["refusals"][0]["exit"] == "lybra overview"
    assert data["notes"] == [] and "unit_text" not in data, "退役拒因不渲染单元"
    assert not Path(data["workspace_root"]).joinpath(".config").exists() and not list(root.rglob("*.service")), "confirm 也零写入"
    assert res.stderr.strip() == f"lybra serve install: {board_deprecation_notice('en')}"
    assert not CJK_RE.search(res.stderr) and all(mark in res.stderr for mark in NOTICE_MARKS + RETIRED_MARKS)
    # 文本面(en): 拒因 + 出口两行, 同一拒码
    text = _run_cli(["--lang", "en", "serve", "--workspace-root", str(root), "install", "--dry-run", "--with-board"], env=env)
    assert text.returncode == 1 and text.stdout.startswith("✗ Refused BOARD_RETIRED: ") and "Exit: lybra overview" in text.stdout, text.stdout
    assert not CJK_RE.search(text.stdout + text.stderr) and not list(root.rglob("*.service"))
    _show(f"[serve install {phase} --with-board --lang en] rc=1 refusals=[BOARD_RETIRED] exit=lybra overview; no unit written\n{res.stderr.strip()}")


# ---------------------------------------------------------------------------
# 件② (d) 两旗同传 = rc 2(serve start / serve install 都拒, 零 JSON 零写入)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("verb", ["start", "install"], ids=["serve start", "serve install --dry-run"])
def test_both_board_flags_together_is_refused_rc2(tmp_path: Path, verb: str) -> None:
    root, conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    tail = ["start", "--board-port", str(_free_port()), "--mcp-port", str(_free_port())] if verb == "start" else ["install", "--dry-run"]
    for order in (["--no-board", "--with-board"], ["--with-board", "--no-board"]):
        res = _run_cli(["serve", "--workspace-root", str(root), verb, *tail, *order], env=env)
        assert res.returncode == 2, (order, res.returncode, res.stderr)
        assert res.stdout == "" and "not allowed with argument" in res.stderr
        _show(f"[{verb} {' '.join(order)}] rc={res.returncode} stderr: {res.stderr.strip().splitlines()[-1]}")
    assert not (conn.parent / "service_state.json").exists()


def test_gate_resident_unit_flags_fail_closed_on_conflict(tmp_path: Path) -> None:
    """gate_resident 库层: 单元始终显式带 --no-board; AIPOS-F314: 任何带 --with-board / no_board=False 的安装 = GateResidentError(看板已退役, 不猜不渲染)。"""
    from tools.aipos_cli import gate_resident
    from tools.aipos_cli.i18n import Localized

    root, _conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    for start_args in (None, ["--no-board"], ["--mcp-port", "7199"]):
        argv = gate_resident.lybra_exec_argv(root, start_args=start_args, no_board=True)
        assert argv[-1] == "--no-board" and argv.count("--no-board") + argv.count("--with-board") == 1, argv
    retired = ((None, False), (["--with-board"], False), (["--with-board"], True), (["--no-board"], False), (["--no-board", "--with-board"], True),
               (["--no-board", "--with-board"], False), (["--mcp-port", "7199"], False))
    for start_args, no_board in retired:
        with pytest.raises(gate_resident.GateResidentError) as info:
            gate_resident.plan_install(root, start_args=start_args, no_board=no_board, platform="linux", env=env)
        reason = info.value.args[0]
        assert isinstance(reason, Localized) and reason.by_lang["en"].strip() and "--with-board" in reason.by_lang["en"] and "retired" in reason.by_lang["en"]
        assert not CJK_RE.search(reason.by_lang["en"]), reason.by_lang["en"]
        assert "AIPOS-F314" in reason.by_lang["zh"] and "退役" in reason.by_lang["zh"]
        _show(f"[retired start_args={start_args} no_board={no_board}] {reason.by_lang['en']}")
    with pytest.raises(gate_resident.GateResidentError):
        gate_resident.lybra_exec_argv(root, start_args=["--with-board"], no_board=False)
    # 缺省 install(no_board 未传)= 无看板单元(ExecStart 显式 --no-board, 无 --with-board)
    plan = gate_resident.install(root, confirm=False, start_args=["--mcp-port", "7199"], platform="linux", env=env)
    exec_lines = [ln for ln in plan["unit_text"].splitlines() if ln.startswith("ExecStart=")]
    assert plan["ok"] is True and len(exec_lines) == 1 and exec_lines[0].endswith("--no-board") and "--with-board" not in plan["unit_text"]
    assert "board + MCP" not in plan["unit_text"] and "MCP" in plan["unit_text"].split("Description=", 1)[1].splitlines()[0]  # AIPOS-F314: 单元描述不再称 board + MCP


# ---------------------------------------------------------------------------
# 件① parity 视图声明 board_retirement + 读取口 fail-closed + lybra board 入口提示
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lang", ["zh", "en"])
def test_parity_view_declares_board_retirement(tmp_path: Path, lang: str) -> None:
    from tools.aipos_cli.agent_cli_contract import board_deprecation_notice

    home = tmp_path / "lhome"
    home.mkdir()
    rc, out, err = _cli("--lang", lang, "overview", "--view", "parity", "--home-root", str(home), "--json")
    assert rc == 0, err
    env = json.loads(out)
    assert env["ok"] is True and env["request"]["view"] == "parity" and env["data"]["all_parse_ok"] is True
    ret = env["data"]["board_retirement"]
    assert ret["mode"] == "retired" and ret["default_no_board"] is True  # AIPOS-F314: 彻底退役
    assert ret["legacy_opt_in_flag"] == "--with-board" and ret["compat_flag"] == "--no-board"
    assert ret["replacement_entry"] == "lybra overview" and ret["replacement_agent"] == "lybra-advisor"
    assert ret["opt_in_flag_parse_ok"] is True and ret["compat_flag_parse_ok"] is True
    assert set(ret["deprecation_notice"]) == {"zh", "en"} and set(ret["deprecation_notice"]["en"]) == {"notice"}
    rc, text_out, text_err = _cli("--lang", lang, "overview", "--view", "parity", "--home-root", str(home))
    label = "[board retirement]" if lang == "en" else "[看板退役]"
    assert rc == 0 and label in text_out and "--with-board" in text_out and "lybra overview" in text_out
    notice = board_deprecation_notice(lang)
    assert notice == ret["deprecation_notice"][lang]["notice"] and all(mark in notice for mark in NOTICE_MARKS)
    if lang == "en":
        # 新增英文文案零 CJK: 文本模式 stdout+stderr / 读取口提示 / 声明英文块(JSON data 其余字段的既有 zh description 不在本卡范围, F304 契约 = 收集器原样)
        for blob in (text_out, text_err, notice, json.dumps(ret["deprecation_notice"]["en"], ensure_ascii=False)):
            assert not CJK_RE.search(blob), blob
    else:
        assert "退役" in notice and "看板" in notice and "AIPOS-F314" in notice
    _show(f"[parity --lang {lang} board_retirement] mode={ret['mode']} default_no_board={ret['default_no_board']} "
          f"opt_in={ret['legacy_opt_in_flag']} compat={ret['compat_flag']}\n{[ln for ln in text_out.splitlines() if label in ln][0]}")


@pytest.mark.parametrize("mutation, mark", [
    ("default_no_board", "default_no_board(须为布尔)"),
    ("legacy_opt_in_flag", "须为 -- 旗标"),
    ("same_flag", "须为不同旗标"),
    ("en_cjk", "含 CJK"),
    ("en_missing_entry", "须点名"),
    ("missing_block", "未声明"),
], ids=["default_no_board-not-bool", "flag-not-dashdash", "legacy-equals-compat", "en-notice-has-cjk", "en-notice-missing-entry", "block-missing"])
def test_board_retirement_reader_fails_closed(monkeypatch: pytest.MonkeyPatch, mutation: str, mark: str) -> None:
    from tools.aipos_cli import agent_cli_contract as acc
    from tools.schema_loader import SchemaLoadError

    decl = json.loads(json.dumps(acc.overview_declaration()))
    block = decl["board_retirement"]
    if mutation == "default_no_board":
        block["default_no_board"] = "yes"
    elif mutation == "legacy_opt_in_flag":
        block["legacy_opt_in_flag"] = "with-board"
    elif mutation == "same_flag":
        block["legacy_opt_in_flag"] = block["compat_flag"]
    elif mutation == "en_cjk":
        block["deprecation_notice"]["en"]["notice"] = "看板 deprecated: use --with-board; replacement lybra overview / lybra-advisor"
    elif mutation == "en_missing_entry":
        block["deprecation_notice"]["en"]["notice"] = "The board is deprecated: use --with-board."
    else:
        del decl["board_retirement"]
    monkeypatch.setattr(acc, "_DECL", decl)
    with pytest.raises(SchemaLoadError) as info:
        acc.board_deprecation_notice("en")
    assert mark in str(info.value), str(info.value)
    _show(f"[reader fail-closed {mutation}] {str(info.value)[:160]}")


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_lybra_board_entry_completely_removed(tmp_path: Path, lang: str) -> None:
    """AIPOS-F324: lybra board 已从 CLI 表面完全移除(argparse 不再识别, 退出码 2)。"""
    import ast
    import inspect

    from tools.aipos_cli import aipos_cli

    # Verify board-related functions are gone
    for name in ("_run_board_command", "_run_board_open", "_run_board_approve", "_board_login_target"):
        assert not hasattr(aipos_cli, name), f"看板处理函数 {name} 应随 web/ 删除"
    
    # Verify no web imports
    imported = {alias.name for node in ast.walk(ast.parse(inspect.getsource(aipos_cli))) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module or "" for node in ast.walk(ast.parse(inspect.getsource(aipos_cli))) if isinstance(node, ast.ImportFrom)}
    assert not any(mod == "web" or mod.startswith("web.") for mod in imported), f"aipos_cli 不得再导入 web.board.app: {sorted(m for m in imported if m.startswith('web'))}"
    
    # Verify web/ directory is gone
    assert not (REPO_ROOT / "web").exists() and not (REPO_ROOT / "web").is_dir(), "产品仓 web/ 目录须整体 git rm"
    
    # AIPOS-F324: board command is completely removed from CLI surface
    for argv in (["board"], ["board", "start"], ["board", "open"], ["board", "approve", "123456"], ["--lang", lang, "board"], ["--lang", lang, "board", "open"]):
        rc, out, err = _cli(*argv)
        # argparse should reject unknown commands with exit code 2
        assert rc == 2, f"{argv} should exit with code 2 (unknown command), got {rc}"
        assert "invalid choice" in err.lower() or "unrecognized arguments" in err.lower(), \
            f"{argv} should produce argparse error, got: {err}"
    _show(f"[lybra board --lang {lang}] rc=2 (command completely removed from CLI surface)")


# ---------------------------------------------------------------------------
# (f) 临时 HOME 全链路冒烟: overview 7 视图 + owner delegate issue 预演 + project set-execution 预演 + audit classify + 缺省 serve start 仅 MCP + stop
# ---------------------------------------------------------------------------

SUB = "exec.f305.advhost"    # 子 agent 执行者(mode=subagent harness=claude-code, 无工位)
AUD = "audit.f305.testbox"   # 独立 pi 审计工位(有工位位置)


def _land(gov: Path, instance: str, role: str, reason: str) -> None:
    """接入日志 land 行(产品唯一渲染 _trail_line + 唯一写口 _write_trail_line; 同 F143 夹具)。"""
    import socket

    from tools.aipos_cli.enrollment import _trail_line, _write_trail_line, enrollment_trail_path, subagent_land_detail

    detail = subagent_land_detail(host="advhost", harness="claude-code", mode="subagent", files=["connection.json"]) \
        if role == "executor" else f"host={socket.gethostname()} workstation={gov.parent / 'ws-audit'} files=['connection.json']"
    _write_trail_line(enrollment_trail_path(gov), _trail_line(action="land", code_id="enroll_fixture", role=role, instance=instance,
                                                              project="alpha", by="(agent-enroll)", reason=detail))


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*") if p.is_file()}


def test_f_full_chain_smoke_on_temp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli.workspace_config import scaffold_project, set_project_repos

    userhome = tmp_path / "userhome"
    (userhome / ".lybra").mkdir(parents=True)
    for var in ("LYBRA_HOME_ROOT", "LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_CONNECTION_JSON", "LYBRA_ACTIVE_PROJECT", "LYBRA_LANG"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "lhome"  # 临时 home 根(不碰真实 home 根 / 真实治理根 / 7117 / 7118)
    repo = tmp_path / "repos" / "alpha-core"
    repo.mkdir(parents=True)
    alpha = scaffold_project(home, "alpha", registered_by="owner.alpha")
    set_project_repos(home, "alpha", {"alpha-core": repo}, default="alpha-core")
    for sub in ("5_tasks/queue/claimed", "5_tasks/records", "5_tasks/drafts", "task_cards", "governance/decision_log"):
        (alpha / sub).mkdir(parents=True, exist_ok=True)
    (alpha / ".lybra").mkdir(exist_ok=True)
    (alpha / ".lybra" / "connection.json").write_text(json.dumps({"config_version": 1, "workspace_root": str(alpha),
                                                                       "mcp": {"rpc_url": "http://127.0.0.1:17118/mcp"}, "tokens": []}), encoding="utf-8")
    (userhome / ".lybra" / "config.json").write_text(json.dumps({"config_version": 2, "home_root": str(home), "active_project": "alpha"}), encoding="utf-8")

    # 1. overview 全 7 视图(en, --json 信封 ok + 文本零 CJK): 无看板即可读到看板曾提供的全部只读视图
    for v in VIEWS:
        argv = ["--lang", "en", "overview", "--view", v, "--home-root", str(home), "--json"] + (["--project", "alpha"] if v in ("project", "envelopes", "setup") else [])
        rc, out, err = _cli(*argv)
        assert rc == 0 and json.loads(out)["ok"] is True and json.loads(out)["request"]["view"] == v, (v, rc, err)
        text_argv = [a for a in argv if a != "--json"]
        rc, out, err = _cli(*text_argv)
        assert rc == 0 and not CJK_RE.search(out + err), (v, [ln for ln in (out + err).splitlines() if CJK_RE.search(ln)])
    rc, out, _ = _cli("--lang", "en", "overview", "--view", "parity", "--home-root", str(home), "--json")
    assert json.loads(out)["data"]["board_retirement"]["mode"] == "retired"
    _show("[(f) overview] 7 views ok (en json + text zero CJK); parity board_retirement.mode=retired (AIPOS-F314)")

    # 2. owner delegate issue --dry-run(预演零写入; 门地址不可达也不影响预演)
    before = _snapshot(home)
    rc, out, err = _cli("--lang", "en", "owner", "delegate", "issue", "--delegate", "lybra-advisor.alpha.testbox", "--projects", "alpha",
                        "--owner-intent-ref", "F305 smoke: advisor takes over board review", "--home-root", str(home), "--dry-run", "--json")
    _show(f"[(f) owner delegate issue --dry-run] rc={rc}\n{out[:400]}{err[:300]}")
    assert rc == 0 and json.loads(out)["ok"] is True, (rc, out, err)
    assert not CJK_RE.search(out + err)
    assert _snapshot(home) == before, "delegate issue 预演零写入"

    # 3. project set-execution 预演(缺省 --dry-run; 实例须已接入)
    _land(alpha, SUB, "executor", "")
    _land(alpha, AUD, "auditor", "")
    before = _snapshot(alpha)
    rc, out, err = _cli("--lang", "en", "project", "set-execution", "--workspace-root", str(alpha), "--subagent-executor", SUB, "--auditor", AUD, "--json")
    _show(f"[(f) project set-execution dry-run] rc={rc}\n{out[:300]}{err[:300]}")
    assert rc == 0 and json.loads(out)["ok"] is True, (rc, out, err)
    # (set-execution --json 的 target_source 文案仍是中文 = 既有 i18n 缺口, 不在本卡车道; 本卡只保证新增英文文案零 CJK)
    assert _snapshot(alpha) == before, "set-execution 预演零写入"

    # 4. audit classify(claimed 卡, en --json)
    card = alpha / "5_tasks" / "queue" / "claimed" / "f305-demo.md"
    card.write_text("---\ntask_id: F305-DEMO\ntitle: Standard code card\nproject: alpha\ntask_mode: code\ntask_class: standard\nstatus: claimed\nlane:\n  paths:\n    - tools/\n---\n# Card\n",
                    encoding="utf-8")
    rc, out, err = _cli("audit", "classify", "--task-id", "F305-DEMO", "--workspace-root", str(alpha), "--lang", "en", "--json")
    _show(f"[(f) audit classify] rc={rc} {out[:200]}{err[:200]}")
    assert rc == 0 and json.loads(out)["ok"] is True and json.loads(out)["effective_tier"] == "L2_STANDARD", (rc, out, err)
    assert not CJK_RE.search(out + err)

    # 5. 缺省 serve start(子进程, 无任何看板旗标)= 仅 MCP 门; 不出废弃提示; stop 干净
    env = _clean_env(tmp_path)
    env["HOME"] = str(userhome)
    board_port, mcp_port = _free_port(), _free_port()
    conn = alpha / ".lybra" / "connection.json"
    conn.unlink()  # 步骤 0 的夹具连接文件只给 overview 用(假地址); serve start 自己写真实连接文件(缺省落点 = 本路径)
    (alpha / ".lybra").chmod(0o700)  # .lybra 权限过宽 = 门侧 BLOCK(既有校验)
    proc = _spawn(alpha, conn, board_port, mcp_port, extra_args=[], env=env, stderr_path=tmp_path / "serve.err")
    try:
        _assert_headless(alpha, conn, board_port, mcp_port, proc, env)
        err_text = _stop_and_assert_clean(proc, conn, env)
    finally:
        fixture_procs.reap(proc, settle=2)
    assert "AIPOS-F305" not in err_text and "deprecated" not in err_text
    _show(f"[(f) serve start default] board_enabled=False processes=[mcp] board port {board_port} unbound; stop PASS; zero residue")
