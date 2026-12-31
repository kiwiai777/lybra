#!/usr/bin/env python3
"""AIPOS-F349: 更新运行中的服务时, 在目标主机上执行的那一半(纯标准库; 不 import 产品其他模块)。

一句话: 参数以正在运行的进程为准, 默认一项不变; 停旧进程之前把启动用和回退用的两份参数都核对完, 有未写明的变化就停下。

治理根一侧(tools/aipos_cli/service_release.py)把 release_helper.py 与本文件经 stdin 送来, 引导钉着两份合起来的 sha256, 在同一个命名空间里
依次执行, 所以计划哈希与文件摘要用的就是 release_helper 的那一份。请求 = stdin 下一行 JSON, 其余字节 = 上传的包; 回答 = stdout 一行 JSON。

op:
  svc_plan      读进程的命令行、环境变量、工作目录、用户与组、配置文件, 算出换包后的参数, 与项目自己的启动配方比对; 原值只写进本机的状态目录(0700)
  svc_stage     收下新包(只新建, 收完核 sha256)
  svc_apply     重新核对现状 → 停旧 → 起新 → 复核; 切换由独立会话里的子进程做, 连接断了也会走完, 进度写在状态目录
  svc_rollback  核对旧包、保存的参数与配置文件 → 停新 → 按原参数起旧 → 复核
  svc_verify    只读: 运行中的参数、业务检查、不许动的服务
  svc_where     只读: 现在用着哪些包和配置文件、单元下次会启动哪个包、是不是正在切换(AIPOS-F350, 给发布目录清单用)

回答里只有参数的名字和「变了 / 少了 / 多了」; 只有项目声明可以明文显示的几项带值。原值、日志和保存的配置只在状态目录里。
只支持 Linux 的 systemd 服务与直接启动的进程。不调 sudo; 只停声明认出的那一个进程。
"""
from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import hmac
import json
import os
import pwd
import re
import resource
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

if "plan_hash" not in globals():  # 目标主机上两份源码共用命名空间; 产品侧 import 时从原模块取
    from tools.aipos_cli.release_helper import _file_sha256, plan_hash

SERVICE_SCHEMA = "lybra-service-release-helper-v1"
STATE_DIRNAME = ".lybra-service"
DROPIN_NAME = "zz-lybra-release.conf"
CONFIG_SUFFIXES = (".yml", ".yaml", ".properties", ".conf", ".cfg", ".cnf", ".ini", ".json", ".xml", ".toml", ".env")
CONFIG_MAX_BYTES = 5 * 1024 * 1024
#: systemd 每次启动现给的变量, 不属于服务自己的参数
RUNTIME_ENV = frozenset("""INVOCATION_ID JOURNAL_STREAM SYSTEMD_EXEC_PID NOTIFY_SOCKET WATCHDOG_PID WATCHDOG_USEC LISTEN_PID LISTEN_FDS
LISTEN_FDNAMES LISTEN_PIDFDID MAINPID MAINPIDFDID MANAGERPID MANAGERPIDFDID MEMORY_PRESSURE_WATCH MEMORY_PRESSURE_WRITE CREDENTIALS_DIRECTORY
RUNTIME_DIRECTORY STATE_DIRECTORY CACHE_DIRECTORY LOGS_DIRECTORY CONFIGURATION_DIRECTORY FDSTORE""".split())
ACCOUNT_ENV = ("HOME", "USER", "LOGNAME", "SHELL")
#: 项目配方由脚本打印时 shell 自己带进去的变量
SHELL_ENV = frozenset(("_", "SHLVL", "PWD", "OLDPWD"))
LIMITS = {name[7:].lower(): getattr(resource, name) for name in ("RLIMIT_NOFILE", "RLIMIT_NPROC", "RLIMIT_CORE", "RLIMIT_STACK", "RLIMIT_MEMLOCK")
          if hasattr(resource, name)}
#: 主进程就是启动命令本身的 systemd 服务类型
UNIT_TYPES = frozenset("simple exec notify notify-reload".split())
CLOCK_SLACK = 2.0
SETTLE_SECONDS = 3.0
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: EnvironmentFile 的一项: 双引号(只有 " \\ ` $ 可转义, 可跨行)/ 单引号 / 不加引号
_ENV_LINE = re.compile(r"""^[ \t]*([A-Za-z_]\w*)[ \t]*=[ \t]*(?:"((?:[^"\\]|\\.)*)"[ \t]*$|'([^']*)'[ \t]*$|([^\n]*)$)""", re.M | re.S)
_PLAIN_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


class Refused(Exception):
    """停在切换之前(服务没动过)。kind: params = 参数会变 / state = 现状与预演不符 / basis = 回退依据不可靠 / unsupported / request。"""

    def __init__(self, kind: str, *problems: dict[str, Any]) -> None:
        super().__init__(kind)
        self.kind = kind
        self.problems = list(problems)


def _p(code: str, **values: Any) -> dict[str, Any]:
    return {"code": code, **values}


# ---------------------------------------------------------------------------
# 状态目录: 0700, 文件 0600
# ---------------------------------------------------------------------------

def _dump(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _put(path: str, data: bytes) -> None:
    tmp = "%s.tmp-%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _open_dir(path: str) -> None:
    """建一个别的用户也能进的目录(本进程的 umask 是 077); 已存在 = 不动。"""
    if not os.path.isdir(path):
        os.mkdir(path)
        os.chmod(path, 0o755)


def _read_json(path: str) -> Any:
    try:
        with open(path, "rb") as handle:
            return json.loads(handle.read().decode("ascii"))
    except (OSError, ValueError):
        return None


def _seal(state_dir: str, value: bytes) -> str:
    """加盐摘要: 盐只在本机状态目录, 拿到记录的人猜不出原值。"""
    try:
        with open(os.path.join(state_dir, "salt"), "rb") as handle:
            salt = handle.read()
    except OSError:
        salt = b""
    if len(salt) < 16:
        raise Refused("basis", _p("saved_missing", path=state_dir))
    return hmac.new(salt, value, hashlib.sha256).hexdigest()


def _saved(plan: dict[str, Any], side: str) -> dict[str, Any]:
    """保存的一份参数(before = 更新前, after = 更新后); 缺失或与计划里的摘要不符 = 拒。"""
    path = os.path.join(plan["state_dir"], side + ".json")
    value = _read_json(path)
    if value is None:
        raise Refused("basis", _p("saved_missing", path=path))
    if _seal(plan["state_dir"], _dump(value)) != plan["params"][side]:
        raise Refused("basis", _p("saved_altered", path=path))
    return value


# ---------------------------------------------------------------------------
# 读进程
# ---------------------------------------------------------------------------

def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _raw(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _slurp(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _stat(pid: int) -> dict[str, int] | None:
    """{ppid, start}; 进程不在或已是僵尸 = None。"""
    try:
        fields = _slurp("/proc/%d/stat" % pid).rsplit(b")", 1)[1].split()
    except (OSError, IndexError):
        return None
    if fields[0] in (b"Z", b"X"):
        return None
    return {"ppid": int(fields[1]), "start": int(fields[19])}


def _started_at(start: int) -> float:
    boot = next(int(line.split()[1]) for line in _slurp("/proc/stat").splitlines() if line.startswith(b"btime"))
    return boot + start / float(os.sysconf("SC_CLK_TCK"))


def _argv_of(pid: int) -> list[str]:
    try:
        raw = _slurp("/proc/%d/cmdline" % pid)
    except OSError:
        return []
    return [_text(part) for part in (raw[:-1] if raw.endswith(b"\0") else raw).split(b"\0")] if raw else []


def _stream_target(pid: int, fd: int) -> str | None:
    try:
        path = os.readlink("/proc/%d/fd/%d" % (pid, fd))
    except OSError:
        return None
    return path if path == "/dev/null" or path.startswith("/") and os.path.isfile(path) else None


def _snapshot(pid: int, *, managed: bool = False) -> dict[str, Any] | None:
    """一个进程的全部启动参数(字节原样)。进程不在 = None; 看不全 = 拒, 不猜。managed = systemd 单元(它可以有自己的挂载视图)。"""
    stat = _stat(pid)
    if stat is None:
        return None
    base = "/proc/%d/" % pid
    try:
        argv, env_raw = _argv_of(pid), _slurp(base + "environ")
        cwd, exe = os.readlink(base + "cwd"), os.readlink(base + "exe")
        status = dict(line.split(":", 1) for line in _text(_slurp(base + "status")).splitlines() if ":" in line)
        container = any(os.stat(base + "ns/" + ns).st_ino != os.stat("/proc/self/ns/" + ns).st_ino for ns in (("pid",) if managed else ("pid", "mnt")))
    except PermissionError:
        raise Refused("unsupported", _p("not_readable", pid=pid))
    except OSError:
        return None
    if container:
        raise Refused("unsupported", _p("in_container", pid=pid))
    env = [_text(part) for part in env_raw.split(b"\0") if part]
    if not argv or any("=" not in entry for entry in env):
        raise Refused("unsupported", _p("params_rewritten", pid=pid))
    if cwd.endswith(" (deleted)"):
        raise Refused("basis", _p("cwd_missing"))
    replaced = exe.endswith(" (deleted)")
    exe = exe[:-len(" (deleted)")] if replaced else exe
    first = argv[0]
    limits = {}
    for name, const in LIMITS.items():
        try:
            limits[name] = list(resource.prlimit(pid, const))
        except (OSError, ValueError):
            pass
    return {"argv": argv, "env": env, "cwd": cwd, "uid": [int(v) for v in status["Uid"].split()[:3]], "gid": [int(v) for v in status["Gid"].split()[:3]],
            "groups": sorted(int(v) for v in status.get("Groups", "").split()), "umask": status.get("Umask", "").strip(), "limits": limits,
            # 能认出是同一个程序时, 用原来写法的路径启动(系统升级后仍有效), 否则用解析后的
            "exe": first if first.startswith("/") and os.path.realpath(first) == exe else exe,
            "exe_replaced": replaced, "stdout": _stream_target(pid, 1), "stderr": _stream_target(pid, 2)}


def _systemctl(run: dict[str, Any], *argv: str, timeout: float = 30) -> subprocess.CompletedProcess:
    command = ["systemctl"] + (["--user"] if run.get("scope") == "user" else []) + list(argv)
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess(command, 124, b"", b"")


def _unit(run: dict[str, Any]) -> dict[str, list[str]]:
    """`systemctl show` 的几项(同名多行都留)。"""
    names = "LoadState,ActiveState,MainPID,Type,ExecStart,Environment,EnvironmentFiles,WorkingDirectory,User,Group,DynamicUser,RequiredBy,BoundBy,ConsistsOf," \
            "UnsetEnvironment,UMask"
    done = _systemctl(run, "show", run["unit"], "--no-pager", "--property=" + names)
    out: dict[str, list[str]] = {}
    for line in _text(done.stdout).splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out.setdefault(key, []).append(value)
    if done.returncode != 0 or out.get("LoadState") != ["loaded"]:
        raise Refused("unsupported", _p("unit_missing", unit=run["unit"]))
    return out


def _can_start_as(params: dict[str, Any]) -> bool:
    """当前账号能不能原样起出同样的用户、组与资源上限(root 都可以)。"""
    if os.geteuid() == 0:
        return True
    return (params["uid"] == list(os.getresuid()) and params["gid"] == list(os.getresgid()) and params["groups"] == sorted(os.getgroups())
            and all(_within(value[1], resource.getrlimit(LIMITS[name])[1]) for name, value in params["limits"].items()))


def _start_problems(params: dict[str, Any]) -> list[dict[str, Any]]:
    """停服务之前先确认: 启动用的程序和工作目录都还在。"""
    out = [] if os.path.isfile(params["exe"]) and os.access(params["exe"], os.X_OK) else [_p("program_missing", path=params["exe"])]
    return out + ([] if os.path.isdir(params["cwd"]) else [_p("cwd_missing")])


def _within(value: int, ceiling: int) -> bool:
    return ceiling == resource.RLIM_INFINITY or value != resource.RLIM_INFINITY and value <= ceiling


def _carries(argv: list[str], wanted: list[str]) -> bool:
    return all(any(want in token for token in argv) for want in wanted)


def _find(run: dict[str, Any]) -> dict[str, int] | None:
    """按声明认出那一个进程 → {pid, start}; 没在运行 = None; 认出不止一个 = 拒。"""
    if run["manager"] == "systemd":
        pid = int((_unit(run).get("MainPID") or ["0"])[0] or 0)
        stat = _stat(pid) if pid else None
        return {"pid": pid, "start": stat["start"]} if stat else None
    own, walk = set(), os.getpid()
    while walk > 1 and walk not in own:
        own.add(walk)
        walk = (_stat(walk) or {"ppid": 0})["ppid"]
    found: dict[int, dict[str, int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) in own:
            continue
        pid = int(name)
        argv = _argv_of(pid)
        if not argv or not _carries(argv, run["args"]):
            continue
        try:
            exe = os.path.basename(os.readlink("/proc/%d/exe" % pid).replace(" (deleted)", ""))
        except OSError:
            exe = os.path.basename(argv[0])
        stat = _stat(pid)
        if stat and (not run.get("exe") or run["exe"] in (exe, os.path.basename(argv[0]))):
            found[pid] = {"pid": pid, **stat}
    roots = [item for item in found.values() if item["ppid"] not in found]  # 主进程带同名子进程 = 只认主进程
    if len(roots) > 1:
        raise Refused("unsupported", _p("service_ambiguous", pids=", ".join(str(r["pid"]) for r in sorted(roots, key=lambda r: r["pid"]))))
    return {"pid": roots[0]["pid"], "start": roots[0]["start"]} if roots else None


# ---------------------------------------------------------------------------
# 参数的名字、比对与改动
# ---------------------------------------------------------------------------

def _arg_name(token: str) -> str:
    """命令行一项可以说出来的名字; 说不准就只说「没有名字的参数」, 不冒险带出值。"""
    if token.startswith("-"):
        name, sep, _value = token.partition("=")
        if _PLAIN_NAME.match(name) and (sep or name.startswith("--") or name == "-jar"):
            return name
        if _PLAIN_NAME.match(name):
            return name[:2] + "…"
    return ""


def _pairs(params: dict[str, Any], kind: str) -> list[tuple[str, str]]:
    if kind == "env":
        return [tuple(entry.split("=", 1)) for entry in params["env"]]  # type: ignore[misc]
    return [(_arg_name(token), token) for token in params["argv"]]


def _shown(kind: str, values: list[str], name: str, visible: list[str]) -> str | None:
    if name not in visible:
        return None
    return ", ".join(v if kind == "env" else v[len(name) + 1:] or v for v in values)


def _group_diff(kind: str, want: list[tuple[str, str]], got: list[tuple[str, str]], visible: list[str], ordered: bool) -> list[dict[str, Any]]:
    out = []
    names = list(dict.fromkeys([n for n, _v in want] + [n for n, _v in got]))
    for name in names:
        before, after = [v for n, v in want if n == name], [v for n, v in got if n == name]
        if before == after:
            continue
        change = ("missing" if len(after) < len(before) else "extra" if not before else "repeated" if len(after) > len(before) else "changed")
        item = _p("param_" + change, kind=kind, name=name if _PLAIN_NAME.match(name) or name.endswith("…") else "")
        for key, values in (("before", before), ("after", after)):
            shown = _shown(kind, values, name, visible)
            if shown is not None and values:
                item[key] = shown
        out.append(item)
    if not out and ordered and want != got:
        out.append(_p("param_order", kind=kind, name=""))
    return out


def _diff(want: dict[str, Any], got: dict[str, Any], visible: list[str], *, managed: bool = False) -> list[dict[str, Any]]:
    """逐项比两份参数。managed = 由 systemd 启动: 每次现给的变量不比, 环境变量不论顺序。"""
    env = [[pair for pair in _pairs(side, "env") if not managed or pair[0] not in RUNTIME_ENV] for side in (want, got)]
    out = _group_diff("arg", _pairs(want, "arg"), _pairs(got, "arg"), visible, True) + _group_diff("env", env[0], env[1], visible, not managed)
    if os.path.realpath(want["exe"]) != os.path.realpath(got["exe"]):
        out.append(_p("param_changed", kind="exe", name=""))
    for key in ("cwd", "uid", "gid", "groups", "umask") + (() if managed else ("limits",)):
        if want[key] != got[key]:
            out.append(_p("param_changed", kind=key, name=""))
    return out


def _package(params: dict[str, Any], pattern: str) -> dict[str, Any]:
    """命令行里正在用的包: {path 绝对路径, real 解析后, spelled 命令行里的写法}。"""
    found: dict[str, dict[str, Any]] = {}
    for token in params["argv"]:
        for piece in (token, token.partition("=")[2]):
            if piece and fnmatch.fnmatchcase(os.path.basename(piece), pattern):
                path = os.path.normpath(os.path.join(params["cwd"], piece))
                entry = found.setdefault(os.path.realpath(path), {"path": path, "real": os.path.realpath(path), "spelled": []})
                entry["spelled"].append(piece)
    if len(found) != 1:
        raise Refused("unsupported", _p("package_not_found" if not found else "package_ambiguous", pattern=pattern, count=len(found)))
    return next(iter(found.values()))


def _with_package(params: dict[str, Any], old: dict[str, Any], new_path: str) -> dict[str, Any]:
    """把旧包路径逐处换成新包路径, 别的一个字节不动。"""
    pattern = re.compile(r"(?<![\w./-])" + re.escape(old["path"]) + r"(?![\w./-])")

    def swap(text: str) -> str:
        head, sep, tail = text.partition("=")
        if text in old["spelled"]:
            return new_path
        if sep and tail in old["spelled"]:
            return head + sep + new_path
        return pattern.sub(lambda _m: new_path, text)

    out = dict(params, argv=[swap(t) for t in params["argv"]], env=[pattern.sub(lambda _m: new_path, e) for e in params["env"]])
    if os.path.realpath(params["exe"]) == old["real"]:
        out["exe"] = new_path
    return out


def _with_changes(params: dict[str, Any], changes: list[dict[str, Any]], package: str, visible: list[str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """逐项执行写明的改动。一项对不上唯一的位置 = 拒。返回 (参数, 可公开的改动清单)。"""
    argv, env, shown = list(params["argv"]), list(params["env"]), []
    for change in changes:
        kind, name, value = change["kind"], change["name"], change.get("value")
        items = argv if kind == "arg" else env
        keyed = value is not None or any(item.startswith(name + "=") for item in items)
        label = (_arg_name(name + "=" if keyed else name) if kind == "arg" else name) or "…"
        hits = [i for i, item in enumerate(items) if item == name and kind == "arg" or item.startswith(name + "=")]
        if len(hits) > 1:
            raise Refused("params", _p("change_ambiguous", kind=kind, name=label, count=len(hits)))
        spread = bool(hits) and items[hits[0]] == name and hits[0] + 1 < len(items) and not items[hits[0] + 1].startswith("-") and items[hits[0] + 1] != package
        old = None if not hits else items[hits[0] + 1] if spread else items[hits[0]][len(name) + 1:]
        if change["action"] == "unset":
            if not hits:
                raise Refused("params", _p("change_absent", kind=kind, name=label))
            if spread:
                raise Refused("params", _p("change_spread", kind=kind, name=label))
            del items[hits[0]]
        elif kind == "arg" and value is None:
            if hits:
                raise Refused("params", _p("change_noop", kind=kind, name=label))
            items.insert(_insert_at(items, name, package), name)
        elif hits and old == value:
            raise Refused("params", _p("change_noop", kind=kind, name=label))
        elif spread:
            items[hits[0] + 1] = value
        elif hits:
            items[hits[0]] = name + "=" + value
        else:
            items.insert(_insert_at(items, name, package) if kind == "arg" else len(items), name + "=" + value)
        row = {"kind": kind, "name": label, "action": "remove" if change["action"] == "unset" else "change" if hits else "add"}
        if name in visible:
            row.update({k: v for k, v in (("before", old), ("after", value if change["action"] != "unset" else None)) if v is not None})
        shown.append(row)
    return dict(params, argv=argv, env=env), shown


def _insert_at(argv: list[str], name: str, package: str) -> int:
    """新增的 -D / -X 放在包之前(给运行时的), 其余放最后(给程序的)。"""
    if not name.startswith(("-D", "-X")):
        return len(argv)
    if "-jar" in argv:
        return argv.index("-jar")
    return argv.index(package) if package in argv[1:] else 1


# ---------------------------------------------------------------------------
# 配置文件
# ---------------------------------------------------------------------------

def _configs(params: dict[str, Any], declared: list[str], package: str) -> list[dict[str, Any]]:
    """声明的配置文件 + 参数里指到的配置文件: [{path, name}]; name = 对外说法(声明的说路径, 指到的说是哪个参数)。"""
    out = {path: {"path": path, "name": path, "kind": "path"} for path in declared}
    for kind in ("arg", "env"):
        for name, item in _pairs(params, kind):
            for piece in (item if kind == "env" else item.partition("=")[2] or item).split(","):
                piece = re.sub(r"^(optional:)?(file:(//)?)?", "", piece)
                if not piece.lower().endswith(CONFIG_SUFFIXES) and not os.path.basename(piece).startswith(".env"):
                    continue
                path = os.path.normpath(os.path.join(params["cwd"], piece))
                if path not in out and path != package and os.path.isfile(path):
                    out[path] = {"path": path, "name": name or path, "kind": kind if name else "path"}
    return list(out.values())


def _config_bytes(path: str) -> bytes:
    try:
        if os.path.getsize(path) > CONFIG_MAX_BYTES:
            raise Refused("unsupported", _p("config_too_big", name=path))
        return _slurp(path)
    except FileNotFoundError:
        return b"\0missing"
    except OSError:
        raise Refused("unsupported", _p("config_unreadable", name=path))


def _config_drift(plan: dict[str, Any], state_dir: str) -> list[dict[str, Any]]:
    """计划里每个配置文件的现在内容是否仍是预演时那份。"""
    paths = _read_json(os.path.join(state_dir, "configs.json"))
    if paths is None or len(paths) != len(plan["config_files"]):
        raise Refused("basis", _p("saved_missing", path=os.path.join(state_dir, "configs.json")))
    return [_p("config_changed", kind=item["kind"], name=item["name"]) for path, item in zip(paths, plan["config_files"])
            if _seal(state_dir, _config_bytes(path)) != item["seal"]]


# ---------------------------------------------------------------------------
# systemd: 本次启动用的附加配置
# ---------------------------------------------------------------------------

def _quote(text: str) -> str:
    out = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$").replace("\n", "\\n").replace("\t", "\\t")
    return '"%s"' % out


def _squeeze(text: str) -> str:
    """`systemctl show` 各版本给命令行加引号的写法不同, 去掉引号、转义与空白再比。"""
    return re.sub(r"[\s\"'\\]", "", text)


def _dropin_dir(run: dict[str, Any]) -> str:
    base = ("/etc/systemd/system" if run.get("scope") != "user" else
            os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "systemd/user"))
    return os.path.join(base, run["unit"] + ".d")


def _env_file(path: str) -> dict[str, str]:
    """读 EnvironmentFile(只为知道服务定义现在会给出什么); 读不懂的行跳过——最多多固定一项, 不会漏。"""
    try:
        text = _text(_slurp(path))
    except OSError:
        return {}
    return {m.group(1): re.sub(r'\\(["\\`$])', r"\1", m.group(2)) if m.group(2) is not None else m.group(3) if m.group(3) is not None else m.group(4).strip()
            for m in _ENV_LINE.finditer(text)}


def _defined_env(run: dict[str, Any], unit: dict[str, list[str]], params: dict[str, Any], own_root: str | None) -> dict[str, str]:
    """按服务定义重启会得到的环境变量。own_root 给定 = 不算本工具以前固定的那份。"""
    out: dict[str, str] = {}
    for line in _text(_systemctl(run, "show-environment").stdout).splitlines():
        name, sep, value = line.partition("=")
        if sep:
            out[name] = value
    for line in unit.get("Environment", []):
        try:
            out.update(entry.split("=", 1) for entry in shlex.split(line) if "=" in entry)
        except ValueError:
            pass
    for line in unit.get("EnvironmentFiles", []):
        path = line.rsplit(" (ignore_errors=", 1)[0]
        if path and not (own_root and path.startswith(own_root + "/")):
            out.update(_env_file(path))
    if own_root is None:
        for name in " ".join(unit.get("UnsetEnvironment", [])).split():
            out.pop(name, None)
    actual = dict(_pairs(params, "env"))
    out.update({name: actual[name] for name in ACCOUNT_ENV if name in actual and name not in out})
    return {k: v for k, v in out.items() if k not in RUNTIME_ENV}


def _account(unit: dict[str, list[str]], run: dict[str, Any]) -> int:
    name = (unit.get("User") or [""])[0]
    if not name:
        return os.geteuid() if run.get("scope") == "user" else 0
    try:
        return int(name) if name.isdigit() else pwd.getpwnam(name).pw_uid
    except KeyError:
        return -1


def _unit_text(run: dict[str, Any], unit: dict[str, list[str]], params: dict[str, Any], env_path: str, own_root: str) -> tuple[str, str, list[str]]:
    """让 systemd 按 params 启动的附加配置: 命令行写死; 服务定义给不出同样值的环境变量另固定(0600 文件)。返回 (配置, 环境文件, 固定的名字)。"""
    defined = _defined_env(run, unit, params, own_root)
    want = {k: v for k, v in _pairs(params, "env") if k not in RUNTIME_ENV}
    pinned = {k: v for k, v in want.items() if defined.get(k) != v}
    for text in params["argv"] + ["%s=%s" % pair for pair in pinned.items()]:
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise Refused("unsupported", _p("not_utf8"))
    bad = [name for name in pinned if not _ENV_NAME.match(name)]
    if bad:
        raise Refused("unsupported", _p("env_name", count=len(bad)))
    env = "".join('%s="%s"\n' % (k, re.sub(r'(["\\`$])', r"\\\1", v)) for k, v in pinned.items())
    command = " ".join([_quote("@" + params["exe"]).replace("$$", "$")] + [_quote(token) for token in params["argv"]])
    gone = sorted(set(defined) - set(want))
    lines = ["# Written by `lybra release`; it keeps this service on the parameters recorded for the release.", "[Service]", "ExecStart=",
             "ExecStart=" + command, "WorkingDirectory=" + params["cwd"].replace("%", "%%"), "EnvironmentFile=" + env_path.replace("%", "%%")]
    lines += ["UnsetEnvironment=" + " ".join(gone)] if gone else []
    return "\n".join(lines) + "\n", env, sorted(set(pinned) - set(ACCOUNT_ENV))


def _install_unit(ctx: "Context", side: str) -> None:
    """装上某一份参数对应的附加配置, 并读回 systemd 实际会用的内容核对。不符 = 拒(调用方恢复原样)。"""
    run, params = ctx.run, ctx.saved(side)
    unit = _unit(run)
    env_path = os.path.join(ctx.state_dir, side + ".env")
    conf, env, _pinned = _unit_text(run, unit, params, env_path, ctx.state_root)
    _put(env_path, _raw(env))
    folder = _dropin_dir(run)
    _open_dir(folder)
    _put(os.path.join(folder, DROPIN_NAME), _raw(conf))
    _systemctl(run, "daemon-reload", timeout=60)
    unit = _unit(run)
    problems = []
    shown = unit.get("ExecStart", [])
    command = re.search(r"argv\[\]=(.*?) ; ignore_errors=", shown[0]) if len(shown) == 1 else None
    if not command or _squeeze(command.group(1)) != _squeeze(" ".join(params["argv"]).replace("$", "$$")):
        problems.append(_p("unit_overridden", kind="arg", name=""))
    got = _defined_env(run, unit, params, None)
    want = [pair for pair in _pairs(params, "env") if pair[0] not in RUNTIME_ENV]
    problems += _group_diff("env", want, list(got.items()), ctx.visible, False)
    if _account(unit, run) != params["uid"][1]:
        problems.append(_p("param_changed", kind="uid", name=""))
    if unit.get("UMask") and params["umask"] and int(unit["UMask"][0], 8) != int(params["umask"], 8):
        problems.append(_p("param_changed", kind="umask", name=""))
    if problems:
        raise Refused("params", *problems)


def _restore_unit(ctx: "Context", content: bytes | None) -> None:
    path = os.path.join(_dropin_dir(ctx.run), DROPIN_NAME)
    if content is None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    else:
        _put(path, content)
    _systemctl(ctx.run, "daemon-reload", timeout=60)


# ---------------------------------------------------------------------------
# 起停
# ---------------------------------------------------------------------------

class _EnvPairs:
    """按原顺序(含重复名)把环境变量交给 execve。"""

    def __init__(self, entries: list[str]) -> None:
        self._items = [entry.split("=", 1) for entry in entries]

    def __getitem__(self, key: Any) -> Any:
        return next(_raw(v) for k, v in self._items if _raw(k) == key)

    def __len__(self) -> int:
        return len(self._items)

    def keys(self) -> list[bytes]:
        return [_raw(k) for k, _v in self._items]

    def values(self) -> list[bytes]:
        return [_raw(v) for _k, v in self._items]


def _spawn(params: dict[str, Any], log_path: str) -> int:
    """按保存的参数起一个独立会话的进程, 返回进程号; 起不来 = OSError。"""
    report_r, report_w = os.pipe()
    pid = os.fork()
    if pid:
        os.close(report_w)
        with os.fdopen(report_r, "rb") as handle:
            failed = handle.read()
        if failed:
            os.waitpid(pid, 0)
            raise OSError(int(failed), os.strerror(int(failed)))
        return pid
    try:  # 子进程: 只 exec 或退出
        os.setsid()
        for number in (signal.SIGPIPE, signal.SIGXFSZ, signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_DFL)  # Python 忽略的信号会被子程序继承
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        for number, target in ((1, params.get("stdout")), (2, params.get("stderr"))):
            os.dup2(os.open(target or log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), number)
        for name, value in params["limits"].items():
            if list(resource.getrlimit(LIMITS[name])) != value:
                resource.setrlimit(LIMITS[name], tuple(value))
        os.chdir(_raw(params["cwd"]))
        if sorted(os.getgroups()) != params["groups"]:
            os.setgroups(params["groups"])
        if list(os.getresgid()) != params["gid"]:
            os.setresgid(*params["gid"])
        if list(os.getresuid()) != params["uid"]:
            os.setresuid(*params["uid"])
        os.umask(int(params["umask"] or "022", 8))
        os.execve(_raw(params["exe"]), [_raw(t) for t in params["argv"]], _EnvPairs(params["env"]))  # type: ignore[arg-type]
    except OSError as exc:
        os.write(report_w, str(exc.errno or 5).encode("ascii"))
    except BaseException:
        os.write(report_w, b"5")
    finally:
        os._exit(127)
    return 0


def _reap() -> None:
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


def _stop(ctx: "Context", proc: dict[str, int] | None) -> bool:
    """停下认出的那个进程(systemd 单元一律经 stop, 免得它自己反复拉起)。到时限没退出 = False, 不强杀。"""
    if ctx.managed:
        _systemctl(ctx.run, "stop", ctx.run["unit"], timeout=ctx.stop_seconds + 15)
    if proc is None:
        return True
    if not ctx.managed and (_stat(proc["pid"]) or {}).get("start") == proc["start"]:
        os.kill(proc["pid"], signal.SIGTERM)
    deadline = time.monotonic() + ctx.stop_seconds
    while True:
        _reap()
        if (_stat(proc["pid"]) or {}).get("start") != proc["start"]:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)


# ---------------------------------------------------------------------------
# 业务检查与不许动的服务
# ---------------------------------------------------------------------------

def _check(spec: dict[str, Any]) -> dict[str, Any]:
    """一条只读检查 → {id, ok, why, got}; 不带回内容(可能含敏感数据)。"""
    seconds, want = float(spec.get("timeout_seconds") or 10), str(spec.get("contains") or "")
    try:
        if "url" in spec:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(spec["url"], timeout=seconds) as answer:
                    got, body = answer.status, answer.read(CONFIG_MAX_BYTES)
            except urllib.error.HTTPError as exc:
                got, body = exc.code, exc.read(CONFIG_MAX_BYTES)
            wanted, why = int(spec.get("status") or 200), "status"
        else:
            done = subprocess.run(spec["command"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=seconds, cwd="/")
            got, body, wanted, why = done.returncode, done.stdout, 0, "exit"
    except subprocess.TimeoutExpired:
        return {"id": spec["id"], "ok": False, "why": "timeout", "got": seconds}
    except (OSError, ValueError):
        return {"id": spec["id"], "ok": False, "why": "unreachable", "got": None}
    if got != wanted:
        return {"id": spec["id"], "ok": False, "why": why, "got": got}
    ok = _raw(want) in body
    return {"id": spec["id"], "ok": ok, "why": None if ok else "contains", "got": None}


def _kept(service: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": item["id"], **(_find(item) or {"pid": None, "start": None})} for item in service["keep_running"]]


def _kept_drift(service: dict[str, Any], before: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now = {item["id"]: item for item in _kept(service)}
    return [_p("kept_changed", name=old["id"], pid=old["pid"], now=now[old["id"]]["pid"] or "-") for old in before
            if old["pid"] and old["id"] in now and now[old["id"]] != old]


# ---------------------------------------------------------------------------
# 一次更新
# ---------------------------------------------------------------------------

class Context:
    def __init__(self, req: dict[str, Any]) -> None:
        self.plan, self.service = req["plan"], req["service"]
        if plan_hash(self.plan) != req.get("plan_hash"):
            raise Refused("request", _p("plan_altered"))
        self.hash = req["plan_hash"]
        self.run, self.visible = self.service["run"], self.service["visible"]
        self.managed = self.run["manager"] == "systemd"
        self.state_dir = self.plan["state_dir"]
        self.state_root = os.path.dirname(self.state_dir)
        self.stop_seconds, self.ready_seconds = float(self.service["stop_seconds"]), float(self.service["ready_seconds"])
        self._saved: dict[str, dict[str, Any]] = {}

    def saved(self, side: str) -> dict[str, Any]:
        if side not in self._saved:
            self._saved[side] = _saved(self.plan, side)
        return self._saved[side]

    def journal(self, name: str) -> str:
        return os.path.join(self.state_dir, name + "-journal.json")

    def now_running(self) -> tuple[str, dict[str, int] | None, list[dict[str, Any]]]:
        """现在跑的是哪一份: new / previous / none / other(附与新参数的差异)。"""
        proc = _find(self.run)
        params = _snapshot(proc["pid"], managed=self.managed) if proc else None
        if params is None:
            return "none", None, []
        problems = _diff(self.saved("after"), params, self.visible, managed=self.managed)
        if not problems:
            return "new", proc, []
        return ("previous" if not _diff(self.saved("before"), params, self.visible, managed=self.managed) else "other"), proc, problems


def _package_problem(path: str, sha256: str, code: str) -> list[dict[str, Any]]:
    real = os.path.realpath(path)
    try:
        return [] if _file_sha256(real) == sha256 else [_p(code + "_altered", path=path)]
    except OSError:
        return [_p(code + "_missing", path=path)]


def _may_read(path: str, params: dict[str, Any], need_exec: bool) -> bool:
    """服务的运行用户能不能读到这个文件(逐级看目录权限)。"""
    uid, groups = params["uid"][1], set(params["groups"]) | {params["gid"][1]}
    if uid == 0:
        return True

    def allowed(target: str, bits: int) -> bool:
        info = os.stat(target)
        shift = 6 if info.st_uid == uid else 3 if info.st_gid in groups else 0
        return (info.st_mode >> shift) & bits == bits

    folder = os.path.dirname(path)
    while allowed(folder, 1):
        if folder == "/":
            return allowed(path, 5 if need_exec else 4)
        folder = os.path.dirname(folder)
    return False


def _lock(state_root: str) -> int:
    fd = os.open(os.path.join(state_root, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Refused("state", _p("busy"))
    return fd


def _busy(state_root: str) -> bool:
    try:
        os.close(_lock(state_root))
    except Refused:
        return True
    return False


def _recipe_problems(service: dict[str, Any], after: dict[str, Any], old: dict[str, Any], new_path: str) -> list[dict[str, Any]]:
    """项目自己的启动配方(声明的只读命令打印 {argv, env?})与本次将用的参数逐项比; 这正是「脚本默认值改掉开关」的那一处。"""
    if not service.get("start_recipe"):
        return []
    try:
        done = subprocess.run(service["start_recipe"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, cwd="/")
        recipe = json.loads(_text(done.stdout)) if done.returncode == 0 else None
        argv = [str(token) for token in recipe["argv"]]
        env = None if recipe.get("env") is None else {str(k): str(v) for k, v in recipe["env"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return [_p("recipe_failed")]
    spelled = {p for t in argv for p in (t, t.partition("=")[2]) if p and fnmatch.fnmatchcase(os.path.basename(p), service["package"])}
    as_new = _with_package({"argv": argv, "env": [], "exe": ""}, dict(old, spelled=list(spelled)), new_path)
    out = _group_diff("arg", _pairs(after, "arg"), _pairs(as_new, "arg"), service["visible"], True)
    if env is not None:
        want, got = ([pair for pair in pairs if pair[0] not in SHELL_ENV | RUNTIME_ENV] for pairs in (_pairs(after, "env"), list(env.items())))
        out += _group_diff("env", want, got, service["visible"], False)
    return out + ([_p("recipe_differs")] if out else [])


def _svc_plan(req: dict[str, Any], _stream: Any) -> dict[str, Any]:
    service, state_dir = req["service"], req["state_dir"]
    run, visible, accepted = service["run"], service["visible"], set(req["accept"])
    root = service["release_root"]
    if not (os.path.isdir(root) and os.access(root, os.W_OK | os.X_OK)):
        raise Refused("unsupported", _p("root_unusable", path=root))
    proc = _find(run)
    before = _snapshot(proc["pid"], managed=run["manager"] == "systemd") if proc else None
    if proc is None or before is None:
        raise Refused("state", _p("not_running"))
    if run["manager"] == "process" and not _can_start_as(before):
        raise Refused("unsupported", _p("cannot_start_as", uid=before["uid"][1]))
    notes: list[dict[str, Any]] = []
    old = _package(before, service["package"])
    if not os.path.isfile(old["real"]):
        raise Refused("basis", _p("old_package_missing", path=old["path"]))
    began = _started_at(proc["start"]) + CLOCK_SLACK
    if before["exe_replaced"]:
        notes.append(_p("program_replaced", path=before["exe"]))
    package = req.get("package") or {"source": "same", "path": old["path"]}
    if package["source"] == "host" and not (os.path.isfile(package["path"]) and os.path.realpath(package["path"]).startswith(os.path.realpath(root) + "/")):
        raise Refused("unsupported", _p("host_package", path=package["path"], root=root))
    after = _with_package(before, old, package["path"])
    after, changes = _with_changes(after, req["changes"], package["path"], visible)
    if after == before:
        raise Refused("request", _p("nothing_to_do"))
    if run["manager"] == "process" and not (_carries(after["argv"], run["args"]) and (
            not run.get("exe") or run["exe"] in (os.path.basename(os.path.realpath(after["exe"])), os.path.basename(after["argv"][0])))):
        raise Refused("unsupported", _p("lost_after_update"))  # 认不出新进程 = 之后的核对和退回都会以为它没在跑
    problems = _recipe_problems(service, after, old, package["path"])
    configs = _configs(after, service["config_files"], package["path"])
    for item in configs:
        if os.path.exists(item["path"]) and os.stat(item["path"]).st_mtime > began:
            if accepted & {item["path"], item["name"]}:
                changes.append({"kind": "config", "name": item["name"], "action": "content"})
            else:
                problems.append(_p("config_since_start", kind=item["kind"], name=item["name"]))
        elif not os.path.exists(item["path"]):
            notes.append(_p("config_absent", name=item["name"]))
    if os.stat(old["real"]).st_mtime > began and old["path"] not in accepted:
        problems.append(_p("old_package_since_start", path=old["path"]))
    if run["manager"] == "systemd":
        unit = _unit(run)
        if (unit.get("Type") or [""])[0] not in UNIT_TYPES or (unit.get("DynamicUser") or ["no"])[0] == "yes":
            raise Refused("unsupported", _p("unit_type", unit=run["unit"]))
        if _account(unit, run) != before["uid"][1]:
            problems.append(_p("unit_user", unit=run["unit"]))
        folder = _dropin_dir(run)
        while not os.path.isdir(folder):
            folder = os.path.dirname(folder)
        if not os.access(folder, os.W_OK | os.X_OK):
            raise Refused("unsupported", _p("unit_not_writable", path=_dropin_dir(run)))
        dependents = set(" ".join(v for k in ("RequiredBy", "BoundBy", "ConsistsOf") for v in unit.get(k, [])).split())
        tied = sorted(item["id"] for item in service["keep_running"] if item.get("unit") in dependents)
        if tied:
            raise Refused("unsupported", _p("kept_tied", name=", ".join(tied)))
        command = re.search(r"argv\[\]=(.*?) ; ignore_errors=", (unit.get("ExecStart") or [""])[0])
        if not command or _squeeze(command.group(1)) != _squeeze(" ".join(before["argv"]).replace("$", "$$")):
            notes.append(_p("unit_command_differs", unit=run["unit"]))
        pinned = _unit_text(run, unit, after, os.path.join(state_dir, "after.env"), os.path.dirname(state_dir))[2]
        if pinned:
            notes.append(_p("unit_env_differs", unit=run["unit"], names=", ".join(pinned)))
    if problems:
        raise Refused("params", *problems)
    folder = os.path.dirname(old["path"])
    stale = sorted({(kind, name) for kind in ("arg", "env") for name, item in _pairs(after, kind)
                    if package["path"] != old["path"] and folder not in ("/", before["cwd"]) and folder + "/" in item})
    notes += [_p("points_at_previous", kind=kind, name=name) for kind, name in stale]
    if run["manager"] == "process" and not (before["stdout"] and before["stderr"]):
        notes.append(_p("log_moved", path=os.path.join(state_dir, "service.log")))
    checks = [_check(spec) for spec in service["checks"]]
    os.makedirs(state_dir, mode=0o700)
    os.chmod(os.path.dirname(os.path.dirname(state_dir)), 0o700)
    os.chmod(os.path.dirname(state_dir), 0o700)
    _put(os.path.join(state_dir, "salt"), os.urandom(32))
    _put(os.path.join(state_dir, "before.json"), _dump(before))
    _put(os.path.join(state_dir, "after.json"), _dump(after))
    _put(os.path.join(state_dir, "configs.json"), _dump([item["path"] for item in configs]))
    real_root = os.path.realpath(root) + "/"
    inside = old["real"][len(real_root):].split("/") if old["real"].startswith(real_root) else []
    return {"process": {**proc, "manager": run["manager"]}, "changes": changes, "notes": notes, "checks": checks, "kept": _kept(service),
            "params": {"before": _seal(state_dir, _dump(before)), "after": _seal(state_dir, _dump(after))},
            "config_files": [{"kind": c["kind"], "name": c["name"], "seal": _seal(state_dir, _config_bytes(c["path"]))} for c in configs],
            "counts": {"args": len(after["argv"]), "env": len(after["env"])},
            "package": {"path": package["path"], "sha256": package.get("sha256") or _file_sha256(os.path.realpath(package["path"]))},
            "previous": {"package_path": old["path"], "package_sha256": _file_sha256(old["real"]), "mode": os.stat(old["real"]).st_mode & 0o777,
                         "release_dir": os.path.join(root, inside[0]) if len(inside) > 1 else os.path.dirname(old["real"])}}


def _svc_stage(req: dict[str, Any], stream: Any) -> dict[str, Any]:
    """收新包。只新建; 收到的不完整或摘要不对就删掉半成品, 已有同摘要的包 = 不再收。"""
    path, want = req["path"], req["sha256"]
    if os.path.lexists(path):
        problems = _package_problem(path, want, "new_package")
        if problems:
            raise Refused("state", *problems)
        return {"present": True}
    if req.get("probe"):
        return {"present": False}
    _open_dir(os.path.dirname(path))
    part, digest, size = path + ".part-%d" % os.getpid(), hashlib.sha256(), 0
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if size != req["size"] or digest.hexdigest() != want:
            raise Refused("state", _p("upload_incomplete", got=size, size=req["size"]))
        os.chmod(part, req["mode"])
        os.link(part, path)
    finally:
        os.unlink(part)
    return {"present": True}


def _bring_up(ctx: Context, side: str, *, installed: bool) -> tuple[bool, list[dict[str, Any]], dict[str, int] | None, list[dict[str, Any]]]:
    """按一份参数启动并等到就绪 → (没有问题, 问题, 进程, 检查结果)。"""
    want = ctx.saved(side)
    if ctx.managed:
        try:
            if not installed:
                _install_unit(ctx, side)
        except Refused as exc:
            return False, exc.problems, None, []
        _systemctl(ctx.run, "start", ctx.run["unit"], timeout=ctx.ready_seconds)
        pid = 0
    else:
        try:
            pid = _spawn(want, os.path.join(ctx.state_dir, "service.log"))
        except OSError as exc:
            return False, [_p("start_error", error=os.strerror(exc.errno or 5))], None, []
    began, proc, checks = time.monotonic(), None, []
    while True:
        _reap()
        stat = _stat(pid) if pid else None
        try:
            proc = {"pid": pid, "start": stat["start"]} if stat else _find(ctx.run)
            params = _snapshot(proc["pid"], managed=ctx.managed) if proc else None
        except Refused as exc:  # 刚拉起、还没换成服务程序的一瞬间读不全, 过了这段仍读不全才算问题
            if time.monotonic() - began > SETTLE_SECONDS:
                return False, exc.problems, proc, checks
            time.sleep(0.2)
            continue
        waited = time.monotonic() - began
        if params is None:
            if waited > SETTLE_SECONDS:
                return False, [_p("start_exited")], None, checks
        else:
            problems = _diff(want, params, ctx.visible, managed=ctx.managed)
            if problems and waited > SETTLE_SECONDS:
                return False, problems, proc, checks
            if not problems:
                checks = [_check(spec) for spec in ctx.service["checks"]]
                failed = [c for c in checks if not c["ok"]]
                if not failed and waited > SETTLE_SECONDS:
                    return True, [], proc, checks
                if waited > ctx.ready_seconds:
                    return False, [_p("check_failed", **c) for c in failed], proc, checks
        time.sleep(0.5)


def _switch(ctx: Context, name: str, proc: dict[str, int] | None, body: dict[str, Any]) -> None:
    """在独立会话里做完停 → 起 → 复核(必要且写明时退一次), 每一步先记进度。"""
    def note(**values: Any) -> None:
        body.update(values)
        _put(ctx.journal(name), _dump(body))

    forward = name == "apply"
    previous_unit = body.pop("_unit", None)
    try:
        note(step="stopping")
        problems = [] if _stop(ctx, proc) else [_p("stop_timeout", seconds=int(ctx.stop_seconds))]
        if not problems and not ctx.managed and _find(ctx.run):
            problems = [_p("respawned", pid=(_find(ctx.run) or {}).get("pid"))]
        if problems:
            if ctx.managed:
                _restore_unit(ctx, None if previous_unit is None else _raw(previous_unit))
            note(step="done", outcome="stop_failed", running=ctx.now_running()[0], problems=problems)
            return
        note(step="starting")
        ok, problems, new, checks = _bring_up(ctx, "after" if forward else "before", installed=True)
        kept = _kept_drift(ctx.service, ctx.plan["kept"])
        note(process=new, checks=checks, problems=problems + kept)
        side = ("new" if forward else "previous") if new else "none"
        if ok:
            note(step="done", outcome=("check_failed" if kept else "active") if forward else "rolled_back", running=side)
            return
        failing = {c["id"] for c in ctx.plan["checks_before"] if not c["ok"]}
        fresh = [item for item in problems if item.get("id") not in failing]
        if not (forward and ctx.plan["auto_rollback"] and fresh):
            note(step="done", outcome=("check_failed" if new else "start_failed") if forward else "rollback_failed", running=side)
            return
        note(step="rolling_back")
        if not _stop(ctx, new):
            note(step="done", outcome="rollback_failed", running="new", problems=body["problems"] + [_p("stop_timeout", seconds=int(ctx.stop_seconds))])
            return
        ok, again, new, checks = _bring_up(ctx, "before", installed=False)
        note(step="done", outcome="rolled_back" if ok else "rollback_failed", running="previous" if new else "none", process=new,
             checks=checks, problems=body["problems"] + [dict(item, after_rollback=True) for item in again])
    except BaseException as exc:
        note(outcome="interrupted", problems=[_p("runner_error", step=body.get("step"), error=type(exc).__name__)])


def _launch(ctx: Context, name: str, proc: dict[str, int] | None, lock: int, unit: bytes | None) -> dict[str, Any]:
    """起独立会话的执行进程并等它做完; 等待中连接断开不影响它。"""
    body: dict[str, Any] = {"plan_hash": ctx.hash, "step": "prepared"}
    if not os.path.exists(ctx.journal(name)):
        os.close(os.open(ctx.journal(name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # 同一计划只切一次
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            null = os.open(os.devnull, os.O_RDWR)
            for number in (0, 1, 2):
                os.dup2(null, number)
            body["_unit"] = None if unit is None else _text(unit)
            _switch(ctx, name, proc, body)
        finally:
            os._exit(0)
    os.close(lock)
    os.waitpid(pid, 0)
    return _outcome(ctx, name)


def _outcome(ctx: Context, name: str, *, replayed: bool = False) -> dict[str, Any]:
    """读进度给出如实的结果; 还在做就等, 做的进程没了就说明停在哪一步、现在跑着哪一份。"""
    deadline = time.monotonic() + 2 * (ctx.stop_seconds + ctx.ready_seconds) + 60
    while True:
        busy = _busy(ctx.state_root)  # 先看有没有人在做, 再读进度: 反过来会把刚做完的看成中断
        body = _read_json(ctx.journal(name)) or {"step": "prepared"}
        if body.get("outcome") or not busy or time.monotonic() > deadline:
            break
        time.sleep(0.3)
    if not body.get("outcome"):
        body.update(outcome="interrupted", problems=[_p("stopped_midway", step=body["step"])])
    if body["outcome"] == "interrupted":
        body["running"] = ctx.now_running()[0]
    return {**{k: body.get(k) for k in ("outcome", "running", "problems", "checks", "process", "step")}, "replayed": replayed}


def _finished_rollback(ctx: Context) -> bool:
    return (_read_json(ctx.journal("rollback")) or {}).get("outcome") == "rolled_back"


def _svc_apply(req: dict[str, Any], _stream: Any) -> dict[str, Any]:
    ctx = Context(req)
    plan = ctx.plan
    if os.path.exists(ctx.journal("apply")):  # 同一计划重跑: 只报告, 不再切
        return _outcome(ctx, "rollback" if _finished_rollback(ctx) else "apply", replayed=True)
    lock = _lock(ctx.state_root)
    if os.path.exists(ctx.journal("apply")):  # 等锁期间另一次执行已经做完
        os.close(lock)
        return _outcome(ctx, "apply", replayed=True)
    before, after = ctx.saved("before"), ctx.saved("after")
    proc = _find(ctx.run)
    now = _snapshot(proc["pid"], managed=ctx.managed) if proc else None
    if proc is None or now is None:
        raise Refused("state", _p("not_running"))
    problems = _diff(before, now, ctx.visible)
    if problems:
        raise Refused("params", *problems, _p("plan_again"))
    if (proc["pid"], proc["start"]) != (plan["process"]["pid"], plan["process"]["start"]):
        raise Refused("state", _p("restarted_since_plan", pid=plan["process"]["pid"], now=proc["pid"]))
    problems = _config_drift(plan, ctx.state_dir)
    if problems:
        raise Refused("params", *problems, _p("plan_again"))
    problems = _package_problem(plan["previous"]["package_path"], plan["previous"]["package_sha256"], "old_package")
    if problems:
        raise Refused("basis", *problems)
    problems = _start_problems(before) or _start_problems(after)
    if problems:
        raise Refused("unsupported", *problems)
    problems = _package_problem(plan["package"]["path"], plan["package"]["sha256"], "new_package")
    if not problems and _may_read(plan["previous"]["package_path"], before, False) and not _may_read(
            os.path.realpath(plan["package"]["path"]), after, after["exe"] == plan["package"]["path"]):  # 旧包都判不准(如另设了 ACL)就不据此拦
        problems = [_p("new_package_unreadable", path=plan["package"]["path"])]
    problems += _kept_drift(ctx.service, plan["kept"])
    if problems:
        raise Refused("state", *problems)
    os.makedirs(os.path.join(ctx.state_dir, "configs"), mode=0o700, exist_ok=True)
    for index, path in enumerate(_read_json(os.path.join(ctx.state_dir, "configs.json"))):
        _put(os.path.join(ctx.state_dir, "configs", str(index)), _config_bytes(path))
    return _launch(ctx, "apply", proc, lock, _rehearse_units(ctx, "before", "after") if ctx.managed else None)


def _rehearse_units(ctx: Context, *sides: str) -> bytes | None:
    """服务还在跑的时候, 把要用的附加配置逐份装上读回核对; 有一份不符就恢复原样并拒。返回原来的附加配置。"""
    path = os.path.join(_dropin_dir(ctx.run), DROPIN_NAME)
    original = _slurp(path) if os.path.exists(path) else None
    _systemctl(ctx.run, "daemon-reload", timeout=60)
    try:
        for side in sides:
            _install_unit(ctx, side)
    except BaseException:
        _restore_unit(ctx, original)
        raise
    return original


def _svc_rollback(req: dict[str, Any], _stream: Any) -> dict[str, Any]:
    ctx = Context(req)
    plan, accepted = ctx.plan, set(req["accept"])
    applied = _read_json(ctx.journal("apply")) or {}
    if not os.path.exists(ctx.journal("apply")):
        raise Refused("state", _p("not_applied"))
    ctx.saved("before")  # 停新版之前先确认起旧版用的那份还在、没被改过
    if not applied.get("outcome"):
        _outcome(ctx, "apply")  # 更新还在做 = 等它做完再看
    side, proc, problems = ctx.now_running()
    if os.path.exists(ctx.journal("rollback")) and side in ("previous", "other"):  # 已经退过: 只报告; 旧版还没起来或新版还在跑才接着退
        return _outcome(ctx, "rollback", replayed=True)
    lock = _lock(ctx.state_root)
    if side == "previous":  # 旧版一直没停
        if ctx.managed:
            _rehearse_units(ctx, "before")
        return {"outcome": "rolled_back", "running": "previous", "problems": [], "checks": [], "process": proc, "step": "done", "replayed": True}
    if side == "other":
        raise Refused("state", _p("not_ours", pid=proc["pid"] if proc else "-"), *problems)
    problems = _package_problem(plan["previous"]["package_path"], plan["previous"]["package_sha256"], "old_package") + _start_problems(ctx.saved("before"))
    if problems:
        raise Refused("basis", *problems)
    drift = [item for item in _config_drift(plan, ctx.state_dir) if item["name"] not in accepted]
    if drift:
        raise Refused("basis", *(dict(item, code="config_changed_rollback", saved=os.path.join(ctx.state_dir, "configs")) for item in drift))
    return _launch(ctx, "rollback", proc, lock, _rehearse_units(ctx, "before") if ctx.managed else None)


def _svc_verify(req: dict[str, Any], _stream: Any) -> dict[str, Any]:
    ctx = Context(req)
    if not os.path.exists(ctx.journal("apply")):
        raise Refused("state", _p("not_applied"))
    done = _outcome(ctx, "rollback" if os.path.exists(ctx.journal("rollback")) else "apply")
    expected = "previous" if done["outcome"] == "rolled_back" else "new"
    side, proc, problems = ctx.now_running()
    if side != expected and expected == "previous" and proc:
        problems = _diff(ctx.saved("before"), _snapshot(proc["pid"], managed=ctx.managed) or ctx.saved("after"), ctx.visible, managed=ctx.managed)
    previous, package = ctx.plan["previous"], ctx.plan["package"]
    path, sha256 = (previous["package_path"], previous["package_sha256"]) if expected == "previous" else (package["path"], package["sha256"])
    return {"outcome": done["outcome"], "running": side, "expected": expected, "process": proc,
            "params": [] if side == expected else problems or [_p("not_running")],
            "package": _package_problem(path, sha256, "running_package"),
            "configs": _config_drift(ctx.plan, ctx.state_dir), "checks": [_check(spec) for spec in ctx.service["checks"]],
            "kept": _kept_drift(ctx.service, ctx.plan["kept"]), "kept_ids": [item["id"] for item in ctx.plan["kept"]]}


def _switching(state_root: str) -> bool:
    """是不是正在更新或退回(只看系统的锁表, 不去抢锁)。"""
    try:
        inode = os.stat(os.path.join(state_root, "lock")).st_ino
    except FileNotFoundError:
        return False
    return any(line.split()[-3].rsplit(":", 1)[-1] == str(inode) for line in _text(_slurp("/proc/locks")).splitlines() if " FLOCK " in line)


def _named_files(tokens: list[str], pattern: str, cwd: str) -> set[str]:
    """命令行里名字对得上的文件: 原写法的绝对路径与解析后的路径。"""
    found = set()
    for token in tokens:
        for piece in {token, *re.split("[=:,;]", token)}:
            if piece and fnmatch.fnmatchcase(os.path.basename(piece), pattern):
                path = os.path.normpath(os.path.join(cwd, piece))
                found |= {path, os.path.realpath(path)}
    return found


def _pointed(params: dict[str, Any], pattern: str, places: list[str]) -> set[str]:
    """一份启动参数(程序、参数、环境变量值、工作目录)里指到 places 之内的路径, 服务包自己不算: 只取路径这一段, 其余原文不带出来(AIPOS-F356)。"""
    found = set()
    for text in [params["cwd"], *params["argv"], *(value for name, value in _pairs(params, "env") if name not in ("PWD", "OLDPWD", "_"))]:
        for piece in {p for marks in (r"[\"'`;|&<>=,:?#]+", r"[\s\"'`;|&<>()=,:?#]+") for p in re.split(marks, text) if "/" in p}:
            for path in {os.path.normpath(os.path.join(params["cwd"], piece)), os.path.normpath(piece[piece.index("/"):])}:
                if not fnmatch.fnmatchcase(os.path.basename(path), pattern):
                    found |= {p for p in (path, os.path.realpath(path)) if any(p.startswith(root + "/") for root in places)}
    return found


def _unit_params(run: dict[str, Any], start: dict[str, list[str]]) -> dict[str, Any]:
    """单元下次启动会用的参数(只为找其中的路径)。"""
    cwd = (start.get("WorkingDirectory") or ["/"])[0].lstrip("!-") or "/"
    files = [line.rsplit(" (ignore_errors=", 1)[0] for line in start.get("EnvironmentFiles", [])]
    env = [*start.get("Environment", []), *(f"file={f}" for f in files), *(f"{k}={v}" for f in files for k, v in _env_file(f).items())]
    return {"argv": start.get("ExecStart", []), "env": [e if "=" in e else f"{e}=" for e in env], "cwd": cwd if cwd.startswith("/") else "/"}


def _svc_where(req: dict[str, Any], _stream: Any) -> dict[str, Any]:
    """现在用着哪些包。named = 启动参数(正在用的、单元里的、saved 各状态目录保存的)指到 places 之内的路径, 不知道参数 = None; unsaved = 读不出的保存参数。"""
    service, run = req["service"], req["service"]["run"]
    managed = run["manager"] == "systemd"
    start = _unit(run) if managed else {}
    command = [re.search(r"argv\[\]=(.*?) ; ignore_errors=", line) for line in start.get("ExecStart", [])]
    unit = _named_files([w for m in command if m for w in m.group(1).split()], service["package"], (start.get("WorkingDirectory") or ["/"])[0] or "/")
    out = {"state": "stopped", "pid": None, "packages": [], "unit": sorted(unit), "configs": [], "cwd": None, "switching": _switching(req["state_root"])}
    proc = _find(run)
    params = _snapshot(proc["pid"], managed=managed) if proc else None
    if proc and params is None:
        raise Refused("state", _p("not_running"))  # 正好在看的时候退出了
    if params:
        used = _named_files(params["argv"], service["package"], params["cwd"])
        if not used:
            raise Refused("unsupported", _p("package_not_found", pattern=service["package"], count=0))
        out.update(state="running", pid=proc["pid"], packages=sorted(used), cwd=params["cwd"], configs=sorted(c["path"] for c in _configs(params, service["config_files"], "")))
    saved = {path: _read_json(path) for state in req.get("saved") or [] for path in (os.path.join(state, side + ".json") for side in ("before", "after"))}
    seen = [params] * bool(params) + [_unit_params(run, start)] * managed + [value for value in saved.values() if value]
    out["named"] = sorted(set().union(*(_pointed(p, service["package"], req.get("places") or []) for p in seen))) if seen else None
    out["unsaved"] = sorted(path for path, value in saved.items() if not value)
    return out


SERVICE_OPS = {"svc_where": _svc_where, "svc_plan": _svc_plan, "svc_stage": _svc_stage, "svc_apply": _svc_apply, "svc_rollback": _svc_rollback, "svc_verify": _svc_verify}


def serve_service(stream: Any) -> int:
    """stdin: 一行 JSON 请求, 其余字节归 op 自己读。异常只报类型名, 不带内容(可能含参数原值)。"""
    try:
        req = json.loads(stream.readline().decode("utf-8", "surrogateescape"))
        if req.get("schema") != SERVICE_SCHEMA or req.get("op") not in SERVICE_OPS:
            raise Refused("request", _p("request_invalid"))
        if not sys.platform.startswith("linux") or not os.path.isdir("/proc/self"):
            raise Refused("unsupported", _p("system", system=sys.platform))
        os.umask(0o077)
        code, result = 0, {"ok": True, **SERVICE_OPS[req["op"]](req, stream)}
    except Refused as exc:
        code, result = 3, {"ok": False, "code": "REFUSED", "kind": exc.kind, "problems": exc.problems}
    except Exception as exc:  # noqa: BLE001 — 回答必须是一行 JSON
        code, result = 3, {"ok": False, "code": "REFUSED", "kind": "unsupported",
                           "problems": [_p("host_error", error=type(exc).__name__, where=getattr(exc, "filename", None) or "-")]}
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return code
