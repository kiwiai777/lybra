"""AIPOS-F339 — 临时目录归档后回收: 预演 → 归档核对落账 → 第二次确认回收 → 按旧路径查到 → 恢复逐文件一致。

靶场: 全部在 tmp_path; 治理仓带本机 bare 远端; 源目录一次放本机草稿根(Linux 侧), 一次放「另一台 Mac」——假 ssh 就地执行, 远端只看得到
一个模拟 macOS 的 python3(platform = Darwin, 没有 /proc, 占用靠假 lsof / ps)与会报错的 tar / stat / shasum / zstd / gzip。不连任何真实主机。
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f187_kickoff_worktree_cleanup import _cli, _git, _show, _write  # noqa: E402
from test_aipos_f331_scratch_lifecycle import NOW, OLD, Box  # noqa: E402
from tools.aipos_cli import scratch_archive as sa  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402

LONG_AGO = "2020-01-01T00:00:00Z"
OWNER = "OWNER 2030-06-30 同意归档"
SECRET = "do-not-leak-this-content"
MB = 1 << 20
MAC_UUID = "0F0F0F0F-1111-2222-3333-444444444444"

_MAC_PYTHON = f"""#!{sys.executable}
import builtins, os, platform, sys
platform.system = lambda: "Darwin"
for name in ("SEEK_HOLE", "SEEK_DATA"):
    if hasattr(os, name):
        delattr(os, name)
isdir, opened, listdir = os.path.isdir, builtins.open, os.listdir
def no_proc(path):
    if isinstance(path, str) and path.startswith("/proc"):
        raise FileNotFoundError(2, "no /proc on this host", path)
def fake_open(path, *a, **k):
    no_proc(path)
    return opened(path, *a, **k)
builtins.open = fake_open
os.path.isdir = lambda p: not str(p).startswith("/proc") and isdir(p)
code, sys.argv = sys.argv[2], ["-c", *sys.argv[3:]]
exec(compile(code, "boot", "exec"), {{"__name__": "__main__"}})
"""


def _script(path: Path, body: str) -> None:
    _write(path, body)
    path.chmod(0o755)


class Rig:
    """治理仓 + 远端 + 一个已结案卡的验证目录(avd 数据 = 要归档的部分, sdk = 同目录别的部分)。"""

    def __init__(self, tmp: Path, mac: bool, monkeypatch) -> None:
        self.box, self.tmp, self.mac = Box(tmp), tmp, mac
        self.gov, self.host = self.box.gov, "fake-mac" if mac else None
        self.root = tmp / "归档 store"
        self.box.project["scratch"] = {"archive_root": str(self.root)}
        self.box.save()
        self.box.card("DEMO-1", closed=LONG_AGO)
        if mac:
            self.box.run_decl("DEMO-1", [("run-1", True)])
            self.box.project["validation_roots"]["declarations"][0]["host_fingerprint"] = helper.host_fingerprint(MAC_UUID)
            self.box.save()
            self._fake_mac(monkeypatch)
        self.item = self.box.base / "DEMO-1" / "run-1" if mac else self.box.drafts / "demo-1"
        self.target = self.item / "avd 数据"
        self._fill()
        _git(tmp, "init", "-q", "--bare", str(tmp / "origin.git"))
        _git(self.gov, "remote", "add", "origin", str(tmp / "origin.git"))
        self.commit("init")
        _git(self.gov, "push", "-q", "-u", "origin", "main")

    def _fake_mac(self, monkeypatch) -> None:
        bindir, mac = self.tmp / "bin", self.tmp / "macbin"
        self.called = self.tmp / "forbidden-tools.log"
        _script(mac / "python3", _MAC_PYTHON)
        _script(mac / "ioreg", f"#!/bin/sh\necho '\"IOPlatformUUID\" = \"{MAC_UUID}\"'\n")
        _script(mac / "lsof", f"#!/bin/sh\necho p1\necho n/\n/bin/cat '{self.tmp}/lsof.out' 2>/dev/null\nexit 0\n")
        _script(mac / "ps", "#!/bin/sh\necho '  1 /sbin/launchd'\n")
        for name in ("tar", "bsdtar", "stat", "shasum", "sha256sum", "zstd", "gzip", "du"):
            _script(mac / name, f"#!/bin/sh\necho {name} >> '{self.called}'\nexit 1\n")
        _script(bindir / "ssh", f"""#!{sys.executable}
import os, subprocess, sys
env = {{**os.environ, "PATH": {str(mac)!r}}}
mode, op = os.environ.get("FAKE_SSH", ""), os.environ.get("FAKE_SSH_OP", "scratch-pack")
if mode == "down":
    sys.stderr.write("ssh: connect: refused\\n"); sys.exit(255)
if mode.startswith("cut:") and op in sys.argv[3]:
    p = subprocess.Popen(["/bin/sh", "-c", sys.argv[3]], stdin=0, stdout=subprocess.PIPE, env=env)
    sys.stdout.buffer.write(p.stdout.read(int(mode[4:]))); sys.stdout.flush()
    p.kill(); p.wait(); sys.stderr.write("client_loop: send disconnect: Broken pipe\\n"); sys.exit(255)
os.execve("/bin/sh", ["sh", "-c", sys.argv[3]], env)
""")
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    def _fill(self) -> None:
        avd = self.target
        _write(self.item / "sdk" / "emulator.bin", "sdk\n" * 100)
        (avd / "快照 one").mkdir(parents=True)
        _sparse(avd / "userdata.img", 64 * MB, {0: b"\x01" * 5000, 20 * MB + 123: b"mid" * 3000, 40 * MB: b"x" * 70000})
        _sparse(avd / "all-holes.img", 8 * MB, {})
        _sparse(avd / "tail.img", 4 * MB + 17, {4 * MB: b"y" * 17})
        (avd / "快照 one" / "内存 映像.bin").write_bytes(os.urandom(3 * MB + 11))
        _write(avd / "快照 one" / "note.txt", SECRET + "\n")
        _write(avd / "empty", "")
        _write(avd / "-dash 'quote'\nline", "odd name\n")
        _write(avd / "bin" / "run.sh", "#!/bin/sh\n")
        (avd / "bin" / "run.sh").chmod(0o750)
        os.link(avd / "bin" / "run.sh", avd / "bin" / "run-hard.sh")
        (avd / "link-in").symlink_to("快照 one/note.txt")
        (avd / "link-dead").symlink_to("/nowhere/at all")
        (avd / "link-dir").symlink_to(self.item / "sdk")
        _write(avd / "locked" / "ro.txt", "read only\n")
        (avd / "locked" / "ro.txt").chmod(0o444)
        os.utime(avd / "locked" / "ro.txt", ns=(1_600_000_000_123_456_789, 1_600_000_000_123_456_789))
        (avd / "locked").chmod(0o555)
        for n in range(30):
            _write(avd / "many" / f"f{n:02d}.txt", f"{n}\n" * n)

    def commit(self, message: str = "change") -> None:
        _git(self.gov, "add", "-A")
        _git(self.gov, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", message)

    def push(self, message: str = "change") -> None:
        self.commit(message)
        _git(self.gov, "push", "-q", "origin", "main")

    # --- 产品入口 ---
    def plan(self, path: Path | None = None, owner: str | None = OWNER) -> dict:
        return sa.plan_archive(self.gov, self.host, str(path or self.target), owner_ref=owner)

    def run(self, path: Path | None = None) -> dict:
        path = path or self.target
        return sa.execute_archive(self.gov, self.host, str(path), digest=self.plan(path)["digest"], owner_ref=OWNER, actor="advisor.x")

    def archived(self) -> str:
        """归档并落账(提交 + 推送), 返回归档号。"""
        done = self.run()
        assert done["done"], done
        self.push("archive record")
        return done["record"]["archive_id"]

    def reclaim_plan(self, archive_id: str) -> dict:
        return sa.plan_reclaim(self.gov, archive_id, owner_ref=OWNER)

    def reclaim(self, archive_id: str, digest: str | None = None) -> dict:
        return sa.execute_reclaim(self.gov, archive_id, digest=digest or self.reclaim_plan(archive_id)["digest"], owner_ref=OWNER, actor="advisor.x")

    def cli(self, *argv: str) -> tuple[int, str, str]:
        return _cli("project", "scratch", *argv, "--workspace-root", str(self.gov))

    def cleanups(self) -> list[Path]:
        return sorted((self.gov / "5_tasks" / "records").rglob("scratch_cleanup_*.md"))


def _sparse(path: Path, size: int, data: dict[int, bytes]) -> None:
    with open(path, "wb") as handle:
        for at, blob in data.items():
            handle.seek(at)
            handle.write(blob)
        handle.truncate(size)


@pytest.fixture(params=[False, True], ids=["linux", "mac"])
def rig(request, tmp_path, monkeypatch):
    yield Rig(tmp_path, request.param, monkeypatch)


@pytest.fixture
def linux(tmp_path, monkeypatch):
    return Rig(tmp_path, False, monkeypatch)


@pytest.fixture
def mac(tmp_path, monkeypatch):
    return Rig(tmp_path, True, monkeypatch)


def _snapshot(root: Path) -> dict[str, tuple]:
    """独立于产品的逐项快照: 类型 / 权限 / 大小 / 内容 / 链接 / 修改时刻。"""
    out = {}
    for base, names, files in os.walk(root):
        names[:] = [n for n in names if n != ".git"]  # git status 会刷新 index 的时间戳
        for name in [*names, *files]:
            path = Path(base) / name
            st = path.lstat()
            rel = str(path.relative_to(root))
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(path))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", stat.S_IMODE(st.st_mode))
            elif stat.S_ISREG(st.st_mode):
                out[rel] = ("file", stat.S_IMODE(st.st_mode), st.st_size, _sha(path), st.st_mtime_ns)
            else:
                out[rel] = ("other",)
    return out


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(MB):
            digest.update(chunk)
    return digest.hexdigest()


def _usage(root: Path) -> int:
    seen = {(st.st_dev, st.st_ino): st.st_blocks * 512 for p in [root, *root.rglob("*")] for st in [p.lstat()]}
    return sum(seen.values())


def _refused(code: str, call, *args, **kwargs) -> str:
    with pytest.raises(sl.ScratchRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code, caught.value
    return str(caught.value)


# ===========================================================================
# 全链(命令行; 两端)
# ===========================================================================

def test_full_chain_from_the_command_line(rig):
    """预演 → 归档 → 核对 → 落账 → 回收预演 → 回收 → 旧路径查到 → 恢复 → 逐文件一致。同目录的 sdk 全程不动。"""
    before, sdk, usage = _snapshot(rig.target), _snapshot(rig.item / "sdk"), _usage(rig.target)
    host = ["--host", rig.host] if rig.host else []
    everything = _snapshot(rig.tmp)
    rc, out, err = rig.cli("archive", "--path", str(rig.target), *host)
    assert rc == 0 and "--confirm" not in out and _snapshot(rig.tmp) == everything, "预演零写入, 没有 Owner 依据不给确认码" + err
    rc, out, err = rig.cli("archive", "--path", str(rig.target), *host, "--owner-ref", OWNER)
    _show(f"---- 归档预演 [{rig.host or '本机'}] ----\n{out}{err}")
    digest = re.search(r"--confirm (sa1\.\S+)", out).group(1)
    assert rc == 0 and _snapshot(rig.tmp) == everything and not rig.root.exists()

    rc, out, err = rig.cli("archive", "--path", str(rig.target), *host, "--owner-ref", OWNER, "--confirm", digest, "--actor", "advisor.x")
    _show(f"---- 归档 exit {rc} ----\n{out}{err}")
    assert rc == 0 and _snapshot(rig.target) == before and _snapshot(rig.item / "sdk") == sdk, "归档不动原件"
    archive_id = re.search(r"arc_[0-9a-f]{16}", out).group(0)
    final = rig.root / archive_id
    assert sorted(p.name for p in final.iterdir()) == ["archive.tar.gz", "manifest.jsonl"] and not list((rig.root / ".partial").iterdir())
    assert [oct(p.stat().st_mode & 0o777) for p in (rig.root, final, final / "archive.tar.gz", final / "manifest.jsonl")] == ["0o700", "0o700", "0o600", "0o600"]
    assert (final / "archive.tar.gz").stat().st_size < usage + MB, "归档没有把空洞写成实数据"
    assert not _git(rig.gov, "status", "--porcelain").strip() and not _git(rig.gov, "log", "@{u}..HEAD", "--format=%h").strip()
    record_path, = (rig.gov / "5_tasks" / "records" / "scratch_archives").rglob("*.md")
    record = require_frontmatter(record_path)[0]
    assert record["source_path"] == str(rig.target) and record["task_id"] == "DEMO-1" and record["owner_ref"] == OWNER and record["archive_id"] == archive_id
    assert record["archive_sha256"] == _sha(final / "archive.tar.gz")
    for text in (record_path.read_text(encoding="utf-8"), (final / "manifest.jsonl").read_text(encoding="utf-8"), out):
        assert SECRET not in text, "记录 / 清单 / 输出只写路径、大小、校验值"

    everything = _snapshot(rig.tmp)
    rc, out, err = rig.cli("clean", "--archive-id", archive_id, "--owner-ref", OWNER)
    _show(f"---- 回收预演 ----\n{out}{err}")
    assert rc == 0 and _snapshot(rig.tmp) == everything
    digest = re.search(r"--confirm (sr1\.\S+)", out).group(1)
    history = record_path.read_bytes()
    rc, out, err = rig.cli("clean", "--archive-id", archive_id, "--owner-ref", OWNER, "--confirm", digest, "--actor", "advisor.x")
    _show(f"---- 回收 exit {rc} ----\n{out}{err}")
    assert rc == 0 and not rig.target.exists() and _snapshot(rig.item / "sdk") == sdk and record_path.read_bytes() == history
    result = require_frontmatter(rig.cleanups()[-1])[0]
    assert result["archive_id"] == archive_id and result["status"] == "finished" and json.loads(result["items"][0])["result"] == "deleted"
    assert not _git(rig.gov, "status", "--porcelain").strip()

    for old in (rig.target, rig.target / "快照 one" / "note.txt", rig.item):
        rc, out, _err = _cli("project", "where", "--workspace-root", str(rig.gov), "--path", str(old))
        assert rc == 0 and archive_id in out and "原件已回收" in out and "scratch restore" in out, out
    _show(f"---- 按旧路径查 ----\n{out}")
    rc, out, _err = _cli("project", "where", "--workspace-root", str(rig.gov), "--path", str(rig.item / "sdk"))
    assert archive_id not in out

    rc, out, err = rig.cli("restore", "--archive-id", archive_id, "--to", str(rig.target), *host)
    assert rc == 0 and not rig.target.exists(), err
    rc, out, err = rig.cli("restore", "--archive-id", archive_id, "--to", str(rig.target), *host, "--confirm", re.search(r"so1\.\S+", out).group(0))
    _show(f"---- 恢复 exit {rc} ----\n{out}{err}原占用 {usage}, 恢复后 {_usage(rig.target)}")
    assert rc == 0 and _snapshot(rig.target) == before and _usage(rig.target) <= usage + 64 * 1024, "稀疏文件恢复后不膨胀"
    assert (rig.target / "bin" / "run.sh").stat().st_ino == (rig.target / "bin" / "run-hard.sh").stat().st_ino
    if rig.mac:
        assert not rig.called.exists(), "源机上不调用 tar / stat / shasum / zstd / gzip"


def test_archive_opens_with_the_system_tar(linux):
    """不用 lybra 也能恢复: 记录里的 tar 命令解出来逐项一致, 稀疏文件仍稀疏。"""
    before = _snapshot(linux.target)
    done = linux.run()
    dest = linux.tmp / "by-tar"
    dest.mkdir()
    subprocess.run(["tar", "-xpzf", done["record"]["archive_path"], "-C", str(dest)], check=True, capture_output=True)
    assert _snapshot(dest) == before and _usage(dest) <= _usage(linux.target) + 64 * 1024
    assert "tar -xpzf" in done["record"]["manual_restore_command"]


def test_whole_item_can_be_archived_and_reclaimed(rig):
    before = _snapshot(rig.item)
    done = rig.run(rig.item)
    rig.push()
    assert done["done"] and rig.reclaim(done["record"]["archive_id"])["done"] and not rig.item.exists()
    assert "arc_" in _refused("source_missing", rig.reclaim_plan, done["record"]["archive_id"])
    plan = sa.plan_restore(rig.gov, done["record"]["archive_id"], rig.host, str(rig.item))
    sa.execute_restore(rig.gov, done["record"]["archive_id"], rig.host, str(rig.item), digest=plan["digest"])
    assert _snapshot(rig.item) == before


def test_large_file_is_streamed_not_loaded(tmp_path):
    """1.5 GiB 的稀疏文件加 48 MiB 实数据: 打包、核对、恢复全程内存峰值远小于文件。"""
    source = tmp_path / "src"
    source.mkdir()
    _sparse(source / "big.img", 1536 * MB, {n * 200 * MB: os.urandom(6 * MB) for n in range(8)})
    code = f"""
import os, resource, sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from tools.aipos_cli import validation_root_helper as h
base = {str(tmp_path)!r}
st = os.stat(base)
spec = {{"root": base, "real": base, "dev": st.st_dev, "ino": st.st_ino, "seconds": 600}}
rows = [r for r, _ in h.scratch_manifest({{**spec, "rel": "src", "hash": True}}) if "summary" not in r]
start = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
with open(base + "/a.tgz", "wb") as out:
    for _row, blob in h.scratch_pack({{**spec, "rel": "src", "rows": rows, "segment": 0, "segment_bytes": 4 << 20}}):
        out.write(blob)
with open(base + "/a.tgz", "rb") as stream:
    print(list(h.scratch_restore({{**spec, "rel": "back", "rows": rows, "bytes": 0, "tag": "t"}}, stream)))
print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    peak = int(out.stdout.split()[-1])
    _show(f"[流式] 文件 1536 MiB(实数据 48 MiB), 归档 {(tmp_path / 'a.tgz').stat().st_size // MB} MiB, 内存峰值 {peak} MiB")
    assert peak < 200 and _sha(tmp_path / "back" / "big.img") == _sha(source / "big.img") and _usage(tmp_path / "back") < 60 * MB


# ===========================================================================
# 中断与续做: 每种都不动原件
# ===========================================================================

def _small_segments(monkeypatch) -> list[int]:
    """每段 1 MiB, 并记下每次从第几段开始打包。"""
    decl = json.loads(json.dumps(sl.declaration()))
    decl["defaults"]["archive_segment_mb"] = 1
    monkeypatch.setattr(sl, "declaration", lambda: decl)
    starts: list[int] = []
    real = sa._frames

    def spy(scope, op, spec, payload=None):
        if op == "pack":
            starts.append(spec["segment"])
        return real(scope, op, spec, payload)

    monkeypatch.setattr(sa, "_frames", spy)
    return starts


def test_transfer_cut_keeps_original_and_resumes(mac, monkeypatch):
    before, starts = _snapshot(mac.target), _small_segments(monkeypatch)
    digest = mac.plan()["digest"]
    monkeypatch.setenv("FAKE_SSH", f"cut:{int(2.5 * MB)}")
    call = lambda: sa.execute_archive(mac.gov, mac.host, str(mac.target), digest=digest, owner_ref=OWNER, actor="advisor.x")  # noqa: E731
    first = call()
    _show(f"[传输中断] 停在 {first['stage']}: {first['error']}")
    assert not first["done"] and first["stage"] == "transfer" and _snapshot(mac.target) == before and not list(mac.root.glob("arc_*"))
    monkeypatch.delenv("FAKE_SSH")
    again = mac.plan()
    assert again["segments"] >= 1 and again["digest"] == digest, "重跑同一条命令就能接上"
    part = mac.root / ".partial" / again["archive_id"] / "archive.tar.gz"
    with open(part, "ab") as handle:
        handle.write(b"half a segment")  # 断电时可能多写了半段
    second = call()
    _show(f"[续传] 两次分别从第 {starts} 段开始")
    assert second["done"] and starts[0] == 0 and starts[1] == again["segments"]
    mac.push()
    assert mac.reclaim(second["record"]["archive_id"])["done"]


def test_checksum_pass_cut_resumes_without_rehashing(mac, monkeypatch):
    digest = mac.plan()["digest"]
    monkeypatch.setenv("FAKE_SSH", "cut:4000")
    monkeypatch.setenv("FAKE_SSH_OP", "scratch-manifest")
    seen: list[int] = []
    real = sa._manifest

    def spy(scope, place, **options):  # 预演那次照常, 只断算校验值的一次
        if not options.get("hash"):
            os.environ.pop("FAKE_SSH", None)
        elif not seen:
            os.environ["FAKE_SSH"] = "cut:4000"
        if options.get("hash"):
            seen.append(sum("sha256" in r for r in options["known"]))
        try:
            return real(scope, place, **options)
        finally:
            os.environ.pop("FAKE_SSH", None)

    monkeypatch.setattr(sa, "_manifest", spy)
    call = lambda: sa.execute_archive(mac.gov, mac.host, str(mac.target), digest=digest, owner_ref=OWNER, actor="a")  # noqa: E731
    first = call()
    assert not first["done"] and first["stage"] == "manifest"
    assert call()["done"] and seen[0] == 0 and seen[1] > 0, f"第二次带着上次已算好的 {seen}"


def test_known_checksum_is_not_trusted_after_a_change(linux):
    """内容改了而大小和修改时刻都改回原样: 续做时不沿用旧校验值。"""
    place = sa._locate(sl.resolve_scope(linux.gov), str(linux.target))
    scope = sl.resolve_scope(linux.gov)
    rows, _summary = sa._manifest(scope, place, hash=True)
    victim = linux.target / "bin" / "run.sh"
    st = victim.stat()
    victim.write_bytes(b"#!/bin/ba\n")
    os.utime(victim, ns=(st.st_atime_ns, st.st_mtime_ns))
    again, _summary = sa._manifest(scope, place, hash=True, known=rows)
    assert [r["path"] for r, s in zip(again, rows) if r.get("sha256") != s.get("sha256")] == ["bin/run-hard.sh", "bin/run.sh"]


def test_source_changing_during_transfer_stops(linux, monkeypatch):
    digest = linux.plan()["digest"]
    real = sa._receive

    def touch_first(plan, rows, sha):
        _write(linux.target / "many" / "f07.txt", "changed while archiving\n")
        return real(plan, rows, sha)

    monkeypatch.setattr(sa, "_receive", touch_first)
    done = sa.execute_archive(linux.gov, None, str(linux.target), digest=digest, owner_ref=OWNER, actor="a")
    assert not done["done"] and "many/f07.txt" in done["error"] and not list(linux.root.glob("arc_*"))
    monkeypatch.setattr(sa, "_receive", real)
    _refused("digest_mismatch", sa.execute_archive, linux.gov, None, str(linux.target), digest=digest, owner_ref=OWNER, actor="a")
    assert linux.run()["done"]


def test_no_space_before_and_during_transfer(linux, monkeypatch):
    before = _snapshot(linux.target)
    usage = shutil.disk_usage(linux.tmp)
    with monkeypatch.context() as patch:
        patch.setattr(sa.shutil, "disk_usage", lambda p: usage._replace(free=1000))
        rc, out, err = linux.cli("archive", "--path", str(linux.target), "--owner-ref", OWNER)
        assert rc == 1 and "空间不够" in out and "--confirm" not in out
    digest = linux.plan()["digest"]
    real = sa._frames

    def full(scope, op, spec, payload=None):
        for row in real(scope, op, spec, payload):
            if op == "pack":
                raise OSError(28, "No space left on device")
            yield row

    monkeypatch.setattr(sa, "_frames", full)
    done = sa.execute_archive(linux.gov, None, str(linux.target), digest=digest, owner_ref=OWNER, actor="a")
    _show(f"[写到一半磁盘满] 停在 {done['stage']}: {done['error']}")
    assert not done["done"] and done["stage"] == "transfer" and "空间不够" in done["error"] and _snapshot(linux.target) == before
    monkeypatch.setattr(sa, "_frames", real)
    assert linux.run()["done"]


def test_record_or_push_failure_blocks_reclaim_until_landed(linux):
    before = _snapshot(linux.target)
    records = linux.gov / "5_tasks" / "records"
    _write(records, "占位: 记录目录建不成")
    done = linux.run()
    assert not done["done"] and done["stage"] == "record" and _snapshot(linux.target) == before
    records.unlink()

    moved = linux.tmp / "origin-away.git"
    (linux.tmp / "origin.git").rename(moved)
    digest = linux.plan()["digest"]
    argv = ("archive", "--path", str(linux.target), "--owner-ref", OWNER, "--confirm", digest, "--actor", "a")
    rc, out, err = linux.cli(*argv)
    _show(f"[推送失败] exit {rc}\n{out}{err}")
    archive_id = re.search(r"arc_[0-9a-f]{16}", out).group(0)
    assert rc == 3 and _snapshot(linux.target) == before
    rc, out, err = linux.cli("clean", "--archive-id", archive_id, "--owner-ref", OWNER)
    assert rc == 1 and "还没有提交并推送" in out and "governance-commit" in out and "--confirm sr1" not in out
    moved.rename(linux.tmp / "origin.git")
    rc, out, err = linux.cli(*argv)
    assert rc == 0, "重跑同一条命令补推送" + out + err
    assert len(sa.archive_records(linux.gov)) == 1, "同一份归档不重复记"
    assert linux.reclaim(archive_id)["done"]


def test_governance_repo_without_remote_cannot_reclaim(linux):
    done = linux.run()
    _git(linux.gov, "remote", "remove", "origin")
    linux.commit()
    plan = linux.reclaim_plan(done["record"]["archive_id"])
    assert plan["digest"] is None and any("没有配置远端" in b for b in plan["blocks_reclaim"])


# ===========================================================================
# 回收前的反向检查
# ===========================================================================

@pytest.mark.parametrize("damage", ["flip", "truncate", "manifest", "swap-archive", "gone"])
def test_altered_archive_is_never_reclaimed_from(linux, damage):
    archive_id = linux.archived()
    before, final = _snapshot(linux.target), linux.root / archive_id
    digest = linux.reclaim_plan(archive_id)["digest"]
    packed = final / "archive.tar.gz"
    raw = packed.read_bytes()
    if damage == "flip":
        packed.write_bytes(raw[:len(raw) // 2] + bytes([raw[len(raw) // 2] ^ 1]) + raw[len(raw) // 2 + 1:])
    elif damage == "truncate":
        packed.write_bytes(raw[:-100])
    elif damage == "manifest":
        listing = (final / "manifest.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
        (final / "manifest.jsonl").write_text("".join(ln for ln in listing if "note.txt" not in ln), encoding="utf-8")
    elif damage == "swap-archive":
        packed.unlink()
        packed.symlink_to(linux.tmp / "elsewhere")
    else:
        packed.unlink()
    with pytest.raises(helper.ArchiveFault) as caught:
        linux.reclaim(archive_id, digest)
    assert caught.value.code == "archive_damaged"
    _show(f"[归档被改 {damage}] {caught.value}")
    assert _snapshot(linux.target) == before and not linux.cleanups()
    rc, out, err = linux.cli("clean", "--archive-id", archive_id, "--owner-ref", OWNER, "--confirm", digest)
    assert rc == 4 and _snapshot(linux.target) == before and "重新归档一次" in err

    done = linux.run()  # 原件还在: 坏的改名留着, 重做一份
    assert done["done"] and len(list(linux.root.glob("*.damaged-*"))) == 1
    linux.push()
    assert linux.reclaim(archive_id)["done"]


@pytest.mark.parametrize("how", ["same-size-and-time", "edited", "retyped", "chmod"])
def test_source_changed_after_archive_is_not_reclaimed(linux, how):
    archive_id = linux.archived()
    digest = linux.reclaim_plan(archive_id)["digest"]
    victim = linux.target / "快照 one" / "note.txt"
    st = victim.stat()
    if how == "same-size-and-time":  # 只有重算内容才看得出来
        victim.write_bytes(b"Z" * st.st_size)
        os.utime(victim, ns=(st.st_atime_ns, st.st_mtime_ns))
        _refused("digest_mismatch", linux.reclaim, archive_id, digest)  # 状态变更时刻不同了, 旧确认码作废
        message = _refused("blocked", linux.reclaim, archive_id)  # 新确认码也不行: 内容对不上归档
    else:
        if how == "edited":
            victim.write_text("new\n")
        elif how == "chmod":
            victim.chmod(0o600)
        else:
            victim.unlink()
            victim.symlink_to("/etc/hostname")
        plan = linux.reclaim_plan(archive_id)
        assert plan["digest"] is None
        message = _refused("blocked", linux.reclaim, archive_id, digest)
    _show(f"[归档后原件变了 {how}] {message}")
    assert "快照 one/note.txt" in message and len(_snapshot(linux.target)) > 40 and not linux.cleanups()
    done = linux.run()  # 说得清怎么接着做: 重新归档一次
    assert done["record"]["archive_id"] != archive_id
    linux.push()
    assert linux.reclaim(done["record"]["archive_id"])["done"]


def test_new_files_after_archive_stay_and_are_reported(rig):
    archive_id = rig.archived()
    extras = {"many/新 文件.txt": "later\n", "fresh dir/deep/a.txt": "later\n"}
    for rel, body in extras.items():
        _write(rig.target / rel, body)
    (rig.target / "new-link").symlink_to(rig.item / "sdk")
    os.mkfifo(rig.target / "pipe")
    plan = rig.reclaim_plan(archive_id)
    assert {"many/新 文件.txt", "fresh dir/deep/a.txt", "new-link", "pipe"} <= set(plan["extra"])
    done = rig.reclaim(archive_id)
    _show("\n".join(sl.render_results(done)))
    row = done["results"][0]
    assert done["done"] and row["result"] == "kept_files" and "新 文件.txt" in row["detail"]
    left = {k for k, v in _snapshot(rig.target).items() if v[0] != "dir"}
    assert left == {*extras, "new-link", "pipe"} and (rig.item / "sdk" / "emulator.bin").is_file()


def test_file_added_between_preview_and_confirm_voids_the_digest(linux):
    archive_id = linux.archived()
    digest = linux.reclaim_plan(archive_id)["digest"]
    _write(linux.target / "late.txt", "x")
    _refused("digest_mismatch", linux.reclaim, archive_id, digest)
    assert (linux.target / "userdata.img").is_file()


def test_process_in_use_blocks_archive_and_reclaim(rig):
    def busy() -> object:
        if rig.mac:
            _write(rig.tmp / "lsof.out", f"p4242\nn{rig.target}/userdata.img\n")
            return None
        return subprocess.Popen(["sleep", "60"], cwd=rig.target)

    def free(proc) -> None:
        if proc is None:
            (rig.tmp / "lsof.out").unlink()
        else:
            proc.terminate()
            proc.wait()

    proc = busy()
    try:
        assert rig.plan()["digest"] is None and any("有进程正在使用" in b for b in rig.plan()["blocks_archive"])
    finally:
        free(proc)
    archive_id = rig.archived()
    digest = rig.reclaim_plan(archive_id)["digest"]
    proc = busy()
    try:
        message = _refused("blocked", rig.reclaim, archive_id, digest)
        assert "有进程正在使用" in message and (rig.target / "userdata.img").is_file()
    finally:
        free(proc)
    other = None if rig.mac else subprocess.Popen(["sleep", "60"], cwd=rig.item / "sdk")
    try:
        assert rig.reclaim(archive_id)["done"], "同目录别的部分有人在用, 不连带拦住"
    finally:
        if other:
            free(other)


# --- 未结案卡与保留要求 -------------------------------------------------------

@pytest.mark.parametrize("mention, expected", [
    ("用 {item}/avd 数据/userdata.img", "named"), ("用 {item}/avd\\ 数据", "named"), ("整个 {item} 都要", "named"), ("`{item}/`", "named"),
    ("{item}/*.img", "named"), ("{item}/{{sdk,avd 数据}}", "named"), ("只读使用既有 {item}/sdk（以固定手册为准）", "other_part"),
    ("沿用 DEMO-1 的 SDK: {item}/sdk/bin", "other_part"), ("复用 DEMO-1 基础与隔离 AVD", "unclear"), ("depends: demo-1", "unclear"),
    ("另一张卡 DEMO-10 与 XDEMO-1", None), ("{item}/avd 数据-old/x", "other_part"), ("无关内容", None),
])
def test_unfinished_cards_that_mention_it(rig, mention, expected):
    archive_id = rig.archived()
    body = mention.format(item=rig.item)
    rig.box.card("DEMO-9", "pending", None)
    card = rig.gov / "5_tasks" / "queue" / "pending" / "demo-9.md"
    card.write_text(card.read_text(encoding="utf-8") + body + "\n", encoding="utf-8")
    rig.push()
    plan = rig.reclaim_plan(archive_id)
    blocks, notes = [b for b in plan["blocks_reclaim"] if "DEMO-9" in b], [n for n in plan["notes"] if "DEMO-9" in n]
    wanted = sa.text(f"mentions.{expected}", task_id="DEMO-9", state="pending", path=rig.target, owner="DEMO-1") if expected else None
    assert blocks == ([wanted] if expected in ("named", "unclear") else []) and notes == ([wanted] if expected == "other_part" else [])
    assert (plan["digest"] is None) == bool(blocks)
    if blocks:
        rig.box.card("DEMO-9", "withdrawn")
        card.unlink()
        rig.push()
        assert rig.reclaim_plan(archive_id)["digest"], "那张卡了结后可以接着做"


def test_card_state_retention_and_registration(linux):
    box = linux.box
    box.card("DEMO-1", "claimed", None)
    (linux.gov / "5_tasks" / "queue" / "completed" / "demo-1.md").unlink()
    plan = linux.plan()
    assert plan["digest"] is None and any("还没结束" in b for b in plan["blocks_archive"])
    (linux.gov / "5_tasks" / "queue" / "claimed" / "demo-1.md").unlink()
    box.card("DEMO-1", closed=OLD)
    archive_id = sa.execute_archive(linux.gov, None, str(linux.target), digest=sa.plan_archive(linux.gov, None, str(linux.target), owner_ref=OWNER, now=NOW)["digest"],
                                    owner_ref=OWNER, actor="a", now=NOW)["record"]["archive_id"]
    linux.push()
    assert any("保留 14 天" in b for b in linux.reclaim_plan(archive_id)["blocks_reclaim"]), "保留期内可归档, 不可回收"
    at = lambda: sa.plan_reclaim(linux.gov, archive_id, owner_ref=OWNER, now=NOW)  # noqa: E731
    assert at()["digest"]
    sl.apply_scratch_change(linux.gov, "keep", dry_run=False, actor="a", path=str(linux.target), purpose="长期样本", now=NOW)
    assert any("长期样本" in b for b in at()["blocks_reclaim"])
    sl.apply_scratch_change(linux.gov, "release", dry_run=False, actor="a", path=str(linux.target), now=NOW)
    assert at()["digest"]
    broken = linux.gov / "5_tasks" / "queue" / "pending" / "bad.md"
    _write(broken, "---\ntask_id: [\n---\n")
    assert at()["digest"] is None, "有在途卡读不出 = 不知道它要不要用 = 不删"


def test_preview_shows_retention_wording_and_documents(linux):
    card = linux.gov / "5_tasks" / "queue" / "completed" / "demo-1.md"
    card.write_text(card.read_text(encoding="utf-8") + "\n结束后保留SDK/AVD/日志。\n", encoding="utf-8")
    _write(linux.gov / "governance" / "history.md", f"证据在 {linux.target}/userdata.img\n")
    _write(linux.gov / "governance" / "other.md", f"见 {linux.item}/sdk/emulator.bin\n")
    plan = linux.plan()
    text = "\n".join(plan["notes"])
    assert "保留SDK/AVD/日志" in text and "governance/history.md" in text and "other.md" not in text and plan["digest"]


def test_archive_record_is_not_a_reference_that_blocks_cleaning(linux):
    """归档记录里写着原路径, 不让同一条目以后因此清不掉。"""
    archive_id = linux.archived()
    assert linux.reclaim(archive_id)["done"]
    linux.push()
    row = next(r for r in sl.assess(linux.gov)["items"] if r["rel"] == "demo-1")
    # AIPOS-F340: 目录里还有没归档的内容 = 待确认, 不是「被引用」
    assert [code for _v, code, _x in row["reasons"]] == ["content_kept", "closed"], row["reasons"]


# ===========================================================================
# 防误删: 自己攻击一遍
# ===========================================================================

def test_digests_are_bound_and_not_interchangeable(linux):
    archive = linux.plan()["digest"]
    archive_id = linux.archived()
    reclaim = linux.reclaim_plan(archive_id)["digest"]
    before = _snapshot(linux.target)
    for bad in (archive, "", archive.replace("sa1.", "sr1."), reclaim.replace("sr1.", "sa1."), reclaim[:-1] + "x"):
        _refused("digest_mismatch", sa.execute_reclaim, linux.gov, archive_id, digest=bad, owner_ref=OWNER, actor="a")
    for owner, code in (("someone else", "digest_mismatch"), ("", "digest_mismatch"), ("two\nlines", "digest_mismatch")):
        _refused(code, sa.execute_reclaim, linux.gov, archive_id, digest=reclaim, owner_ref=owner, actor="a")
    _refused("digest_mismatch", sa.execute_archive, linux.gov, None, str(linux.target), digest=reclaim, owner_ref=OWNER, actor="a")
    _refused("digest_mismatch", sl.execute, linux.gov, digest=reclaim, actor="a", paths=[str(linux.item)], owner_ref=OWNER)
    _refused("digest_mismatch", sa.execute_restore, linux.gov, archive_id, None, str(linux.box.drafts / "back"), digest=reclaim)
    _refused("archive_unknown", sa.plan_reclaim, linux.gov, "arc_0000000000000000", owner_ref=OWNER)
    rc, _out, err = linux.cli("clean", "--archive-id", archive_id, "--path", str(linux.target))
    assert rc == 1 and err and _snapshot(linux.target) == before and not linux.cleanups()


def test_paths_that_are_never_accepted(linux):
    outside = linux.tmp / "outside"
    _write(outside / "precious.txt", "根外")
    (linux.item / "escape").symlink_to(outside)
    (linux.box.drafts / "linked").symlink_to(outside)
    before = _snapshot(outside)
    for path, code in [(f"{linux.item}/../demo-1", "path_outside_roots"), (f"{linux.target}/./bin", "path_outside_roots"), (str(outside), "path_outside_roots"),
                       (str(linux.box.drafts), "path_outside_roots"), ("relative/dir", "path_outside_roots"), (str(linux.item) + "*", "path_not_listed"),
                       (str(linux.box.drafts / "nothing"), "path_not_listed")]:
        _refused(code, sa.plan_archive, linux.gov, None, path, owner_ref=OWNER)
    for path in (linux.item / "escape", linux.item / "escape" / "sub", linux.box.drafts / "linked", linux.target / "bin" / "run.sh", linux.item / "gone"):
        with pytest.raises(helper.ArchiveFault):
            linux.plan(path)
        rc, out, _err = linux.cli("archive", "--path", str(path), "--owner-ref", OWNER)
        assert rc == 4 and "--confirm" not in out
    assert _snapshot(outside) == before


def test_links_pointing_outside_are_archived_as_links_and_never_followed(rig):
    outside = rig.tmp / "outside"
    _write(outside / "precious.txt", "根外")
    (rig.target / "to-outside").symlink_to(outside)
    (rig.target / "to-file").symlink_to(outside / "precious.txt")
    before, usage = _snapshot(outside), rig.plan()["logical"]
    archive_id = rig.archived()
    listing = (rig.root / archive_id / "manifest.jsonl").read_text(encoding="utf-8")
    assert "precious.txt" in listing and _sha(outside / "precious.txt") not in listing and usage == rig.plan()["logical"]
    assert rig.reclaim(archive_id)["done"] and _snapshot(outside) == before


def test_directory_swapped_for_a_link_during_reclaim(linux, monkeypatch):
    """核对之后、动手之前把子目录换成指向根外的链接: 停下, 根外完好。"""
    archive_id = linux.archived()
    outside = linux.tmp / "outside"
    shutil.copytree(linux.target / "many", outside)
    before = _snapshot(outside)
    real = helper._mount_points
    armed = []

    def swap() -> list[str]:
        if armed and not (linux.tmp / "aside").exists():
            (linux.target / "many").rename(linux.tmp / "aside")
            (linux.target / "many").symlink_to(outside)
        return real()

    execute = sl.execute
    monkeypatch.setattr(sl, "execute", lambda *a, **k: (armed.append(1), execute(*a, **k))[1])
    monkeypatch.setattr(helper, "_mount_points", swap)
    done = linux.reclaim(archive_id)
    _show("\n".join(sl.render_results(done)))
    assert not done["done"] and done["results"][0]["result"] == "partial" and _snapshot(outside) == before and (linux.target / "tail.img").is_file()


def test_file_replaced_just_before_deletion_is_kept(linux, monkeypatch):
    archive_id = linux.archived()
    real = helper._unlink_listed

    def replace(base, row, out):
        if row["path"] == "many/f05.txt":
            (linux.target / "many" / "f05.txt").write_text("written at the last moment\n")
        return real(base, row, out)

    monkeypatch.setattr(helper, "_unlink_listed", replace)
    done = linux.reclaim(archive_id)
    assert not done["done"] and done["results"][0]["reason"] == sl.text("results.changed")
    assert (linux.target / "many" / "f05.txt").read_text() == "written at the last moment\n" and (linux.target / "many" / "f06.txt").is_file()


def test_reclaim_interrupted_half_way_resumes(rig, monkeypatch):
    archive_id = rig.archived()
    before = _snapshot(rig.target)
    if rig.mac:
        monkeypatch.setenv("FAKE_SSH", "cut:0")
        monkeypatch.setenv("FAKE_SSH_OP", "scratch-delete")
        done = rig.reclaim(archive_id)
        monkeypatch.delenv("FAKE_SSH")
        assert not done["done"] and done["results"][0]["result"] == "unknown"
    else:
        real, count = helper._unlink_listed, []

        def fail(base, row, out):
            count.append(1)
            if len(count) == 9:
                raise OSError(5, "Input/output error")
            return real(base, row, out)

        monkeypatch.setattr(helper, "_unlink_listed", fail)
        done = rig.reclaim(archive_id)
        monkeypatch.setattr(helper, "_unlink_listed", real)
        assert not done["done"] and done["results"][0]["result"] == "partial"
        left = _snapshot(rig.target)
        assert 0 < len(left) < len(before) and all(before[k] == v for k, v in left.items() if v[0] == "file")
    assert require_frontmatter(rig.cleanups()[-1])[0]["archive_id"] == archive_id
    rig.push()
    if rig.target.exists():
        rc, out, err = rig.cli("clean", "--archive-id", archive_id, "--owner-ref", OWNER)
        _show(f"[回收中断后] {out}{err}")
        assert rc == 0 and (rig.mac or "已经不在" in out)
        assert rig.reclaim(archive_id)["done"]
    assert not rig.target.exists() and (rig.item / "sdk" / "emulator.bin").is_file()


def test_only_one_operation_at_a_time(linux):
    archive_id = linux.archived()
    digest = linux.reclaim_plan(archive_id)["digest"]
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl,sys,time; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); time.sleep(60)",
                               str(linux.root / ".lock")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        _refused("busy", linux.reclaim, archive_id, digest)
        _refused("busy", linux.run)
        assert (linux.target / "userdata.img").is_file()
    finally:
        holder.terminate()
        holder.wait()
        holder.stdout.close()
    assert linux.reclaim(archive_id, digest)["done"], "持锁进程没了锁就放开, 不留死锁"


def test_archive_root_must_be_declared_and_separate(linux):
    link = linux.tmp / "store-link"
    link.symlink_to(linux.tmp)
    _git(linux.tmp, "init", "-q", str(linux.tmp / "repo"))
    for bad in (linux.item / "archives", linux.box.drafts, linux.tmp, linux.gov / "archives", linux.tmp / "repo" / "a", link / "x", Path("/etc/x"),
                linux.tmp / "a" / ".." / "b", Path("relative")):
        rc, out, err = linux.cli("set-archive-root", "--path", str(bad), "--confirm")
        assert rc == 1 and err, (bad, out, err)
        linux.box.project["scratch"] = {"archive_root": str(bad)}
        linux.box.save()
        with pytest.raises(sl.ScratchRefused):
            linux.plan()
    linux.box.project.pop("scratch")
    linux.box.save()
    assert "set-archive-root" in _refused("root_undeclared", linux.plan)
    good = linux.tmp / "store 2"
    rc, out, err = linux.cli("set-archive-root", "--path", str(good))
    assert rc == 0 and "scratch" not in json.loads((linux.gov / "project.json").read_text(encoding="utf-8"))
    rc, out, err = linux.cli("set-archive-root", "--path", str(good), "--confirm")
    assert rc == 0 and json.loads((linux.gov / "project.json").read_text(encoding="utf-8"))["scratch"] == {"archive_root": str(good)}, out + err
    linux.root = good
    assert linux.archived()


def test_other_machine_behind_the_same_name_is_refused(mac):
    archive_id = mac.archived()
    digest = mac.reclaim_plan(archive_id)["digest"]
    entry = mac.box.project["validation_roots"]["declarations"][0]
    entry["host_fingerprint"] = helper.host_fingerprint("another-machine")
    mac.box.save()
    _refused("other_host", mac.reclaim, archive_id, digest)
    assert (mac.target / "userdata.img").is_file()


def test_host_down_or_nonsense_answer(mac, monkeypatch):
    archive_id = mac.archived()
    monkeypatch.setenv("FAKE_SSH", "down")
    rc, out, err = mac.cli("clean", "--archive-id", archive_id, "--owner-ref", OWNER)
    assert rc == 1 and "fake-mac" in err and "--confirm" not in out


# --- 恶意 / 损坏的归档内容 ----------------------------------------------------

def _tar(*members: tuple[str, bytes, dict]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for name, data, fields in members:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            for key, value in fields.items():
                setattr(info, key, value)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _row(path: str, kind: str = "file", data: bytes = b"", **fields) -> dict:
    row = {"path": path, "type": kind, "mode": 0o755 if kind == "dir" else 0o777 if kind == "link" else 0o644, "size": len(data), "mtime_ns": 10**18}
    return {**row, **({"sha256": hashlib.sha256(data).hexdigest()} if kind == "file" else {}), **fields}


def test_restore_never_writes_outside_or_over(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    st = home.stat()
    spec = {"root": str(home), "real": str(home), "dev": st.st_dev, "ino": st.st_ino, "rel": "back", "bytes": 0, "tag": "t", "seconds": 60}
    top = (".", b"", {"type": tarfile.DIRTYPE, "mode": 0o755})
    link = {"type": tarfile.SYMTYPE, "mode": 0o777, "linkname": str(outside)}
    cases = {
        "清单与归档都写 ..": (_tar(top, ("../evil", b"x", {})), [_row("", "dir"), _row("../evil", data=b"x")]),
        "清单与归档都写绝对路径": (_tar(top, ("/evil", b"x", {})), [_row("", "dir"), _row("/evil", data=b"x")]),
        "先链接再往里写": (_tar(top, ("a", b"", link), ("a/evil", b"x", {})), [_row("", "dir"), _row("a", "link", link=str(outside)), _row("a/evil", data=b"x")]),
        "归档多一项": (_tar(top, ("a", b"x", {}), ("b", b"y", {})), [_row("", "dir"), _row("a", data=b"x")]),
        "归档少一项": (_tar(top), [_row("", "dir"), _row("a", data=b"x")]),
        "内容不同": (_tar(top, ("a", b"y", {})), [_row("", "dir"), _row("a", data=b"x")]),
        "权限不同": (_tar(top, ("a", b"x", {"mode": 0o777})), [_row("", "dir"), _row("a", data=b"x")]),
        "设备": (_tar(top, ("a", b"", {"type": tarfile.CHRTYPE})), [_row("", "dir"), _row("a")]),
        "不是归档": (b"junk", [_row("", "dir")]),
    }
    for name, (raw, rows) in cases.items():
        with pytest.raises((helper.ArchiveFault, OSError)):
            list(helper.scratch_restore({**spec, "rows": rows}, io.BytesIO(raw)))
        assert not list(home.iterdir()) and not list(outside.iterdir()) and not (tmp_path / "evil").exists(), name
    good = (_tar(top, ("a", b"x", {})), [_row("", "dir"), _row("a", data=b"x")])
    (home / "back").mkdir()
    _write(home / "back" / "mine", "x")
    with pytest.raises(helper.ArchiveFault) as caught:
        list(helper.scratch_restore({**spec, "rows": good[1]}, io.BytesIO(good[0])))
    assert caught.value.code == "restore_not_empty" and [p.name for p in home.rglob("*")] == ["back", "mine"]
    (home / "back" / "mine").unlink()
    list(helper.scratch_restore({**spec, "rows": good[1]}, io.BytesIO(good[0])))
    assert (home / "back" / "a").read_text() == "x"


def test_restore_targets(rig):
    archive_id = rig.archived()
    _refused("path_outside_roots", sa.plan_restore, rig.gov, archive_id, rig.host, str(rig.tmp / "anywhere"))
    with pytest.raises(helper.ArchiveFault) as caught:
        sa.plan_restore(rig.gov, archive_id, rig.host, str(rig.target))
    assert caught.value.code == "restore_not_empty"
    rc, _out, err = rig.cli("restore", "--archive-id", archive_id, "--to", str(rig.target), *(["--host", rig.host] if rig.host else []))
    assert rc == 4 and "已有内容" in err
    link = rig.item / "link"
    link.symlink_to(rig.tmp / "outside")
    for dest in (link, link / "x"):
        with pytest.raises(helper.ArchiveFault):
            sa.plan_restore(rig.gov, archive_id, rig.host, str(dest))


def test_restore_interrupted_leaves_target_untouched(mac, monkeypatch):
    archive_id = mac.archived()
    dest = mac.item / "back here"
    digest = sa.plan_restore(mac.gov, archive_id, mac.host, str(dest))["digest"]
    real = sa._frames

    def cut(scope, op, spec, payload=None):
        return real(scope, op, spec, io.BytesIO(payload.read(MB)) if payload else None)

    monkeypatch.setattr(sa, "_frames", cut)
    with pytest.raises(helper.ArchiveFault):
        sa.execute_restore(mac.gov, archive_id, mac.host, str(dest), digest=digest)
    assert not dest.exists() and not list(mac.item.glob(".lybra-restore*"))
    monkeypatch.setattr(sa, "_frames", real)
    sa.execute_restore(mac.gov, archive_id, mac.host, str(dest), digest=digest)
    assert _snapshot(dest) == _snapshot(mac.target)


# ===========================================================================
# 主机侧兼容与声明
# ===========================================================================

def test_unreadable_or_odd_entries(linux):
    (linux.target / "sealed").mkdir()
    _write(linux.target / "sealed" / "x", "x")
    (linux.target / "sealed" / "x").chmod(0)
    if os.access(linux.target / "sealed" / "x", os.R_OK):
        (linux.target / "sealed" / "x").unlink()  # 以能读一切的用户跑: 换成非 UTF-8 名字, 同样是读不全
        (linux.target / os.fsdecode(b"bad-\xff")).write_text("x")
    plan = linux.plan()
    assert plan["digest"] is None and any("读不出" in b for b in plan["blocks_archive"])


def test_helper_part_runs_on_the_python_macos_ships():
    """macOS 自带 python3 是 3.9: 送过去的那份文件须能按 3.9 语法解析, 且不 import 产品模块。"""
    tree = ast.parse(Path(helper.__file__).read_text(encoding="utf-8"), feature_version=(3, 9))
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not [m for m in imported if m.startswith("tools")]


def test_declared_texts_cover_every_code():
    decl = sl._verb_declaration()["texts"]
    helper_source, source = (Path(m.__file__).read_text(encoding="utf-8") for m in (helper, sa))
    for lang in ("zh", "en"):
        texts = decl[lang]["archive"]
        assert set(re.findall(r'ArchiveFault\("([a-z_]+)"', helper_source + source)) | {"target_missing"} == set(texts["faults"])
        assert set(re.findall(r'ArchiveRefused\("([a-z_]+)"', source)) == set(texts["refusals"])
        assert set(re.findall(r'out\["stage"\] = "([a-z]+)"', source)) == set(texts["stages"])


def test_time_limit_stops_cleanly(linux):
    place = sa._locate(sl.resolve_scope(linux.gov), str(linux.target))
    with pytest.raises(helper.ArchiveFault) as caught:
        list(sa._frames({"local": True}, "manifest", {**place["spec"], "seconds": 0, "hash": True}))
    assert caught.value.code == "time_limit"
    want = {**place["spec"], "rows": [r for r in sa._manifest({"local": True}, place, hash=True)[0]]}
    assert helper.scratch_reclaim_one(want, time.monotonic() - 1)["reason"] == "time_limit" and (linux.target / "userdata.img").is_file()
