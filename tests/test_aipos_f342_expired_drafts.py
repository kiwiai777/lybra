"""AIPOS-F342 — 到期草稿目录的自动清理: 任一张卡结案时, 顺带清理本项目本机全部过了保留期的卡草稿, 只留安装包、签名材料、日志与报告、认不出的文件(AIPOS-F346), 以及证明不了的 git 仓。

靶场同 F331(tmp_path 内自建治理仓与草稿根), 另建一个「正式仓」, 由 project.json code_repo 声明; 不碰真实目录, 不联网。
R1 范围: 不限刚结案的卡; 未到期 / 没结束 / 占用 / 引用 / 保留 / 登记 / 无标记 / 标记不符 / 运行目录 / 开关关闭都不删。
R2 内容: 三类保留物留下; git 仓逐种攻击, 证明不了「内容都在正式仓里」就整个留下; 不执行仓内配置。
R3 失败与超时不影响结案, 每次都落账; 中途停下不留半个仓, 下次继续。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f187_kickoff_worktree_cleanup import _git, _show, _write  # noqa: E402
from test_aipos_f331_scratch_lifecycle import NOW, OLD, RECENT, Box, _tree_digest  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root as vr  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402

SILENT = {"line": "", "records": [], "deleted": [], "error": None}
ID = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
KEEPABLE = {"out/app-debug.apk": "installer", "work/src/app-release.aab": "installer", "release.keystore": "signing", "logs/src/run.txt": "evidence", "runall-tip.log": "evidence", "最终报告.md": "evidence", "RETURN.md": "evidence", "notes.dat": "other"}
LOOSE = ("probe.py", "work/src/Main.java", "work/a.patch", ".pytest_cache/CACHEDIR.TAG", ".pytest_cache/v/cache/nodeids")


class Yard(Box):
    """F331 的靶场 + 一个正式仓(里面跟踪着测试用签名文件、日志样例、可执行脚本与符号链接)。"""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.official = tmp_path / "official repo"
        self.official.mkdir()
        _git(self.official, "init", "-q", "-b", "main")
        for name in ("app.py", "tests/test_report.py", "tests/fixtures/debug.keystore", "tests/fixtures/sample.log", "docs/说明.md"):
            _write(self.official / name, f"{name}\n")
        _write(self.official / ".gitattributes", "*.py filter=t diff=t\n")
        _write(self.official / ".gitignore", "__pycache__/\n*.tmp\nlocal/\n")
        _write(self.official / "run.sh", "#!/bin/sh\n")
        (self.official / "run.sh").chmod(0o755)
        (self.official / "link").symlink_to("app.py")
        self.commit(self.official, "one")
        _write(self.official / "app.py", "two\n")
        self.commit(self.official, "two")
        self.project["code_repo"] = str(self.official)
        self.save()

    def commit(self, repo: Path, message: str) -> str:
        _git(repo, "add", "-A")
        _git(repo, *ID, "commit", "-q", "-m", message)
        return _git(repo, "rev-parse", "HEAD").strip()

    def clone(self, path: Path, *args: str) -> Path:
        _git(self.tmp, "clone", "-q", *args, str(self.official), str(path))
        return path

    def expired(self, *files: str, task_id: str = "DEMO-1", closed: str = OLD) -> Path:
        self.card(task_id, closed=closed)
        return self.draft(task_id.lower(), marker=True, files=files)

    def auto(self, task_id: str = "DEMO-9") -> dict:
        out = sl.auto_clean(self.gov, task_id, trigger="close", actor="a", now=NOW)
        _show(f"[结案 {task_id}] {out['line'] or '(无话)'}")
        return out

    def result(self, out: dict) -> dict:
        """这次清理落账的结果记录里第一项。"""
        return json.loads(require_frontmatter(self.gov / out["records"][-1])[0]["items"][0])


@pytest.fixture
def yard(tmp_path):
    return Yard(tmp_path)


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir() or p.is_symlink()}


# ===========================================================================
# 正向: 删什么、留什么、落什么账
# ===========================================================================

def test_expired_draft_full_chain(yard):
    """别的卡结案 → 到期草稿里的脚本、缓存、可证明的克隆删除; 三类保留物与有改动的克隆留下; 记录逐项写明; 处理完不再重复。"""
    path = yard.expired(*LOOSE, *KEEPABLE)
    clean = yard.clone(path / "clones" / "clean")
    _write(clean / "tests/__pycache__/test_report.cpython-312-pytest-8.pyc", "x")  # 名字像报告, 但由入库的 test_report.py 生成
    _write(clean / "tests/__pycache__/app.cpython-312.pyc", "x")
    changed = yard.clone(path / "clones" / "changed")
    _write(changed / "app.py", "local\n")
    before = _tree_digest(path)
    official = _tree_digest(yard.official)
    out = yard.auto()
    left = {name for name in before if name in KEEPABLE or name.startswith("clones/changed/")}
    assert out["error"] is None and _tree_digest(path) == {k: v for k, v in before.items() if k in left}
    assert _tree_digest(yard.official) == official
    assert f"{path}/clones/clean" in out["deleted"] and f"{path}/probe.py" in out["deleted"]
    assert len(out["records"]) == 2 and all("/events/DEMO-9/" in p for p in out["records"])
    item = yard.result(out)
    removed, kept = ({e[0]: e[1] for e in item[k]} for k in ("removed", "kept"))
    assert removed == {"clones/clean": "clone", "probe.py": "files", "work/src/Main.java": "files", "work/a.patch": "files", ".pytest_cache": "files"}
    assert kept == {"out/app-debug.apk": "installer", "work/src/app-release.aab": "installer", "release.keystore": "signing", "logs": "evidence", "runall-tip.log": "evidence", "最终报告.md": "evidence", "RETURN.md": "evidence", "notes.dat": "other", "clones/changed": "git_dirty"}
    assert (item["removed_total"], item["kept_total"], item["result"]) == (5, 9, "kept_files") and item["bytes"] > 0
    meta, body = require_frontmatter(yard.gov / out["records"][-1])
    assert meta["status"] == "finished" and meta["trigger"] == "close" and meta["freed_bytes"] == item["bytes"]
    for line in (sl.text("expired_what.clone"), sl.text("expired_what.git_dirty"), sl.text("expired_what.installer"), "clones/clean", "最终报告.md"):
        assert line in body
    _show(body)
    assert yard.auto() == SILENT, "留下的由人决定, 不再反复遍历"
    assert yard.codes("demo-1")[0] == "keep", "手动清单里照样认得它是哪张卡的"


def test_everything_removable_removes_the_directory(yard):
    path = yard.expired(*LOOSE)
    yard.clone(path / "clone")
    second = yard.expired("a.py", task_id="DEMO-2")
    out = yard.auto()
    assert set(out["deleted"]) == {str(path), str(second)} and not path.exists() and not second.exists() and yard.drafts.is_dir()


def test_just_closed_card_is_included_when_due(yard):
    """不限刚结案的卡, 也不排除它(例如重新撤回一张早就结束的卡)。"""
    path = yard.expired("a.py", "run.log")
    assert yard.auto("DEMO-1")["deleted"] == [f"{path}/a.py"] and _files(path) == {"run.log"}


def test_audit_card_waits_for_the_reviewed_card(yard):
    path = yard.expired("a.py", task_id="DEMO-1R")
    yard.card("DEMO-1R", closed=OLD, task_mode="audit", reviewed_task_id="DEMO-1")
    yard.card("DEMO-1", "claimed", None)
    assert yard.auto() == SILENT and (path / "a.py").is_file()
    shutil.rmtree(yard.gov / "5_tasks/queue/claimed")
    yard.card("DEMO-1")
    assert yard.auto()["deleted"] == [str(path)]


def test_only_a_pointed_file_is_kept(yard):
    """引用只点到个别文件 = 那几个文件原地留下, 其余照清; 点进克隆里 = 整个克隆留下。"""
    path = yard.expired("a.py", "b.py", "sub/c.py")
    yard.clone(path / "clone")
    _write(yard.gov / "n.md", f"见 {path}/b.py 与 {path}/clone/app.py\n")
    yard.auto()
    assert {n for n in _files(path) if not n.startswith("clone/")} == {"b.py"} and (path / "clone/run.sh").is_file()


# ===========================================================================
# 反向: 整个目录不动
# ===========================================================================

BLOCKED = ["not_due", "open_card", "in_use", "referenced", "folder_referenced", "needed_by", "carried", "marked_keep", "inner_keep", "registered", "registered_past", "unmarked",
           "forged", "copied", "wrong_name", "symlink", "off", "remote_run", "local_run", "no_card", "no_closing_time"]


@pytest.mark.parametrize("why", BLOCKED)
def test_blocked_directory_is_untouched_and_closing_goes_on(yard, why):
    path = yard.expired("a.py", ".pytest_cache/CACHEDIR.TAG", ".pytest_cache/v/cache/nodeids", closed=RECENT if why == "not_due" else OLD)
    marker = path / helper.SCRATCH_MARKER
    proc = None
    if why in ("open_card", "no_card", "no_closing_time"):
        (yard.gov / "5_tasks/queue/completed/demo-1.md").unlink()
        if why != "no_card":
            yard.card("DEMO-1", "claimed" if why == "open_card" else "completed", None)
    elif why == "in_use":
        proc = subprocess.Popen(["sleep", "60"], cwd=path)
    elif why == "referenced":
        _write(yard.gov / "n.md", f"证据在 {path}\n")
    elif why == "folder_referenced":
        _write(yard.gov / "n.md", f"证据在 {path}/.pytest_cache/v 里\n")
    elif why == "needed_by":
        yard.card("DEMO-5", "pending", None, note="接着 DEMO-1 做")
    elif why == "carried":
        yard.card("DEMO-5", "pending", None, carried_from={"task_id": "DEMO-1", "branch": "b", "sha": "0" * 40})
    elif why in ("marked_keep", "inner_keep"):
        sl.apply_scratch_change(yard.gov, "keep", dry_run=False, actor="a", path=str(path / ("a.py" if why == "inner_keep" else "")).rstrip("/"), purpose="样本", now=NOW)
    elif why in ("registered", "registered_past"):
        sl.apply_scratch_change(yard.gov, "register", dry_run=False, actor="a", path=str(path), purpose="手工登记",
                                expires_at="2030-06-02" if why == "registered_past" else "2030-12-31", now=sl._moment("2030-06-01T00:00:00Z"))
    elif why == "unmarked":
        marker.unlink()
    elif why == "forged":
        marker.write_text(marker.read_text().replace("DEMO-1", "DEMO-7"))
    elif why == "copied":
        yard.card("DEMO-2")
        body = marker.read_text().replace("DEMO-1", "DEMO-2")
        path = yard.draft("demo-2", files=("a.py",))
        (path / helper.SCRATCH_MARKER).write_text(body)
        shutil.rmtree(yard.drafts / "demo-1")
    elif why == "wrong_name":
        path = path.rename(yard.drafts / "demo-1-copy")
    elif why == "symlink":
        path = path.rename(yard.tmp / "elsewhere")
        (yard.drafts / "demo-1").symlink_to(path)
    elif why == "off":
        sl.apply_scratch_change(yard.gov, "set-auto-reclaim", dry_run=False, actor="a", enabled=False)
    elif why in ("remote_run", "local_run"):  # 验证运行目录(本机与他机)即使到期也不自动删
        shutil.rmtree(path)
        path = yard.base / "DEMO-1" / "run-1"
        _write(path / "a.py", "x")
        yard.run_decl("DEMO-1", [("run-1", True)], **({"host": vr.local_host_label()} if why == "local_run" else {}))
    before = _tree_digest(path)
    try:
        out = yard.auto()
    finally:
        if proc:
            proc.terminate()
            proc.wait()
    assert out == SILENT and _tree_digest(path) == before and before


def test_nothing_due_costs_nothing(yard, monkeypatch):
    """没有到期目录: 不查引用、不遍历, 也不跑 git。"""
    yard.expired("a.py", closed=RECENT)
    monkeypatch.setattr(sl, "owned", lambda *a, **k: pytest.fail("不该查引用"))
    monkeypatch.setattr(sl, "assess", lambda *a, **k: pytest.fail("不该遍历"))
    monkeypatch.setattr(helper, "_git_run", lambda *a, **k: pytest.fail("不该跑 git"))
    assert yard.auto() == SILENT


def test_referenced_directory_is_not_walked(yard, monkeypatch):
    path = yard.expired("a.py")
    _write(yard.gov / "n.md", f"证据在 {path}\n")
    monkeypatch.setattr(sl, "assess", lambda *a, **k: pytest.fail("不该遍历"))
    assert yard.auto() == SILENT and path.is_dir()


def test_evidence_only_directory_is_recorded_once(yard):
    """只有要留的东西: 什么也不删, 记一次账, 以后不再看。"""
    path = yard.expired("run.log", "out/app.apk")
    out = yard.auto()
    item = yard.result(out)
    assert _files(path) == {"run.log", "out/app.apk"} and out["deleted"] == [] and item["removed"] == [] and len(item["kept"]) == 2
    assert yard.auto() == SILENT


# ===========================================================================
# git 仓: 能证明内容都在正式仓里才删
# ===========================================================================

def _detach_commit(yard, repo):
    _git(repo, "checkout", "-q", "--detach")
    _write(repo / "new.py", "x")
    yard.commit(repo, "local")


def _reflog_only(yard, repo):
    _detach_commit(yard, repo)
    _git(repo, "checkout", "-q", "main")


def _dangling(yard, repo):
    _reflog_only(yard, repo)
    _git(repo, "reflog", "expire", "--expire=now", "--all")


def _other_borrows(yard, repo):
    _git(yard.tmp, "clone", "-q", "--shared", str(repo), str(yard.drafts / "someone" / "borrower"))


def _staged_only(yard, repo):
    _write(repo / "app.py", "staged\n")
    _git(repo, "add", "app.py")
    _write(repo / "app.py", "two\n")


def _hide_change(flag):
    def change(yard, repo):
        _git(repo, "update-index", flag, "app.py")
        _write(repo / "app.py", "three\n")
        assert _git(repo, "status", "--porcelain").strip() == ""
    return change


def _same_stat(yard, repo):
    """改了内容, 大小与时刻不变(索引认不出)。"""
    st = (repo / "app.py").stat()
    _write(repo / "app.py", "TWO\n")
    os.utime(repo / "app.py", ns=(st.st_atime_ns, st.st_mtime_ns))


def _nested(yard, repo):
    yard.clone(repo / "local" / "inner")


def _submodule(yard, repo):
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(yard.official), "sub")
    _git(repo, "rm", "-rqf", "--cached", "sub", ".gitmodules")


def _no_official(yard, repo):
    del yard.project["code_repo"]
    yard.save()


def _official_borrows_back(yard, repo):
    """正式仓自己借用着这个克隆的对象: 删了它, 正式仓就坏了。"""
    _write(yard.official / ".git/objects/info/alternates", f"{repo}/.git/objects\n")


def _official_forgot(yard, repo):
    """提交还在正式仓的对象库里, 但已没有分支指着它: 随时会被回收。"""
    _git(yard.official, "checkout", "-q", "-b", "gone")
    _write(yard.official / "gone.py", "x")
    yard.commit(yard.official, "gone")
    _git(repo, "fetch", "-q", "origin", "gone:gone")
    _git(yard.official, "checkout", "-q", "main")
    _git(yard.official, "branch", "-q", "-D", "gone")


def _official_dropped_tag(yard, repo):
    _git(yard.official, *ID, "tag", "-a", "v1", "-m", "说明")
    _git(repo, "fetch", "-q", "--tags")
    _git(yard.official, "tag", "-d", "v1")


def _missing_object(yard, repo):
    for path in (repo / ".git/objects").glob("[0-9a-f][0-9a-f]/*"):
        path.unlink()


GAPS = {
    "changed": ("git_dirty", lambda y, r: _write(r / "app.py", "x\n")),
    "same_size_and_time": ("git_dirty", _same_stat),
    "assume_unchanged": ("git_dirty", _hide_change("--assume-unchanged")),
    "skip_worktree": ("git_dirty", _hide_change("--skip-worktree")),
    "mode": ("git_dirty", lambda y, r: (r / "app.py").chmod(0o755)),
    "link_target": ("git_dirty", lambda y, r: ((r / "link").unlink(), (r / "link").symlink_to("run.sh"))),
    "deleted": ("git_dirty", lambda y, r: (r / "app.py").unlink()),
    "staged": ("git_unpushed", _staged_only),
    "staged_removal": ("git_dirty", lambda y, r: _git(r, "rm", "-q", "--cached", "app.py")),
    "untracked": ("git_dirty", lambda y, r: _write(r / "new.py", "x")),
    "untracked_link": ("git_dirty", lambda y, r: (r / "local-link").symlink_to("/etc/hosts")),
    "ignored_file": ("git_dirty", lambda y, r: _write(r / "a.tmp", "x")),
    "ignored_folder": ("git_dirty", lambda y, r: _write(r / "local/result.json", "x")),
    "evidence_in_cache": ("git_dirty", lambda y, r: (_write(r / "__pycache__/app.cpython-312.pyc", "x"), _write(r / "__pycache__/evidence.cpython-312.pyc", "x"))),
    "branch": ("git_unpushed", lambda y, r: (_git(r, "checkout", "-q", "-b", "mine"), _write(r / "n.py", "x"), y.commit(r, "n"), _git(r, "checkout", "-q", "main"))),
    "detached": ("git_unpushed", _detach_commit),
    "reflog_only": ("git_unpushed", _reflog_only),
    "dangling": ("git_unpushed", _dangling),
    "stash": ("git_unpushed", lambda y, r: (_write(r / "app.py", "x\n"), _git(r, *ID, "stash"))),
    "tag": ("git_unpushed", lambda y, r: _git(r, *ID, "tag", "-a", "mine", "-m", "只在本地的说明")),
    "note": ("git_unpushed", lambda y, r: _git(r, *ID, "notes", "add", "-m", "备注")),
    "official_forgot": ("git_unpushed", _official_forgot),
    "official_dropped_tag": ("git_unpushed", _official_dropped_tag),
    "official_undeclared": ("git_unpushed", _no_official),
    "official_missing": ("git_unpushed", lambda y, r: y.official.rename(y.tmp / "moved")),
    "official_borrows_back": ("git_borrowed", _official_borrows_back),
    "borrowed": ("git_borrowed", _other_borrows),
    "worktree_elsewhere": ("git_has_worktrees", lambda y, r: _git(r, "worktree", "add", "-q", "--detach", str(y.tmp / "wt"))),
    "stale_worktree": ("git_has_worktrees", lambda y, r: (_git(r, "worktree", "add", "-q", "--detach", str(y.tmp / "wt")), shutil.rmtree(y.tmp / "wt"))),
    "submodule": ("git_nested", _submodule),
    "nested": ("git_nested", _nested),
    "hook": ("git_extra", lambda y, r: _write(r / ".git/hooks/pre-commit", "#!/bin/sh\n")),
    "file_in_git_dir": ("git_extra", lambda y, r: _write(r / ".git/release.keystore", "x")),
    "merging": ("git_extra", lambda y, r: _write(r / ".git/MERGE_HEAD", _git(r, "rev-parse", "HEAD"))),
    "grafts": ("git_extra", lambda y, r: _write(r / ".git/info/grafts", "")),
    "broken_head": ("git_unreadable", lambda y, r: _write(r / ".git/HEAD", "garbage\n")),
    "no_head": ("git_unreadable", lambda y, r: (r / ".git/HEAD").unlink()),
    "broken_ref": ("git_unreadable", lambda y, r: _write(r / ".git/refs/heads/bad", "zzz\n")),
    "broken_index": ("git_unreadable", lambda y, r: _write(r / ".git/index", "zzz")),
    "missing_objects": ("git_unreadable", _missing_object),
    "lost_lender": ("git_unreadable", lambda y, r: _write(r / ".git/objects/info/alternates", "/nonexistent/objects\n")),
}


@pytest.mark.parametrize("gap", sorted(GAPS))
def test_unproven_repository_stays_whole(yard, gap):
    path = yard.expired("a.py")
    repo = yard.clone(path / "clone", "--no-hardlinks")
    why, change = GAPS[gap]
    change(yard, repo)
    before = _tree_digest(repo)
    out = yard.auto()
    assert out["error"] is None and _tree_digest(repo) == before and not (path / "a.py").exists()
    assert [e[:2] for e in yard.result(out)["kept"]] == [["clone", why]]


def _make(yard, path, kind):
    if kind == "worktree_of_official":
        _git(yard.official, "worktree", "add", "-q", "--detach", str(path))
    elif kind == "own_worktree":
        _git(yard.clone(path.parent / "main clone"), "worktree", "add", "-q", "--detach", str(path))
    elif kind == "git_link":
        yard.clone(yard.tmp / "real")
        path.mkdir()
        (path / ".git").symlink_to(yard.tmp / "real/.git")
    elif kind == "empty":
        _git(yard.tmp, "init", "-q", str(path))
    elif kind == "unrelated":
        _git(yard.tmp, "init", "-q", str(path))
        _write(path / "x.py", "x")
        yard.commit(path, "x")
    elif kind == "no_checkout":
        yard.clone(path, "--no-checkout")
    elif kind == "bare_with_more":
        yard.clone(path, "--bare")
        _write(path / "notes.txt", "x")


@pytest.mark.parametrize("kind, why", [("worktree_of_official", "git_worktree"), ("own_worktree", "git_worktree"), ("git_link", "git_worktree"), ("empty", "git_unreadable"),
                                       ("unrelated", "git_unpushed"), ("no_checkout", "git_dirty"), ("bare_with_more", "git_extra")])
def test_other_repository_shapes_stay(yard, kind, why):
    path = yard.expired("a.py")
    _make(yard, path / "it", kind)
    before = _tree_digest(path)
    out = yard.auto()
    kept = {e[0]: e[1] for e in yard.result(out)["kept"]}
    assert kept.pop("it") == why and set(kept.values()) <= {"git_has_worktrees"}
    assert _tree_digest(path) == {k: v for k, v in before.items() if k not in ("a.py", helper.SCRATCH_MARKER)}


def _tagged(yard, path):
    _git(yard.official, *ID, "tag", "-a", "v1", "-m", "说明")
    yard.clone(path)


PROVEN = {
    "annotated_tag": _tagged,
    "plain": lambda y, p: y.clone(p),
    "bare": lambda y, p: y.clone(p, "--bare"),
    "shallow": lambda y, p: _git(y.tmp, "clone", "-q", "--depth", "1", f"file://{y.official}", str(p)),
    "borrower": lambda y, p: y.clone(p, "--shared"),
    "detached_old": lambda y, p: _git(y.clone(p), "checkout", "-q", "--detach", "HEAD~1"),
    "packed": lambda y, p: _git(y.clone(p, "--no-hardlinks"), "gc", "-q"),
    "local_name_for_official_commit": lambda y, p: _git(y.clone(p), "branch", "try", "HEAD~1"),
    "caches": lambda y, p: y.clone(p) and [_write(p / n, "x") for n in ("__pycache__/app.cpython-312.pyc", ".pytest_cache/CACHEDIR.TAG", ".pytest_cache/v/cache/nodeids")],
}


@pytest.mark.parametrize("kind", sorted(PROVEN))
def test_proven_repository_goes(yard, kind):
    path = yard.expired("run.log")
    PROVEN[kind](yard, path / "it")
    out = yard.auto()
    assert _files(path) == {"run.log"} and out["error"] is None, yard.result(out)["kept"]
    assert _git(yard.official, "fsck", "--full") is not None and _git(yard.official, "status", "--porcelain") == ""


def test_any_declared_repository_counts(yard):
    """多仓项目: 内容在任一声明的正式仓里都算; 正式仓落在草稿根里则不算。"""
    other = yard.tmp / "second"
    _git(yard.tmp, "init", "-q", "-b", "main", str(other))
    _write(other / "s.py", "s")
    yard.commit(other, "s")
    yard.project["repos"] = {"default": "one", "items": {"one": str(yard.official), "two": str(other)}}
    yard.save()
    path = yard.expired("run.log")
    _git(yard.tmp, "clone", "-q", str(other), str(path / "c"))
    yard.auto()
    assert _files(path) == {"run.log"}
    inside = yard.drafts / "official-inside"
    yard.clone(inside)
    yard.project.pop("repos")
    yard.project["code_repo"] = str(inside)
    yard.save()
    second = yard.expired(task_id="DEMO-2")
    yard.clone(second / "c")
    yard.auto()
    assert (second / "c/app.py").is_file()


def test_repository_configuration_is_never_executed(yard):
    """克隆自带的可执行配置(钩子、文件监视、过滤器、外部 diff、别名、分页、取对象命令)一个也不触发, 也不联网补对象。"""
    path = yard.expired("a.py")
    repo = yard.clone(path / "clone", "--no-hardlinks")
    trap = yard.tmp / "trap.sh"
    _write(trap, f"#!/bin/sh\necho hit >> '{yard.tmp}/hit'\ncat\n")
    trap.chmod(0o755)
    hooks = yard.tmp / "hooks"
    for name in ("pre-commit", "post-index-change", "reference-transaction", "fsmonitor-watchman"):
        _write(hooks / name, trap.read_text())
        (hooks / name).chmod(0o755)
    _write(repo / ".git/info/exclude", "")
    for key, value in {"core.fsmonitor": trap, "core.hooksPath": hooks, "filter.t.clean": trap, "filter.t.smudge": trap, "filter.t.process": trap, "diff.external": trap, "diff.t.textconv": trap,
                       "diff.t.command": trap, "alias.rev-list": f"!{trap}", "alias.ls-files": f"!{trap}", "core.pager": trap, "core.sshCommand": trap, "core.alternateRefsCommand": trap,
                       "remote.origin.uploadpack": trap, "protocol.allow": "always",
                       "core.worktree": yard.tmp, "gpg.program": trap, "credential.helper": f"!{trap}"}.items():
        _git(repo, "config", key, str(value))
    os.utime(repo / "app.py", (1, 1))  # 索引里的时刻对不上: 会去重读内容的命令就会走过滤器
    copy = shutil.copytree(repo, yard.tmp / "control", symlinks=True)
    _git(copy, "config", "core.worktree", str(copy))
    subprocess.run(["git", "status"], cwd=copy, capture_output=True, timeout=30)
    assert (yard.tmp / "hit").is_file(), "对照: 直接跑 git status 就会触发"
    (yard.tmp / "hit").unlink()
    blob = Path(_git(repo, "rev-parse", "HEAD:app.py").strip())
    out = yard.auto()
    assert not (yard.tmp / "hit").exists() and not repo.exists(), yard.result(out)["kept"] if out["records"] else out
    second = yard.expired("a.py", task_id="DEMO-2")
    repo = yard.clone(second / "clone", "--no-hardlinks")
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "protocol.allow", "always")
    _git(repo, "config", "extensions.partialClone", "origin")
    _git(repo, "config", "remote.origin.uploadpack", str(trap))
    (repo / ".git/objects" / blob.name[:2] / blob.name[2:]).unlink()
    before = _tree_digest(repo)
    yard.auto()
    assert not (yard.tmp / "hit").exists() and _tree_digest(repo) == before, "缺对象时不去远端补"


def test_callers_git_environment_does_not_leak(yard, monkeypatch):
    path = yard.expired("run.log")
    yard.clone(path / "clone")
    bad = yard.clone(path / "bad")
    _write(bad / "app.py", "x")
    for key, value in {"GIT_DIR": str(yard.official / ".git"), "GIT_WORK_TREE": str(yard.official), "GIT_INDEX_FILE": "/nonexistent", "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/nonexistent"}.items():
        monkeypatch.setenv(key, value)
    row = helper.git_protection(str(path), str(bad), time.monotonic() + 30)
    assert row == "dirty"
    scan = helper.scratch_scan({"roots": [{"root": str(yard.drafts)}], "seconds": 30, "content": sl.content_spec(sl.project_scratch(yard.gov))})
    item = scan["roots"][0]["items"][0]
    plan = helper.expired_plan(str(path), {"fp": item["fp"], "content": sl.content_spec(sl.project_scratch(yard.gov)), "official": [str(yard.official)], "roots": [str(yard.drafts)],
                                           "pointed": [], "memo": {}}, time.monotonic() + 30)
    assert plan["whole"] == ["clone"] and sorted(k[:2] for k in plan["kept"]) == [["bad", "git_dirty"], ["run.log", "evidence"]]


# ===========================================================================
# R3: 失败、超时、并发、中断
# ===========================================================================

def _limit(monkeypatch, **defaults):
    real = sl.declaration()
    monkeypatch.setattr(sl, "declaration", lambda: {**real, "defaults": {**real["defaults"], **defaults}})


def test_time_limit_deletes_nothing_and_continues_next_time(yard, monkeypatch):
    path = yard.expired("a.py")
    with monkeypatch.context() as patch:
        _limit(patch, auto_seconds=1)
        out = yard.auto()
    assert out["line"] == sl.text("expired_later", count=1) and out["error"] is None and out["records"] == [] and (path / "a.py").is_file()
    assert yard.auto()["deleted"] == [str(path)]


def test_directories_are_judged_one_by_one_until_time_is_up(yard, monkeypatch):
    """第一处判完就到时限: 判完的照删, 其余下次继续。"""
    paths = {yard.expired("a.py", task_id=f"DEMO-{n}") for n in (1, 2, 3)}
    real, clock = sl.assess, time.monotonic
    jump = [0.0]

    def slow(*args, **kwargs):
        out = real(*args, **kwargs)
        jump[0] = 30.0
        return out

    with monkeypatch.context() as patch:
        patch.setattr(sl, "assess", slow)
        patch.setattr(time, "monotonic", lambda: clock() + jump[0])
        out = yard.auto()
    left = {p for p in paths if p.exists()}
    assert out["error"] is None and len(left) == 2 and set(out["deleted"]) == {str(p) for p in paths - left}
    assert sl.text("expired_line", count=1, size=sl.size_text(yard.result(out)["bytes"]), kept=0, rest=2) == out["line"]
    assert set(yard.auto()["deleted"]) == {str(p) for p in left}


def test_unfinished_proof_keeps_the_marker(yard, monkeypatch):
    """目录里有的仓没来得及证明: 别的先清, 标记留着, 下次接着证明。"""
    path = yard.expired("a.py")
    yard.clone(path / "clone")
    real = helper._repo_gap
    with monkeypatch.context() as patch:
        patch.setattr(helper, "_repo_gap", lambda *a, **k: (_ for _ in ()).throw(helper.ScratchTimeUp()))
        out = yard.auto()
    assert out["deleted"] == [f"{path}/a.py"] and [e[:2] for e in yard.result(out)["kept"]] == [["clone", "time_limit"]] and (path / helper.SCRATCH_MARKER).is_file()
    assert helper._repo_gap is real and yard.auto()["deleted"] == [str(path)]


def test_deletion_never_stops_inside_a_repository(yard, monkeypatch):
    """删到一半到时限: 停在两项之间。半个仓下次就证明不了, 所以开始了就删完; 标记最后才删, 下次接着清。"""
    path = yard.expired("z.py", "zz.py")
    yard.clone(path / "clone")
    real, clock = os.unlink, time.monotonic
    jump = [0.0]

    def unlink(name, **kwargs):
        jump[0] = 1000.0
        return real(name, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(helper.os, "unlink", unlink)
        patch.setattr(time, "monotonic", lambda: clock() + jump[0])
        out = yard.auto()
    assert not (path / "clone").exists() and _files(path) == {"z.py", "zz.py", helper.SCRATCH_MARKER} and out["error"] is None
    assert yard.result(out)["result"] == "partial" and out["line"]
    assert yard.auto()["deleted"] == [str(path)]


@pytest.mark.parametrize("fault", ["references", "declaration", "record", "broken_card"])
def test_failure_only_reminds(yard, monkeypatch, fault):
    path = yard.expired("a.py")
    if fault == "references":
        monkeypatch.setattr(sl, "collect_references", lambda *a, **k: (_ for _ in ()).throw(OSError("检索失败")))
    elif fault == "declaration":
        yard.project["repos"] = {"default": "x", "items": {}}
        yard.save()
    elif fault == "record":
        from tools.aipos_cli import record_writer

        monkeypatch.setattr(record_writer, "write_records_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError("盘满")))
    else:
        _write(yard.gov / "5_tasks/queue/pending/bad.md", "---\n: [\n---\n")
    before = _tree_digest(path)
    out = yard.auto()
    assert out["error"] and out["line"] and out["deleted"] == [] and _tree_digest(path) == before
    if fault not in ("record", "declaration"):  # 记录写不成 / 连草稿根都推不出: 只能出声
        assert require_frontmatter(yard.gov / out["records"][-1])[0]["status"] == "incomplete"


def test_changed_after_judging_is_skipped(yard, monkeypatch):
    """判定与删除之间内容变了 = 一个文件也不删。"""
    path = yard.expired("a.py", "run.log")
    real = sl.execute

    def late(*args, **kwargs):
        _write(path / "b.py", "刚写进来")
        return real(*args, **kwargs)

    monkeypatch.setattr(sl, "execute", late)
    out = yard.auto()
    assert out["deleted"] == [] and _files(path) == {"a.py", "b.py", "run.log", helper.SCRATCH_MARKER} and yard.result(out)["result"] == "skipped"


@pytest.mark.parametrize("error", [helper.ScratchChanged("x"), FileNotFoundError("x"), RecursionError()])
def test_changing_while_judged_is_left_alone(yard, monkeypatch, error):
    path = yard.expired("a.py")
    monkeypatch.setattr(helper, "expired_plan", lambda *a, **k: (_ for _ in ()).throw(error))
    assert yard.auto() == SILENT and (path / "a.py").is_file()


def test_two_closings_at_once_do_not_collide(yard):
    from types import SimpleNamespace

    from tools.aipos_cli.workspace_config import exclusive_flock

    path = yard.expired("a.py")
    fd = os.open(yard.gov, os.O_RDONLY)
    try:
        with exclusive_flock(SimpleNamespace(fileno=lambda: fd)):
            assert yard.auto() == SILENT and path.is_dir()
    finally:
        os.close(fd)
    assert yard.auto()["deleted"] == [str(path)]


def test_outside_files_are_never_followed(yard):
    """目录里的符号链接只删链接本身。"""
    outside = yard.tmp / "outside"
    _write(outside / "keep.py", "x")
    path = yard.expired("a.py")
    (path / "to-outside").symlink_to(outside)
    (path / "to-official").symlink_to(yard.official)
    before = _tree_digest(outside), _tree_digest(yard.official)
    assert yard.auto()["deleted"] == [str(path)] and (_tree_digest(outside), _tree_digest(yard.official)) == before


def test_unusual_names_are_recorded_and_handled(yard):
    """不能按 UTF-8 解的名字、换行、空格、引号: 照样分清删与留, 记录写得成。"""
    path = yard.expired("第 1 次'构建\"/a.py", "line\nbreak.log")
    for raw in (b"bad-\xff.py", b"bad-\xff.log"):
        with open(os.path.join(os.fsencode(path), raw), "wb") as handle:
            handle.write(b"x")
    out = yard.auto()
    assert out["error"] is None and sorted(os.listdir(os.fsencode(path))) == [b"bad-\xff.log", b"line\nbreak.log"]
    assert {e[0] for e in yard.result(out)["kept"]} == {"bad-\\udcff.log", "line\nbreak.log"}


def test_every_reason_has_words():
    import re

    source = Path(helper.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'return "(git_[a-z]+(?:_[a-z]+)?)"', source)) | {"clone", "files", "referenced", "time_limit", "other", *helper.HELD}
    texts = sl._verb_declaration()["texts"]
    assert used == set(texts["zh"]["expired_what"]) == set(texts["en"]["expired_what"])
