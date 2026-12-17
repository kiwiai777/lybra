"""AIPOS-F270 — 看板写例外⑤「签注册码」(产品化 P3 第三张) —— 共享靶场构件(F274 / F280 复用)。

AIPOS-F314(Phase 5-3): 看板 web.board.app 已随产品仓 web/ 整体删除 —— 本文件原 7 条用例(子进程看板 OTC 登录 → 预演 → 确认签码 →
enroll 兑换端到端 / 六类令牌核验 / 非 Owner 拒 / 预演拒 / 码不入日志审计 / 写例外声明 / 角色与目标推导)全部依赖看板写路由
`/api/owner/enroll-code`, 随之移除。保留: 临时门子进程靶场构件 `_start_gate`(经 fixture_procs 起停)/ `_wait_port` / `_cli`(进程内 CLI)/ `CODE_RE`
(注册码形)与一条构件自检用例; 注册码兑换(enroll)数据层用例见 tests/test_aipos_f280_enroll_scope_cli_project.py。
码只打印打码形; 不碰真实治理根 / 真实门 / 真实工位; 子进程只经 fixture_procs 起停。
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli.tests import fixture_procs  # noqa: E402
from tools.test_aipos_r2_enroll import GATE_READY_MARK, _free_port, _seed_project  # noqa: E402  — 临时门靶场构件唯一来源

#: 注册码形(打印一律经 _show 打码)
CODE_RE = re.compile(r"LYBRAENROLL1\.[A-Za-z0-9_=-]+")


def _show(text: str) -> None:
    print(CODE_RE.sub("LYBRAENROLL1.<已打码>", text), flush=True)


def _cli(*argv: str) -> tuple[int, str, str]:
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc or 0), out.getvalue(), err.getvalue()


def _wait_port(port: int, proc: subprocess.Popen, seconds: float = 90.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"子进程提前退出 rc={proc.returncode}")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise AssertionError(f"{seconds}s 内未监听 127.0.0.1:{port}")


def _start_gate(home: Path, port: int, env: dict[str, str], log_path: Path) -> subprocess.Popen:
    """临时门(本检出, --home-root 靶场 home): 经 fixture_procs.spawn 起(新进程组 + 登记标签); 就绪 = 门打印 listening 行(同步读)。"""
    gate = fixture_procs.spawn([sys.executable, "-m", "tools.mcp_server", "serve-http", "--host", "127.0.0.1", "--port", str(port),
                                "--home-root", str(home)], env=env, cwd=str(REPO_ROOT), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
    seen: list[str] = []
    for line in gate.stdout:
        seen.append(line)
        if GATE_READY_MARK in line or len(seen) > 200:
            break
    log_path.write_text("".join(seen), encoding="utf-8")
    if not any(GATE_READY_MARK in line for line in seen):
        fixture_procs.reap(gate)
        raise AssertionError(f"临时门未就绪:\n{''.join(seen)[-2000:]}")

    def _drain() -> None:  # 就绪后持续把门输出抽到日志文件(防管道写满阻塞门); 日志文件也在 ⑥ grep 范围内
        with log_path.open("a", encoding="utf-8") as fh:
            for rest in gate.stdout:
                fh.write(rest)
                fh.flush()

    threading.Thread(target=_drain, daemon=True).start()
    return gate


# ===========================================================================
# 构件自检: 临时门子进程起得来、监听得见、整组回收(F274 / F280 复用同一构件)
# ===========================================================================

def test_shared_fixture_temporary_gate_starts_listens_and_is_reaped(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    port = _free_port()
    _seed_project(home, f"http://127.0.0.1:{port}")  # 夹具项目 + 自签 owner 凭据(门的角色注册表要读项目)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LYBRA_", "AIPOS_"))}
    env.update({"PYTHONPATH": str(REPO_ROOT), "HOME": str(tmp_path / "user-home"), "LYBRA_HOME_ROOT": str(home)})
    (tmp_path / "user-home").mkdir()
    gate = _start_gate(home, port, env, tmp_path / "gate.log")
    try:
        _wait_port(port, gate)
        assert gate.poll() is None
        assert any(GATE_READY_MARK in line for line in (tmp_path / "gate.log").read_text(encoding="utf-8").splitlines())
    finally:
        fixture_procs.reap(gate)
        assert not fixture_procs.tagged(gate), "临时门已整组回收"
