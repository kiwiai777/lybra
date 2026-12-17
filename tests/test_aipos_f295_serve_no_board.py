"""AIPOS-F295 — P0-S1 无看板 MCP-only 常驻模式：`lybra serve start --no-board` 与 `lybra serve install --no-board`。

验收覆盖(全部在临时目录 + 临时端口运行，零接触 7117/7118 生产端口与真实治理根，所有子进程经 fixture_procs 整组托管与回收):
  (a) `serve start --no-board` 仅拉起 MCP 子进程、绝不启动 `web.board.app`、MCP HTTP 可达、
      `service_state.json` 记录 `board_enabled=False` 且子进程仅 `mcp`、
      `serve status`（中/英/JSON）正常显示且不误报缺 board、`serve stop` 干净停止且零残留；
  (b) board 端口被占位套接字占用时，`serve start --no-board` 仍成功启动 MCP（不因 board 端口冲突被拒），
      而默认模式仍拒；同时验证 `no_board=True` 下跳过 board wildcard bind 检查但仍强制校验 MCP wildcard bind 与 MCP 端口冲突，
      以及已有 connection.json 仅传 `--no-board` 不无故改写；
  (c) `serve install --no-board --dry-run` 在 Linux systemd 与 macOS launchd 两种平台下渲染的单元文本均含 `--no-board`
      且零写入；不传 `--no-board` 时渲染结果与旧版完全一致；`verbs.schema.json` 已声明 `no_board`；
  (d) 默认不传 `--no-board` 行为回归（同时拉起 board + mcp、`board_enabled=True`、`serve status` / `serve stop` 正常）、
      旧 `service_state.json`（无 `board_enabled` 键）向后兼容按 `True` 处理、英文文案零 CJK。
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli import gate_resident, service_mode  # noqa: E402
from tools.aipos_cli.runall_discovery import _pid_alive  # noqa: E402
from tools.aipos_cli.tests import fixture_procs  # noqa: E402

CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]+")


def _show(text: str) -> None:
    print(text, flush=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"127.0.0.1:{port} 未在 {timeout}s 内就绪")


def _port_accepting(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _probe_mcp_root(port: int) -> tuple[int, dict]:
    """按 config.schema setup_check.gate.probe_path ('/') 探测 MCP HTTP 服务（永不探 /mcp SSE）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", method="GET")
    try:
        with opener.open(req, timeout=3) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(body)


def _workspace(tmp_path: Path, name: str = "workspace") -> tuple[Path, Path]:
    root = tmp_path / name
    for state in ("pending", "claimed", "completed", "blocked"):
        (root / "5_tasks" / "queue" / state).mkdir(parents=True, exist_ok=True)
    return root, root / ".lybra" / "connection.json"


def _clean_env(tmp_path: Path | None = None, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    drop = {"LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_LANG", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON"}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    if tmp_path is not None:
        env["HOME"] = str(tmp_path / "home")
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
        (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    if extra:
        env.update(extra)
    return env


def _spawn_serve(
    root: Path,
    conn: Path,
    board_port: int,
    mcp_port: int,
    *,
    extra_args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.Popen:
    argv = [
        sys.executable,
        "-m",
        "tools.aipos_cli.aipos_cli",
        "--workspace-root",
        str(root),
        "serve",
        "--connection-json",
        str(conn),
        "start",
        "--board-port",
        str(board_port),
        "--mcp-port",
        str(mcp_port),
        *(extra_args or []),
    ]
    return fixture_procs.spawn(
        argv,
        cwd=str(REPO_ROOT),
        env=env if env is not None else _clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_cli(args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _read_state(conn: Path) -> dict:
    return json.loads((conn.parent / "service_state.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# (a) serve start --no-board 端到端闭环：仅起 MCP、不起 web.board.app、status 正常、stop 干净零残留
# ---------------------------------------------------------------------------

def test_serve_start_no_board_mcp_only_status_and_stop(tmp_path: Path) -> None:
    root, conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    board_port, mcp_port = _free_port(), _free_port()
    proc = _spawn_serve(root, conn, board_port, mcp_port, extra_args=["--no-board"], env=env)
    try:
        _wait_port(mcp_port, 30)
        # 1. MCP HTTP 门服务真实可达（GET / 返回结构化 NOT_FOUND 响应，绝不探 /mcp）
        code, payload = _probe_mcp_root(mcp_port)
        _show(f"[(a) MCP probe GET /] HTTP {code}: {payload}")
        assert code == 404 and payload.get("error_code") == "NOT_FOUND"
        assert "MCP" in str(payload.get("message") or "")

        # 2. board 端口未监听，且进程树中绝无 web.board.app
        assert not _port_accepting(board_port), "no-board 模式下 board 端口不得被监听"
        tagged = fixture_procs.tagged(proc)
        _show(f"[(a) tagged processes] {tagged}")
        assert tagged, "supervisor 与 mcp 子进程应在登记标签内"
        assert not any("web.board.app" in cmd for _pid, cmd in tagged), f"不得启动 web.board.app: {tagged}"
        assert any("tools.mcp_server" in cmd for _pid, cmd in tagged), f"应启动 tools.mcp_server: {tagged}"

        # 3. service_state.json 记录 board_enabled=False 且子进程仅 mcp
        state = _read_state(conn)
        _show(f"[(a) service_state.json] {json.dumps(state, ensure_ascii=False)}")
        assert state.get("board_enabled") is False
        assert state["supervisor"]["pid"] == proc.pid
        assert [p["name"] for p in state["processes"]] == ["mcp"]
        mcp_pid = state["processes"][0]["pid"]
        assert _pid_alive(mcp_pid)

        # 4. serve status (--json / zh / en) 正常显示单子进程 MCP 且不误报缺 board
        st_json = _run_cli(
            ["--workspace-root", str(root), "serve", "--connection-json", str(conn), "status", "--json"],
            env=env,
        )
        assert st_json.returncode == 0, st_json.stderr
        st_data = json.loads(st_json.stdout)
        assert st_data["ok"] is True and st_data["verdict"] == "PASS"
        assert st_data["service_state"]["board_enabled"] is False
        assert st_data["service_state"]["status"] == "recorded"
        assert [p["name"] for p in st_data["service_state"]["processes"]] == ["mcp"]

        st_zh = _run_cli(
            ["--workspace-root", str(root), "serve", "--connection-json", str(conn), "status"],
            env=env,
        )
        _show("---- [(a) serve status zh] ----\n" + st_zh.stdout)
        assert st_zh.returncode == 0
        assert "Board: (retired; see `lybra overview`)" in st_zh.stdout  # AIPOS-F314: 看板已退役(status 不再称 disabled)
        assert f"supervisor pid {proc.pid}" in st_zh.stdout
        assert f"mcp pid {mcp_pid}" in st_zh.stdout
        assert "board pid" not in st_zh.stdout
        assert "看板已退役(AIPOS-F314; 替代入口 lybra overview)" in st_zh.stdout

        st_en = _run_cli(
            ["--lang", "en", "--workspace-root", str(root), "serve", "--connection-json", str(conn), "status"],
            env=env,
        )
        _show("---- [(a) serve status en] ----\n" + st_en.stdout)
        assert st_en.returncode == 0
        assert "Board: (retired; see `lybra overview`)" in st_en.stdout
        assert "board retired (AIPOS-F314; replacement: lybra overview)" in st_en.stdout
        assert not CJK_RE.search(st_en.stdout), f"en 输出含 CJK: {st_en.stdout}"

        # 5. serve stop 干净停止且零残留
        stop_proc = _run_cli(["serve", "--connection-json", str(conn), "stop", "--json"], env=env)
        assert stop_proc.returncode == 0, stop_proc.stderr
        stop_data = json.loads(stop_proc.stdout)
        _show(f"[(a) serve stop] {json.dumps(stop_data, ensure_ascii=False)}")
        assert stop_data["ok"] is True and stop_data["verdict"] == "PASS"
        assert stop_data["blocking_reasons"] == []
        assert [row["name"] for row in stop_data["processes"]] == ["supervisor", "mcp"]
        assert proc.wait(timeout=30) == 0

        after_state = _read_state(conn)
        assert after_state.get("board_enabled") is False
        assert after_state.get("stopped_reason") == "stop_signal" and after_state.get("stopped_at")
        assert not _pid_alive(mcp_pid)
        assert fixture_procs.tagged(proc) == [], "stop 后不得残留任何子进程"
        assert _port_free(mcp_port), "MCP 端口应已释放"
    finally:
        fixture_procs.reap(proc, settle=5)


# ---------------------------------------------------------------------------
# (b) board 端口被占位时 --no-board 仍成功起 MCP；默认模式仍拒；bind/advertise 与 connection.json 兼容
# ---------------------------------------------------------------------------

def test_occupied_board_port_allows_no_board_and_board_mode_is_retired(tmp_path: Path) -> None:
    """AIPOS-F314: 看板模式(no_board=False)已退役 —— 不再看端口, 先按 BOARD_RETIRED BLOCK(零子进程零写入); --no-board 模式 board 端口被占仍照常起 MCP。"""
    board_port, mcp_port = _free_port(), _free_port()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", board_port))
        holder.listen(1)

        # 1. 看板模式（no_board=False; AIPOS-F314 起退役）：fail-closed BLOCK(退役拒因先于端口检查), 不拉起任何子进程
        root_default, conn_default = _workspace(tmp_path, "ws-default")
        blocked = service_mode.start_report(
            root_default,
            board_host="127.0.0.1",
            board_port=board_port,
            mcp_host="127.0.0.1",
            mcp_port=mcp_port,
            start_processes=True,
            connection_target=conn_default,
            no_board=False,
        )
        _show(f"[(b) board mode blocked: retired] {blocked['blocking_reasons']}")
        assert blocked["ok"] is False and blocked["verdict"] == "BLOCK"
        assert any("Board retired (AIPOS-F314)" in str(r.get("message", "")) for r in blocked["blocking_reasons"])
        assert all(str(board_port) not in str(r.get("message", "")) for r in blocked["blocking_reasons"])
        assert not (conn_default.parent / "service_state.json").exists()

        # 2. --no-board 模式：board 端口被占仍成功拉起 MCP，不影响占位套接字
        root_nb, conn_nb = _workspace(tmp_path, "ws-no-board")
        env = _clean_env(tmp_path)
        proc = _spawn_serve(root_nb, conn_nb, board_port, mcp_port, extra_args=["--no-board"], env=env)
        try:
            _wait_port(mcp_port, 30)
            code, payload = _probe_mcp_root(mcp_port)
            assert code == 404 and payload.get("error_code") == "NOT_FOUND"
            state = _read_state(conn_nb)
            assert state["board_enabled"] is False
            assert [p["name"] for p in state["processes"]] == ["mcp"]
            assert not any("web.board.app" in cmd for _pid, cmd in fixture_procs.tagged(proc))

            stop_proc = _run_cli(["serve", "--connection-json", str(conn_nb), "stop", "--json"], env=env)
            assert stop_proc.returncode == 0
            assert proc.wait(timeout=30) == 0
            assert fixture_procs.tagged(proc) == []
        finally:
            fixture_procs.reap(proc, settle=5)


def test_no_board_mcp_port_conflict_and_bind_advertise_and_existing_connection(tmp_path: Path) -> None:
    root, conn = _workspace(tmp_path)
    board_port, mcp_port = _free_port(), _free_port()

    # 1. no_board=True 时跳过 board wildcard 阻断检查
    ok_board_wild = service_mode.start_report(
        root,
        board_host="0.0.0.0",
        board_port=board_port,
        mcp_host="127.0.0.1",
        mcp_port=mcp_port,
        board_advertise_host=None,
        mcp_advertise_host=None,
        start_processes=False,
        connection_target=conn,
        no_board=True,
    )
    assert ok_board_wild["ok"] is True and ok_board_wild["verdict"] == "PASS"
    assert ok_board_wild["board_enabled"] is False
    assert conn.is_file()

    # 2. 已有 connection.json 且仅传 no_board=True（不传 host 覆盖）时，不无故改写 connection.json
    before_bytes = conn.read_bytes()
    before_mtime_ns = conn.stat().st_mtime_ns
    rerun = service_mode.start_report(
        root,
        board_host=None,
        board_port=board_port,
        mcp_host=None,
        mcp_port=mcp_port,
        start_processes=False,
        connection_target=conn,
        no_board=True,
    )
    assert rerun["ok"] is True and rerun["board_enabled"] is False
    assert conn.read_bytes() == before_bytes
    assert conn.stat().st_mtime_ns == before_mtime_ns

    # 3. no_board=True 仍严格校验 MCP wildcard bind（未给 --mcp-advertise 时 fail-closed BLOCK）
    blocked_mcp_wild = service_mode.start_report(
        root,
        board_host=None,
        board_port=board_port,
        mcp_host="0.0.0.0",
        mcp_port=mcp_port,
        mcp_advertise_host=None,
        start_processes=False,
        connection_target=conn,
        no_board=True,
    )
    assert blocked_mcp_wild["ok"] is False and blocked_mcp_wild["verdict"] == "BLOCK"
    assert any("mcp" in str(r.get("message", "")).lower() for r in blocked_mcp_wild["blocking_reasons"])

    # 4. no_board=True 时 MCP 端口被占仍 BLOCK
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as mcp_holder:
        mcp_holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        mcp_holder.bind(("127.0.0.1", mcp_port))
        mcp_holder.listen(1)
        blocked_mcp_port = service_mode.start_report(
            root,
            board_host=None,
            board_port=board_port,
            mcp_host="127.0.0.1",
            mcp_port=mcp_port,
            start_processes=True,
            connection_target=conn,
            no_board=True,
        )
    assert blocked_mcp_port["ok"] is False and blocked_mcp_port["verdict"] == "BLOCK"
    assert any(str(mcp_port) in str(r.get("message", "")) for r in blocked_mcp_port["blocking_reasons"])
    assert not (conn.parent / "service_state.json").exists()


# ---------------------------------------------------------------------------
# (c) serve install --no-board --dry-run：Linux systemd 与 macOS launchd 渲染含 --no-board 且零写入
# ---------------------------------------------------------------------------

def test_serve_install_no_board_dry_run_linux_and_darwin(tmp_path: Path) -> None:
    gov, _conn = _workspace(tmp_path, "hr/demo")
    env = _clean_env(tmp_path, extra={"LYBRA_HOME_ROOT": str(tmp_path / "hr")})
    systemd_unit = tmp_path / "xdg" / "systemd" / "user" / "lybra-gate.service"
    launchd_unit = tmp_path / "home" / "Library" / "LaunchAgents" / "lybra-gate.plist"

    # 1. CLI 入口 `lybra serve install --no-board --dry-run`（当前平台）
    cli_res = _run_cli(
        ["serve", "--workspace-root", str(gov), "install", "--no-board", "--dry-run", "--mcp-port", "7199", "--json"],
        env=env,
    )
    assert cli_res.returncode == 0, cli_res.stderr
    cli_data = json.loads(cli_res.stdout)
    _show(f"[(c) CLI serve install --no-board --dry-run]\n{cli_data['unit_text']}")
    assert cli_data["ok"] is True and cli_data["phase"] == "dry_run"
    assert "--no-board" in cli_data["unit_text"]
    assert not Path(cli_data["unit_path"]).exists(), "dry-run 必须零写入"

    # 2. Linux systemd 模板渲染：只有 --no-board 一种单元(AIPOS-F314: no_board=False / 带 --with-board = GateResidentError, 不渲染)
    linux_nb = gate_resident.install(
        gov, confirm=False, start_args=["--mcp-port", "7199", "--no-board"], platform="linux", env=env
    )
    linux_nb_kw = gate_resident.install(
        gov, confirm=False, start_args=["--mcp-port", "7199"], no_board=True, platform="linux", env=env
    )
    linux_default = gate_resident.install(
        gov, confirm=False, start_args=["--mcp-port", "7199"], platform="linux", env=env
    )
    assert linux_nb["ok"] is True and linux_nb["unit_text"] == linux_nb_kw["unit_text"] == linux_default["unit_text"]
    exec_lines = [ln for ln in linux_nb["unit_text"].splitlines() if ln.startswith("ExecStart=")]
    assert len(exec_lines) == 1 and "--no-board" in exec_lines[0] and "--mcp-port 7199" in exec_lines[0]
    for start_args, no_board in ((["--mcp-port", "7199"], False), (["--mcp-port", "7199", "--with-board"], False), (["--mcp-port", "7199", "--with-board"], True)):
        with pytest.raises(gate_resident.GateResidentError) as retired_info:
            gate_resident.install(gov, confirm=False, start_args=start_args, no_board=no_board, platform="linux", env=env)
        assert "AIPOS-F314" in str(retired_info.value.args[0].by_lang["en"]) and not CJK_RE.search(retired_info.value.args[0].by_lang["en"])
    assert not systemd_unit.exists(), "Linux dry-run 必须零写入"

    # 3. macOS launchd plist 渲染：ProgramArguments 只含 --no-board(AIPOS-F314: 同上, 带 --with-board / no_board=False = GateResidentError)
    darwin_nb = gate_resident.install(
        gov, confirm=False, start_args=["--mcp-port", "7199", "--no-board"], platform="darwin", env=env
    )
    darwin_nb_kw = gate_resident.install(
        gov, confirm=False, start_args=["--mcp-port", "7199"], no_board=True, platform="darwin", env=env
    )
    darwin_default = gate_resident.install(
        gov, confirm=False, start_args=["--mcp-port", "7199"], platform="darwin", env=env
    )
    assert darwin_nb["ok"] is True and darwin_nb["unit_text"] == darwin_nb_kw["unit_text"] == darwin_default["unit_text"]
    plist_nb = plistlib.loads(darwin_nb["unit_text"].encode("utf-8"))
    prog_nb = " ".join(str(x) for x in plist_nb["ProgramArguments"])
    _show(f"[(c) darwin ProgramArguments --no-board] {prog_nb}")
    assert "--no-board" in prog_nb and "--mcp-port 7199" in prog_nb and "--with-board" not in prog_nb
    with pytest.raises(gate_resident.GateResidentError):
        gate_resident.install(gov, confirm=False, start_args=["--mcp-port", "7199", "--with-board"], no_board=False, platform="darwin", env=env)
    assert not launchd_unit.exists(), "macOS dry-run 必须零写入"

    # 4. verbs.schema.json 同步声明 lybra_serve_install.parameters.properties.no_board
    verbs_schema = json.loads((REPO_ROOT / "schema" / "verbs.schema.json").read_text(encoding="utf-8"))
    props = verbs_schema["verbs"]["lybra_serve_install"]["parameters"]["properties"]
    assert "no_board" in props and props["no_board"]["type"] == "boolean"


# ---------------------------------------------------------------------------
# (d) 默认不传 --no-board 行为回归 + 旧 service_state.json 向后兼容 + en 零 CJK
# ---------------------------------------------------------------------------

def test_default_serve_start_regression_and_legacy_state_and_en_zero_cjk(tmp_path: Path) -> None:
    """AIPOS-F314 对齐: 缺省 serve start = 仅 MCP(看板已彻底退役, --with-board = fail-closed rc 1 见 F305); 断言集: board_enabled False /
    processes [mcp] / 零 web.board.app 子进程 / status 退役行 / stop PASS; 旧 service_state.json(无 board_enabled 键 / 含 board 进程项)向后兼容。"""
    root, conn = _workspace(tmp_path)
    env = _clean_env(tmp_path)
    board_port, mcp_port = _free_port(), _free_port()
    proc = _spawn_serve(root, conn, board_port, mcp_port, extra_args=[], env=env)
    try:
        _wait_port(mcp_port, 30)
        state = _read_state(conn)
        assert state.get("board_enabled") is False
        assert [p["name"] for p in state["processes"]] == ["mcp"]
        assert not any("web.board.app" in cmd for _pid, cmd in fixture_procs.tagged(proc))
        assert not _port_accepting(board_port), "看板端口不得被占"

        st_zh = _run_cli(
            ["--workspace-root", str(root), "serve", "--connection-json", str(conn), "status"],
            env=env,
        )
        assert st_zh.returncode == 0
        assert "Board: (retired; see `lybra overview`)" in st_zh.stdout
        assert "board pid" not in st_zh.stdout and "mcp pid" in st_zh.stdout
        assert "看板已退役(AIPOS-F314; 替代入口 lybra overview)" in st_zh.stdout

        stop_proc = _run_cli(["serve", "--connection-json", str(conn), "stop", "--json"], env=env)
        assert stop_proc.returncode == 0
        assert json.loads(stop_proc.stdout)["verdict"] == "PASS"
        assert proc.wait(timeout=30) == 0
        assert fixture_procs.tagged(proc) == []
    finally:
        fixture_procs.reap(proc, settle=5)

    # 旧 service_state.json（无 board_enabled 键）向后兼容按 True 处理
    legacy_state = {
        "mode": "service_v0",
        "started_at": "2026-12-01T00:00:00Z",
        "supervisor": {"pid": 1001, "started_at": "2026-12-01T00:00:00Z", "service_manager": None},
        "processes": [
            {"name": "board", "pid": 1002, "service_owned": True, "started_at": "2026-12-01T00:00:00Z", "restarts": 0},
            {"name": "mcp", "pid": 1003, "service_owned": True, "started_at": "2026-12-01T00:00:00Z", "restarts": 0},
        ],
    }
    redacted_legacy = service_mode.redacted_service_state(legacy_state)
    assert redacted_legacy["board_enabled"] is True
    line_legacy_zh = service_mode.render_service_state_line(redacted_legacy, "zh")
    line_legacy_en = service_mode.render_service_state_line(redacted_legacy, "en")
    assert "board pid 1002, mcp pid 1003" in line_legacy_zh and "--no-board" not in line_legacy_zh
    assert "board pid 1002, mcp pid 1003" in line_legacy_en and "--no-board" not in line_legacy_en
    assert not CJK_RE.search(line_legacy_en)

    # config.schema.json serve.texts.en 全部英文文案零 CJK
    en_block = service_mode._serve_block()["en"]

    def _walk_strings(obj: object) -> list[str]:
        if isinstance(obj, str):
            return [obj]
        if isinstance(obj, dict):
            out: list[str] = []
            for v in obj.values():
                out.extend(_walk_strings(v))
            return out
        return []

    en_strings = _walk_strings(en_block)
    assert "board_disabled" in en_block and "retired" in en_block["board_disabled"]  # AIPOS-F314: 文案改为退役
    assert all(not CJK_RE.search(s) for s in en_strings), f"serve.texts.en 含 CJK: {en_strings}"
