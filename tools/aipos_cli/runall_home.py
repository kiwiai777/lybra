"""AIPOS-F331 件① — 测试临时 HOME 的生命周期(建 / 删 / 回收被 SIGKILL 的上一轮)。

一句话: run-all 执行器(runall_discovery.run)与直接跑 pytest(isolate_test_session)共用这一份实现; 测试子进程的 TMPDIR / TMP / TEMP
都指到临时 HOME 下的专用目录(home_vars), 随本轮 HOME 一起删, 不再逐个文件往系统临时目录里留东西。

回收(reclaim_dead_homes)只碰能证明属于本执行器且所属进程已不在的目录: 名字前缀 + 本用户所有的真目录 + 目录内归属标记, 且标记里
记的 (设备, inode, 路径) 就是该目录本身(整份复制的标记不算)+ 同一主机 + 所属进程启动时刻指纹已对不上(判活唯一实现
loop_run_record.process_alive)+ 没有仍以该目录为隔离 HOME 的存活进程。任何一项判不出 = 不碰(本功能上线前留下的无标记目录同样不碰)。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

#: 临时 HOME 名字前缀(执行器一轮 / 直接跑 pytest 的一次会话)。
#: 取短名: 渲染类用例把临时目录路径多次写进有体积上限的章程(roles.schema charter_size_guard), 路径每长 1 个字符渲染物长几十字节;
#: 连同下面的 PYTEST_BASETEMP, 用例拿到的 tmp_path 前缀不长于 pytest 缺省的 /tmp/pytest-of-<用户>/pytest-<n>/。
RUNALL_HOME_PREFIX = "lyr-"
SESSION_HOME_PREFIX = "lyt-"
#: 归属标记文件名(建目录时写在临时 HOME 根; 删除时最后删, 删到一半被杀下一轮仍认得出)。
OWNER_MARKER = ".lybra-test-home-owner.json"
OWNER_KIND = "lybra-test-home"
#: 临时 HOME 下的专用临时目录名(取一个字母: Unix socket 路径上限约 108 字节, macOS 约 104, 给测试自己的路径留余地)。
TMP_SUBDIR = "t"
TMP_ENV_KEYS = ("TMPDIR", "TMP", "TEMP")
#: 专用临时目录下给 pytest 作 --basetemp 的目录名(pytest 开跑时自建; 已在则清空, 故只给本进程自己的临时 HOME 用)。
PYTEST_BASETEMP = "p"


def home_vars(home: str) -> dict[str, str]:
    """HOME 与临时目录环境变量(目录由 prepare_home 建; Python tempfile / Node os.tmpdir() / shell mktemp 都认)。"""
    return {"HOME": home, **{key: os.path.join(home, TMP_SUBDIR) for key in TMP_ENV_KEYS}}


def pytest_basetemp(home: Path | str) -> str:
    return os.path.join(str(home), TMP_SUBDIR, PYTEST_BASETEMP)


def prepare_home(home: Path | str) -> None:
    """建临时 HOME(已在则不动)及其专用临时目录。TMPDIR 指向不存在的目录时 tempfile 会悄悄退回 /tmp, 故须先建。"""
    os.makedirs(os.path.join(str(home), TMP_SUBDIR), mode=0o700, exist_ok=True)


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None  # 本平台没有该 /proc 项: 记 null, 判活改由进程指纹(ps lstart 绝对时刻)承担


def _pid_namespace() -> str | None:
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def _host_identity() -> dict[str, Any]:
    return {"host": socket.gethostname(), "boot": _read_text("/proc/sys/kernel/random/boot_id"), "pidns": _pid_namespace()}


def create_home(prefix: str) -> str:
    """新建一个带归属标记的临时 HOME, 返回路径。"""
    from tools.aipos_cli.loop_run_record import process_fingerprint

    home = tempfile.mkdtemp(prefix=prefix)
    try:
        st = os.lstat(home)
        marker = {"kind": OWNER_KIND, "path": os.path.realpath(home), "dev": st.st_dev, "ino": st.st_ino, "pid": os.getpid(),
                  "process": process_fingerprint(os.getpid()), **_host_identity()}
        (Path(home) / OWNER_MARKER).write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")
        prepare_home(home)
    except BaseException:
        shutil.rmtree(home)
        raise
    return home


def _unlock_dirs(root: Path) -> None:
    """测试留下的不可写 / 不可进目录补回属主权限(不跟随符号链接), 否则删不掉。"""
    for base, dirs, _files in os.walk(root, topdown=True, followlinks=False):
        for name in dirs:
            path = os.path.join(base, name)
            if not os.path.islink(path):
                os.chmod(path, stat.S_IRWXU)


def remove_home(home: Path | str) -> str | None:
    """删掉一个临时 HOME: 先删内容、最后删归属标记与目录本身。成功(含已不在)= None, 失败 = 原因原文(调用方出声)。"""
    root = Path(home)
    if not root.is_dir() or root.is_symlink():
        return None
    try:
        os.chmod(root, stat.S_IRWXU)
        _unlock_dirs(root)
        for child in sorted(root.iterdir(), key=lambda p: p.name == OWNER_MARKER):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)
        root.rmdir()
    except FileNotFoundError:
        return None if not root.exists() else f"{root}: 删除途中内容仍在变动"
    except OSError as exc:
        return f"{root}: {type(exc).__name__}: {exc}"
    return None


def _dead_owner(root: Path) -> bool:
    """目录是否「能证明属于本执行器且所属进程已不在」。判不出 = False。"""
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, process_alive
    from tools.aipos_cli.runall_discovery import ISOLATED_HOME_ENV, processes_with_env

    try:
        st = os.lstat(root)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return False
        marker = json.loads((root / OWNER_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(marker, dict) or marker.get("kind") != OWNER_KIND or not marker.get("process") or not isinstance(marker.get("pid"), int):
        return False
    if (marker.get("path"), marker.get("dev"), marker.get("ino")) != (os.path.realpath(root), st.st_dev, st.st_ino):
        return False  # 标记是从别处复制来的
    here = _host_identity()
    if marker.get("host") != here["host"]:
        return False
    if marker.get("boot") == here["boot"]:  # 重启过 = 所属进程必已不在; 同一次开机须在同一 pid 命名空间里判活
        if marker.get("pidns") != here["pidns"]:
            return False
        try:
            if process_alive(marker["pid"], marker["process"]):
                return False
        except LoopRunRecordError:
            return False
        prefix = f"{ISOLATED_HOME_ENV}={marker['path']}"
        if processes_with_env(prefix, prefix=True):
            return False  # 执行器已被杀, 但它拉起的测试进程还在用这个 HOME
    return True


def reclaim_dead_homes(warn: Callable[[str], None] | None = None) -> list[str]:
    """回收系统临时目录下被 SIGKILL 的上一轮留下的临时 HOME(判据 _dead_owner), 返回已删路径; 删不掉的出声, 不抛。"""
    say = warn or (lambda text: print(text, file=sys.stderr))
    removed: list[str] = []
    base = Path(tempfile.gettempdir())
    try:
        names = sorted(e.name for e in os.scandir(base) if e.name.startswith((RUNALL_HOME_PREFIX, SESSION_HOME_PREFIX)))
    except OSError as exc:
        say(f"[runall_home] 警告: 读不出临时目录 {base}: {exc}")
        return removed
    for name in names:
        root = base / name
        if not _dead_owner(root):
            continue
        error = remove_home(root)
        if error:
            say(f"[runall_home] 警告: 上一轮留下的临时 HOME 未能清理: {error}")
        else:
            removed.append(str(root))
    return removed
