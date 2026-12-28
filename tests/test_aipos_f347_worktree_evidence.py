"""AIPOS-F347 — 自动删工作树: 被 Git 忽略的文件认不出能再生就整棵留; 删不完不留半棵树; 预演、输出、记录与盘上一致。

靶场同 AIPOS-F187 / F184 / F285: 临时治理仓 + 临时产品仓, 五个入口(撤换 / 撤回 / 复核结案 / 批量走 CLI, 结案走 loop 全链), 不碰真实项目。
"""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f187_kickoff_worktree_cleanup as f187  # noqa: E402
import test_aipos_f285_concurrent_landing_claim_residue as f285  # noqa: E402
from test_aipos_f90_loop_one_stage import POLICY, TASK, rig  # noqa: E402,F401  — pytest 夹具复用
from test_aipos_f184_queue_landing_supersede import _card as _q_card, _commit_all, rig as qrig  # noqa: E402,F401
from test_aipos_f285_concurrent_landing_claim_residue import rig as claim_rig  # noqa: E402,F401
from test_aipos_f187_kickoff_worktree_cleanup import DRIVER, Q_DRIVER, _cli, _git, _q_claim, _q_product, _show, _write  # noqa: E402

CARD = "PROJ-E1"
EVIDENCE = {"build/clarity/inventory.jsonl": '{"n": 1}\n' * 500, "build/clarity/check/stdout": "ok\n", "build/clarity/check/java-after.jsonl": "z\n" * 4000}
CACHES = {"app/__pycache__/w.cpython-312.pyc": "code", "app/__pycache__/report.cpython-312.pyc": "code", ".pytest_cache/CACHEDIR.TAG": "tag",
          ".pytest_cache/v/cache/nodeids": "[]", "target/maven-status/maven-compiler-plugin/compile/default-compile/inputFiles.lst": "A",
          "target/classes/com/A.class": "class", "target/classes/com/report/Report$1.class": "class", "target/classes/app.yml": "port: 1\n",
          "build/classes/java/main/B.class": "class", "build/tmp/compileJava/previous-compilation-data.bin": "x",
          ".gradle/buildOutputCleanup/buildOutputCleanup.lock": "l", ".gradle/8.5/fileHashes/fileHashes.lock": "l", ".gradle/8.5/fileHashes/fileHashes.bin": "b"}
SOURCES = {"app/w.py": "work\n", "app/report.py": "print()\n", "pom.xml": "<project/>\n", "build.gradle.kts": "plugins {}\n", "package.json": "{}\n",
           "package-lock.json": "{}\n", "src/main/java/com/report/Report.java": "class Report {}\n", "src/main/resources/app.yml": "port: 1\n"}
IGNORES = "build/\ntarget/\n__pycache__/\n.pytest_cache/\n.gradle/\nnode_modules\nlocal/\nout\n*.log\n"


def _ignore(product: Path) -> None:
    with open(product / ".git" / "info" / "exclude", "a", encoding="utf-8") as handle:
        handle.write(IGNORES)


def _fill(tree: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        _write(tree / rel, body)


def _node_modules(tree: Path, *, stray: dict[str, str] | None = None) -> None:
    """npm 装出来的样子: 包里自带名字像日志 / 报告 / 证书的文件, 清单最后写。"""
    _fill(tree, {"node_modules/left-pad/index.js": "x", "node_modules/left-pad/lib/report-error.js": "x", "node_modules/@a/b/test/logs/x.json": "x",
                 "node_modules/@a/b/key.pem": "x", "node_modules/.bin/left-pad": "x"})
    old = time.time() - 3600
    for path in (tree / "node_modules").rglob("*"):
        os.utime(path, (old, old))
    _write(tree / "node_modules" / ".package-lock.json", json.dumps({"packages": {"node_modules/left-pad": {}, "node_modules/@a/b": {}}}))
    _fill(tree, stray or {})


def _snapshot(tree: Path) -> dict[str, bytes]:
    return {str(p.relative_to(tree)): p.read_bytes() for p in sorted(tree.rglob("*")) if p.is_file() and not p.is_symlink() and p.name != ".git"}


def _claimed(qrig, task_id: str = CARD) -> Path:
    """一张已认领的卡(分支上有提交、工作树干净)与它的接替卡。返回工作树。"""
    repo, gov = qrig["repo"], qrig["gov"]
    _ignore(_q_product(gov))
    _q_card(gov, task_id, "pending")
    _q_card(gov, f"{task_id}N", "pending")
    _commit_all(repo, "publish")
    tree = _q_claim(gov, task_id)
    _fill(tree, SOURCES)
    _git(tree, "add", "--", *SOURCES)
    _git(tree, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "work")
    _commit_all(repo, "claimed")
    return tree


def _retire(qrig, task_id: str = CARD) -> None:
    """卡直接进终态而不触发清理(存量形)。"""
    gov = qrig["gov"]
    source = gov / "5_tasks" / "queue" / "claimed" / f"{task_id.lower()}.md"
    (source.parent.parent / "withdrawn" / source.name).write_text(source.read_text(encoding="utf-8").replace("status: claimed", "status: withdrawn"), encoding="utf-8")
    source.unlink()
    _commit_all(qrig["repo"], "terminal")


def _batch(gov: Path, *flags: str) -> tuple[int, str]:
    rc, out, err = _cli("project", "cleanup-worktrees", "--workspace-root", str(gov), *flags)
    _show(out + err)
    return rc, out + err


def _supersede(gov: Path, *flags: str) -> dict:
    rc, out, err = _cli("--workspace-root", str(gov), "queue", "supersede", "--task-id", CARD, "--by", f"{CARD}N", "--actor", Q_DRIVER, "--owner-words", "换做法",
                        "--json", *flags)
    assert rc == 0, out + err
    return json.loads(out[:out.rindex("}") + 1])


def _finish(entry: str, qrig) -> tuple[str, str]:
    """经一个入口把卡收掉。返回 (给人看的话, 清理记录正文; 批量不写记录 = 空)。"""
    gov = qrig["gov"]
    if entry == "batch":
        _retire(qrig)
        rc, text = _batch(gov, "--confirm")
        assert rc == 0
        return text, ""
    if entry == "supersede":
        text = _supersede(gov, "--confirm")["worktree_cleanup"]["line"]
    else:
        argv = (["queue", "withdraw", "--task-id", CARD, "--actor", Q_DRIVER, "--reason", "不做了"] if entry == "withdraw" else
                ["mark-concluded", "--task-id", CARD, "--actor", Q_DRIVER, "--conclusion-note", "已核对", "--outcome", "pass"])
        rc, out, err = _cli("--workspace-root", str(gov), *argv)
        assert rc == 0, out + err
        text = json.loads(out[:out.rindex("}") + 1])["data"]["worktree_cleanup"]["line"]
    _show(f"[{entry}] {text}")
    record, = (gov / "5_tasks" / "records" / "events" / CARD).glob("worktree_cleanup_*.md")
    return text, record.read_text(encoding="utf-8")


def _close_by_loop(rig, tmp_path: Path, fill) -> tuple[str, Path, str]:
    """结案入口: 子 agent 卡走完整条 loop。fill(工作树) 在执行体交回前放文件。"""
    from tools.aipos_cli.loop_driver import run_loop

    f187._lybra_shape(rig, tmp_path)
    _ignore(rig.code_repo)
    tree = f90.nr.card_worktree_location(rig.gov, TASK)[1]
    out = io.StringIO()
    res = run_loop(TASK, rig.gov, actor=DRIVER, policy_id=POLICY, out=out, watch=f187._kickoff_watch(rig, {}, before_executor=lambda: fill(tree)), interval=0.05, max_wait=5, max_steps=30)
    assert res.exit_code == 0 and res.outcome == "completed", out.getvalue()
    record, = (rig.gov / "5_tasks" / "records" / "events" / TASK).glob("worktree_cleanup_*.md")
    return out.getvalue(), tree, record.read_text(encoding="utf-8")


# ===========================================================================
# R1: 五个入口都不丢证据; 只剩缓存照常删
# ===========================================================================

@pytest.mark.parametrize("entry", ["supersede", "withdraw", "conclude", "batch"])
def test_r1_ignored_evidence_survives_every_entry(qrig, entry):
    tree = _claimed(qrig)
    _fill(tree, {**EVIDENCE, **CACHES})
    before = _snapshot(tree)
    text, record = _finish(entry, qrig)
    assert _snapshot(tree) == before, "整棵原样"
    for told in (text, record or text):
        assert str(tree) in told and all(rel in told for rel in EVIDENCE) and "7.8 KB" in told and "被 Git 忽略的文件认不出能再生" in told
        assert "__pycache__" not in told, "可再生的不混在清单里"
    assert not (tree.parent / ".lybra-removing").exists()


def test_r1_ignored_evidence_survives_close(rig, tmp_path):
    text, tree, record = _close_by_loop(rig, tmp_path, lambda tree: _fill(tree, EVIDENCE))
    assert all((tree / rel).read_text() == body for rel, body in EVIDENCE.items())
    residual = next(ln for ln in text.splitlines() if "worktree_cleanup:" in ln)
    _show(residual)
    assert all(rel in record and rel in residual for rel in EVIDENCE) and (rig.gov / "5_tasks" / "queue" / "completed" / f"{TASK.lower()}.md").is_file()


@pytest.mark.parametrize("entry", ["supersede", "withdraw", "conclude", "batch"])
def test_r1_cache_only_tree_is_still_removed(qrig, entry):
    tree = _claimed(qrig)
    _fill(tree, CACHES)
    _node_modules(tree)
    tip = _git(tree, "rev-parse", "HEAD")
    text, record = _finish(entry, qrig)
    product = _q_product(qrig["gov"])
    assert not tree.exists() and _git(product, "rev-parse", f"card/{CARD}") == tip and str(tree) not in _git(product, "worktree", "list")
    assert not (tree.parent / ".lybra-removing").exists() and (entry == "batch" or f"removed:\n- {tree}" in record), (text, record)


def test_r1_cache_only_tree_is_still_removed_on_close(rig, tmp_path):
    caches = {k: v for k, v in CACHES.items() if not k.startswith(("app/", "target/", "build/"))}
    text, tree, record = _close_by_loop(rig, tmp_path, lambda tree: _fill(tree, {**caches, "tools/__pycache__/x.cpython-312.pyc": "c"}))
    assert not tree.exists() and str(tree) in record.split("kept:")[0] and "worktree_cleanup:" not in text


NASTY = {
    "mixed_in_pycache": {"app/__pycache__/w.cpython-312.pyc": "c", "app/__pycache__/trace.jsonl": "t"},
    "mixed_in_maven": {**CACHES, "target/surefire-reports/TEST-a.xml": "t"},
    "mixed_same_name_other_content": {**CACHES, "target/classes/app.yml": "port: 2\n"},
    "name_only_pycache": {"app/__pycache__/data.txt": "t"},
    "name_only_target": {"target/classes/com/A.class": "c"},
    "name_only_node_modules": {"node_modules/results.json": "t"},
    "unnamed": {"out": "t"},
    "empty_marker": {"local/DONE": ""},
    "server_log": {"server.log": "t"},
}


@pytest.mark.parametrize("shape", [*NASTY, "stray_in_package_dir", "stray_beside_packages", "newer_report_in_package", "symlink", "symlinked_cache", "nested_repo", "unreadable_dir",
                                   "assume_unchanged"])
def test_r1_anything_not_recognised_keeps_the_whole_tree(qrig, tmp_path, shape):
    gov = qrig["gov"]
    tree = _claimed(qrig)
    outside = tmp_path / "outside"
    _write(outside / "kept.txt", "outside\n")
    _fill(tree, NASTY.get(shape, {}))
    locked = tree / "build" / "sealed"
    if shape == "stray_in_package_dir":
        _node_modules(tree, stray={"node_modules/run-1/result.json": "t"})
    elif shape == "stray_beside_packages":
        _node_modules(tree, stray={"node_modules/result.json": "t"})
    elif shape == "newer_report_in_package":
        _node_modules(tree, stray={"node_modules/left-pad/report.json": "t"})
        later = time.time() + 5
        os.utime(tree / "node_modules/left-pad/report.json", (later, later))
    elif shape == "symlink":
        (tree / "out").symlink_to(outside)
    elif shape == "symlinked_cache":
        (tree / "node_modules").symlink_to(outside)
    elif shape == "nested_repo":
        (tree / "local").mkdir()
        _git(tree / "local", "init", "-q", "clone")
    elif shape == "unreadable_dir":
        _write(locked / "a.json", "t")
        locked.chmod(0)
    elif shape == "assume_unchanged":
        _git(tree, "update-index", "--assume-unchanged", "app/w.py")
        _write(tree / "app/w.py", "changed by hand\n")
    before = _snapshot(tree) if shape != "unreadable_dir" else {}
    _retire(qrig)
    try:
        rc, text = _batch(gov, "--confirm")
        assert rc == 0 and "有要留的文件(留)" in text and tree.is_dir()
        rc, text = _batch(gov, "--task-id", CARD)
        assert ("--discard" in text) == (shape != "unreadable_dir"), "没看全的不给按清单删的出口"
    finally:
        if locked.exists():
            locked.chmod(0o755)
    assert shape == "unreadable_dir" or _snapshot(tree) == before
    assert (outside / "kept.txt").read_text() == "outside\n"


def test_r1_project_cache_rule_makes_a_directory_removable(qrig):
    gov = qrig["gov"]
    tree = _claimed(qrig)
    _fill(tree, {"local/tool-cache/tool.lock": "l", "local/tool-cache/a.bin": "b"})
    _retire(qrig)
    assert "local/tool-cache/a.bin" in _batch(gov)[1]
    f187._update_project(gov, scratch={"cache_rules": [{"id": "own_tool", "kind": "cache", "label": "工具缓存", "names": ["tool-cache"], "inside": ["tool.lock"], "holds": ["*"]}]})
    assert _batch(gov, "--confirm")[0] == 0 and not tree.exists()


def test_r1_ignored_product_logs_are_moved_first(qrig):
    gov = qrig["gov"]
    f187._update_project(gov, paths={"scratch_root": str(qrig["repo"].parent / "drafts")})
    tree = _claimed(qrig)
    _write(tree / "runall-tip.log", "tip\n")
    _retire(qrig)
    rc, text = _batch(gov, "--confirm")
    assert rc == 0 and not tree.exists() and (qrig["repo"].parent / "drafts" / CARD.lower() / "runall-tip.log").read_text() == "tip\n"


def test_r1_kept_tree_has_a_way_out_with_the_same_command(qrig):
    gov = qrig["gov"]
    tree = _claimed(qrig)
    _fill(tree, EVIDENCE)
    _retire(qrig)
    rc, text = _batch(gov, "--task-id", CARD)
    digest = text.split("--discard ")[1].split()[0]
    assert "要留的先拷到" in text and f"{CARD}" in text
    _write(tree / "build/clarity/late.json", "new")  # 看过清单之后又多了一个文件: 摘要对不上, 什么都不删
    rc, text = _batch(gov, "--task-id", CARD, "--discard", digest, "--confirm")
    assert rc == 3 and "什么都没删" in text and (tree / "build/clarity/late.json").is_file()
    assert _batch(gov, "--discard", digest, "--confirm")[0] == 3 and _batch(gov, "--task-id", CARD, "--discard", digest)[0] == 3 and tree.is_dir()
    digest = _batch(gov, "--task-id", CARD)[1].split("--discard ")[1].split()[0]
    rc, text = _batch(gov, "--task-id", CARD, "--discard", digest, "--confirm")
    assert rc == 0 and not tree.exists() and _git(_q_product(gov), "rev-parse", "--verify", f"card/{CARD}")


def test_r1_many_files_are_listed_by_directory(qrig):
    tree = _claimed(qrig)
    _fill(tree, {f"build/run/{i:03}.json": "x" * 100 for i in range(300)} | {"build/note.txt": "n"})
    _retire(qrig)
    text = _batch(qrig["gov"])[1]
    assert "build/run/(300 个文件, 29.3 KB)" in text and "build/note.txt(1 B)" in text


# ===========================================================================
# 人加的锁
# ===========================================================================

@pytest.mark.parametrize("reason", ["", "手工保留", "added with --lock"])
def test_human_lock_is_never_undone(qrig, reason):
    gov = qrig["gov"]
    tree = _claimed(qrig)
    _git(tree, "worktree", "lock", *(["--reason", reason] if reason else []), str(tree))
    text, record = _finish("withdraw", qrig)
    assert tree.is_dir() and "人加了 Git 锁" in text and (reason or "原因: -") in record
    assert "locked" in _git(tree, "worktree", "list", "--porcelain")
    assert "已锁(留)" in _batch(gov, "--confirm")[1] and tree.is_dir()


@pytest.mark.parametrize("reason", ["initializing", "初始化"])
def test_lock_left_by_building_the_tree_is_released(qrig, reason):
    tree = _claimed(qrig)
    (Path(_git(tree, "rev-parse", "--absolute-git-dir")) / "locked").write_text(reason, encoding="utf-8")
    _finish("withdraw", qrig)
    assert not tree.exists() and str(tree) not in _git(_q_product(qrig["gov"]), "worktree", "list")


@pytest.mark.parametrize("shape", ["evidence", "evidence_half_built", "locked_half_built", "locked_missing"])
def test_claim_leftover_with_evidence_or_a_human_lock_is_kept(claim_rig, shape):
    """认领半成品同一套规则: 有要留的文件 / 人加了锁 = 清理不删, 重跑认领要删它时也拒。"""
    gov = claim_rig["gov"]
    f285._card(gov, f285.TASK3, "pending")
    repo, tree = f285._gate_side_residue(gov, shape="incomplete" if "half_built" in shape else "clean")
    _ignore(repo)
    admin = repo / ".git" / "worktrees" / tree.name
    if "evidence" in shape:
        _fill(tree, EVIDENCE)
    else:
        (admin / "locked").write_text("别动", encoding="utf-8")
    if shape == "locked_missing":
        tree.rename(tree.parent / "elsewhere")
    rc, text = _batch(gov, "--task-id", f285.TASK3, "--confirm")
    assert rc == 0 and tree.exists() == (shape != "locked_missing") and ("build/clarity/inventory.jsonl" if "evidence" in shape else "人加了 Git 锁") in text
    if "half_built" in shape or shape == "locked_missing":
        refused = f285._claim(gov)
        why = " ".join(refused["blocking_reasons"])
        assert refused["verdict"] == "BLOCK" and ("build/clarity/inventory.jsonl" if "evidence" in shape else "别动") in why and f285._pending(gov), why
    assert admin.is_dir() and _git(repo, "rev-parse", "--verify", f"card/{f285.TASK3}")
    assert "evidence" not in shape or _snapshot(tree).items() >= {k: v.encode() for k, v in EVIDENCE.items()}.items()


def test_claim_leftover_missing_directory_unregisters_only_itself(claim_rig):
    """登记还在、目录已不在的残留: 只注销这一棵; 别的暂时不在盘的树(移动硬盘之类)登记不动。"""
    gov = claim_rig["gov"]
    f285._card(gov, f285.TASK3, "pending")
    repo, tree = f285._gate_side_residue(gov, shape="clean")
    away = repo.parent / "away"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(away))
    away.rename(repo.parent / "unplugged")
    tree.rename(repo.parent / "gone")
    assert f285._claim(gov).get("moved") and tree.is_dir()
    assert str(away) in _git(repo, "worktree", "list", "--porcelain")


# ===========================================================================
# R2: 不留半棵树
# ===========================================================================

_KILL = """
import os, signal, sys
sys.path.insert(0, {repo!r})
from pathlib import Path
from tools.aipos_cli import worktree_cleanup as wc, worktree_removal as wr, validation_root_helper as helper
die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
step = {step!r}
if step == "after_move":
    real = wr.look
    wr.look = lambda tree, **k: die() if ".lybra-removing" in str(tree) else real(tree, **k)
elif step == "before_unregister":
    wc.remove_worktree = die
elif step == "after_unregister":
    real_remove = wc.remove_worktree
    wc.remove_worktree = lambda *a, **k: (real_remove(*a, **k), die())
else:
    real_unlink, seen = os.unlink, []
    def unlink(name, *a, **k):
        if k.get("dir_fd") is not None:
            seen.append(name)
            if len(seen) == 5:
                die()
        return real_unlink(name, *a, **k)
    os.unlink = unlink
wc.cleanup_project_worktrees(Path({gov!r}), confirm=True)
"""


@pytest.mark.parametrize("step", ["after_move", "before_unregister", "after_unregister", "while_deleting"])
def test_r2_killed_at_any_step_leaves_no_half_tree_and_next_run_finishes(qrig, step):
    gov = qrig["gov"]
    tree = _claimed(qrig)
    _fill(tree, CACHES)
    before = _snapshot(tree)
    _retire(qrig)
    done = subprocess.run([sys.executable, "-c", _KILL.format(repo=str(REPO_ROOT), gov=str(gov), step=step)], capture_output=True, text=True, timeout=60)
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert not tree.exists(), "原位没有残留"
    held, = (tree.parent / ".lybra-removing").glob("*/tree")
    left = _snapshot(held)
    assert left.items() <= before.items() and (step == "while_deleting") == (len(left) < len(before))
    rc, text = _batch(gov)
    assert rc == 0 and str(held) in text and held.is_dir(), "预演照实说, 不动它"
    rc, text = _batch(gov, "--confirm")
    assert rc == 0 and "上次没删完的已删完" in text
    assert not (tree.parent / ".lybra-removing").exists() and str(tree) not in _git(_q_product(gov), "worktree", "list")
    assert _git(_q_product(gov), "rev-parse", "--verify", f"card/{CARD}")


def test_r2_killed_before_the_recheck_then_evidence_shows_up_puts_the_tree_back(qrig):
    gov = qrig["gov"]
    tree = _claimed(qrig)
    _retire(qrig)
    subprocess.run([sys.executable, "-c", _KILL.format(repo=str(REPO_ROOT), gov=str(gov), step="after_move")], capture_output=True, timeout=60)
    held, = (tree.parent / ".lybra-removing").glob("*/tree")
    _write(held / "build/late.json", "late")
    rc, text = _batch(gov, "--confirm")
    assert rc == 0 and "已放回原位" in text and "build/late.json" in text and (tree / "build/late.json").read_text() == "late" and _git(tree, "status", "--porcelain") == ""


def test_r2_time_limit_while_deleting_is_told_and_another_card_finishes_it(qrig, monkeypatch):
    """自动清理删到一半到时限: 记录写「没删完」与剩下的在哪; 下一张卡结束时接着删完。"""
    from tools.aipos_cli import validation_root_helper as helper

    gov = qrig["gov"]
    tree = _claimed(qrig)
    _fill(tree, CACHES)
    real, calls = helper._remove_seen, []

    def slow(parent_fd, name, node, rel, keep, freed, ci, until=None, stop=None):
        calls.append(rel)
        if len(calls) > 6:
            raise helper.ScratchTimeUp()
        return real(parent_fd, name, node, rel, keep, freed, ci, until, stop)

    monkeypatch.setattr(helper, "_remove_seen", slow)
    text, record = _finish("supersede", qrig)
    held, = (tree.parent / ".lybra-removing").glob("*/tree")
    assert not tree.exists() and "已删 0 棵" in text and "没删完 1 棵" in text and str(held) in text and f"unfinished:\n- {tree}" in record.replace("'", "")
    assert "removed: []" in record and "kept: []" in record
    monkeypatch.setattr(helper, "_remove_seen", real)
    _q_card(gov, "PROJ-E2", "pending")
    _commit_all(qrig["repo"], "publish E2")
    other = _q_claim(gov, "PROJ-E2")
    f187._commit_in(other, "app/z.py", "z")
    _commit_all(qrig["repo"], "claimed E2")
    rc, out, err = _cli("--workspace-root", str(gov), "queue", "withdraw", "--task-id", "PROJ-E2", "--actor", Q_DRIVER, "--reason", "不做了")
    data = json.loads(out[:out.rindex("}") + 1])["data"]["worktree_cleanup"]
    _show(data["line"])
    assert data["removed"] == [str(tree), str(other)] and not (tree.parent / ".lybra-removing").exists()


@pytest.mark.parametrize("fault", ["rename", "unregister"])
def test_r2_failure_leaves_the_tree_whole_in_place(qrig, monkeypatch, fault):
    from tools.aipos_cli import worktree_cleanup as wc

    tree = _claimed(qrig)
    _fill(tree, CACHES)
    before = _snapshot(tree)
    if fault == "rename":
        real = os.rename
        monkeypatch.setattr(os, "rename", lambda a, b, **k: (_ for _ in ()).throw(OSError(18, "cross-device")) if str(a) == str(tree) else real(a, b, **k))
    else:
        monkeypatch.setattr(wc, "remove_worktree", lambda repo, path: "fatal: simulated")
    text, record = _finish("withdraw", qrig)
    assert _snapshot(tree) == before and "已删 0 棵" in text and "删失败" in record and _git(tree, "status", "--porcelain") == "" and not (tree.parent / ".lybra-removing").exists()


def test_r2_not_enough_time_to_look_leaves_the_tree_alone(qrig, monkeypatch):
    from tools.aipos_cli import validation_root_helper as helper

    tree = _claimed(qrig)
    monkeypatch.setattr(helper._ScratchWalk, "_tick", lambda self, count: (_ for _ in ()).throw(helper.ScratchTimeUp()))
    text, _record = _finish("withdraw", qrig)
    assert tree.is_dir() and "时限内没看完" in text and _git(tree, "status", "--porcelain") == ""


# ===========================================================================
# 判定之后新写入的
# ===========================================================================

@pytest.mark.parametrize("moment", ["before_move", "after_move", "tracked_after_move", "while_deleting"])
def test_files_written_after_the_judgment_are_not_lost(qrig, monkeypatch, moment):
    from tools.aipos_cli import validation_root_helper as helper, worktree_cleanup as wc

    gov = qrig["gov"]
    tree = _claimed(qrig)
    _fill(tree, CACHES)
    real_rename, real_remove = os.rename, wc.remove_worktree
    rel = "app/w.py" if moment == "tracked_after_move" else "build/late/result.jsonl"
    if moment == "while_deleting":
        def removed(repo, path):
            problem = real_remove(repo, path)
            held, = (tree.parent / ".lybra-removing").glob("*/tree")
            _write(held / rel, "late\n")
            return problem
        monkeypatch.setattr(wc, "remove_worktree", removed)
    else:
        def rename(a, b, **k):
            if str(a) == str(tree) and moment == "before_move":
                _write(tree / rel, "late\n")
            real_rename(a, b, **k)
            if str(a) == str(tree) and moment != "before_move":
                _write(Path(b) / rel, "late\n")
        monkeypatch.setattr(os, "rename", rename)
    text, record = _finish("withdraw", qrig)
    monkeypatch.undo()
    if moment != "while_deleting":
        assert (tree / rel).read_text() == "late\n" and "已删 0 棵" in text and "保留 1 棵" in text and ("未提交改动 1 个" in text if moment == "tracked_after_move" else rel in text)
        return
    held, = (tree.parent / ".lybra-removing").glob("*/tree")
    assert _snapshot(held) == {rel: b"late\n"} and rel in text and rel in record and "没删完 1 棵" in text and not tree.exists()
    rc, text = _batch(gov, "--task-id", CARD)
    digest = text.split("--discard ")[1].split()[0]
    assert _batch(gov, "--confirm")[0] == 1 and (held / rel).is_file(), "没点名确认就一直留着"
    assert _batch(gov, "--task-id", CARD, "--discard", digest, "--confirm")[0] == 0 and not (tree.parent / ".lybra-removing").exists()


def test_a_new_tree_at_the_same_place_is_not_touched_by_the_leftover(qrig):
    """上次没删完, 同一张卡的树又建了回来: 只收尾移出处, 新树与它的登记不动。"""
    gov = qrig["gov"]
    tree = _claimed(qrig)
    _retire(qrig)
    subprocess.run([sys.executable, "-c", _KILL.format(repo=str(REPO_ROOT), gov=str(gov), step="while_deleting")], capture_output=True, timeout=60)
    product = _q_product(gov)
    _git(product, "worktree", "add", "-q", str(tree), f"card/{CARD}")
    _write(tree / "build/new.json", "new")
    rc, text = _batch(gov, "--confirm")
    assert rc == 0 and "上次没删完的已删完" in text and (tree / "build/new.json").is_file() and _git(tree, "status", "--porcelain") == ""


# ===========================================================================
# R3: 预演 = 确认
# ===========================================================================

@pytest.mark.parametrize("entry, shape", [*((e, s) for e in ("supersede", "withdraw") for s in ("clean", "evidence", "dirty", "locked")), ("supersede", "carried")])
def test_r3_preview_matches_what_confirming_does(qrig, entry, shape):
    from tools.aipos_cli.board_adapter import withdraw_task

    gov = qrig["gov"]
    tree = _claimed(qrig)
    _fill(tree, CACHES)
    if shape == "evidence":
        _fill(tree, EVIDENCE)
    elif shape == "dirty":
        _write(tree / "Plan.md", "draft\n")
    elif shape == "locked":
        _git(tree, "worktree", "lock", str(tree))
    index = Path(_git(tree, "rev-parse", "--absolute-git-dir")) / "index"
    before = (_snapshot(tree), index.stat().st_mtime_ns)
    if entry == "supersede":
        flags = ("--carry-branch",) if shape == "carried" else ()
        shown = _supersede(gov, *flags)
        plan, said = shown["worktree_plan"], shown["warnings"]
        assert (_snapshot(tree), index.stat().st_mtime_ns) == before, "预演零写入"
        done = _supersede(gov, *flags, "--confirm")["worktree_cleanup"]
    else:
        shown = withdraw_task(task_id=CARD, actor=Q_DRIVER, reason="不做了", dry_run=True, repo_root=gov)
        plan, said = shown["data"]["worktree_plan"], shown["warnings"]
        assert (_snapshot(tree), index.stat().st_mtime_ns) == before, "预演零写入"
        done = withdraw_task(task_id=CARD, actor=Q_DRIVER, reason="不做了", dry_run=False, repo_root=gov)["data"]["worktree_cleanup"]
    _show("\n".join(said) + "\n→ " + done["line"])
    assert [p["worktree"] for p in plan if p["action"] == "remove"] == done["removed"] == ([str(tree)] if shape == "clean" else [])
    assert [(p["worktree"], p["reason"]) for p in plan if p["action"] == "keep"] == [(k["worktree"], k["reason"]) for k in done["kept"]]
    assert any(str(tree) in line and ("确认后会删" in line) == (shape == "clean") for line in said) and tree.exists() == (shape != "clean")


# ===========================================================================
# 大目录、声明、开工说明
# ===========================================================================

#: 常驻一万个: 临时目录常是 inode 有限的内存盘, 与全量并行时一次占十万个会把别的用例顶到「没有空间」; 十万档单独跑: F347_FILES=100000
MANY = int(os.environ.get("F347_FILES", "10000"))


def test_many_ignored_files_are_judged_quickly(qrig):
    from tools.aipos_cli import worktree_cleanup as wc, worktree_removal as wr

    gov = qrig["gov"]
    tree = _claimed(qrig)
    for folder in range(MANY // 500):
        base = tree / "app" / f"p{folder}" / "__pycache__"
        base.mkdir(parents=True)
        for n in range(500):
            (base / f"m{n}.cpython-312.pyc").touch()
    decl, started = wc.cleanup_declaration(), time.monotonic()
    found = wr.look(tree, rules=wr.content_rules(gov), decl=decl, deadline=started + 600)
    judged = time.monotonic() - started
    _show(f"[{MANY} 个忽略文件] 判定 {judged:.2f} 秒, 结论 {found['action']}")
    assert MANY >= 10000 and found["action"] == "remove" and judged < decl["time_limits"]["auto_seconds"] / 2
    started = time.monotonic()
    text, _record = _finish("withdraw", qrig)
    _show(f"[{MANY} 个忽略文件] 撤回连同清理 {time.monotonic() - started:.2f} 秒: {text}")
    assert not tree.exists()


def test_kickoff_says_where_evidence_goes_and_texts_are_bilingual():
    from tools.aipos_cli.subagent_kickoff import kickoff_contract
    from tools.schema_loader import load_schema

    line = kickoff_contract()["texts"]["return_evidence"]
    assert "{evidence_dir}" in line and "不要只留在工作树里" in line
    texts = load_schema("verbs")["verbs"][f187.CLEANUP]["tree_texts"]
    assert set(texts["zh"]) == set(texts["en"])


def test_only_one_place_unregisters_card_trees():
    src = (REPO_ROOT / "tools" / "worktree_manager.py").read_text(encoding="utf-8")
    assert "'worktree', 'remove'" not in src and "remove_kept_safe" in src
    assert '"worktree", "prune"' not in (REPO_ROOT / "tools" / "aipos_cli" / "worktree_cleanup.py").read_text(encoding="utf-8")
