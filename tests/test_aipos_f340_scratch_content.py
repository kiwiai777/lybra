"""AIPOS-F340 — 临时目录清理看内容: 只有明确可再生的缓存可清; 安装包 / 签名材料 / 证据 / 源码 / 认不出的一律留下; 被引用的目录里缓存可单独清; 结案自动回收。

靶场同 F331(tmp_path 内自建治理仓、草稿根、验证根与假 ssh); 不连真实主机, 不碰真实目录。
R1 分类: 混放夹具逐类判对, 每条缓存认法少一个标志就不认; 缓存里混进的保留物原地留下。
R2 引用: 笼统提到整个目录只护其他内容; 点到哪一块哪一块不动; 没结束的卡要用就都不动。
R3 结案回收: 刚结案那张卡自己的目录里只清缓存, 即时、落账、可关; 各种不能动与失败只提醒(别的卡到期的草稿见 test_aipos_f342_expired_drafts)。
R4 预演 / 确认码 / 占用 / 复核 / 记录照旧; 攻击: 链接、替换、并发、中断、挂载、改名、中文与空格路径。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f184_queue_landing_supersede import _card as _q_card, _commit_all, rig as qrig  # noqa: E402,F401
from test_aipos_f187_kickoff_worktree_cleanup import _cli, _commit_in, _git, _show, _write  # noqa: E402
from test_aipos_f331_scratch_lifecycle import NOW, OLD, RECENT, Box, _terminal_tree, _tree_digest, box, ssh  # noqa: E402,F401
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root as vr  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402

HASH = "0123456789abcdef0123456789abcdef"
GRADLE = "gradle-home/caches"
INTERMEDIATES = "modules/app/intermediates"
CACHE_FILES = (f"{GRADLE}/journal-1/journal-1.lock", f"{GRADLE}/journal-1/file-access.bin", f"{GRADLE}/modules-2/modules-2.lock",
               f"{GRADLE}/modules-2/files-2.1/com.x/lib/1.0/{HASH}/lib-1.0.jar", f"{GRADLE}/jars-9/{HASH}/lib.jar",
               f"{GRADLE}/transforms-3/{HASH}/transformed/res/icon.png", f"{GRADLE}/7.5/fileHashes/fileHashes.bin")
INTERMEDIATE_FILES = (f"{INTERMEDIATES}/incremental/debug/merger.xml", f"{INTERMEDIATES}/merged_manifest/debug/AndroidManifest.xml",
                      f"{INTERMEDIATES}/navigation_json/debug/navigation.json", f"{INTERMEDIATES}/javac/debug/classes/com/x/Main.class")
KEPT_FILES = {"modules/app/outputs/apk/debug/app-debug.apk": "installer", "android/debug.keystore": "signing", "evidence/shot-1.png": "evidence",
              "logs/build.log": "evidence", "modules/app/outputs/logs/manifest-merger-report.txt": "evidence", "src/Main.java": "source",
              "modules/app/generated/BuildConfig.java": "source", "notes.dat": "other"}


def _fill(root: Path, *names: str, size: int = 9000) -> None:
    for name in names:
        _write(root / name, f"{name}\n" + "x" * size)


def _mixed(root: Path) -> Path:
    """一个构建目录: 缓存、中间产物与四类保留物混放。"""
    _fill(root, *CACHE_FILES, *INTERMEDIATE_FILES, *KEPT_FILES)
    return root


def _clear(row: dict) -> set[str]:
    return {c["rel"] for c in row["clear"]}


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir() or p.is_symlink()}


BOTH = {GRADLE, INTERMEDIATES}


# ===========================================================================
# R1: 分类
# ===========================================================================

def test_r1_mixed_directory_full_chain(box):
    """预演逐类写明大小 → 确认 → 只清缓存与中间产物, 其余一字节不变 → 剩下的变成待确认, 只有 Owner 点名才整个删。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", marker=True, files=()))
    before = _tree_digest(path)
    outcome = box.plan()
    row = outcome["items"][0]
    page = "\n".join(sl.render_plan(outcome, workspace=str(box.gov), paths=None, owner_ref=None))
    _show(page)
    assert {k: v[0] for k, v in row["content"].items()} == {"cache": len(CACHE_FILES), "intermediate": len(INTERMEDIATE_FILES), "installer": 1, "signing": 1,
                                                            "evidence": 3, "source": 2, "other": 1}
    assert _clear(row) == BOTH and row["reclaim"] == row["content"]["cache"][1] + row["content"]["intermediate"][1]
    for kind, (count, size) in row["content"].items():
        assert sl.text("content_part", kind=sl.text(f"content.{kind}"), size=sl.size_text(size), files=count) in page
    assert _tree_digest(path) == before and not box.records(), "预演零写入"
    done = box.confirm(outcome["digest"])
    _show("\n".join(sl.render_results(done)))
    assert done["done"] and [r["result"] for r in done["results"]] == ["kept_files"] and done["results"][0]["bytes"] == row["reclaim"]
    assert _tree_digest(path) == {k: v for k, v in before.items() if k in KEPT_FILES or k == helper.SCRATCH_MARKER}
    assert not any((path / c).exists() for c in BOTH)
    final = json.loads(require_frontmatter(box.records()[-1])[0]["items"][0])
    assert {c[0] for c in final["caches"]} == BOTH and final["bytes"] == row["reclaim"]
    assert box.codes("demo-1") == ("pending", ["content_kept", "closed"]) and box.plan()["digest"] is None
    with pytest.raises(sl.ScratchRefused) as exc:
        box.plan(paths=[str(path)])
    assert exc.value.code == "owner_ref_required" and sl.text("content.installer") in sl.reason_text(box.row("demo-1"))
    named = {"paths": [str(path)], "owner_ref": "OWNER-2030-07-01"}
    assert box.confirm(box.plan(**named)["digest"], **named)["results"][0]["result"] == "deleted" and not path.exists()


RULE_CASES = {
    "gradle_user_home": ("caches", (), ("journal-1/journal-1.lock", "modules-2/modules-2.lock"), (f"jars-9/{HASH}/a.jar",), ("jars-9/handmade.jar", "my-notes.txt")),
    "gradle_project_cache": ("project-cache", (), ("buildOutputCleanup/buildOutputCleanup.lock", "7.5/fileHashes/fileHashes.lock"), ("7.5/fileHashes/fileHashes.bin",), ("result.txt",)),
    "android_intermediates": ("intermediates", ("generated/a", "outputs/a"), ("incremental/a/merger.xml", "merged_manifests/a/AndroidManifest.xml", "navigation_json/a/navigation.json"),
                              ("merged_res/debug/a.flat",), ("photo.png", "merged_res/debug/a.png")),
    "gradle_classes": ("build", ("build.gradle.kts",), ("classes/java/main/com/A.class",), ("tmp/compileJava/previous-compilation-data.bin",), ("libs/app-1.0.jar", "test-results/test/TEST-a.xml")),
    "maven_classes": ("target", ("pom.xml",), ("maven-status/maven-compiler-plugin/compile/default-compile/inputFiles.lst",), ("classes/com/A.class",), ("app-1.0.jar", "surefire/TEST-a.xml")),
    "cargo_target": ("target", ("Cargo.toml",), ("CACHEDIR.TAG", ".rustc_info.json"), ("release/deps/libx.rlib",), ("release/myapp",)),
    "xcode_derived_data": ("App-build", (), ("info.plist", "Build/Intermediates.noindex/x.build/a.o"), ("Index.noindex/DataStore/a",), ("Build/Products/Debug/tool", "info.plist")),
    "npm_packages": ("node_modules", ("package.json", "package-lock.json"), (".package-lock.json",), ("left-pad/index.js", "left-pad/README.md"), ("left-pad/npm-debug.log",)),
    "python_bytecode": ("__pycache__", (), ("a.cpython-312.pyc",), ("b.cpython-312.pyc",), ("evidence-note.txt",)),
    "python_tool_cache": (".pytest_cache", (), ("CACHEDIR.TAG",), ("v/cache/nodeids",), ("kept.json",)),
}


def test_r1_every_declared_rule_has_a_case_and_texts():
    rules = {r["id"] for r in sl.content_declaration()["caches"]}
    decl = sl._verb_declaration()["texts"]
    assert rules == set(RULE_CASES) == set(decl["zh"]["cache_rules"]) == set(decl["en"]["cache_rules"])
    assert set(decl["zh"]["content"]) == set(decl["en"]["content"]) == set(helper.CONTENT_CLASSES)


@pytest.mark.parametrize("rule", sorted(RULE_CASES))
def test_r1_rule_needs_every_marker(box, rule):
    """认得出 = 只清该缓存自己生成的文件; 少任何一个标志(光有目录名)= 一个文件也不清。"""
    name, beside, inside, holds, stray = RULE_CASES[rule]
    box.card("DEMO-1")
    path = box.draft("demo-1", files=())
    _fill(path, *(f"w/{b}" for b in beside), *(f"w/{name}/{f}" for f in (*inside, *holds, *stray)))
    row = box.row("demo-1")
    assert [(c["rel"], c["rule"]) for c in row["clear"]] == [(f"w/{name}", rule)], row["caches"]
    spare = box.tmp / "spare"
    for marker in (*beside, *inside):
        top = path / "w" / (marker.split("/")[0] if marker in beside else f"{name}/{marker.split('/')[0]}")
        shutil.move(top, spare)
        if rule == "python_bytecode":  # 任何一个 .pyc 都是标志
            shutil.move(path / "w" / name / "b.cpython-312.pyc", box.tmp / "spare2")
        assert box.row("demo-1")["caches"] == [], f"少了 {marker} 仍被当作缓存"
        shutil.move(spare, top)
        if rule == "python_bytecode":
            shutil.move(box.tmp / "spare2", path / "w" / name / "b.cpython-312.pyc")
    assert box.confirm(box.plan()["digest"])["done"]
    left = _files(path)
    assert {f"w/{name}/{s}" for s in stray} <= left and not {f"w/{name}/{h}" for h in holds} & left and {f"w/{b}" for b in beside} <= left


def test_r1_directory_named_like_a_cache_is_not_a_cache(box):
    box.card("DEMO-1")
    path = box.draft("demo-1", files=())
    _fill(path, "build/shot.png", "cache/result.json", "caches/a.jar", "target/app", "intermediates/a.class", "node_modules/x.js", "DerivedData/a", ".gradle/x.bin")
    row = box.row("demo-1")
    assert row["caches"] == [] and (row["verdict"], row["reasons"][0][1]) == ("pending", "content_kept")


INTRUDERS = ("release.apk", "release.jks", "release.keystore.bak", "my-p12-backup.p12.txt", "signing.properties", "run.log", "daemon.log.1", "test-report.html", "Main.java",
             "crash.trace", "验收截图.png", "数据.bin", "release.bin", "id_rsa", "evidence/shot.png", "logs/a", "repo/.git/HEAD", "repo/code.txt")


@pytest.mark.parametrize("place", [GRADLE, f"{GRADLE}/jars-9", f"{GRADLE}/transforms-3/{HASH}/transformed", INTERMEDIATES, f"{INTERMEDIATES}/javac/debug/classes"])
def test_r1_protected_things_inside_a_cache_stay(box, place):
    """缓存里混进安装包、签名材料(含改了后缀的)、日志、报告、源码、git 仓、符号链接: 全部原地留下, 其余照清。
    唯一例外写明: 放在工具生成的散列目录深处、名字又与缓存文件无异的(这里 transforms 里的 数据.bin / release.bin)只看名字分不出来。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    _fill(path / place, *INTRUDERS, size=10)
    outside = box.tmp / "outside"
    _fill(outside, "precious.txt")
    (path / place / "link").symlink_to(outside)
    before = _tree_digest(path)
    assert box.confirm(box.plan()["digest"])["done"]
    expect = set(KEPT_FILES) | {f"{place}/{n}" for n in (*INTRUDERS, "link")}
    if "transformed" in place:
        expect -= {f"{place}/数据.bin", f"{place}/release.bin"}
    assert _files(path) == expect and (outside / "precious.txt").is_file()
    assert {k: v for k, v in _tree_digest(path).items()} == {k: before[k] for k in expect if k in before}


def test_r1_evidence_directory_holding_a_real_cache_is_left_alone(box):
    """放在证据目录里的缓存 = 有人特意留的样本: 不认。"""
    box.card("DEMO-1")
    path = box.draft("demo-1", files=())
    _mixed(path / "evidence")
    assert box.row("demo-1")["caches"] == []


def test_r1_directory_with_only_caches_goes_as_a_whole(box):
    box.card("DEMO-1")
    path = box.draft("demo-1", marker=True, files=(*CACHE_FILES,))
    (path / "logs").mkdir()
    assert box.codes("demo-1") == ("clearable", ["closed"]) and box.row("demo-1")["clear"] == []
    assert box.confirm(box.plan()["digest"])["results"][0]["result"] == "deleted" and not path.exists()


def test_r1_never_opens_a_file_it_classifies(box, monkeypatch):
    """只看名字、位置、类型: 判定过程不打开任何被分类的文件(归属标记除外)。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    real, opened = os.open, []

    def spy(name, flags, *args, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        if not flags & os.O_DIRECTORY:
            opened.append(str(name))
        return real(name, flags, *args, **kw)

    monkeypatch.setattr(helper.os, "open", spy)
    assert _clear(box.row("demo-1")) == BOTH
    names = {Path(f).name for f in _files(path)}
    assert not names & {Path(o).name for o in opened}


# ===========================================================================
# R2: 引用与在途卡
# ===========================================================================

@pytest.mark.parametrize("mention, clear", [
    ("{path}", BOTH), ("{path}/", BOTH), ("{path}/*", BOTH), ("{drafts}/demo-*", BOTH), ("{path}/src/Main.java", BOTH), ("{path}/modules/app/outputs", BOTH),
    ("{path}/gradle-home", {INTERMEDIATES}), ("{path}/gradle-home/", {INTERMEDIATES}), (f"{{path}}/{CACHE_FILES[4]}", {INTERMEDIATES}),
    ("{path}/gradle-home/caches/*.jar", {INTERMEDIATES}), ("{path}/modules/app/intermediates/javac/debug/classes/com/x/Main.class:3", {GRADLE}),
    ("{path}/modules", {GRADLE}), ("{path}/**/intermediates", set()), ("{path}/<模块>/intermediates", set()), ("{path}/modules/<模块>/x", {GRADLE}), ("{path}/../demo-1/modules", set()), ("{path}/.../a", set()), ("{drafts}/demo-*/modules", set()),
    ("{path} 与 {path}/modules/app", {GRADLE}), ("{path}/gone.txt", BOTH),
])
def test_r2_reference_protects_only_what_it_points_at(box, mention, clear):
    """笼统提到目录 = 其他内容不动, 缓存仍可清; 点到缓存里或其上级 = 那一整块不动; 说不清点到哪 = 都不动。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    _write(box.gov / "5_tasks" / "notes.md", mention.replace("{path}", str(path)).replace("{drafts}", str(box.drafts)) + "\n")
    before = _tree_digest(path)
    row = box.row("demo-1")
    assert _clear(row) == clear, row["reasons"]
    if not clear:
        assert row["verdict"] == "keep" and box.plan()["digest"] is None
        return
    assert box.confirm(box.plan()["digest"])["done"]
    gone = {f for f in (*CACHE_FILES, *INTERMEDIATE_FILES) if any(f.startswith(c + "/") for c in clear)}
    assert _tree_digest(path) == {k: v for k, v in before.items() if k not in gone}


def test_r2_reference_into_a_directory_with_spaces(box):
    """文字里的路径遇空格就断: 前半段落在哪个目录, 那个目录里的缓存就不动。"""
    box.card("DEMO-1")
    path = box.draft("demo-1", files=())
    _mixed(path / "第一次 构建")
    _mixed(path / "第二次 构建")
    _write(box.gov / "n.md", f"留着 {path}/第一次 构建/gradle-home/caches 做对照\n")
    assert _clear(box.row("demo-1")) == {f"第二次 构建/{c}" for c in BOTH}


def test_r2_many_references_never_widen_what_is_cleared(box, monkeypatch):
    monkeypatch.setattr(sl, "_SUB_LIMIT", 3)
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    _write(box.gov / "n.md", "\n".join(f"{path}/src/f{i}" for i in range(5)) + f"\n{path}/gradle-home/caches\n")
    assert _clear(box.row("demo-1")) == set()


@pytest.mark.parametrize("body, clear", [("复用 {path} 的构建", set()), ("DEMO-1 的后续返工", set()), ("只用 {path}/src 里的源码, 见 DEMO-1", BOTH),
                                         ("用 {path}/gradle-home/caches", {INTERMEDIATES}), ("DEMO-10 与 DEMO-1-x 无关", BOTH)])
@pytest.mark.parametrize("state", ["pending", "claimed"])
def test_r2_unfinished_card_that_needs_it_blocks(box, body, clear, state):
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    box.card("DEMO-2", state, None)
    card = box.gov / "5_tasks" / "queue" / state / "demo-2.md"
    _write(card, card.read_text() + body.replace("{path}", str(path)) + "\n")
    row = box.row("demo-1")
    assert _clear(row) == clear
    if not clear:
        assert (row["verdict"], row["reasons"][0][1]) == ("keep", "needed_by") and "DEMO-2" in sl.reason_text(row)
    box.card("DEMO-2", "completed")
    card.unlink()
    assert _clear(box.row("demo-1")) == BOTH, "那张卡结束后即可清"


@pytest.mark.parametrize("closed, why", [(RECENT, "retention"), (None, "closure_time_unknown")])
def test_r2_retention_covers_everything_but_caches(box, closed, why):
    box.card("DEMO-1", closed=closed)
    path = _mixed(box.draft("demo-1", files=()))
    row = box.row("demo-1")
    assert _clear(row) == BOTH and [c for _v, c, _x in row["reasons"]] == ["cache_only", why]
    assert box.confirm(box.plan()["digest"])["done"] and _files(path) == set(KEPT_FILES)
    assert box.codes("demo-1") == ("keep", [why])


def test_r2_git_repositories(box):
    """仓里有未提交内容 = 目录不删, 但仓里没被跟踪的缓存仍可清(AIPOS-F346: 只看要删的文件自己有没有被跟踪); 被跟踪的那个文件原地留下。"""
    remote = box.tmp / "remote.git"
    _git(box.tmp, "init", "-q", "--bare", str(remote))
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    repo = path / "repo"
    _git(box.tmp, "clone", "-q", str(remote), str(repo))
    _write(repo / ".gitignore", "gradle-home/\n")
    _commit_in(repo, "a.txt", "1")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore")
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(repo, "fetch", "-q")
    _fill(repo, *CACHE_FILES)
    assert _clear(box.row("demo-1")) == {*BOTH, f"repo/{GRADLE}"}
    _write(repo / "loose.txt", "x")
    row = box.row("demo-1")
    assert _clear(row) == {*BOTH, f"repo/{GRADLE}"} and [c for _v, c, _x in row["reasons"]][1] == "git_dirty"
    _git(repo, "add", "-f", CACHE_FILES[4])
    assert next(c for c in box.row("demo-1")["clear"] if c["rel"] == f"repo/{GRADLE}")["keep"] == [f"repo/{CACHE_FILES[4]}"]
    assert box.confirm(box.plan()["digest"])["done"] and (repo / CACHE_FILES[4]).is_file() and not (repo / CACHE_FILES[0]).exists() and (repo / "loose.txt").is_file()


# ===========================================================================
# R4: 不能动的、预演之后的变化、攻击
# ===========================================================================

def test_r4_hard_protections_cover_caches_too(box, monkeypatch):
    for n, state in ((1, "claimed"), (2, "completed"), (3, "completed"), (4, "withdrawn")):
        box.card(f"DEMO-{n}", state, None if state == "claimed" else OLD)
        _mixed(box.draft(f"demo-{n}", files=()))
    box.card("DEMO-9", "pending", None, carried_from={"task_id": "DEMO-4", "branch": "card/DEMO-4", "tip": "a" * 40})
    sl.apply_scratch_change(box.gov, "keep", dry_run=False, actor="a", path=str(box.drafts / "demo-2"), purpose="样本", now=NOW)
    proc = subprocess.Popen(["sleep", "60"], cwd=box.drafts / "demo-3")
    try:
        got = {r["rel"]: (r["verdict"], r["reasons"][0][1], r["clear"]) for r in box.list()["items"]}
    finally:
        proc.terminate()
        proc.wait()
    _show(f"[连缓存也不动] {got}")
    assert got == {"demo-1": ("keep", "in_flight", []), "demo-2": ("keep", "marked_keep", []), "demo-3": ("keep", "in_use", []), "demo-4": ("keep", "carried", [])}
    monkeypatch.setattr(helper, "_mount_points", lambda: [str(box.drafts / "demo-3" / GRADLE / "jars-9")])
    row = box.row("demo-3")
    assert _clear(row) == {INTERMEDIATES} and [c for _v, c, _x in row["reasons"]] == ["cache_only", "mount", "closed"], "挂载点所在的那一块不动(AIPOS-F346: 别的块照清)"


def test_r4_mount_or_other_device_seen_at_delete_time(box, monkeypatch):
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    digest = box.plan()["digest"]
    before, calls = _tree_digest(path), []
    real = helper._mount_points
    monkeypatch.setattr(helper, "_mount_points", lambda: calls.append(1) or (real() if len(calls) < 2 else [str(path / GRADLE)]))
    result = box.confirm(digest)["results"][0]
    after = _tree_digest(path)
    assert result["result"] == "partial" and result["reason"] == sl.text("results.mount") and after == {k: v for k, v in before.items() if not k.startswith(INTERMEDIATES)}
    walk = helper._ScratchWalk(time.monotonic() + 60, rules=helper.ContentRules(sl.content_spec(sl.project_scratch(box.gov))))
    fd = os.open(box.drafts, os.O_RDONLY)
    try:
        walk.walk(fd, "demo-1", os.fstat(fd).st_dev + 1)
    finally:
        os.close(fd)
    assert walk.mount and not walk.caches, "另一个文件系统: 不进去, 也不认其中的缓存"


@pytest.mark.parametrize("change", ["new_in_cache", "edit_kept", "edit_cache", "new_reference", "reopened", "rule"])
def test_r4_change_after_preview_skips(box, change):
    """预演之后变了的那一块不清, 没变的照清(AIPOS-F346); 目录整个不该动了(卡重开、认法变了)= 一块不清。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    digest = box.plan()["digest"]
    if change == "new_in_cache":
        _write(path / GRADLE / "jars-9" / HASH / "late.jar", "x")
    elif change == "edit_kept":
        _write(path / "logs/build.log", "改过")
    elif change == "edit_cache":
        _write(path / CACHE_FILES[4], "改过")
    elif change == "new_reference":
        _write(box.gov / "late.md", f"{path}/gradle-home\n")
    elif change == "reopened":
        (box.gov / "5_tasks/queue/completed/demo-1.md").unlink()
        box.card("DEMO-1", "claimed", None)
    else:
        box.project["scratch"] = {"cache_rules": [{"id": "extra", "kind": "cache", "label": "额外", "names": ["x"], "inside": ["mark"], "holds": ["*"]}]}
        box.save()
    before = _tree_digest(path)
    result = box.confirm(digest)
    _show("\n".join(sl.render_results(result)))
    spared = {"new_in_cache": GRADLE, "edit_cache": GRADLE, "new_reference": GRADLE, "edit_kept": None}.get(change, "")  # "" = 整个目录都不动
    assert [r["result"] for r in result["results"]] == [{"": "skipped", None: "kept_files"}.get(spared, "partial")]
    gone = set() if spared == "" else {k for k in before if k.startswith(tuple(f"{c}/" for c in BOTH if c != spared))}
    assert _tree_digest(path) == {k: v for k, v in before.items() if k not in gone}


def test_r4_links_posing_as_caches(box):
    """缓存目录本身是指向根外 / 指向别的卡目录的链接: 不认、不跟; 标志文件是链接也不算数。"""
    for n in (1, 2, 3):
        box.card(f"DEMO-{n}", "claimed" if n == 2 else "completed", None if n == 2 else OLD)
    other = _mixed(box.draft("demo-2", files=()))
    outside = box.tmp / "outside"
    _mixed(outside)
    path, fake = box.draft("demo-1", files=("logs/a.log",)), box.draft("demo-3", files=())
    (path / "a").symlink_to(outside)
    (path / "b").symlink_to(other)
    (path / "gradle-home").mkdir()
    (path / GRADLE).symlink_to(outside / GRADLE)
    _fill(fake, *CACHE_FILES)
    marker = fake / CACHE_FILES[0]
    marker.unlink()
    marker.symlink_to(outside / CACHE_FILES[0])
    before = _tree_digest(outside), _tree_digest(other)
    assert box.row("demo-1")["caches"] == [] and box.row("demo-3")["caches"] == [] and box.plan()["digest"] is None
    assert (_tree_digest(outside), _tree_digest(other)) == before


def test_r4_cache_swapped_for_a_link_during_deletion(box, monkeypatch):
    outside = box.tmp / "outside"
    _mixed(outside)
    before = _tree_digest(outside)
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    digest = box.plan()["digest"]
    real, fired = helper._attach_blocks, []

    def swap(node, rel, sizes):  # noqa: ANN001, ANN202
        if not fired:
            fired.append(1)
            (path / GRADLE / "jars-9").rename(box.tmp / "aside")
            (path / GRADLE / "jars-9").symlink_to(outside / GRADLE / "jars-9")
        return real(node, rel, sizes)

    monkeypatch.setattr(helper, "_attach_blocks", swap)
    result = box.confirm(digest)
    _show("\n".join(sl.render_results(result)))
    assert result["results"][0]["result"] in ("partial", "skipped") and _tree_digest(outside) == before and (box.tmp / "aside" / HASH / "lib.jar").is_file()
    assert set(KEPT_FILES) <= _files(path)


def test_r4_interrupted_clear_is_still_recognised(box, monkeypatch):
    """删到一半停下: 认出缓存用的标志文件最后才删, 重新预演仍认得出剩下的, 接着清完。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    digest = box.plan()["digest"]
    real, count = os.unlink, []

    def fail_fourth(name, **kw):  # noqa: ANN001, ANN003, ANN202
        if kw.get("dir_fd") is not None and Path(name).suffix in (".bin", ".jar", ".png", ".lock"):
            count.append(name)
            if len(count) == 5:
                raise OSError(5, "I/O error")
        return real(name, **kw)

    monkeypatch.setattr(helper.os, "unlink", fail_fourth)
    first = box.confirm(digest)["results"][0]
    monkeypatch.setattr(helper.os, "unlink", real)
    assert first["result"] == "partial" and len(count) == 5
    again = box.plan()
    assert GRADLE in _clear(again["items"][0])
    assert box.confirm(again["digest"])["done"] and _files(path) == set(KEPT_FILES)


def test_r4_recheck_reports_a_kept_file_lost_meanwhile(box, monkeypatch):
    """清理期间别人动了这块缓存里该留下的文件: 清后复核如实报出, 不说成功。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    kept = f"{GRADLE}/build.log"
    _fill(path, kept)
    digest = box.plan()["digest"]
    real = helper._remove_seen
    monkeypatch.setattr(helper, "_remove_seen", lambda *a, **k: (path / kept).unlink(missing_ok=True) or real(*a, **k))
    result = box.confirm(digest)["results"][0]
    assert result["result"] == "partial" and kept in result["reason"]


def test_r4_two_cleanups_at_once(box):
    """同一确认码同时确认三次: 该留的都在; 每个文件只算在真正删掉它的那一次头上, 发现别人在删就如实停下, 不说清完; 剩下的再清一次即可。"""
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    digest, reclaim = box.plan()["digest"], box.row("demo-1")["reclaim"]
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from datetime import datetime; from tools.aipos_cli import scratch_lifecycle as sl; import json\n"
            "r = sl.execute(sys.argv[2], digest=sys.argv[3], actor='a', now=datetime.fromisoformat(sys.argv[4])); print(json.dumps(r['results']))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(REPO_ROOT), str(box.gov), digest, NOW.isoformat()], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(3)]
    outs = [p.communicate(timeout=120) for p in procs]
    rows = [json.loads(o)[0] for o, _e in outs]
    _show(f"[并发] {[(r['result'], r['bytes']) for r in rows]}")
    assert {r["result"] for r in rows} <= {"kept_files", "partial", "skipped"} and set(KEPT_FILES) <= _files(path)
    assert sum(r["bytes"] for r in rows) <= reclaim
    if _files(path) != set(KEPT_FILES):  # 几次都看见对方在删 = 都停下
        assert box.confirm(box.plan()["digest"])["done"]
    assert _files(path) == set(KEPT_FILES)


def test_r4_names_with_spaces_chinese_and_quotes(box, tmp_path):
    root = box.tmp / "草稿 目录"
    root.mkdir()
    box.drafts = root
    box.project["paths"]["scratch_root"] = str(root)
    box.save()
    box.card("DEMO-1")
    path = box.draft("demo-1", files=())
    _mixed(path / "第 1 次'构建\"")
    assert box.confirm(box.plan()["digest"])["done"]
    assert _files(path) == {f"第 1 次'构建\"/{k}" for k in KEPT_FILES}


def test_r4_hard_linked_cache_file_keeps_the_other_copy(box):
    box.card("DEMO-1")
    path = _mixed(box.draft("demo-1", files=()))
    os.link(path / CACHE_FILES[4], path / "logs" / "copy.jar")
    row = box.row("demo-1")
    result = box.confirm(box.plan()["digest"])["results"][0]
    assert (path / "logs/copy.jar").is_file() and result["bytes"] == row["reclaim"], "释放量不算别处还有链接的"


# ===========================================================================
# R3: 结案自动回收
# ===========================================================================

def _auto(box: Box, task_id: str = "DEMO-1") -> dict:
    out = sl.auto_clean(box.gov, task_id, trigger="close", actor="a", now=NOW)
    _show(f"[结案回收 {task_id}] {out['line'] or '(无话)'}")
    return out


def test_r3_only_this_cards_caches_and_records(box):
    """刚结案(保留期内)即回收; 草稿与它的本机运行目录都算; 别的卡没到期, 同样有缓存也不动; 落账写明清了什么、释放多少。"""
    box.card("DEMO-1", closed=RECENT)
    box.card("DEMO-2", closed=RECENT)
    mine, other = _mixed(box.draft("demo-1", marker=True, files=())), _mixed(box.draft("demo-2", marker=True, files=()))
    box.run_decl("DEMO-1", [("run-1", True), ("run-2", False)], host=vr.local_host_label())
    box.run_decl("DEMO-2", [("run-1", True)], host=vr.local_host_label())
    runs = [_mixed(box.base / rel) for rel in ("DEMO-1/run-1", "DEMO-1/run-2", "DEMO-2/run-1")]
    untouched = [_tree_digest(p) for p in (other, runs[1], runs[2])]
    out = _auto(box)
    assert out["error"] is None and set(out["deleted"]) == {f"{p}/{c}" for p in (mine, runs[0]) for c in BOTH}
    assert _files(mine) == set(KEPT_FILES) | {helper.SCRATCH_MARKER} and _files(runs[0]) == set(KEPT_FILES)
    assert [_tree_digest(p) for p in (other, runs[1], runs[2])] == untouched and str(runs[1]) in out["line"]
    assert all("/events/DEMO-1/" in p for p in out["records"]) and len(out["records"]) == 2
    final = require_frontmatter(box.gov / out["records"][-1])[0]
    items = [json.loads(i) for i in final["items"]]
    assert final["trigger"] == "close" and final["freed_bytes"] == sum(i["bytes"] for i in items) > 0 and all({c[0] for c in i["caches"]} == BOTH for i in items)
    assert _auto(box)["records"] == [], "没有缓存了 = 不出声不写记录(未收口的那次仍会提醒)"


def test_r3_whole_directory_stays_within_retention(box):
    """目录里只有缓存、还在保留期内: 自动回收只清缓存, 目录留着。"""
    box.card("DEMO-1", closed=RECENT)
    path = box.draft("demo-1", marker=True, files=CACHE_FILES)
    assert _auto(box)["deleted"] == [f"{path}/{GRADLE}"] and _files(path) == {helper.SCRATCH_MARKER}


@pytest.mark.parametrize("why", ["in_use", "rework", "audit", "reference", "marked", "unmarked_draft", "forged", "reopened"])
def test_r3_blocked_cases_only_speak(box, why):
    box.card("DEMO-1", "claimed" if why == "reopened" else "completed", None if why == "reopened" else RECENT)
    path = _mixed(box.draft("demo-1", marker=why != "unmarked_draft", files=()))
    proc = None
    if why == "in_use":
        proc = subprocess.Popen(["sleep", "60"], cwd=path)
    elif why == "rework":
        box.card("DEMO-1F", "pending", None, source_task_id="DEMO-1")
    elif why == "audit":
        box.card("DEMO-1R", "claimed", None, task_mode="audit", reviewed_task_id="DEMO-1")
    elif why == "reference":
        _write(box.gov / "n.md", f"{path}/gradle-home 与 {path}/modules 要留\n")
    elif why == "marked":
        sl.apply_scratch_change(box.gov, "keep", dry_run=False, actor="a", path=str(path), purpose="样本", now=NOW)
    elif why == "forged":
        marker = path / helper.SCRATCH_MARKER
        marker.write_text(marker.read_text().replace("DEMO-1", "DEMO-7"))
    before = _tree_digest(path)
    try:
        out = _auto(box)
    finally:
        if proc:
            proc.terminate()
            proc.wait()
    assert out["deleted"] == [] and out["records"] == [] and out["error"] is None and _tree_digest(path) == before
    assert str(path) in out["line"]


def test_r3_off_switch_and_no_cache_stay_silent(box):
    box.card("DEMO-1", closed=RECENT)
    path = _mixed(box.draft("demo-1", marker=True, files=()))
    sl.apply_scratch_change(box.gov, "set-auto-reclaim", dry_run=False, actor="a", enabled=False)
    before = _tree_digest(path)
    silent = {"line": "", "records": [], "deleted": [], "error": None}
    assert _auto(box) == silent and _tree_digest(path) == before
    assert _clear(box.row("demo-1")) == BOTH, "关掉的只是自动, 手动清理照旧"
    sl.apply_scratch_change(box.gov, "set-auto-reclaim", dry_run=False, actor="a", enabled=True)
    box.card("DEMO-3", closed=RECENT)
    box.draft("demo-3", marker=True, files=("run.log",))
    assert _auto(box, "DEMO-3") == silent and _auto(box, "DEMO-404") == silent


def test_r3_failures_only_remind(box, monkeypatch):
    box.card("DEMO-1", closed=RECENT)
    path = _mixed(box.draft("demo-1", marker=True, files=()))
    before = _tree_digest(path)
    monkeypatch.setattr(sl, "collect_references", lambda *a, **k: (_ for _ in ()).throw(OSError("检索失败")))
    out = _auto(box)
    assert out["error"] and "检索失败" in out["line"] and _tree_digest(path) == before
    assert require_frontmatter(box.gov / out["records"][-1])[0]["status"] == "incomplete"
    real = sl.declaration()
    monkeypatch.setattr(sl, "declaration", lambda: {**real, "defaults": {**real["defaults"], "auto_seconds": 0}})
    assert sl.text("incomplete.time") in _auto(box)["line"] and _tree_digest(path) == before


def test_r3_remote_run_and_unreachable_host(box, ssh, monkeypatch):
    """他机(假 ssh)上的运行目录同样回收; 连不上只提醒, 本机那份照做。"""
    box.card("DEMO-1", closed=RECENT)
    box.run_decl("DEMO-1", [("run-1", True)])
    run = _mixed(box.base / "DEMO-1" / "run-1")
    local = _mixed(box.draft("demo-1", marker=True, files=()))
    monkeypatch.setenv("FAKE_SSH", "down")
    out = _auto(box)
    assert out["error"] and "fake-mac" in out["error"] and set(CACHE_FILES) <= _files(run) and _files(local) == set(KEPT_FILES) | {helper.SCRATCH_MARKER}
    monkeypatch.delenv("FAKE_SSH")
    out = _auto(box)
    assert out["error"] is None and _files(run) == set(KEPT_FILES) and "fake-mac" in out["line"]


def test_r3_hanging_host_is_cut_off(box, ssh, monkeypatch):
    """主机不应答: 到时限就停, 不拖住结案。"""
    box.card("DEMO-1", closed=RECENT)
    box.run_decl("DEMO-1", [("run-1", True)])
    _mixed(box.base / "DEMO-1" / "run-1")
    (box.tmp / "bin" / "ssh").write_text("#!/bin/sh\nexec sleep 60\n")
    real = sl.declaration()
    monkeypatch.setattr(sl, "declaration", lambda: {**real, "defaults": {**real["defaults"], "auto_seconds": 3, "auto_grace_seconds": 1}})
    started = time.monotonic()
    out = _auto(box)
    assert time.monotonic() - started < 20 and out["error"] and sl.text("incomplete.time") in out["line"]


def test_r3_real_close_path(qrig):
    """真实结案路径: 本卡目录里的缓存随结案回收并进 line 与记录; 另一张卡到期的草稿一并清理, 安装包、签名材料、日志与报告、认不出的文件留下(AIPOS-F342 / F346)。"""
    from tools.aipos_cli import worktree_cleanup as wc

    gov, _tree, own = _terminal_tree(qrig, "AIPOS-T9")
    _mixed(own)
    old = own.parent / "aipos-t8"
    _q_card(gov, "AIPOS-T8", "completed", extra={"completed_at": "2020-01-01T00:00:00Z"})
    sl.ensure_card_draft_dir(gov, "AIPOS-T8", role="exec.x")
    _mixed(old)
    out = wc.cleanup_after(gov, "AIPOS-T9", trigger="close", actor="advisor.x")
    _show(f"[结案] {out['line']}")
    assert {f"{own}/{c}" for c in BOTH} <= set(out["scratch"]["deleted"]) and out["scratch"]["line"] in out["line"] and out["scratch"]["records"]
    assert set(KEPT_FILES) <= _files(own) and _files(old) == {name for name, kind in KEPT_FILES.items() if kind in (*helper.HELD, "other")}


# ===========================================================================
# 项目补充与命令
# ===========================================================================

def test_project_rule_and_switch_from_the_command_line(box):
    _git(box.tmp, "init", "-q", "--bare", str(box.tmp / "origin.git"))
    _git(box.gov, "remote", "add", "origin", str(box.tmp / "origin.git"))
    _commit_all(box.gov, "init")
    box.card("DEMO-1", closed="2020-01-01T00:00:00Z")
    path = box.draft("demo-1", files=())
    _fill(path, "oak-cache/index.db", "oak-cache/blobs/a.blob", "oak-cache/blobs/a.keystore", "oak-cache/blobs/a.apk", "oak-cache/readme.txt", "result.txt")
    base = ("project", "scratch")
    where = ("--workspace-root", str(box.gov))
    rule = ("--id", "oak_blobs", "--label", "OAK 分片缓存", "--dir-name", "oak-cache", "--inside", "index.db", "--holds", "blobs/**", "--holds", "index.db")
    rc, out, err = _cli(*base, "set-cache-rule", *where, *rule)
    assert rc == 0 and "scratch" not in json.loads((box.gov / "project.json").read_text()), err
    rc, out, err = _cli(*base, "set-cache-rule", *where, *rule, "--confirm")
    _show(out)
    assert rc == 0 and "oak_blobs" in out, err
    rc, out, err = _cli(*base, "clean", *where)
    _show(out)
    assert rc == 0 and "OAK 分片缓存" in out, err
    rc, out, err = _cli(*base, "clean", *where, "--confirm", re.search(r"--confirm (\S+)", out).group(1), "--actor", "advisor.x")
    assert _files(path) == {"oak-cache/blobs/a.keystore", "oak-cache/blobs/a.apk", "oak-cache/readme.txt", "result.txt"}, out + err
    rc, out, err = _cli(*base, "set-auto-reclaim", *where, "--mode", "off", "--confirm")
    assert rc == 0 and json.loads((box.gov / "project.json").read_text())["scratch"]["auto_reclaim"] is False, err
    rc, out, err = _cli(*base, "set-cache-rule", *where, "--id", "oak_blobs", "--remove", "--confirm")
    assert rc == 0 and json.loads((box.gov / "project.json").read_text())["scratch"]["cache_rules"] == [], err
    rc, out, err = _cli(*base, "set-cache-rule", *where, "--id", "oak_blobs", "--remove", "--confirm")
    assert rc == 1 and "oak_blobs" in err


@pytest.mark.parametrize("change", [{"inside": []}, {"inside": ["*"]}, {"inside": ["**/x"]}, {"names": []}, {"names": ["a/b"]}, {"holds": []}, {"holds": ["../x"]}, {"holds": ["/etc/*"]},
                                    {"holds": ["[!a]"]}, {"id": "gradle_user_home"}, {"id": "Bad Id"}, {"kind": "installer"}, {"label": ""}, {"code": True}, {"links": True}, {"more": 1}])
def test_project_rule_must_be_specific_and_cannot_loosen(box, change):
    rule = {"id": "mine", "kind": "cache", "label": "说明", "names": ["c"], "inside": ["mark"], "holds": ["**"], **change}
    before = (box.gov / "project.json").read_bytes()
    with pytest.raises(sl.ScratchRefused) as exc:
        sl.apply_scratch_change(box.gov, "set-cache-rule", dry_run=False, actor="a", rule=rule)
    assert exc.value.code == "declaration_invalid" and (box.gov / "project.json").read_bytes() == before
    box.project["scratch"] = {"cache_rules": [rule]}
    box.save()
    with pytest.raises(sl.ScratchRefused):
        box.list()
