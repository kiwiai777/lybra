"""AIPOS-F356 — 存量验证目录接管为发布目录: 预演、一次写入、谁都不能再按卡清理它, 接管前后与撤销之后都不失去保护。

靶场: F349 / F350 的假服务与假 ssh, 目录全在 tmp_path; 形状按真实情形去标识搬来: 一个旧验证目录上 23 条登记(过期、没过期、收口、没收口、卡没结束各有)、
128 个目录, 在跑包、回退包、配置、临时目录都在里面, 新版本的发布目录在另一处。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import service_release_rig as sr  # noqa: E402
from test_aipos_f251_release_surface import _show, rig  # noqa: E402,F401
from test_aipos_f350_release_dirs import OWNER, Server, _state  # noqa: E402
from test_aipos_f95_harness_launch import _land, _workstation  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root as vr  # noqa: E402
from tools.aipos_cli import workspace_config as wc  # noqa: E402

f251, f78 = sr.f251, sr.f251.f78
PAST, SOON = "2026-01-04T00:00:00Z", (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
#: 卡没结束的: 121 过期且没收口, 122 没过期但都收口, 123 过期且收口
OPEN_CARDS = {121, 122, 123}


class OldRoot(Server):
    """public = 旧验证目录 test-runs, 每张卡的运行目录 WEB-<n>/run-1(101–123 有登记, 之后的没有)。在跑 120, 上一版 119, 配置在 114/meter, 临时目录在 115/tmp。"""

    def __init__(self, svc: sr.Rig, *, folders: int = 24, host: str = f251.HOST) -> None:
        self.svc, self.gov, self.host = svc, svc.gov, host
        self.public, self.new = svc.tmp / "srv" / "test-runs", svc.tmp / "srv" / "deploy" / "releases"
        self.public.mkdir(), self.new.mkdir(parents=True)
        svc.root = self.new
        self.live, self.last = self.run(120), self.run(119)
        for n in (121, 122, 123, *range(101, 121), *range(124, 101 + folders)):  # 包的新旧看落盘先后: 120 最新, 其次 119
            self.card(f"WEB-{n}", queue="claimed" if n in OPEN_CARDS else "completed")
            self.run(n).mkdir(parents=True)
            if n > 123 or n in (114, 115):
                (self.run(n) / "notes.txt").write_text("scratch", encoding="utf-8")
            else:
                svc.package(str(n), folder=self.run(n))
        svc.old_dir, svc.old_package = self.live, self.live / "app-120.py"
        self.meter, self.jvm = self.run(114) / "meter", self.run(115) / "tmp"
        self.meter.mkdir(), self.jvm.mkdir()
        (self.meter / "device.yml").write_text("meter: 1\n", encoding="utf-8")
        (self.jvm / "hsperf").write_text("x", encoding="utf-8")
        self.register([self.entry(n) for n in range(101, 124)])
        if host == f251.HOST:
            assert self.cli("project", "validation-root", "set-host", "--host", host, "--ssh-alias", f251.ALIAS, "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")[0] == 0

    def run(self, n: int) -> Path:
        return self.public / f"WEB-{n}" / "run-1"

    def entry(self, n: int, *, base: Path | None = None, host: str = "", expires: str | None = None, finished: bool | None = None) -> dict[str, Any]:
        """一条登记; 缺省各种情形都有: 每 3 条一条没过期, 每 2 条一条没收口(没过期又没收口的 105、111、117, 卡都结束了)。"""
        done = (n % 2 == 0 or n == 123) if finished is None else finished
        return {"id": f"vr-web-{n}-executor-1", "host": host or self.host, "host_fingerprint": vr.helper.host_fingerprint(), "base": str(base or self.public), "task_id": f"WEB-{n}",
                "instance": f251.EXEC, "role_class": "executor", "owner_ref": f251.OWNER_REF, "declared_by": f251.ADVISOR, "declared_at": "2026-01-01T00:00:00Z",
                "expires_at": expires or (SOON if n % 3 == 0 or n == 122 else PAST), "revoked_at": None, "revoked_by": None, "revoke_reason": None,
                "runs": [{"run_id": "run-1", "candidate": "a" * 40, "started_at": "2026-01-01T00:00:00Z", "started_by": f251.EXEC,
                          "finished_at": "2026-01-02T00:00:00Z" if done else None, "finished_by": f251.EXEC if done else None}]}

    def register(self, entries: list[dict[str, Any]], **sections: Any) -> None:
        path, data = self.gov / "project.json", self.project()
        section = data.setdefault("validation_roots", {"declarations": []})
        section["declarations"] = [*(section.get("declarations") or []), *entries]
        path.write_text(json.dumps({**data, **sections}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        f78._git(self.gov, "add", "project.json"), f78._git(self.gov, "commit", "-qm", "registrations")

    def project(self) -> dict[str, Any]:
        return json.loads((self.gov / "project.json").read_text(encoding="utf-8"))

    def entries(self) -> list[dict[str, Any]]:
        return self.project()["validation_roots"]["declarations"]

    def directories(self, **over: Any) -> dict[str, list[str]]:
        return {"releases": [str(self.public)], "config": [str(self.meter)], **over}

    def declare(self, *extra: Any, confirm: bool = True, **over: Any) -> tuple[int, str]:
        """登记服务; confirm=False 只预演。"""
        path = self.svc.tmp / "service.json"
        path.write_text(json.dumps(self.svc.spec(**{"directories": self.directories(), **over})), encoding="utf-8")
        return self.cli("project", "release-target", "declare", "--id", sr.TARGET, "--host", self.host, "--service", path, "--owner-ref", f251.OWNER_REF,
                        "--actor", f251.ADVISOR, *extra, *(["--confirm"] if confirm else []))

    def cli(self, *argv: Any) -> tuple[int, str]:
        rc, out, err = self.svc.keep(f251._cli(*argv[:3], "--workspace-root", self.gov, *argv[3:]))
        return rc, out + err

    def scratch(self, *argv: Any, ok: int = 0, host: bool = True) -> str:
        return super().scratch(*argv, ok=ok, host=host and self.host == f251.HOST)

    def start(self) -> int:
        return self.svc.start([*self.svc.argv(), f"-Djava.io.tmpdir={self.jvm}", f"--meter={self.meter}/device.yml"])

    def take(self, **over: Any) -> str:
        rc, out = self.declare("--take-over", self.public, **over)
        assert rc == 0, out
        return out

    def revoke(self) -> str:
        rc, out = self.cli("project", "release-target", "revoke", "--id", sr.TARGET, "--reason", "不再发布", "--actor", f251.ADVISOR, "--confirm")
        assert rc == 0, out
        return out


@pytest.fixture()
def old(rig):  # noqa: F811
    svc = sr.Rig(rig)
    yield OldRoot(svc)
    svc.close()


@pytest.fixture()
def local(rig):  # noqa: F811
    """旧目录就在治理根所在的机器上(归位、到期清理只看本机)。"""
    svc = sr.Rig(rig)
    yield OldRoot(svc, host=vr.local_host_label())
    svc.close()


def _command(out: str) -> list[str]:
    """拒绝信息里那条接管命令, 去掉开头的 lybra。"""
    line, = [x for x in out.splitlines() if "--take-over" in x]
    return shlex.split(line[line.index("lybra project release-target"):])[1:]


def _view(rows: dict[str, dict[str, Any]], *numbers: int) -> dict[int, tuple[str, str]]:
    return {n: (rows[f"WEB-{n}/run-1"]["class"], rows[f"WEB-{n}/run-1"]["verdict"]) for n in numbers}


def test_take_over_then_update_and_go_back(rig):  # noqa: F811
    """验收: 23 条登记、128 个目录; 被拒时给的命令原样可用; 接管一次写入, 登记、文件、进程都不变; 接管后更新一次并实际退回一次。"""
    svc = sr.Rig(rig)
    try:
        old = OldRoot(svc, folders=128)
        pid, files, entries = old.start(), _state(old.public), old.entries()
        assert len(entries) == 23 and len(list(old.public.iterdir())) == 128
        rc, out = old.declare()
        _show(f"[没写接管] exit {rc}\n{out}")
        assert rc == 1 and "RT_ROOT_FORBIDDEN" in out and out.count("重叠") == 2
        before = (old.gov / "project.json").read_bytes()
        rc, out, err = f251._cli(*_command(out))
        _show(f"[接管预演] exit {rc}\n{out}{err}")
        assert rc == 0 and "未撤销的登记 23 条（14 条已过期），运行 23 次（11 次没收口）" in out and out.count("vr-web-") >= 23
        assert "WEB-121, WEB-122, WEB-123" in out and "scratch adopt" in out and (old.gov / "project.json").read_bytes() == before
        head = f78._git(old.gov, "rev-list", "--count", "HEAD")
        _show(f"[确认]\n{old.take()[-1500:]}")
        assert int(f78._git(old.gov, "rev-list", "--count", "HEAD")) == int(head) + 1  # 服务声明与接管标记同一次写入
        mark, = old.project()["validation_takeovers"]
        assert (mark["host"], mark["path"], mark["target_id"], mark["owner_ref"]) == (f251.HOST, str(old.public), sr.TARGET, f251.OWNER_REF)
        assert old.entries() == entries and _state(old.public) == files and svc.pid() == pid
        assert "已接管的旧验证目录" in old.cli("project", "release-target", "list")[1] and "已接管的旧验证目录" in old.cli("project", "validation-root", "list")[1]
        rows = old.rows()  # 还没登记用途: 有包的一个都不能回收
        assert all(r["verdict"] == "keep" for r in rows.values() if r["class"] in ("history", "running", "rollback")) and not old.code()

        out = old.adopt()
        _show(f"[登记用途]\n{out[:5000]}")
        rows = old.rows()
        assert _view(rows, 117, 118, 119, 120) == {117: ("history", "keep"), 118: ("history", "clearable"), 119: ("rollback", "keep"), 120: ("running", "keep")}
        assert _view(rows, 114, 115, 121, 122, 123) == {114: ("config", "keep"), 115: ("temporary", "keep"), 121: ("history", "keep"), 122: ("history", "keep"), 123: ("history", "keep")}
        assert old.entries() == entries and _state(old.public) == files and svc.pid() == pid

        rc, out = svc.apply(svc.planned("--package", svc.package("201")))
        assert rc == 0 and "version=201" in svc.wait_up(), out
        assert Path(svc.record()["release_dir"]).parent == old.new and _state(old.public) == files
        assert _view(old.rows(), 120)[120] == ("rollback", "keep")
        rc, out = svc.rollback()
        assert rc == 0 and "version=120" in svc.wait_up() and svc.verify()[0] == 0, out
        assert _view(old.rows(), 119, 120)[120] == ("running", "keep") and _state(old.public) == files and old.entries() == entries
    finally:
        svc.close()


def _cache(old: OldRoot, n: int) -> Path:
    """把这个运行目录换成只剩可再生的缓存: 平常的清理最先删的就是这种。"""
    (old.run(n) / f"app-{n}.py").unlink()
    path = old.run(n) / ".pytest_cache"
    f78._write(path / "CACHEDIR.TAG", "x"), f78._write(path / "v" / "cache" / "nodeids", "x" * 4096)
    return path


def test_per_card_cleaning_never_reaches_a_taken_directory(old):
    """验收: 接管后结案自动清理、平常清理都不碰它; 发布目标撤销之后也一样, 不退回按卡清理。对照: 接管前, 同样的缓存会被结案清掉。"""
    control, cache = _cache(old, 102), _cache(old, 104)
    assert sl.auto_clean(old.gov, "WEB-102", trigger="close", actor=f251.ADVISOR)["deleted"] and not control.exists()
    pid = old.start()
    old.take()
    files = _state(old.public)
    done = sl.auto_clean(old.gov, "WEB-104", trigger="close", actor=f251.ADVISOR)
    assert not done["deleted"] and not done["error"] and cache.is_dir() and _state(old.public) == files
    assert "仍原样保留" in old.revoke()
    done = sl.auto_clean(old.gov, "WEB-104", trigger="close", actor=f251.ADVISOR)
    assert not done["deleted"] and not done["error"]
    listing = json.loads(old.scratch("list", "--json"))
    mine = [r for r in listing["items"] if r["path"].startswith(str(old.public))]
    assert len(mine) >= 23 and {r["verdict"] for r in mine} == {"keep"} and all("声明" in r["reason"] for r in mine if r["path"] == str(old.run(104)))
    assert "不走清理" in old.scratch("clean", "--path", old.run(104), "--owner-ref", OWNER, ok=1)
    assert "--confirm" not in old.scratch("clean", "--path", old.run(104), "--owner-ref", OWNER, "--inside")
    assert not old.code() and _state(old.public) == files and old.svc.pid() == pid


def test_taken_but_not_listed_stays_as_it_is(old):
    """接管了、旧目录却没写进 releases(只用到里面的配置位置): 预演说明会原样保留, 一项都不进回收清单。"""
    old.start()
    out = old.take(directories={"config": [str(old.meter)]})
    assert "没有写进 `directories.releases`" in out
    rows = [r for r in json.loads(old.scratch("list", "--json"))["items"] if r["path"].startswith(str(old.public))]
    assert rows and {r["verdict"] for r in rows} == {"keep"} and not old.code()


@pytest.mark.parametrize("revoked", [False, True])
def test_tidying_expiry_and_archives_leave_it_alone(local, revoked):
    """验收: 归位、到期清理(只看本机)与归档后的回收都不碰接管过的目录; 归档只读, 仍可做。"""
    from tools.aipos_cli import file_tidy, scratch_archive

    old = local
    archives = old.svc.tmp / "archives"
    old.register([], scratch={"archive_root": str(archives)})
    _cache(old, 104), _cache(old, 106)
    assert [r for r in file_tidy.assess(old.gov, work=True)["items"] if r["area"] == "work" and r["category"] != file_tidy.KEEP and str(old.public) in r["path"]]  # 对照
    old.start()
    old.take()
    if revoked:
        old.revoke()
    files = _state(old.public)
    assert not [r for r in file_tidy.assess(old.gov, work=True)["items"] if r["area"] == "work" and r["category"] != file_tidy.KEEP and str(old.public) in r["path"]]
    done = sl.auto_clean(old.gov, "WEB-104", trigger="close", actor=f251.ADVISOR)
    assert not done["deleted"] and not done["error"]
    kept = scratch_archive.plan_archive(old.gov, None, str(old.run(106)), owner_ref=OWNER)
    made = scratch_archive.execute_archive(old.gov, None, str(old.run(106)), digest=kept["digest"], owner_ref=OWNER, actor=f251.ADVISOR)
    f78._git(old.gov, "push", "-q")
    ready = scratch_archive.plan_reclaim(old.gov, made["record"]["archive_id"], owner_ref=OWNER)
    _show(f"[归档后回收] {ready['blocks_reclaim']}")
    assert ready["digest"] is None and any(str(old.public) in b for b in ready["blocks_reclaim"])
    assert _state(old.public) == files


def test_a_running_validation_blocks_and_is_named(old):
    """反向: 登记没到期、卡没结束、运行没收口 = 拦住并点名, 什么都不写; 收口后放行。查不到的卡按没结束算。"""
    old.register([{**old.entry(121, expires=SOON, finished=False), "id": "vr-web-121-executor-2"}, {**old.entry(999, expires=SOON, finished=False)}])
    old.start()
    before = (old.gov / "project.json").read_bytes()
    for confirm in (False, True):
        rc, out = old.declare("--take-over", old.public, confirm=confirm)
        assert rc == 1 and "RT_STATE_CONFLICT" in out and "2 条登记的运行还在执行" in out and "validation_takeovers" not in old.project() and "release_targets" not in old.project()
    _show(out)
    assert "vr-web-105-executor-1：卡 WEB-105（completed）的运行" not in out and "查不到" in out
    commands = [shlex.split(x[x.index("lybra project validation-root"):])[1:] for x in out.splitlines() if "run-finish" in x]
    assert len(commands) == 2 and (old.gov / "project.json").read_bytes() == before
    for argv in commands:
        rc, out, err = f251._cli(*argv)
        assert rc == 0, out + err
    old.take()


def test_what_cannot_be_taken_over(old):
    """反向: 目录写错、上级或下级目录、别的主机、声明没用到、静态发布、发布根放在旧目录里, 都拒而且不写。"""
    from tools.aipos_cli.file_layout import project_name, work_root

    other = old.svc.tmp / "srv" / "elsewhere"
    old.register([{**old.entry(101, base=other, host="builder"), "id": "vr-web-101-executor-2"}, {**old.entry(102, base=other / "own"), "id": "vr-web-102-executor-2"}])
    assert old.declare(confirm=False)[0] == 1
    before = (old.gov / "project.json").read_bytes()
    for path, said in ((old.public.parent / "test-run", "不是主机"), (old.public.parent, "不是主机"), (old.run(120), "不是主机"), ("relative", "--take-over"),
                       (other, "登记在主机 builder 上"), (other / "own", "没有用到")):
        rc, out = old.declare("--take-over", old.public, "--take-over", path)
        assert rc == 1 and "RT_DECLARATION_INVALID" in out and said in out, out
    for root in (old.public, old.public / "releases", old.public.parent):
        for extra in ((), ("--take-over", old.public)):
            rc, out = old.declare(*extra, release_root=str(root), directories={"config": [str(old.meter)]})
            assert rc == 1 and "RT_ROOT_FORBIDDEN" in out and "release_root" in out, out
    rc, out = old.cli("project", "release-target", "declare", "--id", "site", "--host", f251.HOST, "--take-over", old.public, "--repo", "web", "--allow", "dist/", "--release-root", old.new,
                      "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")
    assert rc not in (0, 1) and "--service" in out, out
    assert (old.gov / "project.json").read_bytes() == before
    # 本项目放工作文件的标准目录不能交出去
    work = Path(work_root(project_name(old.gov)))
    old.register([{**old.entry(103, base=work, host=vr.local_host_label()), "id": "vr-web-103-executor-2"}])
    path = old.svc.tmp / "local.json"
    path.write_text(json.dumps(old.svc.spec(directories={"releases": [str(work)]})), encoding="utf-8")
    rc, out = old.cli("project", "release-target", "declare", "--id", "local", "--host", vr.local_host_label(), "--service", path, "--take-over", work,
                      "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")
    assert rc == 1 and "不能接管" in out, out


def test_validation_cannot_come_back(old):
    """接管后: 新登记、起运行都不能再指向它(上级、下级也不行), 给出标准目录; 已有的运行仍可收口, 撤销发布目标后照旧拦。"""
    old.start()
    old.take()
    _land(old.gov, f251.EXEC, "executor", _workstation(old.svc.tmp, old.gov, "seat", "executor", f251.EXEC))
    argv = ["project", "validation-root", "declare", "--host", f251.HOST, "--host-fingerprint", vr.helper.host_fingerprint(), "--task-id", f251.CARD, "--instance", f251.EXEC,
            "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm"]
    entries = old.entries()
    for _round in range(2):
        for base in (old.public, old.public / "next", old.meter.parent, old.public.parent):
            rc, out = old.cli(*argv, "--base", base)
            assert rc == 1 and "VR_BASE_FORBIDDEN" in out and "发布目录管理" in out and "--base" in out, out
        rc, out = old.cli("project", "validation-root", "run-start", "--id", "vr-web-122-executor-1", "--candidate", "b" * 40, "--actor", f251.EXEC, "--confirm")
        assert rc == 1 and "发布目录管理" in out, out
        assert old.entries() == entries
        if not _round:
            old.revoke()
    _show(out)
    rc, out = old.cli("project", "validation-root", "run-finish", "--id", "vr-web-105-executor-1", "--run-id", "run-1", "--actor", f251.ADVISOR, "--confirm")
    assert rc == 0 and next(e for e in old.entries() if e["id"] == "vr-web-105-executor-1")["runs"][0]["finished_at"], out
    rc, out = old.cli(*argv, "--base", old.svc.tmp / "srv" / "fresh")
    assert rc == 0, out  # 别处照常


def test_a_failed_write_leaves_the_old_protection(old, monkeypatch):
    """反向: 写到一半失败、写后复核不过 = project.json 逐字节还原, 旧登记照旧管着。"""
    old.start()
    old.declare(confirm=False)
    before, real = (old.gov / "project.json").read_bytes(), os.write
    calls = []

    def torn(fd: int, body: bytes) -> int:
        if not calls and b"validation_takeovers" in body:
            calls.append(real(fd, body[:200]))
            raise OSError(28, "No space left on device")
        return real(fd, body)

    monkeypatch.setattr(wc.os, "write", torn)
    rc, out = old.declare("--take-over", old.public)
    monkeypatch.undo()
    assert calls and rc != 0 and "No space left" in out and (old.gov / "project.json").read_bytes() == before, out
    from tools.aipos_cli import release_target as rt

    real_read, seen = rt._takeovers, []

    def broken(gov: Any, host: Any, *, project: Any = None) -> Any:
        if project is None and real_read(gov, host):
            seen.append(1)
            raise rt._err("RT_DECLARATION_INVALID", "复核不过(注入)")
        return real_read(gov, host, project=project)

    monkeypatch.setattr(rt, "_takeovers", broken)
    rc, out = old.declare("--take-over", old.public)
    monkeypatch.undo()
    assert seen and rc == 1 and (old.gov / "project.json").read_bytes() == before, out
    old.take()


def test_a_run_started_between_preview_and_confirm_is_seen(old, monkeypatch):
    """反向: 写入前在锁内按盘上现状再判一次 —— 预演之后才起的运行也拦得住。"""
    from tools.aipos_cli import workspace_config

    old.start()
    old.declare(confirm=False)
    real = workspace_config.update_project_json

    def late(root: Any, mutate: Any, **kw: Any) -> Any:
        monkeypatch.setattr(workspace_config, "update_project_json", real)
        old.register([{**old.entry(121, expires=SOON, finished=False), "id": "vr-web-121-executor-2"}])
        return real(root, mutate, **kw)

    monkeypatch.setattr(workspace_config, "update_project_json", late)
    rc, out = old.declare("--take-over", old.public)
    assert rc == 1 and "vr-web-121-executor-2" in out and "validation_takeovers" not in old.project(), out


def test_kept_directories_still_count_as_the_version_to_go_back_to(old):
    """点名保留的上一版仍认作回退版本, 不误推更早的; 卡没结束的旧包一起留下但不顶替。"""
    for n in (119, 114):
        old.scratch("keep", "--path", old.run(n), "--reason", "接管前保留", "--actor", f251.ADVISOR, "--confirm")
    newer = old.run(121) / "app-121.py"
    os.utime(newer, (1_770_000_000,) * 2)
    old.start()
    old.take()
    out = old.adopt()
    rows = old.rows()
    assert _view(rows, 118, 119, 120, 121) == {118: ("history", "clearable"), 119: ("rollback", "keep"), 120: ("running", "keep"), 121: ("rollback", "keep")}, out
    assert "它的卡还没结束" in out
    old.card("WEB-121")  # 之后卡结束了: 登记过的回退版到下次发布前都留着
    (old.gov / "5_tasks" / "queue" / "claimed" / "web-121.md").unlink()
    assert _view(old.rows(), 119, 121) == {119: ("rollback", "keep"), 121: ("rollback", "keep")}


def _finish_runs(old: OldRoot) -> None:
    for e in old.entries():
        if not e["runs"][0]["finished_at"]:
            assert old.cli("project", "validation-root", "run-finish", "--id", e["id"], "--run-id", "run-1", "--actor", f251.ADVISOR, "--confirm")[0] == 0


def test_a_stopped_service_keeps_its_configuration_and_temporary_directories(old):
    """服务停着、没有进程占用可看: 参数指到的配置与临时目录、在跑与回退的包仍不进回收清单; 别的历史版本照常可回收。"""
    old.svc.start([*old.svc.argv(), f"-Djava.io.tmpdir={old.jvm}", f"--meter={old.meter}/device.yml"])
    old.take(directories={"releases": [str(old.public)]})  # 配置没有另外写进声明
    old.adopt()
    _finish_runs(old)
    sr.fixture_procs.reap(old.svc.procs.pop(0))
    assert old.svc.pid() is None
    rows = old.rows()
    _show(str(_view(rows, 114, 115, 118, 119, 120)))
    assert {v for _c, v in _view(rows, 114, 115, 119, 120).values()} == {"keep"} and "启动参数" in rows["WEB-114/run-1"]["reason"] and "启动参数" in rows["WEB-115/run-1"]["reason"]
    code = old.code()
    assert code and str(old.run(118)) in old.said and not any(f"{old.run(n)}" in old.said for n in (114, 115, 119, 120, 121, 122, 123))
    files = {n: _state(old.run(n)) for n in (114, 115, 119, 120, 121, 122, 123)}
    old.clean(code)
    assert not old.run(118).exists() and all(_state(old.run(n)) == was for n, was in files.items())


def test_a_service_that_was_never_seen_running_keeps_everything(old):
    """反向: 服务一直停着、参数从没记下过 = 说不清它用着哪里, 一个都不进回收清单。"""
    old.take(directories={"releases": [str(old.public)]})
    out = old.adopt()
    _finish_runs(old)
    assert "没有记录说明上次跑的是哪一版" in out and {r["verdict"] for r in old.rows().values()} == {"keep"} and not old.code()


def test_parameters_never_leave_the_host(old):
    """参数只带出落在发布目录里的路径: 接管登记与输出里没有密码、令牌和别的参数值。"""
    old.svc.start([*old.svc.argv(), f"-Djava.io.tmpdir={old.jvm}", f"--db.url=jdbc:x://h/db?password={sr.SECRETS['arg']}&dir={old.meter}"])
    old.take()
    old.adopt()
    record, = (old.gov / "5_tasks" / "records" / "release_adoptions").rglob("*.md")
    body = record.read_text(encoding="utf-8") + "".join(old.svc.output)
    assert str(old.jvm) in record.read_text(encoding="utf-8") and str(old.meter) in body and not any(v in body for v in sr.SECRETS.values())


def test_alias_of_a_taken_directory_is_covered(old):
    """同一批文件还登记在一个符号链接写法下: 从那边列出来也判为保留。"""
    alias = old.svc.tmp / "srv" / "runs-link"
    alias.symlink_to(old.public)
    old.register([{**old.entry(104, base=alias, finished=True), "id": "vr-web-104-executor-2"}])
    _cache(old, 104)
    old.start()
    old.take()
    old.revoke()
    items = [i for i in json.loads(old.scratch("list", "--json"))["items"] if i["path"].startswith(str(alias))]
    assert items and {i["verdict"] for i in items} == {"keep"}
    assert not sl.auto_clean(old.gov, "WEB-104", trigger="close", actor=f251.ADVISOR)["deleted"]


def test_repeat_and_bad_marks(old):
    """再次声明同一服务不重复登记接管; 接管标记被改坏 = 登记、清理都拒, 不当作没接管。"""
    old.start()
    old.take()
    assert "以前已经接管过" in old.take(keep_rollback=2) and len(old.project()["validation_takeovers"]) == 1
    assert old.declare(keep_rollback=1)[0] == 0  # 不再写 --take-over 也可以
    good = old.project()["validation_takeovers"]
    for bad in (None, {}, [{**good[0], "path": "relative"}], [{**good[0], "extra": "x"}], [{k: v for k, v in good[0].items() if k != "host"}]):
        old.register([], validation_takeovers=bad)
        assert old.declare(confirm=False)[0] == 1 and "validation_takeovers" in old.scratch("clean", "--owner-ref", OWNER, ok=1)
        assert not sl.auto_clean(old.gov, "WEB-104", trigger="close", actor=f251.ADVISOR)["deleted"]


def test_english_messages(old, monkeypatch):
    from tools.aipos_cli.i18n import has_cjk
    from tools.schema_loader import code_repo_schema_root, load_schema

    texts = load_schema("verbs", code_repo_schema_root())["verbs"]["lybra_release"]["texts"]
    assert set(texts["zh"]["take_over"]) == set(texts["en"]["take_over"]) and not has_cjk(json.dumps(texts["en"]["take_over"], ensure_ascii=False))
    slots = lambda value: sorted(re.findall(r"\{(\w+)\}", value))  # noqa: E731
    assert all(slots(value) == slots(texts["en"]["take_over"][key]) for key, value in texts["zh"]["take_over"].items())
    monkeypatch.setenv("LYBRA_LANG", "en")
    out = old.declare(confirm=False)[1]
    assert "preview a takeover first" in out and "--take-over" in out


def test_f356_fixture_discovered_by_runall():
    from tools.aipos_cli.workspace_config import default_test_contract, is_test_file

    assert is_test_file("tests/test_aipos_f356_take_over.py", default_test_contract())
