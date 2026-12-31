"""AIPOS-F349 靶场(两个用例文件共用): 自建的假服务、假 ssh、假 systemctl, 全在临时目录里。

- 治理根 / 源仓 / 已审提交 / 假 ssh 复用 F251 的 rig; 假服务是一个 HTTP 小程序(包 = app-<版本>.py), 由本机 python 直接启动;
- 起过的进程都带 fixture_procs 的登记标签(环境变量沿用, 更新后的新进程也带), 收尾只按标签清自己的;
- 不连任何真实主机, 不碰真实 systemd。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f251_release_surface as f251  # noqa: E402
from tools.aipos_cli.tests import fixture_procs  # noqa: E402

TARGET = "api"
SECRETS = {"arg": "Arg-S3cret-Value-91", "env": "Env-S3cret-Value-92", "config": "Conf-S3cret-Value-93"}
APP = '''import http.server, os, signal, sys, time
MODE = "@MODE@"
VERSION = "@VERSION@"
opts = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
with open(opts["starts"], "a") as handle:
    handle.write("%s %d\\n" % (VERSION, os.getpid()))
if MODE == "crash":
    sys.exit(7)
if MODE == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        good = MODE != "sick" and opts.get("scan.enabled") == "true"
        body = ("version=%s scan=%s" % (VERSION, "running" if good else "stopped")).encode()
        self.send_response(200 if good else 503)
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer.allow_reuse_address = True
http.server.ThreadingHTTPServer(("127.0.0.1", int(opts["port"])), Handler).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def raw(pid: int, name: str) -> bytes:
    return Path(f"/proc/{pid}/{name}").read_bytes()


def alive(pid: int) -> bool:
    try:
        return raw(pid, "stat").rsplit(b")", 1)[1].split()[0] != b"Z"
    except OSError:
        return False


class Rig:
    def __init__(self, r: dict[str, Any]) -> None:
        self.r, self.tmp, self.gov = r, r["tmp"], r["gov"]
        self.root = self.tmp / "srv" / "releases"
        self.root.mkdir(parents=True)
        self.old_dir = self.root / "first"
        self.old_dir.mkdir()
        self.config = self.tmp / "srv" / "application.yml"
        self.config.write_text(f"db:\n  password: {SECRETS['config']}\n", encoding="utf-8")
        self.starts = self.tmp / "starts.log"
        self.port = free_port()
        self.old_package = self.package("1", folder=self.old_dir)
        self.long_ago(self.config, self.old_package)
        self.procs: list[Any] = []
        self.output: list[str] = []

    # -- 假服务 --
    def long_ago(self, *paths: Path) -> None:
        for path in paths:
            os.utime(path, (time.time() - 3600,) * 2)

    def package(self, version: str, mode: str = "", folder: Path | None = None) -> Path:
        path = (folder or self.tmp) / f"app-{version}.py"
        path.write_text(APP.replace("@MODE@", mode).replace("@VERSION@", version), encoding="utf-8")
        return path

    def argv(self, package: Path | None = None) -> list[str]:
        return [sys.executable, str(package or self.old_package), f"--port={self.port}", "--scan.enabled=true", "--plan.execute=true",
                f"--starts={self.starts}", f"--db.password={SECRETS['arg']}", f"--config.location={self.config}", "--mode", "steady value"]

    def env(self) -> dict[str, str]:
        return {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "DB_TOKEN": SECRETS["env"], "NOTE": 'a "quoted" $value %h \\ end', "SCAN_MODE": "on"}

    def start(self, argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
        proc = fixture_procs.spawn(argv or self.argv(), env=env or self.env(), cwd=str(self.old_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        self.wait_up()
        return proc.pid

    def wait_up(self) -> str:
        for _ in range(600):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=2) as answer:
                    return answer.read().decode()
            except urllib.error.HTTPError as exc:
                return exc.read().decode()
            except OSError:
                time.sleep(0.05)
        raise AssertionError("假服务没有起来")

    def bystander(self) -> int:
        proc = fixture_procs.spawn([sys.executable, "-c", "import time; time.sleep(600)", f"--bystander={self.tmp}"], env=self.env())
        self.procs.append(proc)
        time.sleep(0.1)
        return proc.pid

    def restart(self, argv: list[str], env: dict[str, str] | None = None) -> int:
        fixture_procs.reap(self.procs.pop(0))
        return self.start(argv, env)

    def restart_same(self) -> int:
        """停掉再按逐字节相同的参数起一份(只有进程号变)。登记标签也相同, 收尾照样认得。"""
        pid = self.procs[0].pid
        argv, env = (raw(pid, name).split(b"\0")[:-1] for name in ("cmdline", "environ"))
        self.procs[0].terminate()
        self.procs[0].wait()
        again = subprocess.Popen(argv, env=dict(e.split(b"=", 1) for e in env), cwd=str(self.old_dir), start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_up()
        return again.pid

    def close(self) -> None:
        for proc in self.procs:
            fixture_procs.reap(proc)

    def started(self) -> list[str]:
        return [line.split()[0] for line in self.starts.read_text().splitlines()]

    # -- 命令 --
    def spec(self, **over: Any) -> dict[str, Any]:
        spec = {"environment": "test", "repo": "web", "release_root": str(self.root), "package": "app-*.py",
                "run": {"manager": "process", "exe": Path(os.path.realpath(sys.executable)).name, "args": [f"--starts={self.starts}"]},
                "checks": [{"id": "scan", "url": f"http://127.0.0.1:{self.port}/", "contains": "scan=running"}],
                "visible": ["--scan.enabled", "--plan.execute", "SCAN_MODE"], "stop_seconds": 20, "ready_seconds": 40}
        return {k: v for k, v in {**spec, **over}.items() if v is not None}

    def declare(self, *extra: str, **over: Any) -> tuple[int, str, str]:
        rc, out, err = self.keep(f251._cli("project", "validation-root", "set-host", "--workspace-root", self.gov, "--host", f251.HOST,
                                           "--ssh-alias", f251.ALIAS, "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm"))
        assert rc == 0, out + err
        path = self.tmp / "service.json"
        path.write_text(json.dumps(self.spec(**over)), encoding="utf-8")
        return self.keep(f251._rt(self.r, "declare", "--id", TARGET, "--host", f251.HOST, "--service", path, "--owner-ref", f251.OWNER_REF,
                                  "--actor", f251.ADVISOR, *extra, "--confirm"))

    def keep(self, result: tuple[int, str, str]) -> tuple[int, str, str]:
        self.output.append(result[1] + result[2])
        return result

    def run(self, command: str, *argv: Any) -> tuple[int, str]:
        rc, out, err = self.keep(f251._rel(self.r, command, "--task-id", f251.CARD, "--target", TARGET, *argv))
        return rc, out + err

    def plan(self, *argv: Any, commit: str | None = None) -> tuple[int, str]:
        return self.run("plan", "--commit", commit or self.r["audited"], "--actor", f251.EXEC, *argv)

    def planned(self, *argv: Any) -> str:
        rc, out = self.plan(*argv)
        assert rc == 0, out
        return f251._plan_hash(out)

    def apply(self, plan_hash: str) -> tuple[int, str]:
        return self.run("apply", "--plan-hash", plan_hash, "--actor", f251.EXEC)

    def rollback(self, *argv: Any) -> tuple[int, str]:
        return self.run("rollback", "--actor", f251.EXEC, *argv)

    def verify(self) -> tuple[int, str]:
        return self.run("verify")

    def pid(self) -> int | None:
        """现在在跑的那一个假服务(按本靶场唯一的参数认)。"""
        found = []
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    tokens = raw(int(name), "cmdline").split(b"\0")
                except OSError:
                    continue
                if f"--starts={self.starts}".encode() in tokens and alive(int(name)):
                    found.append(int(name))
        assert len(found) < 2, found
        return found[0] if found else None

    def record(self) -> dict[str, Any]:
        """最新一份部署记录的 frontmatter。"""
        from tools.aipos_cli.service_release import _records

        return _records(self.gov)[-1][0]

    def state_dir(self) -> Path:
        return max((self.root / ".lybra-service" / TARGET).glob("2*"), key=lambda p: (p / "configs.json").stat().st_mtime_ns)

    def flaky_ssh(self, cut: str) -> None:
        """换一个会断线的假 ssh。cut=upload: 只送出前面一截就断; cut=switch: 切换开始后断开, 远端的等待进程一并没了。"""
        path = self.tmp / "fakebin" / "ssh"
        path.write_text(FLAKY_SSH.replace("@PYTHON@", sys.executable).replace("@CUT@", cut), encoding="utf-8")

    def steady_ssh(self) -> None:
        (self.tmp / "fakebin" / "ssh").write_text('#!/bin/sh\nshift 2\nexec sh -c "$*"\n', encoding="utf-8")


FLAKY_SSH = '''#!@PYTHON@
import subprocess, sys, time
data = sys.stdin.buffer.read()
upload, switch = b'"op": "svc_stage"' in data and b'"probe": true' not in data, b'"op": "svc_apply"' in data
if "@CUT@" == "upload" and upload:
    data = data[:-200]
proc = subprocess.Popen(["sh", "-c", "exec " + sys.argv[3]], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
if "@CUT@" == "switch" and switch:
    proc.stdin.write(data)
    proc.stdin.close()
    time.sleep(1.5)
    proc.kill()
    proc.wait()
    sys.exit(255)
sys.stdout.buffer.write(proc.communicate(data)[0])
sys.exit(proc.returncode)
'''


#: 假 systemctl: 单元文件、附加配置、daemon-reload 才生效、起停真实子进程; 每次启动另给一个随机的 INVOCATION_ID
FAKE_SYSTEMCTL = '''#!@PYTHON@
import json, os, re, shlex, signal, subprocess, sys, time, uuid
from pathlib import Path
os.umask(0o022)  # 真 systemd 不继承调用方的掩码
args = [a for a in sys.argv[1:] if a != "--user"]
base = Path(os.environ["HOME"]) / ".config/systemd/user"
store = Path("@STORE@")
state = json.loads(store.read_text()) if store.exists() else {"loaded": {}, "pid": {}}
MANAGER = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
def load(unit):
    conf = {}
    for path in [base / unit, *sorted((base / (unit + ".d")).glob("*.conf"))]:
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if not sep or line.startswith("#"):
                continue
            if not value:
                conf[key] = []
            elif key in ("ExecStart", "Environment", "EnvironmentFile", "UnsetEnvironment"):
                conf.setdefault(key, []).append(value)
            else:
                conf[key] = [value]
    return conf
def words(line):
    return [w.replace("%%", "%") for w in shlex.split(line)]
def running(unit):
    pid = state["pid"].get(unit)
    try:
        ok = pid and Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        ok = False
    return pid if ok else 0
verb, unit = args[0], next((a for a in args[1:] if a.endswith(".service")), None)
if verb == "daemon-reload" or unit and unit not in state["loaded"]:
    for path in base.glob("*.service"):
        state["loaded"][path.name] = load(path.name)
conf = state["loaded"].get(unit, {})
if verb == "show-environment":
    print("\\n".join("%s=%s" % kv for kv in MANAGER.items()))
elif verb == "show":
    if not conf:
        print("LoadState=not-found")
        sys.exit(0)
    print("LoadState=loaded\\nMainPID=%d\\nType=%s\\nUser=\\nDynamicUser=no\\nUMask=0022" % (running(unit), conf.get("Type", ["simple"])[0]))
    for line in conf.get("ExecStart", []):
        argv = words(line)
        path = argv[0].lstrip("@")
        argv = argv[1:] if argv[0].startswith("@") else argv
        print("ExecStart={ path=%s ; argv[]=%s ; ignore_errors=no ; start_time=[n/a] ; pid=0 }" % (path, " ".join(argv)))
    print("Environment=" + " ".join(conf.get("Environment", [])))
    for path in conf.get("EnvironmentFile", []):
        print("EnvironmentFiles=%s (ignore_errors=no)" % path)
    print("UnsetEnvironment=" + " ".join(conf.get("UnsetEnvironment", [])))
    print("RequiredBy=" + " ".join(conf.get("X-RequiredBy", [])))
elif verb == "stop":
    pid = running(unit)
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            if not running(unit):
                break
            time.sleep(0.05)
elif verb == "start":
    env = dict(MANAGER, INVOCATION_ID=uuid.uuid4().hex)
    for line in conf.get("Environment", []):
        env.update(w.split("=", 1) for w in words(line))
    for path in conf.get("EnvironmentFile", []):
        for name, value in re.findall(r\'^(\\w+)="((?:[^"\\\\]|\\\\.)*)"$\', Path(path).read_text(), re.M | re.S):
            env[name] = re.sub(r"\\\\(.)", r"\\1", value)
    for name in " ".join(conf.get("UnsetEnvironment", [])).split():
        env.pop(name, None)
    argv = [w.replace("$$", "$") for w in words(conf["ExecStart"][-1])]
    path = argv[0].lstrip("@")
    argv = argv[1:] if argv[0].startswith("@") else argv
    proc = subprocess.Popen(argv, executable=path, env=env, cwd=conf.get("WorkingDirectory", ["/"])[0], start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    state["pid"][unit] = proc.pid
store.write_text(json.dumps(state))
'''
