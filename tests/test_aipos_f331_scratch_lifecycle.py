"""AIPOS-F331 — 临时文件生命周期: 堵源头(测试临时目录 / 审计日志 / 部署快照)+ 清单 + 两阶段清理 + 结案满期自动清理。

靶场: 全部在 tmp_path; 治理仓 / 产品仓 / 草稿根 / 验证根都是本用例自建; 跨机走假 ssh(本机起同一份 helper 源码); 时间由参数给。
件① 四种结束(通过 / 失败 / 超时 / SIGTERM)后系统临时目录净增 0; SIGKILL 的由下一轮按归属证明回收, 伪造 / 复制的标记不碰。
件② 只剩产品日志的终态工作树: 日志核对后移到本卡草稿目录再删; 多一个式样外文件 / 暂存 / 符号链接仍判脏; 移不成 = 不删。
件③ 部署快照不含声明的工作树根(缺省 / 自定义 / 仓外 / 带空格与通配字符), 其余内容不变。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f187_kickoff_worktree_cleanup as f187  # noqa: E402
from test_aipos_f184_queue_landing_supersede import _card as _q_card, _commit_all, rig as qrig  # noqa: E402,F401
from test_aipos_f184_queue_landing_supersede import DRIVER as Q_DRIVER  # noqa: E402
from test_aipos_f187_kickoff_worktree_cleanup import _cli, _commit_in, _git, _q_claim, _show, _write  # noqa: E402
from test_aipos_f315_runall_parallel import RUNALL, _fake_real_home, _product_repo  # noqa: E402
from tools.aipos_cli import runall_home  # noqa: E402


# ===========================================================================
# 件①: 测试临时目录
# ===========================================================================

_DRIVER = """
import sys
sys.path.insert(0, {repo!r})
from pathlib import Path
from tools.aipos_cli import runall_discovery as rd
from tools.aipos_cli.workspace_config import default_test_contract
rd.FILE_TIMEOUT_SECONDS = {timeout}
contract = {{**default_test_contract(), "runall_path": {runall!r}}}
sys.exit(rd.run(Path({product!r}), {runall!r}, contract, guard_env={{"HOME": {home!r}}}, jobs=1))
"""

_LEAKY = '''
import os, pathlib, subprocess, tempfile, time

def _litter():
    tempfile.mkdtemp(prefix="leak-py-")
    subprocess.run(["bash", "-c", "mktemp -d; mktemp"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([__import__("sys").executable, "-c", "import tempfile; tempfile.mkstemp(prefix='leak-sub-')"], check=True)
    locked = pathlib.Path(tempfile.mkdtemp(prefix="leak-ro-")) / "locked"
    locked.mkdir()
    (locked / "f").write_text("x")
    locked.chmod(0o500)
    pathlib.Path(os.environ["F331_SEEN"] if "F331_SEEN" in os.environ else {seen!r}).write_text(tempfile.gettempdir())

def test_x():
    _litter()
    {tail}
'''


def _leak_round(tmp_path: Path, tail: str, *, timeout: float = 60) -> tuple[subprocess.Popen, Path, Path]:
    """另起进程跑一轮执行器, 系统临时目录 = 本用例自建的空目录(净增直接数得出来)。"""
    home, _root = _fake_real_home(tmp_path)
    seen = tmp_path / "seen.txt"
    product = _product_repo(tmp_path, {"test_leaky.py": _LEAKY.format(seen=str(seen), tail=tail)})
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    code = _DRIVER.format(repo=str(REPO_ROOT), runall=RUNALL, product=str(product), home=str(home), timeout=timeout)
    env = {**os.environ, "TMPDIR": str(systmp), "TMP": str(systmp), "TEMP": str(systmp)}
    proc = subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            start_new_session=True)
    return proc, systmp, seen


def _finish(proc: subprocess.Popen, limit: float) -> str:
    """等本用例自己起的执行器结束; 逾时先停它(SIGTERM 会连带收掉它的测试子进程)再报红, 不留进程。"""
    try:
        return proc.communicate(timeout=limit)[0]
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.communicate(timeout=60)
        raise


def _wait_file(path: Path, proc: subprocess.Popen, limit: float = 60) -> None:
    deadline = time.monotonic() + limit
    while not path.exists():
        assert proc.poll() is None and time.monotonic() < deadline, f"等不到 {path.name}"
        time.sleep(0.02)


@pytest.mark.parametrize("tail, timeout, ok", [("pass", 60, True), ("assert False", 60, False), ("time.sleep(600)", 4, False)],
                         ids=["pass", "fail", "timeout"])
def test_item1_round_leaves_nothing_in_system_temp(tmp_path, tail, timeout, ok):
    proc, systmp, seen = _leak_round(tmp_path, tail, timeout=timeout)
    text = _finish(proc, 120)
    assert (proc.returncode == 0) is ok, text
    used = seen.read_text()
    _show(f"[件① {tail}] rc={proc.returncode} 测试用的临时目录 {used}; 系统临时目录净增 {sorted(os.listdir(systmp))}")
    assert used.startswith(str(systmp) + "/" + runall_home.RUNALL_HOME_PREFIX) and used.endswith("/" + runall_home.TMP_SUBDIR)
    assert os.listdir(systmp) == [], text


def test_item1_sigterm_reclaims_and_sigkill_is_reclaimed_next_round(tmp_path):
    proc, systmp, seen = _leak_round(tmp_path, "time.sleep(600)")
    _wait_file(seen, proc)
    proc.send_signal(signal.SIGTERM)
    text = _finish(proc, 60)
    assert os.listdir(systmp) == [], text

    seen.unlink()
    other = tmp_path / "second"
    other.mkdir()
    proc, systmp, seen = _leak_round(other, "time.sleep(600)")
    _wait_file(seen, proc)
    left = [n for n in os.listdir(systmp) if n.startswith(runall_home.RUNALL_HOME_PREFIX)]
    assert len(left) == 1
    os.killpg(proc.pid, signal.SIGKILL)
    proc.communicate(timeout=60)
    from tools.aipos_cli.runall_discovery import ISOLATED_HOME_ENV, processes_with_env

    prefix = f"{ISOLATED_HOME_ENV}={systmp / left[0]}"
    env = {**os.environ, "TMPDIR": str(systmp)}
    reclaim = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); from tools.aipos_cli import runall_home as h; "
                                     "print(h.reclaim_dead_homes())"]
    orphans = processes_with_env(prefix, prefix=True)
    if orphans:  # 执行器被杀后测试子进程(另起会话)还活着: 目录仍在用, 不得回收
        assert subprocess.run(reclaim, env=env, capture_output=True, text=True, check=True).stdout.strip() == "[]"
        assert (systmp / left[0]).is_dir()
        for pid, _cmd in orphans:
            os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 20
        while processes_with_env(prefix, prefix=True):
            assert time.monotonic() < deadline
            time.sleep(0.05)
    out = subprocess.run(reclaim, env=env, capture_output=True, text=True, check=True).stdout
    _show(f"[件① SIGKILL 后下一轮回收] {out.strip()}")
    assert left[0] in out and os.listdir(systmp) == []


def test_item1_reclaim_only_touches_provably_dead_own_homes(tmp_path, monkeypatch):
    monkeypatch.setattr(runall_home.tempfile, "tempdir", str(tmp_path))
    live = Path(runall_home.create_home(runall_home.RUNALL_HOME_PREFIX))  # 所属进程 = 本进程, 活着
    unmarked = tmp_path / f"{runall_home.RUNALL_HOME_PREFIX}old"
    unmarked.mkdir()

    def dead(name: str, **changes) -> Path:
        root = tmp_path / f"{runall_home.SESSION_HOME_PREFIX}{name}"
        root.mkdir()
        st = root.lstat()
        marker = json.loads((live / runall_home.OWNER_MARKER).read_text())
        marker.update(path=str(root), dev=st.st_dev, ino=st.st_ino, process="never-this-process")
        marker.update(changes)
        (root / runall_home.OWNER_MARKER).write_text(json.dumps(marker))
        return root

    good = dead("good")
    copied, other_host, no_process = dead("copied", ino=1), dead("host", host="elsewhere"), dead("noproc", process=None)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (good / "link").symlink_to(outside)
    link = tmp_path / f"{runall_home.RUNALL_HOME_PREFIX}link"
    link.symlink_to(outside)
    assert runall_home.reclaim_dead_homes() == [str(good)]
    assert all(p.exists() for p in (live, unmarked, copied, other_host, no_process, link, outside / "keep"))


def test_item1_direct_pytest_session_uses_and_removes_its_own_temp(tmp_path):
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    probe = REPO_ROOT / "tests" / "test_aipos_f331_scratch_lifecycle.py"
    env = {k: v for k, v in os.environ.items() if k not in ("RUNALL_ISOLATED_HOME",)}
    env.update(HOME=str(tmp_path), TMPDIR=str(systmp), TMP=str(systmp), TEMP=str(systmp))
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", f"{probe}::test_item1_probe_paths"],
                          cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    line = next(ln for ln in proc.stdout.splitlines() if "[probe]" in ln)
    _show(line)
    assert line.count(str(systmp) + "/" + runall_home.SESSION_HOME_PREFIX) == 2
    assert os.listdir(systmp) == []


def test_item1_probe_paths(tmp_path):
    import tempfile

    print(f"[probe] gettempdir={tempfile.gettempdir()} tmp_path={tmp_path}")
    assert str(tmp_path).startswith(tempfile.gettempdir()) or os.environ.get("RUNALL_ISOLATED_HOME")
    assert os.environ["TMPDIR"] == os.environ["TMP"] == os.environ["TEMP"]


# ===========================================================================
# 件②: 工作树里只剩产品日志
# ===========================================================================

def _terminal_tree(qrig, task_id: str) -> tuple[Path, Path, Path]:
    """一张已认领又撤回(终态)的卡, 其工作树仍在盘(撤回时为在途改动, 之后只留给定内容)。返回 (治理根, 工作树, 草稿目录)。"""
    repo, gov = qrig["repo"], qrig["gov"]
    f187._update_project(gov, paths={"scratch_root": str(repo.parent / "drafts")})
    _q_card(gov, task_id, "pending")
    _commit_all(repo, "publish")
    tree = _q_claim(gov, task_id)
    _commit_in(tree, "app/w.py", "work")
    source = gov / "5_tasks" / "queue" / "claimed" / f"{task_id.lower()}.md"
    target = gov / "5_tasks" / "queue" / "withdrawn" / source.name
    target.write_text(source.read_text(encoding="utf-8").replace("status: claimed", "status: withdrawn"), encoding="utf-8")
    source.unlink()
    _commit_all(repo, "terminal")
    return gov, tree, repo.parent / "drafts" / task_id.lower()


def _cleanup(gov: Path, *flags: str) -> tuple[int, str]:
    rc, out, err = _cli("project", "cleanup-worktrees", "--workspace-root", str(gov), *flags)
    return rc, out + err


def test_item2_log_only_tree_moves_logs_then_removes(qrig):
    gov, tree, drafts = _terminal_tree(qrig, "PROJ-L1")
    _write(tree / "runall-tip.log", "tip log\n" * 1000)
    _write(tree / ".audit-tmp" / "runall-main.log", "main log\n")
    _write(drafts / "runall-tip.log", "earlier, different\n")
    rc, text = _cleanup(gov)
    _show(f"---- 件② 预演 ----\n{text}")
    assert rc == 0 and "只剩产品日志(可清)" in text and tree.is_dir() and (tree / "runall-tip.log").is_file()
    rc, text = _cleanup(gov, "--confirm")
    _show(f"---- 件② 确认 ----\n{text}")
    assert rc == 0 and not tree.exists()
    assert (drafts / "runall-tip.log").read_text() == "earlier, different\n"  # 不覆盖同名异内容
    assert (drafts / "runall-tip-1.log").read_text() == "tip log\n" * 1000
    assert (drafts / "runall-main.log").read_text() == "main log\n"
    assert _git(f187._q_product(gov), "rev-parse", "--verify", "card/PROJ-L1")


def test_item2_close_hook_moves_logs_and_records_destination(qrig):
    from tools.aipos_cli.worktree_cleanup import cleanup_after

    gov, tree, drafts = _terminal_tree(qrig, "PROJ-L2")
    _write(tree / "runall-tip.log", "tip\n")
    out = cleanup_after(gov, "PROJ-L2", trigger="withdraw", actor=Q_DRIVER)
    assert out["ok"] and out["removed"] == [str(tree)] and (drafts / "runall-tip.log").read_text() == "tip\n"
    assert str(drafts / "runall-tip.log") in (gov / out["record"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("spoil", ["other_file", "other_log", "nested_log", "staged", "tracked", "symlink", "symlink_dir"])
def test_item2_anything_else_is_still_dirty(qrig, tmp_path, spoil):
    gov, tree, drafts = _terminal_tree(qrig, "PROJ-L3")
    _write(tree / "runall-tip.log", "tip\n")
    outside = tmp_path / "outside"
    _write(outside / "runall-x.log", "outside\n")
    if spoil == "other_file":
        _write(tree / "notes.md", "x\n")
    elif spoil == "other_log":
        _write(tree / "server.log", "x\n")
    elif spoil == "nested_log":
        _write(tree / "app" / "runall-tip.log", "x\n")
    elif spoil == "staged":
        _git(tree, "add", "-f", "runall-tip.log")
    elif spoil == "tracked":
        _write(tree / "app" / "w.py", "changed\n")
    elif spoil == "symlink":
        (tree / "runall-main.log").symlink_to(outside / "runall-x.log")
    else:
        (tree / ".audit-tmp").symlink_to(outside)
    rc, text = _cleanup(gov, "--confirm")
    assert rc == 0 and "脏(不碰)" in text and (tree / "runall-tip.log").read_text() == "tip\n"
    assert not (drafts / "runall-tip.log").exists() and (outside / "runall-x.log").read_text() == "outside\n"


def test_item2_move_failure_keeps_tree(qrig):
    gov, tree, drafts = _terminal_tree(qrig, "PROJ-L4")
    _write(tree / "runall-tip.log", "tip\n")
    if drafts.exists():
        shutil.rmtree(drafts)
    _write(drafts, "这里是文件, 建不出草稿目录\n")
    rc, text = _cleanup(gov, "--confirm")
    _show(f"---- 件② 日志移不成 ----\n{text}")
    assert rc == 1 and "工作树未删" in text and (tree / "runall-tip.log").read_text() == "tip\n"


def test_item2_patterns_must_stay_narrow():
    from tools.aipos_cli.worktree_cleanup import cleanup_declaration, product_log_patterns
    from tools.schema_loader import SchemaLoadError

    assert product_log_patterns(cleanup_declaration()) == ("runall-*.log", ".audit-tmp/runall-*.log")
    for bad in ("*.log", "r*.log", "*/runall-*.log", "../runall-*.log", "runall-*", "/runall-*.log", "[r]unall-*.log"):
        with pytest.raises(SchemaLoadError):
            product_log_patterns({"product_log_patterns": [bad]})


# ===========================================================================
# 件③: 部署快照不含工作树根
# ===========================================================================

@pytest.fixture
def deploy_repo(tmp_path):
    repo = tmp_path / "pro duct"
    ignore = shutil.ignore_patterns("__pycache__", "node_modules")
    for name in ("tools", "schema", "agents"):
        shutil.copytree(REPO_ROOT / name, repo / name, ignore=ignore)
    _git(repo, "init", "-q", "-b", "main")
    for rel in ("docs/keep.md", "tools/.worktrees/keep.md", "wtx/keep.md", ".worktrees-notes/keep.md"):
        _write(repo / rel, "keep\n")
    gov = tmp_path / "gov"
    (gov / "5_tasks" / "queue" / "pending").mkdir(parents=True)
    _write(gov / "project.json", json.dumps({"project": "gov", "code_repo": str(repo), "config_version": 1}))
    return repo, gov


def _snapshot(repo: Path, gov: Path, dest: Path) -> subprocess.CompletedProcess:
    """只跑脚本里的 snapshot_to(部署拷贝唯一口), 不发布、不切换、不碰门。"""
    script = (repo / "tools" / "lybra-deploy").read_text(encoding="utf-8")
    probe = repo / "tools" / "snapshot-probe"
    probe.write_text(re.sub(r'\nmain "\$@"\s*$', "\n", script) + f'\nGOVERNANCE_ROOT="{gov}"\nsnapshot_to "$1"\n', encoding="utf-8")
    dest.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        return subprocess.run(["bash", str(probe), str(dest)], cwd=str(repo), env=env, capture_output=True, text=True, timeout=120)
    finally:
        probe.unlink()


def _files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()} - {"tools/snapshot-probe"}


@pytest.mark.parametrize("declared, leaf", [(None, ".worktrees"), ("{code_repo}/wt [x]*/trees", "wt [x]*/trees"), ("outside", None)],
                         ids=["default", "custom", "outside-repo"])
def test_item3_snapshot_excludes_declared_worktree_root_only(deploy_repo, tmp_path, declared, leaf):
    repo, gov = deploy_repo
    clean = _snapshot(repo, gov, tmp_path / "before")
    assert clean.returncode == 0, clean.stderr
    if declared:
        value = declared if "{" in declared else str(tmp_path / "trees-outside")
        _write(gov / ".lybra" / "config.json", json.dumps({"config_version": 2, "worktree_root": value}))
    _write((repo / leaf if leaf else tmp_path / "trees-outside") / "CARD-1" / "big.py", "copy\n")
    done = _snapshot(repo, gov, tmp_path / "after")
    assert done.returncode == 0, done.stderr
    before, after = _files(tmp_path / "before"), _files(tmp_path / "after")
    _show(f"[件③ {declared or '缺省'}] 快照文件 {len(before)} → {len(after)}; 含工作树副本 {[f for f in after if 'big.py' in f]}")
    assert before == after and {"docs/keep.md", "tools/.worktrees/keep.md", "wtx/keep.md", ".worktrees-notes/keep.md"} <= after


def test_item3_unresolvable_worktree_root_refuses_to_snapshot(deploy_repo, tmp_path):
    repo, gov = deploy_repo
    _write(gov / ".lybra" / "config.json", json.dumps({"config_version": 2, "worktree_root": "{code_repo}"}))
    done = _snapshot(repo, gov, tmp_path / "after")
    assert done.returncode != 0 and "refusing to snapshot" in done.stderr and not _files(tmp_path / "after")
