"""AIPOS-F267 — 看板「设置自检」页(产品化 P3 第一张): 复用 setup_check.run_setup_check 结构化结果, 只读 GET; pi 未装 / 无可用模型 =
页顶醒目提醒 + 安装出口(只读 setup_check.pi 声明); 首页 / 接入页一行自检摘要链到本页; 看板进程内短时缓存 +「重新检查」GET。

靶场 = 临时 HOME + 临时 XDG_CONFIG_HOME + 临时 home 根(`lybra project new` 建一个靶场项目, git 仓)+ 看板服务进程工作区 = 临时治理根
(其 .lybra/connection.json 只声明 mcp.rpc_url 指向本用例的门替身, 另放一个假令牌用于断言「不进页面」); PATH 只含本用例自建 bin 目录:
python3 / git / node 指向真实可执行, pi 为夹具替身(装了 + 有模型 / 没装 / 装了无模型三种)。看板 = 测试进程内线程起的
ThreadingHTTPServer(临时端口, 测试客户端 urllib), 门替身 = 本进程线程起的 HTTP 夹具(对任何路径回 404 = 门已应答)。
不碰真实治理根 / 真实门 / 真实用户 systemd, 不起真实 pi; 夹具子进程(若有)一律经 tools/aipos_cli/tests/fixture_procs.py。

验收(卡面 ★验收): ① 三种环境页面关键段原文(全 ✓ / 去掉 pi / pi 无模型)② 首页 / 接入页摘要原文 ③ 英文页原文(声明原文照显)
④ 缓存命中与「重新检查」两次请求的检查时刻原文 ⑤ 只读(请求前后临时根 git status / 文件 mtime 不变, 进程内无写打开, 令牌不进页面)
+ 声明 / i18n / 单一实现不变量。

AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除 —— 「设置自检」页 / 首页摘要 / 英文页 / 页面缓存命中 / 只读页面 / 声明 i18n 的 8 条页面级用例
随之移除; 保留自检摘要的缓存声明(秒数缺省)与「摘要从不阻塞、后台刷新过期」两条数据层用例(setup_check 同一结构化结果, `lybra overview`
与 CLI `lybra doctor` 共读), 以及 `fake_gate` / `rig` / `hermetic_toolchain` 夹具构件。
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402  — 靶场构件唯一来源
from test_aipos_f171_roadmap_board_readonly import _cli

PROJECT = "f267-probe"            # 靶场项目名(非真实项目)
ADVISOR = f"advisor.{PROJECT}.h1"
FAKE_TOKEN = "f267-fixture-token-not-a-secret"

PI_OK = ('case "$1" in --version) echo 0.85.1;; --list-models) printf "provider  model  context\\nkiwiai  m-one  100K\\n'
         'kiwiai  m-two  100K\\n";; esac\nexit 0\n')
PI_NO_MODELS = 'case "$1" in --version) echo 0.85.1;; --list-models) echo "No models available.";; esac\nexit 0\n'


def _show(text: str) -> None:
    print(text, flush=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _script(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def hermetic_toolchain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, pi: str | None = None,
                       gate_url: str | None = None) -> Path:
    """本用例的 PATH(python3 / git / node = 真实可执行的符号链接; pi = 夹具替身或不装)+ 门地址兜底(env LYBRA_GATE_URL; 缺省 = 已关闭端口)。
    别的看板用例 GET 设置自检页时也用它: 页面会跑 run_setup_check, 须不起真实 pi、不探真实门。"""
    bindir = tmp_path / "f267-bin"
    real = {name: shutil.which(name) for name in ("python3", "git", "node")}  # 先解析(再次调用时 PATH 已是本目录)
    real = {name: os.path.realpath(path) for name, path in real.items() if path}
    if bindir.exists():
        shutil.rmtree(bindir)
    bindir.mkdir()
    for name, path in real.items():
        os.symlink(path, bindir / name)
    if pi is not None:
        _script(bindir / "pi", pi)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setenv("LYBRA_GATE_URL", gate_url or f"http://127.0.0.1:{_free_port()}")
    return bindir


class _Gate404(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self):  # noqa: N802 - 门对未知路径回 404 结构化错误的替身
        type(self).hits.append(self.path)
        body = b'{"error":{"code":"NOT_FOUND"}}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: D401
        return None


@pytest.fixture
def fake_gate():
    _Gate404.hits = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Gate404)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_gate: str):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT",
                "LYBRA_WORKSPACE_ROOT", "LYBRA_DRIVER_INSTANCE", "USER"):
        monkeypatch.delenv(var, raising=False)
    hroot = home / "lybra-home"
    rc, out, err = _cli("project", "new", PROJECT, "--home-root", str(hroot), "--actor", ADVISOR)
    assert rc == 0, out + err
    init_governance_repo(hroot)
    gov = hroot / PROJECT
    # 看板服务进程工作区 = 临时治理根; 门地址只经其 connection.json mcp.rpc_url(与 CLI 同一推导口), 令牌原文不得进页面
    conn = gov / ".lybra" / "connection.json"
    conn.parent.mkdir(parents=True, exist_ok=True)
    conn.write_text(json.dumps({"config_version": 1, "mcp": {"rpc_url": f"{fake_gate}/mcp"},
                                "tokens": [{"role": "owner", "token": FAKE_TOKEN, "scopes": ["owner_confirm"], "token_ref": "owner-fixture"}]}),
                    encoding="utf-8")
    return {"tmp": tmp_path, "home": hroot, "gov": gov, "gate": fake_gate, "monkeypatch": monkeypatch}


# ===========================================================================
# ④ 缓存 +「重新检查」(数据层: 摘要从不阻塞 / 过期后台刷新 / 声明秒数缺省)
# ===========================================================================


def test_item4_summary_never_waits_and_refreshes_stale_in_background(rig, monkeypatch):
    from tools.aipos_cli import board_pages, setup_check

    hermetic_toolchain(rig["tmp"], monkeypatch, pi=PI_OK)
    ws = rig["gov"]
    assert board_pages.setup_check_latest(ws) is None  # 没跑过 = 不等待、不当场跑
    first = board_pages.setup_check_entry(ws)
    latest = board_pages.setup_check_latest(ws)
    assert latest["run"] == first["run"] and latest["stale"] is False
    monkeypatch.setattr(setup_check, "board_cache_seconds", lambda decl=None: 1)
    board_pages._SETUP_CACHE[board_pages._setup_key(ws)]["at"] -= 5  # 过期
    stale = board_pages.setup_check_latest(ws)  # 先给上次结果, 后台重跑
    assert stale["stale"] is True and stale["run"] == first["run"]
    after = board_pages.setup_check_entry(ws)  # 等后台那一次(同一时刻只跑一次)
    _show(f"[④ 摘要过期后台重跑] first run={first['run']} stale run={stale['run']} after run={after['run']}")
    assert after["run"] > first["run"]


def test_item4_cache_seconds_declared_with_default():
    from tools.aipos_cli.setup_check import BOARD_CACHE_DEFAULT_SECONDS, SetupCheckError, board_cache_seconds, setup_check_declaration

    decl = setup_check_declaration()
    assert decl["board"]["cache_seconds"] == BOARD_CACHE_DEFAULT_SECONDS == board_cache_seconds()
    assert board_cache_seconds({k: v for k, v in decl.items() if k != "board"}) == BOARD_CACHE_DEFAULT_SECONDS  # 缺键 = 缺省
    for bad in (0, -1, "60", True, None):
        with pytest.raises(SetupCheckError):
            board_cache_seconds({**decl, "board": {"cache_seconds": bad}})


# ===========================================================================
# ① ② ③ ⑤ 看板页级用例(三种环境页 / 首页摘要 / 英文页 / 只读页面)+ 声明 i18n —— AIPOS-F314: 看板 web/ 已整体删除, 随之移除
# ===========================================================================
