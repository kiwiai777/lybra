"""AIPOS-F350 — 服务器上的发布目录: 存量接管、分类、按清单回收、回收后仍能退回。

靶场: F349 的假服务与假 ssh(service_release_rig), 目录全在 tmp_path; 不连真实主机。形状按真实情形去标识搬来: 一个公共目录下一张卡一个目录,
服务以完整包路径直接启动、没有 current 链接, 在跑目录里另有一份旧包备份, 存量目录没有任何发布记录。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import service_release_rig as sr  # noqa: E402
from test_aipos_f251_release_surface import _show, rig  # noqa: E402,F401
from test_aipos_f349_service_release import svc  # noqa: E402,F401
from test_aipos_f349_service_release_failures import RUN, UNIT, unit  # noqa: E402,F401
from tools.aipos_cli import release_dirs as rd  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402

f251, f78 = sr.f251, sr.f251.f78
OWNER = "Owner 12-31 定: 回收历史版本(靶场)"
MIB = 1 << 20


def _state(root: Path) -> dict[str, tuple]:
    """目录里每一项的内容与各种时间(不含访问时间)。"""
    out = {}
    for path in [root, *root.rglob("*")]:
        st = path.lstat()
        out[str(path)] = (st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, path.read_bytes() if path.is_file() and not path.is_symlink() else "")
    return out


class Server:
    """一台有存量目录的测试服务器。public = 公共目录, 在跑的是 WEB-20, 上一版是 WEB-19(在跑目录里另有它的备份)。"""

    def __init__(self, svc: sr.Rig) -> None:
        self.svc, self.gov, self.public = svc, svc.gov, svc.tmp / "srv" / "public"
        self.public.mkdir()
        self.live, self.last = self.public / "WEB-20", self.public / "WEB-19"
        svc.root = self.public
        self.card("WEB-19", "WEB-20")
        self.last.mkdir(), self.live.mkdir()
        old = svc.package("19", folder=self.last)
        old.write_text(old.read_text() + "#" * MIB + "\n", encoding="utf-8")
        svc.old_dir, svc.old_package = self.live, svc.package("20", folder=self.live)
        shutil.copy(old, self.live / "app-19.py.before")

    def card(self, *ids: str, queue: str = "completed", closed: str = "2026-01-05T00:00:00Z", body: str = "") -> None:
        for task_id in ids:
            f78._card(self.gov, task_id, queue, assigned=f251.EXEC, body=body or f"# {task_id}\n\n一张测试卡。\n",
                      extra={"project": f251.PROJECT, **({"closed_at": closed} if queue == "completed" else {})})

    def folder(self, name: str, **files: str) -> Path:
        """建一个目录; 键里的 __ = 点, 如 app_1__py = app_1.py。"""
        path = self.public / name
        path.mkdir(parents=True)
        for key, body in files.items():
            (path / key.replace("__", ".")).write_text(body, encoding="utf-8")
        return path

    def history(self, *numbers: int, **files: str) -> list[Path]:
        out = []
        for n in numbers:
            self.card(f"WEB-{n}")
            out.append(self.folder(f"WEB-{n}", **files))
            self.svc.package(str(n), folder=out[-1])
        return out

    def scratch(self, *argv: Any, ok: int = 0, host: bool = True) -> str:
        rc, out, err = self.svc.keep(f251._cli("project", "scratch", argv[0], "--workspace-root", self.gov, *(["--host", f251.HOST] if host else []), *argv[1:]))
        assert rc == ok, out + err
        return out + err

    def adopt(self, *argv: Any) -> str:
        out = self.scratch("adopt", *argv)
        code = re.search(r"--confirm (ra1\.\w+)", out).group(1)
        self.scratch("adopt", *argv, "--confirm", code, "--actor", f251.ADVISOR)
        return out

    def rows(self, *argv: Any, **kw: Any) -> dict[str, dict[str, Any]]:
        data = json.loads(self.scratch("list", "--json", *argv, **kw))
        assert data["complete"], data["problems"]
        self.notes = data["notes"]
        return {i["path"][len(str(self.public)) + 1:]: i for i in data["items"] if "class" in i and i["path"].startswith(str(self.public))}

    def classes(self) -> dict[str, str]:
        return {k: r["class"] for k, r in self.rows().items()}

    def code(self, *paths: Any, extra: tuple = (), owner: str | None = OWNER, ok: int = 0) -> str:
        argv = [a for p in paths for a in ("--path", p)] + (["--owner-ref", owner] if owner else []) + list(extra)
        out = self.scratch("clean", *argv, ok=ok)
        self.said, self.argv = out, argv
        found = re.search(r"--confirm (sc1\.\S+)", out)
        return found.group(1) if found else ""

    def clean(self, code: str, ok: int = 0) -> str:
        return self.scratch("clean", *self.argv, "--confirm", code, "--actor", f251.ADVISOR, ok=ok)

    def result(self) -> dict[str, Any]:
        """最近一次清理的结果记录。"""
        path = max((self.gov / "5_tasks" / "records" / "scratch_cleanups").rglob("*_result.md"), key=lambda p: p.stat().st_mtime_ns)
        meta = require_frontmatter(path)[0]
        return {**meta, "items": [json.loads(i) for i in meta["items"]]}


@pytest.fixture()
def server(rig):  # noqa: F811
    svc = sr.Rig(rig)
    yield Server(svc)
    svc.close()


def test_adopt_a_server_with_over_a_hundred_directories(server):
    """验收 ①: 一百多个存量目录接管后每个都有分类和依据, 目录内容与时间不变; 没有 ssh 别名时错误信息给出完整登记命令。"""
    svc = server.svc
    server.history(*range(21, 61))
    for n in range(61, 91):
        server.card(f"WEB-{n}")
        server.folder(f"WEB-{n}", notes__txt="scratch")
    for n in range(91, 106):
        server.card(f"WEB-{n}")
        server.folder(f"WEB-{n}", run__log="only copy", summary__txt="x")
    for n in range(39):
        server.folder(f"misc-{n}", app_x__py="?")
    server.card("WEB-110", queue="claimed")
    server.folder("WEB-110", notes__txt="now")
    pid, before = svc.start(), _state(server.public)

    rc, out, err = f251._cli("project", "scratch", "list", "--workspace-root", server.gov, "--host", f251.HOST)
    _show(f"[没登记过的主机] exit {rc}\n{out}{err}")
    assert rc == 1 and f"validation-root set-host --workspace-root <治理根> --host {f251.HOST} --ssh-alias" in err

    assert svc.declare()[0] == 0
    out = server.scratch("adopt")
    _show(f"[接管预演]\n{out[:6000]}\n…\n{out[-1200:]}")
    assert "只登记, 不搬动" in out and "旧包备份一模一样" in out  # 上一版凭在跑目录里的备份认出来
    server.adopt()
    rows = server.rows()
    count = {k: sum(r["class"] == k for r in rows.values()) for k in rd.CLASSES}
    _show(f"[接管后] {count}")
    assert count == {"running": 1, "rollback": 1, "history": 40, "unused_plan": 0, "temporary": 31, "evidence": 15, "config": 0, "data": 0, "unknown": 39}
    assert rows["WEB-20"]["class"] == "running" and str(pid) in rows["WEB-20"]["basis"]
    assert rows["WEB-19"]["class"] == "rollback" and "接管时登记" in rows["WEB-19"]["basis"] and rows["WEB-110"]["verdict"] == "keep"
    assert len(rows) == 127 and all(r["basis"].strip("-") and r["reason"] for r in rows.values())
    assert {r["verdict"] for k, r in rows.items() if k.startswith("misc")} == {"keep"} and {r["verdict"] for r in rows.values() if r["class"] == "evidence"} == {"keep"}
    assert _state(server.public) == before and svc.pid() == pid
    record, = (server.gov / "5_tasks" / "records" / "release_adoptions").rglob("*.md")
    assert len(require_frontmatter(record)[0]["items"]) == len(rows) and not f78._git(server.gov, "status", "--porcelain", "5_tasks/records")
    _rc, out, _err = f251._rt(svc.r, "list")
    assert str(server.live) in out and str(server.last) in out


def test_reclaim_history_then_release_and_go_back(server):
    """验收 ②: 按清单回收历史版本, 在跑的服务不受影响; 回收后照样更新, 并实际退回成功; 清单里的数与实际释放一致。"""
    svc = server.svc
    whole, *_rest = server.history(21, 22, 23)
    mixed, = server.history(24, start__sh="java -jar app", run__log="only copy")
    pid = svc.start()
    assert svc.declare()[0] == 0
    assert "接管" in server.rows()["WEB-21"]["reason"] and not server.code()  # 接管前一个都不能回收
    server.adopt()
    assert not server.code(owner=None) and "4 个发布目录可以回收" in server.said  # 没有 Owner 依据不进清单
    assert "须附 Owner 依据" in server.scratch("clean", "--path", whole, ok=1)
    code = server.code()
    _show(f"[预演]\n{server.said}")
    assert f"删 {whole}/app-21.py" in server.said and "依据: " in server.said and "风险: " in server.said and str(server.last) not in server.said
    freed = sum(p.stat().st_blocks * 512 for n in (21, 22, 23, 24) for p in server.public.glob(f"WEB-{n}/app-*"))
    out = server.clean(code)
    _show(f"[执行]\n{out}")
    assert not whole.exists() and sorted(p.name for p in mixed.iterdir()) == ["run.log", "start.sh"]
    done = server.result()
    assert done["freed_bytes"] == freed and done["status"] == "finished" and done["owner_ref"] == OWNER
    assert {p["path"] for i in done["items"] for p in i["packages"]} == {f"app-{n}.py" for n in (21, 22, 23, 24)}
    assert svc.pid() == pid and server.last.is_dir()
    assert svc.apply(svc.planned("--package", svc.package("25")))[0] == 0
    classes = server.classes()
    assert [k for k, c in classes.items() if c == "running" and "/" not in k][0].startswith("api-") and classes["WEB-20"] == "rollback"
    server.code()  # 更新之后刚停用的 20 是回退版本(缺省留一个), 更早的 19 这时才可回收
    assert "WEB-20" not in server.said and str(server.last) in server.said
    rc, out = svc.rollback()
    _show(f"[回收后退回]\n{out}")
    assert rc == 0 and "version=20" in svc.wait_up() and svc.verify()[0] == 0
    assert server.classes()["WEB-20"] == "running"


def test_three_releases_add_one_package_each_and_keep_the_declared_number(server):
    """验收 ④: 连续发布三次, 每次只多一份新包, 旧包不另拷; 保留的回退版本数 = 声明; 在跑与回退版本保存的参数不可删。"""
    svc = server.svc
    svc.start()
    assert svc.declare(keep_rollback=2)[0] == 0
    server.adopt()
    made = []
    for n, version in enumerate(("31", "32", "33"), start=1):
        packages = len(list(server.public.rglob("app-*.py")))
        assert svc.apply(svc.planned("--package", svc.package(version)))[0] == 0
        assert len(list(server.public.rglob("app-*.py"))) == packages + 1 and not list(server.public.rglob("app-20*"))[1:]
        made.append(Path(svc.record()["release_dir"]).name)
    rows = server.rows()
    kinds = {name: rows[name]["class"] for name in (*made, "WEB-20", "WEB-19")}
    _show(f"[三次发布后] {kinds}")
    assert kinds == {made[2]: "running", made[1]: "rollback", made[0]: "rollback", "WEB-20": "history", "WEB-19": "history"}
    states = {k: r["class"] for k, r in rows.items() if k.startswith(".lybra-service")}
    assert sorted(states.values()) == ["rollback", "rollback", "running"] and all(rows[k]["verdict"] == "keep" for k in states)
    assert server.rows()["WEB-20"]["verdict"] == "keep"  # 进程的工作目录还在这里
    server.code()
    assert "WEB-19" in server.said and all(name not in server.said for name in (*made, "WEB-20"))


def _stuck(server: Server, name: str, *said: str) -> None:
    row = server.rows()[name]
    _show(f"[{name}] {row['class']}: {row['basis']} / {row['reason']}")
    assert row["verdict"] == "keep" and all(s in row["basis"] + row["reason"] + " ".join(row["risk"]) for s in said), row
    before = _state(server.public / name)
    server.code()
    assert f"{server.public / name}/" not in server.said
    assert "不能删" in server.scratch("clean", "--path", server.public / name, "--owner-ref", OWNER, ok=1)
    assert _state(server.public / name) == before


def test_records_say_history_but_the_process_uses_it(server):
    """反向: 登记的在跑版本与实际不符时, 实际在用的不删, 登记的那版也留着, 并说明不一致。"""
    svc = server.svc
    old, other = server.history(41, 42)
    svc.start()
    assert svc.declare()[0] == 0
    server.adopt("--rollback", server.last)
    assert server.classes()["WEB-41"] == "history"
    svc.restart(svc.argv(old / "app-41.py"))
    rows = server.rows()
    assert rows["WEB-41"]["class"] == "running" and "与实际不符" in " ".join(rows["WEB-41"]["risk"]) and rows["WEB-20"]["class"] == "rollback"
    _stuck(server, "WEB-41", "正在用这里的包")
    extra = sr.fixture_procs.spawn([sys.executable, "-c", "import time; time.sleep(600)", f"{other}/app-42.py"], env={**svc.env()})
    svc.procs.append(extra)
    time.sleep(0.2)
    _stuck(server, "WEB-42", "有进程正在使用")


def test_places_that_still_point_at_a_version_protect_it(server):
    """反向: 启动配置写到(含用变量拼的路径)、别处有链接指向、在途卡要用的历史版本都不删。"""
    svc = server.svc
    server.history(43, 44, 45, 46, 47)
    svc.start()
    unit = svc.r["tmp"] / "home" / ".config" / "systemd" / "user" / "next.service"
    f78._write(unit, "[Service]\nEnvironment=BASE=/srv\nExecStart=/usr/bin/java -jar ${BASE}/WEB-43/app-43.py\n")
    declared = svc.tmp / "srv" / "conf.d"
    f78._write(declared / "next.env", f"PACKAGE={server.public}/WEB-44/app-44.py\n")
    (server.public / "current").symlink_to(server.public / "WEB-45")
    server.card("WEB-120", queue="pending", body=f"# WEB-120\n\n在 {server.public}/WEB-46 上接着验证。\n")
    f78._write(server.gov / "governance" / "history.md", f"WEB-47 发布在 {server.public}/WEB-47/app-47.py。\n")
    assert svc.declare(directories={"config": [str(declared)]})[0] == 0
    server.adopt()
    _stuck(server, "WEB-43", "启动配置", str(unit))
    _stuck(server, "WEB-44", "启动配置", "next.env")
    _stuck(server, "WEB-45", "链接指向它", "current")
    _stuck(server, "WEB-46", "WEB-120")
    assert server.rows()["current"]["class"] == "unknown"
    row = server.rows()["WEB-47"]
    assert row["verdict"] == "clearable" and "history.md 提到过它" in " ".join(row["risk"])  # 治理文档提到旧版本只作风险写明


def test_change_after_the_preview_skips_only_that_directory(server):
    """反向: 预演后包变了、目录换成符号链接、多出文件的都不删, 别的照删; 换掉 Owner 依据确认码作废。"""
    svc = server.svc
    changed, swapped, fine, grown = server.history(51, 52, 53, 54)
    svc.start()
    assert svc.declare()[0] == 0
    server.adopt()
    code = server.code()
    (changed / "app-51.py").write_text("print('rebuilt')\n", encoding="utf-8")
    away = svc.tmp / "elsewhere"
    swapped.rename(away)
    swapped.symlink_to(away)
    (grown / "new.log").write_text("evidence", encoding="utf-8")
    argv, server.argv = server.argv, ["--owner-ref", "另一条依据"]
    assert "对不上" in server.clean(code, ok=1)
    server.argv = ["--owner-ref", ""]
    assert "对不上" in server.clean(code, ok=1) and fine.exists()
    server.argv = argv
    out = server.clean(code)
    _show(f"[预演后有变化]\n{out}")
    assert not fine.exists() and (changed / "app-51.py").is_file() and (away / "app-52.py").is_file() and swapped.is_symlink()
    assert (grown / "app-54.py").is_file() and out.count("跳过") == 3


def test_packages_need_an_identical_copy_on_the_declared_host(server):
    """反向(跨主机): 声明了保留位置后, 那里没有、内容不同、连不上的包都不删; 执行前再比一次; 一致的才删, 记录带 SHA-256 与保留副本。"""
    svc = server.svc
    server.history(61, 62, 63, 64)
    temp = server.folder("WEB-65", run__log="only copy")
    server.card("WEB-65")
    shutil.copy(server.public / "WEB-61" / "app-61.py", temp / "app-61.py")
    kept = svc.tmp / "builder" / "packages"
    kept.mkdir(parents=True)
    for n in (61, 64):
        shutil.copy(server.public / f"WEB-{n}" / f"app-{n}.py", kept / f"release-{n}.py")
    twin = (server.public / "WEB-62" / "app-62.py").read_text()
    (kept / "app-62.py").write_text(twin.replace("version", "Version", 1), encoding="utf-8")
    svc.start()
    assert f251._cli("project", "validation-root", "set-host", "--workspace-root", server.gov, "--host", "builder", "--ssh-alias", "builder-alias",
                     "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")[0] == 0
    assert svc.declare(kept_packages=[{"host": "builder", "path": str(kept)}])[0] == 0
    server.adopt()
    _stuck(server, "WEB-62", "没有找到大小与 SHA-256 都一致的包")
    _stuck(server, "WEB-63", "没有找到大小与 SHA-256 都一致的包")
    code = server.code()
    _show(f"[跨主机比对]\n{server.said}")
    assert f"保留副本 builder:{kept}/release-61.py" in server.said and str(temp / "app-61.py") in server.said
    (kept / "release-64.py").write_text("gone bad", encoding="utf-8")  # 预演后保留副本变了
    out = server.clean(code)
    _show(out)
    assert not (server.public / "WEB-61").exists() and (server.public / "WEB-64" / "app-64.py").is_file()
    assert sorted(p.name for p in temp.iterdir()) == ["run.log"]  # 证据目录里只删重复的包
    assert all(p["kept_copy"].startswith("builder:") and len(p["sha256"]) == 64 for i in server.result()["items"] if i["result"] in ("deleted", "kept_files") for p in i["packages"])
    ssh = svc.tmp / "fakebin" / "ssh"
    ssh.write_text(ssh.read_text().replace('alias="$1"', 'alias="$1"; [ "$alias" = builder-alias ] && { echo "no route" >&2; exit 255; }', 1), encoding="utf-8")
    shutil.copy(server.public / "WEB-64" / "app-64.py", kept / "release-64.py")
    _stuck(server, "WEB-64", "保留位置没有查成", "no route")


def test_a_package_is_never_its_own_retained_copy(server):
    """反向: 保留位置写成同一台主机、又把发布目录包在里面时, 历史版本不能拿自己(或另一个历史版本)当副本。"""
    svc = server.svc
    first, second = server.history(66, 67)
    shutil.copy(first / "app-66.py", second / "app-67.py")
    svc.start()
    assert svc.declare(kept_packages=[{"host": f251.HOST, "path": str(server.public.parent)}])[0] == 0
    server.adopt()
    _stuck(server, "WEB-66", "没有找到大小与 SHA-256 都一致的包")
    _stuck(server, "WEB-67", "没有找到大小与 SHA-256 都一致的包")
    kept = server.public.parent / "kept"
    kept.mkdir()
    shutil.copy(first / "app-66.py", kept / "app-66.py")
    assert {server.rows()[n]["verdict"] for n in ("WEB-66", "WEB-67")} == {"clearable"}  # 同一台机器上发布目录之外的一份算数


def test_interrupted_run_resumes_without_touching_anything_else(server):
    """验收 ⑤: 只删目录里的包, 其余原样; 中途断线后重跑接着做, 不重复、不多删。"""
    svc = server.svc
    dirs = server.history(71, 72, 73, notes__txt="stay", start__sh="x")
    svc.start()
    assert svc.declare()[0] == 0
    server.adopt()
    rest = {p: _state(p) for d in dirs for p in (d / "notes.txt", d / "start.sh")}
    code = server.code(*dirs)
    ssh = svc.tmp / "fakebin" / "ssh"
    good = ssh.read_text()
    ssh.write_text(f"#!{sys.executable}\n" + CUT_AFTER_FIRST, encoding="utf-8")
    out = server.clean(code, ok=4)
    _show(f"[断线]\n{out}")
    left = [d for d in dirs if any(d.glob("app-*"))]
    assert len(left) == 2
    ssh.write_text(good, encoding="utf-8")
    assert "跳过" in server.clean(code) and not any(any(d.glob("app-*")) for d in dirs)  # 同一个确认码接着做, 已删的那项跳过
    assert {p: _state(p) for p in rest} == rest and server.result()["status"] == "finished"
    assert not server.code()


CUT_AFTER_FIRST = '''
import os, re, subprocess, sys
if "scratch-delete" not in sys.argv[3]:
    os.execvp("sh", ["sh", "-c", sys.argv[3]])
proc = subprocess.Popen(["sh", "-c", "exec " + sys.argv[3]], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
size = int(re.search(r"' (\\d+) [0-9a-f]{64} ", sys.argv[3]).group(1))
proc.stdin.write(sys.stdin.buffer.read(size) + sys.stdin.buffer.readline())
proc.stdin.flush()
sys.stdout.buffer.write(proc.stdout.readline())
sys.stdout.flush()
proc.stdin.close()
proc.wait()
sys.exit(255)
'''


def test_previews_that_never_ran_can_go_and_saved_parameters_stay(server):
    """交接约束: 没执行过的预演留下的小目录证明没用过才清; 在途卡的、执行过的都不删。"""
    svc = server.svc
    svc.start()
    assert svc.declare()[0] == 0
    server.adopt()
    svc.planned("--package", svc.package("81"))
    ran = svc.planned("--package", svc.package("82"))
    assert svc.apply(ran)[0] == 0
    states = {k: r for k, r in server.rows().items() if k.startswith(".lybra-service")}
    assert sorted(r["class"] for r in states.values()) == ["running", "unused_plan"] and {r["verdict"] for r in states.values()} == {"keep"}
    server.card("WEB-3")
    for path in (server.gov / "5_tasks" / "queue" / "claimed").glob("web-3.md"):
        path.unlink()
    assert {r["verdict"] for k, r in server.rows().items() if k.startswith(".lybra-service")} == {"keep"}  # 它的审计卡还没结束
    for path in (server.gov / "5_tasks" / "queue").glob("[!c]*/web-3r.md"):
        path.unlink()
    unused, = [k for k, r in states.items() if r["class"] == "unused_plan"]
    used, = [k for k, r in states.items() if r["class"] == "running"]
    rows = server.rows()
    _show(f"[结案后] {rows[unused]}")
    server.code()
    assert unused in server.said and used not in server.said
    server.clean(server.code())
    assert not (server.public / unused).exists() and (server.public / used / "before.json").is_file()


def test_unclear_service_keeps_every_version(server):
    """拿不准就都留: 服务停着又没有记录、认出两个进程、看不到别人的进程用哪个目录的同名包。"""
    svc = server.svc
    server.history(91, 92)
    assert svc.declare()[0] == 0
    _rc, out, err = f251._cli("project", "scratch", "list", "--workspace-root", server.gov, "--host", f251.HOST, "--json")
    assert "没有在运行" in " ".join(json.loads(out)["notes"])
    assert not server.code()
    svc.start()
    server.adopt()
    assert server.rows()["WEB-91"]["verdict"] == "clearable"
    second = sr.fixture_procs.spawn(svc.argv(server.last / "app-19.py")[:2] + [f"--port={sr.free_port()}", "--scan.enabled=true", f"--starts={svc.starts}"], env=svc.env())
    svc.procs.append(second)
    time.sleep(0.5)
    _stuck(server, "WEB-91", "认出不止一个进程")


def test_unreadable_declared_configuration_keeps_every_version(server):
    """声明的配置文件太大读不全: 不知道写到了哪一版, 历史版本都留。"""
    svc = server.svc
    server.history(98)
    svc.start()
    big = svc.tmp / "srv" / "conf.d" / "big.yml"
    f78._write(big, "x: 1\n" * 500_000)
    assert svc.declare(directories={"config": [str(big.parent)]})[0] == 0
    server.adopt()
    _stuck(server, "WEB-98", "big.yml", "读不出或太大")


def test_processes_of_other_users_are_reported_and_doubtful_directories_stay(server, monkeypatch):
    svc = server.svc
    server.history(93, 94)
    svc.start()
    assert svc.declare()[0] == 0
    server.adopt()
    scan = sl._run_op

    def seen(scope, op, spec, *a, **k):
        answer = scan(scope, op, spec, *a, **k)
        if op == "scan" and "unseen" in answer:
            answer["unseen"] = {"count": 2, "users": ["deploy"], "names": ["app-93.py"]}
        return answer

    monkeypatch.setattr(sl, "_run_op", seen)
    _stuck(server, "WEB-93", "deploy", "app-93.py")
    assert server.rows()["WEB-94"]["verdict"] == "clearable" and "2 个其他用户的进程" in " ".join(server.notes)


def test_places_are_declared_separately_and_only_two_kinds_are_listed(server):
    """R1: 五类位置分开声明; 配置、数据、证据不进回收清单, 平常的临时目录清理也碰不到声明过的位置。"""
    svc = server.svc
    for name in ("uploads", "conf", "audit-2026"):
        server.folder(name, a__txt="x")
    temp = svc.tmp / "srv" / "try"
    server.card("WEB-95")
    (temp / "WEB-95").mkdir(parents=True)
    (temp / "WEB-95" / "note.txt").write_text("x")
    svc.start()
    kinds = {"temporary": [str(temp), str(svc.tmp / "not-yet")], "data": [str(server.public / "uploads")], "config": [str(server.public / "conf")], "evidence": [str(server.public / "audit-2026")]}
    for bad, said in (({"cache": []}, "directories"), ({"releases": [str(temp)], "temporary": [str(temp)]}, "不能同时归两类"), ({"temporary": ["/etc/demo"]}, "系统目录"),
                      ({"data": [str(server.public.parent)]}, "从不回收")):
        rc, out, err = svc.declare(directories=bad)
        assert rc == 1 and said in out + err, out + err
    assert svc.declare(keep_rollback=0)[0] == 1 and svc.declare(kept_packages=["x"])[0] == 1
    assert svc.declare(directories=kinds)[0] == 0
    server.adopt()
    rows = server.rows()
    assert {n: (rows[n]["class"], rows[n]["verdict"]) for n in ("uploads", "conf", "audit-2026")} == {"uploads": ("data", "keep"), "conf": ("config", "keep"), "audit-2026": ("evidence", "keep")}
    listing = server.scratch("list")
    _show(listing[-3500:])
    assert f"[临时验证] {temp}/WEB-95" in listing
    assert "须附 Owner 依据" in server.scratch("clean", "--path", temp / "WEB-95", ok=1)
    server.clean(server.code(temp / "WEB-95"))
    assert not (temp / "WEB-95").exists() and (server.public / "uploads" / "a.txt").is_file()


def test_automatic_cleaning_and_archiving_never_reach_release_places(server):
    """边界: 结案自动回收、归位与归档的范围里没有发布目录; 声明过的位置落在别的临时根里也留下。"""
    svc = server.svc
    server.history(96)
    svc.start()
    assert svc.declare()[0] == 0
    server.adopt()
    scope = sl.resolve_scope(server.gov, None)
    assert not scope["services"] and all("releases" not in r["kinds"] for r in scope["roots"])
    before = _state(server.public / "WEB-96")
    done = sl.auto_clean(server.gov, "WEB-96", trigger="close", actor=f251.ADVISOR)
    assert not done["deleted"] and not done["error"] and _state(server.public / "WEB-96") == before


def test_guard_for_ordinary_roots(server, monkeypatch):
    """声明的位置落在普通工作根里: 平常的清理判为保留。"""
    from tools.aipos_cli import validation_root as vr
    from tools.aipos_cli.file_layout import draft_roots

    svc = server.svc
    work = Path(draft_roots(server.gov)[0][0])
    server.card("WEB-97")
    (work / "WEB-97" / "releases").mkdir(parents=True)
    (work / "WEB-97" / "releases" / "x").write_text("x")
    path = svc.tmp / "local.json"
    path.write_text(json.dumps(svc.spec(release_root=str(work / "WEB-97" / "releases"))), encoding="utf-8")
    rc, out, err = f251._rt(svc.r, "declare", "--id", "local", "--host", vr.local_host_label(), "--service", path, "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")
    assert rc == 0, out + err
    report = sl.assess(server.gov, scope=sl.resolve_scope(server.gov))
    row, = [r for r in report["items"] if r["path"] == str(work / "WEB-97")]
    assert row["verdict"] == "keep" and row["reasons"][0][1] == "declared_place"


def test_systemd_version_for_the_next_start_is_protected(unit):  # noqa: F811
    """systemd 服务: 正在跑的与单元下次会启动的都护住(单元改了还没重启)。"""
    for n in ("17", "18", "19"):
        (unit.root / f"WEB-{n}").mkdir()
        unit.package(n, folder=unit.root / f"WEB-{n}")
        f78._card(unit.gov, f"WEB-{n}", "completed", assigned=f251.EXEC, extra={"project": f251.PROJECT, "closed_at": "2026-01-05T00:00:00Z"})
    assert unit.declare(run=RUN)[0] == 0
    path = unit.units / UNIT
    path.write_text(path.read_text().replace(str(unit.old_package), f"{unit.root}/WEB-17/app-17.py"), encoding="utf-8")
    os.system("systemctl --user daemon-reload")
    report = sl.assess(unit.gov, f251.HOST)
    found = {r["rel"]: (r["class"], r["basis"]) for r in report["items"] if r.get("class")}
    _show(str(found))
    assert found["first"][0] == "running" and str(unit.pid()) in found["first"][1]
    assert found["WEB-17"][0] == "running" and "单元" in found["WEB-17"][1]
    assert found["WEB-19"][0] == "rollback" and found["WEB-18"][0] == "history"  # 没有任何记录: 留最近的一个旧版


def test_adoption_refusals_and_english_output(server, monkeypatch):
    from tools.aipos_cli.i18n import has_cjk

    svc = server.svc
    server.history(99)
    temp = server.folder("misc", note__txt="x")
    svc.start()
    assert f251._cli("project", "validation-root", "set-host", "--workspace-root", server.gov, "--host", f251.HOST, "--ssh-alias", f251.ALIAS,
                     "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")[0] == 0
    assert "没有登记过指纹" in server.scratch("adopt", ok=1)
    assert "还没有声明服务" in f251._cli("project", "scratch", "adopt", "--workspace-root", server.gov)[2]
    assert svc.declare()[0] == 0
    for path in (temp, server.live, server.public / "nowhere"):
        assert "不能登记为回退版本" in server.scratch("adopt", "--rollback", path, ok=1)
    server.scratch("adopt", "--confirm", "ra1." + "0" * 32, ok=1)
    assert not (server.gov / "5_tasks" / "records" / "release_adoptions").exists()
    server.adopt("--rollback", server.public / "WEB-99")
    rows = server.rows()
    assert rows["WEB-99"]["class"] == "rollback" and rows["WEB-19"]["class"] == "history"
    monkeypatch.setenv("LYBRA_LANG", "en")
    out = server.scratch("list")
    _show(out)
    assert "kept for going back" in out and not has_cjk(out.replace(OWNER, ""))


def test_same_host_service(server):
    """服务就在治理根所在的机器上: 不经 ssh, 结果一样。"""
    from tools.aipos_cli import validation_root as vr

    svc = server.svc
    old, = server.history(100)
    svc.start()
    path = svc.tmp / "local.json"
    path.write_text(json.dumps(svc.spec()), encoding="utf-8")
    rc, out, err = f251._rt(svc.r, "declare", "--id", "local", "--host", vr.local_host_label(), "--service", path, "--owner-ref", f251.OWNER_REF, "--actor", f251.ADVISOR, "--confirm")
    assert rc == 0, out + err
    plan = rd.plan_adoption(server.gov, None)
    rd.execute_adoption(server.gov, None, digest=plan["digest"], actor=f251.ADVISOR)
    ready = sl.plan(server.gov, owner_ref=OWNER)
    assert [r["path"] for r in ready["items"]] == [str(old)] and next(i for i in plan["items"] if i["path"] == str(server.live))["class"] == "running"


def test_old_declarations_without_the_new_keys_still_work(server):
    from tools.aipos_cli import release_target as rt

    server.svc.start()
    assert server.svc.declare()[0] == 0
    entry = rt.project_release_targets(server.gov)[sr.TARGET]
    assert not {"directories", "keep_rollback", "kept_packages"} & set(entry)


def test_start_configuration_scan_returns_names_only(tmp_path):
    from tools.aipos_cli import validation_root_helper as helper

    conf = tmp_path / "conf"
    f78._write(conf / "a" / "app.env", "PASSWORD=S3cret-Value-1\nDIR=$BASE/WEB-1/\n")
    f78._write(conf / "b.sh", "cd /srv/WEB-12 && ./run\n")
    (conf / "link").symlink_to("/srv/WEB-3/app.jar")
    f78._write(conf / "big.txt", "x" * 100)
    found = helper.scratch_refs({"places": [str(conf), str(tmp_path / "none")], "shallow": [], "names": ["WEB-1", "WEB-2", "WEB-3", "WEB-12"], "file_bytes": 90, "seconds": 30})
    assert {n for n, _s in found["hits"]} == {"WEB-1", "WEB-3", "WEB-12"} and "S3cret" not in json.dumps(found) and found["unreadable"] == [str(conf / "big.txt")]


def test_hidden_process_names(monkeypatch):
    from tools.aipos_cli import validation_root_helper as helper

    seen = helper._unseen([(os.getpid(), "java -Xmx1g -jar app-7.jar"), (os.getpid(), "java -cp lib:/srv/app-8.jar X")], ["app-*.jar"])
    assert seen["count"] == 2 and seen["names"] == ["app-7.jar"]


def test_f350_fixture_discovered_by_runall():
    from tools.aipos_cli.workspace_config import default_test_contract, is_test_file

    assert is_test_file("tests/test_aipos_f350_release_dirs.py", default_test_contract())
