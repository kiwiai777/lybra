"""AIPOS-F346 — 目录要留着, 只清里面能单独清的部分: 可再生的编译中间文件, 以及与保留副本逐字节一致的构建副本; 百万级文件也跑得完; 到期草稿不误删原始取证。

靶场同 F331(tmp_path 内自建治理仓与草稿根); 不碰真实目录, 不往系统临时目录建大量文件。
R1 重复包: 项目声明成对位置, 同一构建目录内一对一, 大小与 SHA-256 都一致且有 Owner 依据才删构建副本; 反向逐种都不删。
R2 中间文件: 目录被引用、查不到归属、别的构建目录有改动或在用, 都不连累。
R3 预演逐项列出, 按摘要确认, 执行前重核、执行后复核, 记录写明实际释放。
R4 引用索引: 增改删之后与全量重查一致; 过期、损坏、写到一半 = 重查; 查引用的时限不被遍历用掉。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f184_queue_landing_supersede import _commit_all  # noqa: E402
from test_aipos_f187_kickoff_worktree_cleanup import _cli, _git, _show, _write  # noqa: E402
from test_aipos_f331_scratch_lifecycle import NOW, OLD, Box, _tree_digest, box, ssh  # noqa: E402,F401
from tools.aipos_cli import reference_index as ri  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402

RULE = {"id": "built_jar", "label": "构建包", "copy": "work/*/target/*.jar", "keep": "package/*.jar"}
JAR = "work/app/target/app-1.0.jar"
KEPT = "package/app-1.0.jar"
CLASSES = ("work/app/target/classes/com/A.class", "work/app/target/classes/com/B.class", "work/app/target/maven-status/maven-compiler-plugin/compile/default-compile/inputFiles.lst")
OWNER = "OWNER-2030-07-01"
ID = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


@pytest.fixture(autouse=True)
def own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "user-cache"))


def _payload(name: str) -> bytes:
    return hashlib.sha256(name.encode()).digest() * 2000


def _build(top: Path, *, dirty: bool = False) -> Path:
    """一个构建目录: 克隆 work(编译中间文件 + 构建包 + 改写前的原件)与放好的保留副本 package。"""
    _write(top / "work/.gitignore", "target/\n")
    _write(top / "work/app/pom.xml", "<project/>\n")
    _write(top / "work/app/src/A.java", "class A {}\n")
    _git(top / "work", "init", "-q", "-b", "main")
    _git(top / "work", "add", "-A")
    _git(top / "work", *ID, "commit", "-qm", "one")
    if dirty:
        _write(top / "work/app/src/A.java", "class A { int 没提交; }\n")
    for name in CLASSES:
        _write(top / name, name * 300)
    for name in (JAR, KEPT):
        (top / name).parent.mkdir(parents=True, exist_ok=True)
        (top / name).write_bytes(_payload(top.name))
    (top / f"{JAR}.original").write_bytes(b"o" * 9000)
    _write(top / "package/签名说明.txt", "x")
    _write(top / "debug.keystore", "k")
    return top


class Shelf(Box):
    """查不到归属、被治理文档引用着的一个大目录, 里面几个构建目录。"""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.project["scratch"] = {"duplicate_rules": [dict(RULE)]}
        self.save()
        self.top = self.drafts / "device-builds"
        self.top.mkdir()
        _write(self.gov / "governance/notes.md", f"构建都在 {self.top}\n")

    def inside(self, **kw: object) -> dict:
        return self.plan(paths=[str(self.top)], inside=True, **{"owner_ref": OWNER, **kw})

    def go(self, outcome: dict, **kw: object) -> dict:
        done = self.confirm(outcome["digest"], paths=[str(self.top)], inside=True, **{"owner_ref": OWNER, **kw})
        _show("\n".join(sl.render_results(done)))
        return done

    def seen(self, **kw: object) -> tuple[set[str], set[str], dict[str, str]]:
        """(可清的缓存, 可删的构建副本, {没清的部分: 原因码})。"""
        outcome = self.inside(**kw)
        assert outcome["report"]["complete"], outcome["report"]["problems"]
        row = outcome["report"]["items"][0]
        return {c["rel"] for c in row["clear"]}, {c["rel"] for c in row["copies"]}, {p["rel"]: p["code"] for p in row["passed"]}


@pytest.fixture
def shelf(tmp_path):
    return Shelf(tmp_path)


def _used(path: Path) -> int:
    return sum(p.lstat().st_blocks * 512 for p in path.rglob("*") if not p.is_dir())


# ===========================================================================
# 正向
# ===========================================================================

def test_full_chain_from_the_command_line(shelf):
    """被引用且无归属的目录里四个构建克隆, 一个源码没提交, 一个正被占用: 重复包与中间文件照清, 被占用的那个与其余一切原样。"""
    _git(shelf.tmp, "init", "-q", "--bare", str(shelf.tmp / "origin.git"))
    _git(shelf.gov, "remote", "add", "origin", str(shelf.tmp / "origin.git"))
    shelf.project.pop("scratch")
    shelf.save()
    shelf.card("DEMO-1")
    _commit_all(shelf.gov, "init")
    for name in ("b1", "b2", "b3", "b4"):
        _build(shelf.top / name, dirty=name == "b2")
    base, where = ("project", "scratch"), ("--workspace-root", str(shelf.gov))
    rule = ("--id", RULE["id"], "--label", RULE["label"], "--copy", RULE["copy"], "--keep", RULE["keep"])
    rc, out, err = _cli(*base, "set-duplicate-rule", *where, *rule)
    assert rc == 0 and "scratch" not in json.loads((shelf.gov / "project.json").read_text()), err
    rc, out, err = _cli(*base, "set-duplicate-rule", *where, *rule, "--confirm")
    assert rc == 0 and json.loads((shelf.gov / "project.json").read_text())["scratch"]["duplicate_rules"] == [RULE], out + err
    before = _tree_digest(shelf.top)
    proc = subprocess.Popen(["sleep", "300"], cwd=shelf.top / "b3/work")
    try:
        rc, out, err = _cli(*base, "list", *where)
        assert rc == 0 and f"--inside --path {shelf.top}" in out, out + err
        ask = (*base, "clean", *where, "--inside", "--path", str(shelf.top))
        rc, out, err = _cli(*ask)
        _show(out)
        assert rc == 0 and sl.text("reasons.part_owner_ref") in out and f"{shelf.top}/b1/{JAR}" in out and "--inside --path" in out, out + err
        rc, out, err = _cli(*ask, "--owner-ref", OWNER)
        _show(out)
        sha = hashlib.sha256(_payload("b1")).hexdigest()
        assert rc == 0 and sl.text("duplicate_line", path=f"{shelf.top}/b1/{JAR}", keep=f"{shelf.top}/b1/{KEPT}", size=sl.size_text(len(_payload("b1"))), sha256=sha) in out
        assert str(proc.pid) in out and _tree_digest(shelf.top) == before, "预演不动任何东西"
        used = _used(shelf.top)
        rc, out, err = _cli(*ask, "--owner-ref", OWNER, "--actor", "advisor.x", "--confirm", re.search(r"--confirm (\S+)", out).group(1))
        _show(out)
        assert rc == 0, out + err
    finally:
        proc.kill()
        proc.wait()
    gone = {f"{b}/{name}" for b in ("b1", "b2", "b4") for name in (*CLASSES, JAR)}
    assert _tree_digest(shelf.top) == {k: v for k, v in before.items() if k not in gone}
    meta, body = require_frontmatter(shelf.records()[-1])
    item = json.loads(meta["items"][0])
    assert item["result"] == "kept_files" and item["bytes"] == meta["freed_bytes"] == used - _used(shelf.top) > 0 and meta["owner_ref"] == OWNER
    assert {(d["path"], d["kept_copy"], d["sha256"], d["result"]) for d in item["duplicates"]} == {
        (f"{b}/{JAR}", f"{b}/{KEPT}", hashlib.sha256(_payload(b)).hexdigest(), "deleted") for b in ("b1", "b2", "b4")}
    assert {(c[0], c[4]) for c in item["caches"]} == {(f"{b}/work/app/target", "kept_files") for b in ("b1", "b2", "b4")} and f"b1/{JAR}" in body
    rc, out, err = _cli(*base, "set-duplicate-rule", *where, "--id", RULE["id"], "--remove", "--confirm")
    assert rc == 0 and json.loads((shelf.gov / "project.json").read_text())["scratch"]["duplicate_rules"] == [], out + err


def test_ordinary_cleaning_never_enters_unknown_directories_or_deletes_copies(shelf):
    """不加 --inside: 无归属目录照旧只列出; 有归属的卡目录里的重复包不列入; 结案自动回收也不碰重复包。"""
    _build(shelf.top / "b1")
    assert shelf.plan()["digest"] is None and shelf.codes("device-builds")[0] == "keep"
    with pytest.raises(sl.ScratchRefused) as exc:
        shelf.plan(inside=True)
    assert exc.value.code == "inside_needs_path"
    shelf.card("DEMO-1")
    own = shelf.draft("demo-1", marker=True, files=())
    _build(own / "b1")
    row = next(r for r in shelf.plan()["items"] if r["rel"] == "demo-1")
    assert [c["rel"] for c in row["clear"]] == ["b1/work/app/target"] and row["copies"] == []
    out = sl.auto_clean(shelf.gov, "DEMO-1", trigger="close", actor="a", now=NOW)
    _show(out["line"])
    assert (own / "b1" / JAR).is_file() and (own / "b1" / KEPT).is_file() and not (own / "b1" / CLASSES[0]).exists()


def test_other_host(box, ssh):
    """他机(假 ssh)同一套: 哈希在那台机器上算, 删除也在那台机器上复核。"""
    box.project["scratch"] = {"duplicate_rules": [dict(RULE)]}
    box.card("DEMO-1")
    box.run_decl("DEMO-1", [("run-1", True)])
    run = box.base / "DEMO-1" / "run-1"
    _build(run / "b1")
    named = {"paths": [str(run)], "inside": True, "owner_ref": OWNER}
    outcome = box.plan("fake-mac", **named)
    assert [c["rel"] for c in outcome["items"][0]["copies"]] == [f"b1/{JAR}"]
    done = box.confirm(outcome["digest"], "fake-mac", **named)
    assert done["done"] and not (run / "b1" / JAR).exists() and (run / "b1" / KEPT).is_file() and not (run / "b1" / CLASSES[0]).exists()


# ===========================================================================
# 反向: 这一处不删, 别处照清
# ===========================================================================

def _tamper(shelf: Shelf, why: str) -> subprocess.Popen | None:
    """把 b1 弄成不该删的样子(b2 始终正常)。"""
    b1 = shelf.top / "b1"
    jar, kept = b1 / JAR, b1 / KEPT
    if why == "pair_differs":  # 大小相同, 内容差一个字节
        kept.write_bytes(kept.read_bytes()[:-1] + b"?")
    elif why == "size_differs":
        kept.write_bytes(kept.read_bytes() + b"?")
    elif why == "pair_missing":
        kept.unlink()
    elif why == "kept_elsewhere":  # 只有别的构建目录里才有一样的
        kept.unlink()
        (shelf.top / "b2/package/other.jar").write_bytes(jar.read_bytes())
    elif why == "hard_link":
        kept.unlink()
        os.link(jar, kept)
    elif why == "part_tracked":
        _git(b1 / "work", "add", "-f", JAR.removeprefix("work/"))
    elif why == "part_referenced":
        _write(shelf.gov / "governance/more.md", f"交付的是 {jar}\n")
    elif why == "needed_by":
        shelf.card("DEMO-2", "claimed", None)
        _write(shelf.gov / "5_tasks/queue/claimed/demo-2.md", (shelf.gov / "5_tasks/queue/claimed/demo-2.md").read_text() + f"用 {b1}/work 里的构建\n")
    elif why == "not_regular":
        jar.unlink()
        jar.symlink_to(kept)
    elif why == "kept_is_link":
        kept.unlink()
        kept.symlink_to(jar)
    elif why == "pair_ambiguous":
        _write(b1 / "work/lib/pom.xml", "<project/>")
        (b1 / "work/lib/target").mkdir(parents=True)
        (b1 / "work/lib/target/app-1.0.jar").write_bytes(jar.read_bytes())
    elif why == "part_protected":
        (b1 / "work/app").rename(b1 / "work/release-signing")
    elif why == "git_unreadable":
        (b1 / "work/.git/index").write_bytes(b"broken")
    elif why == "in_use":
        return subprocess.Popen(["sleep", "300"], cwd=b1 / "work/app")
    elif why == "open_file":
        return subprocess.Popen([sys.executable, "-c", "import sys,time; f=open(sys.argv[1]); print(1, flush=True); time.sleep(300)", str(jar)], stdout=subprocess.DEVNULL, cwd="/")
    return None


CASES = {"pair_differs": "pair_differs", "size_differs": "pair_differs", "pair_missing": "pair_missing", "kept_elsewhere": "pair_missing", "hard_link": "hard_link",
         "part_tracked": "part_tracked", "part_referenced": "part_referenced", "needed_by": "part_referenced", "not_regular": "not_regular", "kept_is_link": "pair_missing",
         "pair_ambiguous": "pair_ambiguous", "part_protected": "part_protected", "git_unreadable": "git_unreadable", "in_use": "in_use", "open_file": "in_use"}


@pytest.mark.parametrize("why", sorted(CASES))
def test_copy_that_must_stay(shelf, why):
    for name in ("b1", "b2"):
        _build(shelf.top / name)
    proc = _tamper(shelf, why)
    try:
        if why == "open_file":
            _wait(lambda: any(os.path.realpath(f"/proc/{proc.pid}/fd/{fd}") == str(shelf.top / "b1" / JAR) for fd in os.listdir(f"/proc/{proc.pid}/fd")))
        clear, copies, passed = shelf.seen()
        jar = JAR.replace("/app/", "/release-signing/") if why == "part_protected" else JAR
        _show(f"[{why}] 可删 {sorted(copies)} 没清 {passed}")
        assert copies == {f"b2/{JAR}"} and passed[f"b1/{jar}"] == CASES[why] and "b2/work/app/target" in clear
        before = _tree_digest(shelf.top / "b1")
        links = {p: os.readlink(p) for p in (shelf.top / "b1").rglob("*") if p.is_symlink()}
        assert shelf.go(shelf.inside())["done"]
        after = _tree_digest(shelf.top / "b1")
        assert {k for k in before if k not in after} <= set(CLASSES) | {c.replace("/app/", "/release-signing/") for c in CLASSES}, "b1 里最多清掉编译中间文件"
        assert all(after[k] == before[k] for k in after) and all(os.readlink(p) == v for p, v in links.items())
        assert not (shelf.top / "b2" / JAR).exists() and (shelf.top / "b2" / KEPT).is_file()
        assert (shelf.top / f"b2/{JAR}.original").is_file()
    finally:
        if proc:
            proc.kill()
            proc.wait()


def _wait(ready, limit: float = 20) -> None:  # noqa: ANN001
    until = time.monotonic() + limit
    while not ready():
        assert time.monotonic() < until
        time.sleep(0.02)


@pytest.mark.parametrize("shape", ["worktree", "nested", "above"])
def test_tracked_files_are_seen_whatever_the_repository_looks_like(shelf, shape):
    """仓是别处仓的工作树、仓里套着仓(外层跟踪着它)、整个目录在一个更大的仓里: 都认得出受跟踪的副本与缓存文件。"""
    _build(shelf.top / "b2")
    b1 = _build(shelf.top / "b1")
    rel = JAR.removeprefix("work/")
    if shape == "worktree":
        (b1 / "work").rename(shelf.tmp / "elsewhere")
        _git(shelf.tmp / "elsewhere", "worktree", "add", "-q", str(b1 / "work"), "-b", "side")
        for name in (*CLASSES, JAR):
            _write(b1 / name, "x")
        (b1 / JAR).write_bytes((b1 / KEPT).read_bytes())
        _git(b1 / "work", "add", "-f", rel, CLASSES[0].removeprefix("work/"))
    else:
        outer = b1 if shape == "nested" else shelf.drafts
        (b1 / "work/.git").rename(shelf.tmp / "aside.git")
        _git(outer, "init", "-q", "-b", "main")
        for name in (JAR, CLASSES[0]):
            _git(outer, "add", "-f", str((b1 / name).relative_to(outer)))
        if shape == "nested":
            (shelf.tmp / "aside.git").rename(b1 / "work/.git")
    clear, copies, passed = shelf.seen()
    assert copies == {f"b2/{JAR}"} and passed == {f"b1/{JAR}": "part_tracked"} and "b1/work/app/target" in clear
    assert shelf.go(shelf.inside())["done"]
    assert (b1 / JAR).is_file() and (b1 / CLASSES[0]).is_file() and not (b1 / CLASSES[1]).exists()


def test_registered_part_stays(shelf):
    """只登记保留了里面一处: 那一处不动, 别处照清。"""
    for name in ("b1", "b2"):
        _build(shelf.top / name)
    sl.apply_scratch_change(shelf.gov, "keep", dry_run=False, actor="a", path=str(shelf.top / "b1/work"), purpose="样本", now=NOW)
    clear, copies, passed = shelf.seen()
    assert clear == {"b2/work/app/target"} and copies == {f"b2/{JAR}"} and set(passed.values()) == {"part_reserved"}


def test_reference_to_the_item_through_a_wildcard_or_unfinished_card_blocks_everything(shelf):
    _build(shelf.top / "b1")
    _write(shelf.gov / "n.md", f"{shelf.top}/*/work/app\n")
    clear, copies, passed = shelf.seen()
    assert (clear, copies) == (set(), set()) and set(passed.values()) == {"part_referenced"} and shelf.inside()["digest"] is None
    (shelf.gov / "n.md").unlink()
    shelf.card("DEMO-2", "pending", None)
    card = shelf.gov / "5_tasks/queue/pending/demo-2.md"
    _write(card, card.read_text() + f"接着用 {shelf.top}\n")
    clear, copies, passed = shelf.seen()
    assert (clear, copies) == (set(), set()) and set(passed.values()) == {"needed_by"}


def test_without_owner_reference_only_intermediates_go(shelf):
    _build(shelf.top / "b1")
    clear, copies, passed = shelf.seen(owner_ref=None)
    assert clear == {"b1/work/app/target"} and not copies and passed == {f"b1/{JAR}": "part_owner_ref"}
    outcome = shelf.inside(owner_ref=None)
    with pytest.raises(sl.ScratchRefused) as exc:  # 没有依据时拿到的确认码, 补上依据也不能用来删重复包
        shelf.go(outcome)
    assert exc.value.code == "digest_mismatch"
    assert shelf.go(outcome, owner_ref=None)["done"] and (shelf.top / "b1" / JAR).is_file() and not (shelf.top / "b1" / CLASSES[0]).exists()


def test_reference_written_with_dotdot(shelf):
    """路径里写了 ..: 只护住回退到的那一层; 途经的目录是符号链接就说不清落在哪, 整个不动。"""
    for name in ("b1", "b2"):
        _build(shelf.top / name)
    _write(shelf.gov / "n.md", f"cp {shelf.top}/b1/work/../package/app-1.0.jar /somewhere\n")
    clear, copies, passed = shelf.seen()
    assert clear == {"b2/work/app/target"} and copies == {f"b2/{JAR}"} and passed[f"b1/{JAR}"] == "part_referenced"
    (shelf.top / "b1/work").rename(shelf.top / "b1/work-real")
    (shelf.top / "b1/work").symlink_to(shelf.top / "b2/work")
    assert shelf.seen()[:2] == (set(), set())


# ===========================================================================
# 预演之后的变化与中途变化
# ===========================================================================

@pytest.mark.parametrize("change", ["copy_changed", "copy_touched", "kept_changed", "kept_gone", "kept_linked", "tracked", "referenced", "in_use", "copy_is_link", "repo_edited", "new_build", "plan_lost"])
def test_change_after_preview_only_spares_that_part(shelf, change):
    for name in ("b1", "b2"):
        _build(shelf.top / name)
    outcome = shelf.inside()
    assert len(outcome["items"][0]["copies"]) == 2
    b1, proc = shelf.top / "b1", None
    jar, kept = b1 / JAR, b1 / KEPT
    if change == "copy_changed":
        jar.write_bytes(jar.read_bytes()[:-1] + b"?")
    elif change == "copy_touched":
        os.utime(jar, ns=(1, 1))
    elif change == "kept_changed":
        kept.write_bytes(kept.read_bytes()[:-1] + b"?")
    elif change == "kept_gone":
        kept.unlink()
    elif change == "kept_linked":
        kept.unlink()
        os.link(jar, kept)
    elif change == "tracked":
        _git(b1 / "work", "add", "-f", JAR.removeprefix("work/"))
    elif change == "referenced":
        _write(shelf.gov / "late.md", f"交付 {jar}\n")
    elif change == "in_use":
        proc = subprocess.Popen(["sleep", "300"], cwd=b1)
    elif change == "copy_is_link":
        jar.unlink()
        jar.symlink_to(kept)
    elif change == "repo_edited":  # 源码又改了: 与要删的无关
        _write(b1 / "work/app/src/A.java", "class A { int later; }\n")
    elif change == "new_build":  # 别处又多出一个构建目录: 照旧清, 新的不碰
        _build(shelf.top / "b3")
    else:  # 预演清单被清掉, 又有一处变了: 不知道变的是哪一处, 整个跳过
        for path in ri.cache_dir(shelf.gov).glob("plan-*.json"):
            path.unlink()
        os.utime(jar, ns=(1, 1))
    before = _tree_digest(shelf.top)
    try:
        done = shelf.go(outcome)
    finally:
        if proc:
            proc.kill()
            proc.wait()
    after = _tree_digest(shelf.top)
    lost = {k for k in before if k not in after}
    assert all(after[k] == before[k] for k in after)
    whole = {f"{b}/{n}" for b in ("b1", "b2") for n in (*CLASSES, JAR)}
    if change in ("repo_edited", "new_build"):
        assert lost == whole and done["results"][0]["result"] == "kept_files"
    elif change == "plan_lost":
        assert not lost and done["results"][0]["result"] == "skipped"
    else:
        assert f"b1/{JAR}" not in lost and lost >= {f"b2/{n}" for n in (*CLASSES, JAR)} and done["results"][0]["result"] == "partial"
        assert jar.exists() and any(rel == f"b1/{JAR}" and why for rel, why in done["results"][0]["skipped_parts"])


@pytest.mark.parametrize("when", ["kept_gone", "copy_swapped", "kept_changed_unseen"])
def test_change_during_the_last_check(shelf, monkeypatch, when):
    """哈希读完到删除之间: 保留副本没了、副本被换掉 = 不删; 换内容还把时间改回去, 也看得出来。"""
    _build(shelf.top / "b1")
    outcome = shelf.inside()
    jar, kept = shelf.top / "b1" / JAR, shelf.top / "b1" / KEPT
    aside = shelf.tmp / "aside.jar"
    real, calls = helper.process_paths, []

    def late(*args):  # noqa: ANN002, ANN202
        found = real(*args)
        if not (shelf.top / "b1" / CLASSES[0]).exists():  # 缓存已清完 = 正在处理副本
            calls.append(1)
            if len(calls) == 2:
                if when == "kept_gone":
                    kept.rename(aside)
                elif when == "copy_swapped":
                    jar.rename(aside)
                    jar.write_bytes(b"new build")
                else:
                    st = kept.stat()
                    kept.write_bytes(b"z" * st.st_size)
                    os.utime(kept, ns=(st.st_atime_ns, st.st_mtime_ns))
        return found

    monkeypatch.setattr(helper, "process_paths", late)
    result = shelf.go(outcome)["results"][0]
    assert len(calls) == 2 and jar.is_file() and result["result"] == "partial"
    assert result["reason"].startswith(sl.text("results.changed" if when == "copy_swapped" else "results.keep_changed"))


def test_kept_copy_lost_right_after_deletion_is_reported(shelf, monkeypatch):
    _build(shelf.top / "b1")
    outcome = shelf.inside()
    kept, real = shelf.top / "b1" / KEPT, os.unlink

    def unlink(name, **kw):  # noqa: ANN001, ANN003, ANN202
        real(name, **kw)
        if name == Path(JAR).name:
            real(kept)

    monkeypatch.setattr(helper.os, "unlink", unlink)
    result = shelf.go(outcome)["results"][0]
    assert result["result"] == "partial" and result["duplicates"][0]["result"] == "partial" and "app-1.0.jar" in result["reason"], "删后复核不过 = 如实报出"


def test_deletion_hashes_again_even_when_the_preview_was_cached(shelf, monkeypatch):
    """预演的哈希有缓存; 删除前总是两份都重读。"""
    _build(shelf.top / "b1")
    for name in (JAR, KEPT):  # 早已静止的文件才进缓存
        os.utime(shelf.top / "b1" / name, ns=(10**18, 10**18))
    monkeypatch.setattr(ri, "SETTLED_NS", -(10**12))
    shelf.inside()
    read, real = [], helper._read_sha256
    monkeypatch.setattr(helper, "_read_sha256", lambda fd, limit: read.append(os.fstat(fd).st_ino) or real(fd, limit))
    outcome = shelf.inside()
    assert read == [], "没变的文件预演不重读"
    assert shelf.go(outcome)["done"] and len(set(read)) == len(read) == 2


def test_hashing_stops_at_the_limit_and_continues(shelf, monkeypatch):
    """核对重复包到时限停下: 清单不完整、不给确认码, 已核对的存着; 重跑接着核, 最后结果与一次核完相同。"""
    for name in ("b1", "b2", "b3"):
        _build(shelf.top / name)
    monkeypatch.setattr(ri, "SETTLED_NS", -(10**12))
    real, decl = sl._run_op, sl.declaration()
    rounds: list[int] = []

    def one_at_a_time(scope, name, spec, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
        if name == "hash":
            if rounds and rounds[-1]:
                return {"hashes": []}
            rounds.append(1)
            spec = {**spec, "seconds": 0}
        return real(scope, name, spec, *a, **k)

    monkeypatch.setattr(sl, "_run_op", one_at_a_time)
    assert decl["defaults"]["hash_seconds"] > 0
    for n in range(20):
        rounds.append(0)
        outcome = shelf.inside()
        if outcome["report"]["complete"]:
            break
        assert outcome["digest"] is None and sl.text("incomplete.hashes", done=n + 1, total=6) in outcome["report"]["problems"]
    assert n == 6 - 1 and len(outcome["items"][0]["copies"]) == 3


# ===========================================================================
# 声明
# ===========================================================================

@pytest.mark.parametrize("change", [{"copy": "work/**/target/*.jar"}, {"copy": "../x/*.jar"}, {"copy": "/work/*.jar"}, {"copy": "work/target/*"}, {"copy": "work/*.apk"}, {"copy": "work/*.jks"},
                                    {"copy": "work/*.jar.original"}, {"copy": "work/*.log"}, {"copy": "work/*.java"}, {"copy": "package/*.jar"}, {"copy": "work/[!a]/x.jar"}, {"copy": "work/<模块>/x.jar"},
                                    {"keep": ""}, {"keep": "a//b.jar"}, {"id": "Bad Id"}, {"label": ""}, {"label": "a\nb"}, {"extra": 1}])
def test_bad_pair_rule_is_refused(shelf, change):
    shelf.project["scratch"] = {"duplicate_rules": [{**RULE, **change}]}
    shelf.save()
    with pytest.raises(sl.ScratchRefused) as exc:
        sl.project_scratch(shelf.gov)
    assert exc.value.code == "declaration_invalid"


def test_wide_pair_rule_still_cannot_take_protected_files(shelf):
    """声明写得再宽, .jar.original、源码、签名材料、保留副本自己都不会成为要删的副本。"""
    _build(shelf.top / "b1")
    shelf.project["scratch"] = {"duplicate_rules": [{**RULE, "copy": "*/*.jar", "keep": "package/*.jar"}]}
    shelf.save()
    clear, copies, passed = shelf.seen()
    assert not copies and passed == {f"b1/{KEPT}": "pair_ambiguous", f"b1/{JAR}": "pair_missing"}


def test_every_reason_code_has_words_in_both_languages():
    texts = sl._verb_declaration()["texts"]
    source = Path(sl.__file__).read_text(encoding="utf-8")
    host = Path(helper.__file__).read_text(encoding="utf-8")
    judged = source.split("def _part_problem(")[1].split("\ndef ")[0]
    passed = set(re.findall(r'_pass\(row, [^\n]*?"([a-z_]+)"', source)) | set(re.findall(r'(?:return \(?|if [^\n]* else )"([a-z_]+)", \{', judged)) | {"part_tracked", "git_unreadable"}
    raised = set(re.findall(r'ScratchSkip\("([a-z_]+)"', host)) | {"keep_changed"}
    assert {"pair_missing", "part_owner_ref", "part_unreadable", "in_use"} <= passed and {"hard_link", "in_use", "changed"} <= raised
    for lang in ("zh", "en"):
        assert passed - {"changed"} <= set(texts[lang]["reasons"]) and raised <= set(texts[lang]["results"])
        for key in ("reasons", "results", "changed", "incomplete", "refusals"):
            assert set(texts["zh"][key]) == set(texts["en"][key])


# ===========================================================================
# 引用: 快, 但一处不漏
# ===========================================================================

def _references(shelf: Shelf) -> dict:
    root = str(shelf.drafts)
    forms = {root: sl._path_forms(root, os.path.realpath(root), str(Path.home()), False)}
    refs = sl.collect_references(shelf.gov, forms, {root: sorted(os.listdir(root))}, {root: set()}, ignore_case=False, deadline=time.monotonic() + 60)
    return {k: dict(v) for k, v in refs.hits.items()}


def _fresh(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> dict:
    """不用任何索引, 从头全查。"""
    with monkeypatch.context() as m:
        m.setattr(ri, "load", lambda *_a: None)
        m.setattr(ri, "save", lambda *_a: True)
        return _references(shelf)


def test_index_matches_a_full_search_after_every_change(shelf, monkeypatch):
    monkeypatch.setattr(ri, "SETTLED_NS", -(10**12))  # 刚写的文件也进索引: 考验只靠身份认变化
    for name in ("a", "b", "c"):
        (shelf.drafts / name).mkdir()
    rng, notes = random.Random(346), shelf.gov / "notes"
    for step in range(60):
        path = notes / f"n{rng.randrange(8)}.md"
        action = rng.choice(["write", "write", "delete", "rename", "same_size", "ignore", "commit"])
        if action == "delete":
            path.unlink(missing_ok=True)
        elif action == "rename" and path.exists():
            path.rename(notes / f"n{rng.randrange(8)}.md")
        elif action == "same_size" and path.exists():
            st = path.stat()
            path.write_text(path.read_text().replace("/a/", "/b/"))
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # 内容变了, 大小与修改时间都没变
        elif action == "ignore":
            _write(shelf.gov / ".gitignore", rng.choice(["", "notes/n1.md\n"]))
        elif action == "commit":
            _git(shelf.gov, "add", "-A")
            _git(shelf.gov, *ID, "commit", "-qm", "x", "--allow-empty")
        else:
            _write(path, "".join(f"见 {shelf.drafts}/{rng.choice('abc')}/x{rng.randrange(5)}\n" for _ in range(rng.randrange(4))))
        assert _references(shelf) == _fresh(shelf, monkeypatch), (step, action)
    found = {k[1] for k in _references(shelf)}
    assert {"a", "b", "c"} & found and "device-builds" in found


@pytest.mark.parametrize("harm", ["empty", "half", "flipped", "other_key", "garbage", "directory", "link", "stale", "body_only"])
def test_broken_or_stale_index_is_rebuilt_never_read_as_no_reference(shelf, monkeypatch, harm):
    monkeypatch.setattr(ri, "SETTLED_NS", -(10**12))
    expected = _references(shelf)
    (index,) = ri.cache_dir(shelf.gov).glob("references-*.json")
    assert expected and index.stat().st_mode & 0o077 == 0
    data = index.read_bytes()
    if harm == "empty":
        index.write_bytes(b"")
    elif harm == "half":
        index.write_bytes(data[:len(data) // 2])
    elif harm == "flipped":
        index.write_bytes(data.replace(b"device-builds", b"device-bui1ds"))
    elif harm == "other_key":
        index.write_bytes(data.replace(b'"format": 1', b'"format": 0'))
    elif harm == "garbage":
        index.write_bytes(b"\xff\x00[[[")
    elif harm == "directory":
        index.unlink()
        index.mkdir()
    elif harm == "link":
        index.rename(index.with_suffix(".real"))
        index.symlink_to(index.with_suffix(".real"))
    elif harm == "stale":
        _write(shelf.gov / "governance/notes.md", f"改到 {shelf.top}/b9\n")
        expected = {(str(shelf.drafts), "device-builds"): {"b9": next(iter(expected.values()))[None]}}
    else:
        index.write_bytes(data.partition(b"\n")[2])
    assert _references(shelf) == expected == _fresh(shelf, monkeypatch)


def test_just_written_files_are_read_again(shelf):
    """刚写过的文件不进索引: 同一时刻里再改写一次, 时间戳看不出来。"""
    _references(shelf)
    (index,) = ri.cache_dir(shelf.gov).glob("references-*.json")
    assert json.loads(index.read_bytes().partition(b"\n")[2])["files"] == {}


def test_search_stopped_half_way_is_incomplete_and_continues(shelf, monkeypatch):
    """查到一半到时限: 清单标为不完整、不给确认码, 而不是当作没有引用; 读过的存下, 下次接着读。"""
    _build(shelf.top / "b1")
    for n in range(200):
        _write(shelf.gov / f"many/n{n:03}.md", f"{shelf.top}/b1/work/app\n")
    monkeypatch.setattr(ri, "SETTLED_NS", -(10**12))
    root = str(shelf.drafts)
    forms = sorted(sl._path_forms(root, os.path.realpath(root), str(Path.home()), False), key=len, reverse=True)
    names = ri.text_files(shelf.gov, True, [], time.monotonic() + 60)
    clock = iter([0.0, 0.0, 99.0])
    with monkeypatch.context() as m:
        m.setattr(ri.time, "monotonic", lambda: next(clock, 99.0))
        with pytest.raises(subprocess.TimeoutExpired):
            ri.mentions(shelf.gov, shelf.gov, names, forms, ignore_case=False, deadline=50.0)
    (index,) = ri.cache_dir(shelf.gov).glob("references-*.json")
    assert len(json.loads(index.read_bytes().partition(b"\n")[2])["files"]) == 128
    assert len(ri.mentions(shelf.gov, shelf.gov, names, forms, ignore_case=False, deadline=time.monotonic() + 60)) == 201

    def late(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise subprocess.TimeoutExpired("references", 0)

    monkeypatch.setattr(ri, "mentions", late)
    outcome = shelf.inside()
    assert not outcome["report"]["complete"] and outcome["digest"] is None and outcome["report"]["items"][0]["clear"] == []


def test_pointed_lookup_equals_comparing_one_by_one():
    """引用成千上万时的查法, 与逐条比较同一结果。"""
    rng = random.Random(7)
    parts = ["a", "ab", "a b", "a-b", "目录", "目", "x.jar", "x", "a.b"]

    def path() -> str:
        return "/".join(rng.choice(parts) for _ in range(rng.randrange(1, 5)))

    for _ in range(400):
        subs = {path() for _ in range(rng.randrange(0, 12))}
        pointed = sl._Pointed(subs)
        for rel in (path() for _ in range(20)):
            assert (pointed.hit(rel) is not None) == any(helper.paths_touch(rel, s) for s in subs), (rel, subs)
            assert pointed.hit(rel) is None or helper.paths_touch(rel, pointed.hit(rel))


def test_long_walk_does_not_eat_the_time_for_references(shelf, monkeypatch):
    """遍历一百多万个文件用了很久(模拟: 遍历完时钟走过 50 分钟), 查引用仍有自己的时间, 预演照样完整; 引用几万处也很快判完。"""
    _build(shelf.top / "b1")
    _write(shelf.gov / "many.md", "".join(f"{shelf.top}/old/{n}/x\n" for n in range(60_000)))
    real_op, skew = sl._run_op, [0.0]
    clock = time.monotonic

    def op(scope, name, spec, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
        out = real_op(scope, name, spec, *a, **k)
        if name == "scan":
            out["roots"][0]["items"][0]["files"] = 1_300_000
            skew[0] += 3000
        return out

    monkeypatch.setattr(sl, "_run_op", op)
    monkeypatch.setattr(sl.time, "monotonic", lambda: clock() + skew[0])
    started = time.perf_counter()
    outcome = shelf.inside()
    took = time.perf_counter() - started
    _show(f"[6 万处引用] 预演 {took:.1f} 秒")
    assert skew[0] == 3000 and outcome["report"]["complete"] and len(outcome["items"][0]["copies"]) == 1 and took < 60


# ===========================================================================
# 看不全的地方只影响自己
# ===========================================================================

def test_unreadable_corner_only_spares_itself(shelf):
    if os.getuid() == 0:
        pytest.skip("root 读得了一切")
    for name in ("b1", "b2"):
        _build(shelf.top / name)
    locked = shelf.top / "b1/work/app/target/classes"
    locked.chmod(0)
    try:
        clear, copies, passed = shelf.seen()
        assert clear == {"b2/work/app/target"} and copies == {f"b1/{JAR}", f"b2/{JAR}"} and passed == {"b1/work/app/target": "part_unreadable"}
        assert shelf.go(shelf.inside())["done"] and shelf.codes("device-builds")[0] == "unreadable"
    finally:
        locked.chmod(0o755)
    assert (shelf.top / "b1" / CLASSES[0]).is_file()


# ===========================================================================
# 到期草稿: 原始取证不误删
# ===========================================================================

def test_expired_draft_keeps_big_evidence(shelf):
    """按开工说明放的大证据与名字不像证据的原始数据到期后仍在, 可再生的照清; 两边位置取自同一处声明。"""
    from tools.aipos_cli.file_layout import work_dir

    name = sl.content_declaration()["evidence_dir"]
    shelf.card("DEMO-1")
    path = shelf.draft("demo-1", marker=True, files=("probe.py", "tool.sh"))
    assert work_dir(shelf.gov, "DEMO-1") == path
    raw = {f"{name}/session.jsonl", f"{name}/raw/heap.dump", f"{name}/replay.py", "capture/session.jsonl", "capture/frames.bin", "core.1234", "trace-0001"}
    for rel in raw:
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_bytes(b"\0\1raw" * 4000)
    _build(path / "b1")
    out = sl.auto_clean(shelf.gov, "DEMO-9", trigger="close", actor="a", now=NOW)
    _show(out["line"])
    assert out["error"] is None and all((path / rel).is_file() for rel in raw)
    assert not (path / "probe.py").exists() and not (path / "tool.sh").exists()
    item = json.loads(require_frontmatter(shelf.gov / out["records"][-1])[0]["items"][0])
    kept = {rel: why for rel, why, *_n in item["kept"]}
    assert kept[name] == "evidence" and kept["capture"] == kept["core.1234"] == "other"


def test_kickoff_names_the_same_place(shelf):
    from tools.aipos_cli.subagent_kickoff import kickoff_contract

    assert "{scratch_evidence_dir}" in kickoff_contract()["texts"]["return_evidence"]
    source = (REPO_ROOT / "tools/aipos_cli/subagent_kickoff.py").read_text(encoding="utf-8")
    assert 'content_declaration()["evidence_dir"]' in source
    rules = helper.ContentRules({**sl.content_declaration(), "evidence_dir": "raw-material", "pairs": []})
    assert rules.named("raw-material") == "evidence" and rules.named("raw-other") is None, "改声明一处, 清理的认法跟着变"
