"""AIPOS-F331 — 临时文件生命周期: 堵源头(测试临时目录 / 审计日志 / 部署快照)+ 清单 + 两阶段清理 + 结案满期自动清理。

靶场: 全部在 tmp_path; 治理仓 / 产品仓 / 草稿根 / 验证根都是本用例自建; 跨机走假 ssh(本机起同一份 helper 源码); 时间由参数给。
件① 四种结束(通过 / 失败 / 超时 / SIGTERM)后系统临时目录净增 0; SIGKILL 的由下一轮按归属证明回收, 伪造 / 复制的标记不碰。
件② 只剩产品日志的终态工作树: 日志核对后移到本卡草稿目录再删; 多一个式样外文件 / 暂存 / 符号链接仍判脏; 移不成 = 不删。
件③ 部署快照不含声明的工作树根(缺省 / 自定义 / 仓外 / 带空格与通配字符), 其余内容不变。
件④ 归属: 认领即建草稿目录与标记; 登记 / 长期保留。件⑤ 四类判定、引用(整目录 / 个别文件)、进程、git 仓、伪造标记。
件⑥ 摘要确认、变化即跳过、点名 + Owner 依据、链接与替换攻击下根外完好、记录写不成零删除、中断续跑。件⑦ 假 ssh 全链与各种断法。
件⑧ 结案触发只清本卡自己目录里的缓存(AIPOS-F340 改); 失败出声不影响结案。
AIPOS-F340 起判定看内容: 整个可清的草稿用只有缓存的目录(DRAFT_FILES), 考保留与引用的用带日志的目录(LOG_FILES)。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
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
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root as vr  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.subagent_kickoff import card_scratch_dir  # noqa: E402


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
    pathlib.Path({seen!r}).write_text(tempfile.gettempdir())

def test_x():
    _litter()
    {tail}
'''


def _leak_round(tmp_path: Path, tail: str, *, timeout: float = 60) -> tuple[subprocess.Popen, Path, Path]:
    """另起进程跑一轮执行器, 系统临时目录 = 本用例自建的空目录(净增直接数得出来)。"""
    home, _root = _fake_real_home(tmp_path)
    seen = tmp_path / "product" / "seen.txt"  # 产品仓内: 隔离沙箱(含嵌套 landlock)下测试进程仍可写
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


# ===========================================================================
# 件④–⑧: 归属 / 清单 / 确认后删除 / 跨机 / 自动清理
# ===========================================================================

NOW = datetime(2030, 6, 30, tzinfo=timezone.utc)
OLD, RECENT = "2030-05-01T00:00:00Z", "2030-06-25T00:00:00Z"  # 结案: 已过 / 未过 14 天保留期(NOW 由参数给)
PROJECT = "demo-proj"


#: 草稿缺省内容 = 整个可再生的缓存(AIPOS-F340: 只有这样的目录才判「整个可清」; 含日志等保留物的见 test_aipos_f340_scratch_content)
DRAFT_FILES = (".pytest_cache/CACHEDIR.TAG", ".pytest_cache/v/cache/nodeids")
LOG_FILES = ("run.log", "sub/data.bin")


class Box:
    """一个自建的治理仓 + 草稿根 + 验证根(后者经假 ssh 当作另一台主机)。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.gov, self.drafts, self.base = tmp_path / "gov", tmp_path / "drafts", tmp_path / "vr base"
        self.gov.mkdir()
        self.drafts.mkdir()
        _git(self.gov, "init", "-q", "-b", "main")
        self.project = {"project": PROJECT, "paths": {"scratch_root": str(self.drafts)}}
        self.save()

    def save(self) -> None:
        _write(self.gov / "project.json", json.dumps(self.project, ensure_ascii=False))

    def card(self, task_id: str, state: str = "completed", closed: str | None = OLD, **fields: object) -> None:
        field = {"completed": "completed_at", "withdrawn": "withdrawn_at"}.get(state, "note_at")
        meta = {"task_id": task_id, "status": state, "task_mode": "code", **({field: closed} if closed else {}), **fields}
        body = "\n".join(f"{k}: {json.dumps(v)}" for k, v in meta.items())
        _write(self.gov / "5_tasks" / "queue" / state / f"{task_id.lower()}.md", f"---\n{body}\n---\n\n# {task_id}\n")

    def draft(self, name: str, *, marker: bool = False, files: tuple[str, ...] = DRAFT_FILES) -> Path:
        path = self.drafts / name
        path.mkdir()
        if marker:
            helper.write_scratch_marker(str(path), {"project": PROJECT, "task_id": name.upper(), "role": "exec.x", "purpose": "card_draft"})
        for rel in files:
            _write(path / rel, f"{rel}\n" * 50)
        return path

    def run_decl(self, task_id: str, runs: list[tuple[str, bool]], *, host: str = "fake-mac") -> None:
        section = self.project.setdefault("validation_roots", {"declarations": [], "hosts": {}})
        if host == "fake-mac":
            section["hosts"][host] = {"ssh_alias": "fake-alias", "owner_ref": "o", "declared_by": "a", "declared_at": OLD}
        section["declarations"].append({
            **{k: None for k in vr.entry_key_table()["entry"]}, "id": f"vr-{task_id.lower()}", "host": host, "base": str(self.base), "task_id": task_id,
            "instance": "exec.x", "role_class": "executor", "owner_ref": "o", "declared_by": "a", "declared_at": OLD, "expires_at": "2031-01-01T00:00:00Z",
            "host_fingerprint": helper.host_fingerprint(), "runs": [
                {**{k: None for k in vr.entry_key_table()["run"]}, "run_id": rid, "started_at": OLD, "started_by": "a", "candidate": "0" * 40,
                 "finished_at": OLD if done else None} for rid, done in runs]})
        self.save()

    def list(self, host: str | None = None, now: datetime = NOW) -> dict:
        return sl.assess(self.gov, host, now=now)

    def row(self, name: str, host: str | None = None, now: datetime = NOW) -> dict:
        return next(r for r in self.list(host, now)["items"] if r["rel"] == name)

    def codes(self, name: str, host: str | None = None, now: datetime = NOW) -> tuple[str, list[str]]:
        row = self.row(name, host, now)
        return row["verdict"], [c for _v, c, _x in row["reasons"]]

    def plan(self, host: str | None = None, **kw: object) -> dict:
        return sl.plan(self.gov, host, now=NOW, **kw)

    def confirm(self, digest: str, host: str | None = None, **kw: object) -> dict:
        return sl.execute(self.gov, host, digest=digest, actor="advisor.x", now=NOW, **kw)

    def records(self) -> list[Path]:
        return sorted((self.gov / "5_tasks" / "records").rglob("scratch_cleanup_*.md"))


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def _tree_digest(root: Path) -> dict[str, str]:
    """根下每个文件的校验和 + 修改时刻(前后比对用)。"""
    return {str(p.relative_to(root)): f"{hashlib.sha256(p.read_bytes()).hexdigest()} {p.stat().st_mtime_ns}"
            for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


@pytest.fixture
def ssh(box, monkeypatch):
    """假 ssh: `ssh -- <别名> <命令>` 就地 sh 执行, stdin 透传; 环境变量注入各种毛病。"""
    bindir = box.tmp / "bin"
    log = box.tmp / "ssh.log"
    _write(bindir / "ssh", f"#!{sys.executable}\nimport os,subprocess,sys\nopen({str(log)!r},'a').write(sys.argv[2]+'\\n')\n"
           "mode=os.environ.get('FAKE_SSH','')\n"
           "if mode=='down': sys.stderr.write('connect: refused');sys.exit(255)\n"
           "if mode=='tamper':\n import select\n p=subprocess.Popen(['sh','-c',sys.argv[3]],stdin=subprocess.PIPE)\n os.write(p.stdin.fileno(),b'X');os.read(0,1)\n"
           " while p.poll() is None:\n  if select.select([0],[],[],0.1)[0]:\n   p.stdin.write(os.read(0,65536));p.stdin.flush()\n sys.exit(p.returncode)\n"
           "if mode=='cut' and 'scratch-delete' in sys.argv[3]:\n"
           " p=subprocess.Popen(['sh','-c',sys.argv[3]],stdin=0,stdout=subprocess.PIPE)\n"
           " sys.stdout.buffer.write(p.stdout.readline());sys.stdout.flush();p.stdout.readline();p.kill();sys.exit(255)\n"
           "os.execvp('sh',['sh','-c',sys.argv[3]])\n")
    (bindir / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


# --- 件④ 归属 ---------------------------------------------------------------

def test_item4_claim_creates_marked_draft_dir_and_kickoff_stays_read_only(qrig):
    gov = qrig["gov"]
    f187._update_project(gov, paths={"scratch_root": str(qrig["repo"].parent / "drafts")})
    _q_card(gov, "AIPOS-T1", "pending")
    _commit_all(qrig["repo"], "card")
    _q_claim(gov, "AIPOS-T1")
    path = card_scratch_dir(gov, "AIPOS-T1")
    marker = json.loads((path / helper.SCRATCH_MARKER).read_text(encoding="utf-8"))
    _show(f"[件④ 认领后] {path}: {marker}")
    assert marker["task_id"] == "AIPOS-T1" and marker["project"] == json.loads((gov / "project.json").read_text())["project"]
    assert marker["role"] and marker["purpose"] and marker["created_at"] and oct(path.stat().st_mode & 0o777) == "0o700"


def test_item4_draft_dir_failure_speaks_but_does_not_block(box):
    box.drafts.rmdir()
    box.drafts.write_text("占位文件", encoding="utf-8")
    out = sl.ensure_card_draft_dir(box.gov, "DEMO-1", role="exec.x")
    _show(f"[件④ 建不成] {out['line']}")
    assert out["error"] and "DEMO-1" in out["line"] and not out["marker"]


def test_item4_existing_unmarked_draft_is_not_adopted(box):
    path = box.draft("demo-1")
    out = sl.ensure_card_draft_dir(box.gov, "DEMO-1", role="exec.x")
    assert out["error"] is None and not out["marker"] and not (path / helper.SCRATCH_MARKER).exists()


def test_item4_register_keep_release_and_retention(box):
    keep, temp = box.draft("notes"), box.draft("trial")
    change = lambda action, **kw: sl.apply_scratch_change(box.gov, action, actor="advisor.x", now=NOW, **kw)  # noqa: E731
    before = (box.gov / "project.json").read_bytes()
    assert change("keep", dry_run=True, path=str(keep), purpose="长期样本")["changed"] and (box.gov / "project.json").read_bytes() == before
    change("keep", dry_run=False, path=str(keep), purpose="长期样本")
    change("register", dry_run=False, path=str(temp), purpose="一次试验", expires_at="2030-07-10")
    assert box.codes("notes") == ("keep", ["marked_keep"]) and box.codes("trial") == ("keep", ["registered_until"])
    assert box.codes("trial", now=datetime(2030, 7, 12, tzinfo=timezone.utc)) == ("clearable", ["registration_expired"])
    change("release", dry_run=False, path=str(keep))
    assert box.codes("notes") == ("pending", ["owner_unknown"])
    change("set-retention", dry_run=False, days=90)
    box.card("DEMO-1")
    box.draft("demo-1", files=LOG_FILES)
    assert box.codes("demo-1") == ("keep", ["retention"])
    for kw, code in [({"path": "/etc/x", "purpose": "p", "expires_at": "2030-07-10"}, "path_outside_roots"),
                     ({"path": str(box.drafts), "purpose": "p", "expires_at": "2030-07-10"}, "path_outside_roots"),
                     ({"path": f"{box.drafts}/../x", "purpose": "p", "expires_at": "2030-07-10"}, "path_outside_roots"),
                     ({"path": str(temp), "purpose": "", "expires_at": "2030-07-10"}, "purpose_required"),
                     ({"path": str(temp), "purpose": "p", "expires_at": "2030-01-01"}, "expiry_invalid"),
                     ({"path": str(temp), "purpose": "p", "expires_at": "2030-07-10", "host": "nobody"}, "host_undeclared")]:
        with pytest.raises(sl.ScratchRefused) as exc:
            change("register", dry_run=False, **kw)
        assert exc.value.code == code


# --- 件⑤ 判定 ---------------------------------------------------------------

def test_item5_full_chain_local(box, capsys):
    """清单 → 预演 → 确认 → 删除 → 记录; 清单与预演零写入。"""
    box.card("DEMO-1")
    box.card("DEMO-2", "claimed", None)
    done, live = box.draft("demo-1", marker=True), box.draft("demo-2", marker=True)
    box.draft("mystery")
    state = (_tree_digest(box.tmp), sorted(str(p) for p in box.tmp.rglob("*")))
    report = box.list()
    lines = sl.render_list(report, workspace=str(box.gov))
    outcome = box.plan()
    _show("\n".join([*lines, "---", *sl.render_plan(outcome, workspace=str(box.gov), paths=None, owner_ref=None)]))
    assert state == (_tree_digest(box.tmp), sorted(str(p) for p in box.tmp.rglob("*"))), "清单与预演零写入"
    assert {r["rel"]: r["verdict"] for r in report["items"]} == {"demo-1": "clearable", "demo-2": "keep", "mystery": "pending"}
    assert [r["rel"] for r in outcome["items"]] == ["demo-1"]
    result = box.confirm(outcome["digest"])
    _show("\n".join(sl.render_results(result)))
    assert result["done"] and [r["result"] for r in result["results"]] == ["deleted"]
    assert not done.exists() and live.is_dir() and (box.drafts / "mystery").is_dir()
    intent, final = (require_frontmatter(p)[0] for p in box.records())
    assert intent["phase"] == "intent" and final["status"] == "finished" and intent["actor"] == "advisor.x"
    assert intent["plan_digest"] == outcome["digest"] and json.loads(final["items"][0])["path"] == str(done)
    assert json.loads(final["items"][0])["result"] == "deleted" and final["freed_bytes"] > 0


def test_item5_protections_never_clearable(box):
    box.card("DEMO-1", "claimed", None)
    box.card("DEMO-2", closed=RECENT)
    box.card("DEMO-3", closed=None)
    box.card("DEMO-4", "withdrawn")
    box.card("DEMO-5", "pending", None, carried_from={"task_id": "DEMO-4", "branch": "card/DEMO-4", "tip": "a" * 40})
    box.card("DEMO-6", "claimed", None)
    box.card("DEMO-6R", "completed", task_mode="audit", reviewed_task_id="DEMO-6")
    box.card("DEMO-7")
    box.card("DEMO-7R", "completed", task_mode="audit", reviewed_task_id="DEMO-7")
    for name in ("demo-1", "demo-2", "demo-3", "demo-4", "demo-6r", "demo-7r", "demo-99", "demo-7-old", "scrap"):
        box.draft(name, files=DRAFT_FILES if name == "demo-7r" else LOG_FILES)
    got = {r["rel"]: (r["verdict"], r["reasons"][0][1]) for r in box.list()["items"]}
    _show(f"[件⑤ 判定] {got}")
    assert got == {"demo-1": ("keep", "in_flight"), "demo-2": ("keep", "retention"), "demo-3": ("keep", "closure_time_unknown"),
                   "demo-4": ("keep", "carried"), "demo-6r": ("keep", "in_flight"), "demo-7r": ("clearable", "closed"),
                   "demo-99": ("pending", "looks_like_card"), "demo-7-old": ("pending", "looks_like_card"), "scrap": ("pending", "owner_unknown")}


def test_item5_marker_alone_never_grants(box):
    """伪造(自称已结案卡)/ 整份复制到别处的标记: 一律不升为可清; 与推导不符时把原本可清的也降为待确认。"""
    box.card("DEMO-1")
    real = box.draft("demo-1", marker=True)
    forged = box.draft("scrap")
    helper.write_scratch_marker(str(forged), {"project": PROJECT, "task_id": "DEMO-1", "role": "x", "purpose": "card_draft"})
    box.card("DEMO-2")
    copied = box.draft("demo-2")
    shutil.copy2(real / helper.SCRATCH_MARKER, copied / helper.SCRATCH_MARKER)
    assert box.codes("demo-1")[0] == "clearable"
    assert box.codes("scrap")[0] == "pending" and box.codes("demo-2") == ("pending", ["marker_mismatch", "closed"])


@pytest.mark.parametrize("mention", ["{path}", "~/drafts/demo-1", "$HOME/drafts/demo-1/", "some-host:{path}/sub", "{path}/sub/*.bin", "{path}/gone.txt",
                                     "{path}*", "{drafts}/demo-*", "见{path}。"])
def test_item5_whole_reference_keeps_directory(box, monkeypatch, mention):
    monkeypatch.setenv("HOME", str(box.tmp))
    box.card("DEMO-1")
    path = box.draft("demo-1", files=LOG_FILES)
    _write(box.gov / "5_tasks" / "notes.md", "证据在 " + mention.replace("{path}", str(path)).replace("{drafts}", str(box.drafts)) + " 里\n")
    assert box.codes("demo-1") == ("keep", ["referenced", "closed"])


@pytest.mark.parametrize("mention", ["{path}2/x", "{path}-old", "{drafts}/<卡号>/x", "其他目录 /srv/demo-1"])
def test_item5_other_names_are_not_references(box, mention):
    box.card("DEMO-1")
    path = box.draft("demo-1")
    _write(box.gov / "notes.md", mention.replace("{path}", str(path)).replace("{drafts}", str(box.drafts)))
    assert box.codes("demo-1")[0] == "clearable"


def test_item5_only_referenced_files_stay(box):
    box.card("DEMO-1")
    path = box.draft("demo-1", files=(*DRAFT_FILES, ".pytest_cache/v/cache/lastfailed"))
    _write(box.gov / "5_tasks" / "return.md", f"标志 `{path}/.pytest_cache/CACHEDIR.TAG`, 数据({path}/.pytest_cache/v/cache/lastfailed:12)。\n")
    before = _tree_digest(path)
    outcome = box.plan()
    assert outcome["items"][0]["keep_files"] == [".pytest_cache/CACHEDIR.TAG", ".pytest_cache/v/cache/lastfailed"]
    result = box.confirm(outcome["digest"])
    assert result["results"][0]["result"] == "kept_files" and result["done"]
    assert _tree_digest(path) == {k: v for k, v in before.items() if k != ".pytest_cache/v/cache/nodeids"}, "被引用的文件原地不动"
    assert box.codes("demo-1") == ("keep", ["only_evidence_left", "closed"])


def test_item5_process_and_git_protection(box):
    for n in range(1, 7):
        box.card(f"DEMO-{n}")
    busy = box.draft("demo-1")
    proc = subprocess.Popen(["sleep", "60"], cwd=busy)
    try:
        assert box.codes("demo-1") == ("keep", ["in_use", "closed"])
    finally:
        proc.terminate()
        proc.wait()
    remote = box.tmp / "remote.git"
    _git(box.tmp, "init", "-q", "--bare", str(remote))
    repos = {}
    for n in (2, 3, 4, 5):
        repos[n] = box.draft(f"demo-{n}", files=()) / "repo"
        _git(box.tmp, "clone", "-q", str(remote), str(repos[n]))
        _commit_in(repos[n], "a.txt", str(n))
        if n != 2:
            _git(repos[n], "push", "-q", "origin", f"HEAD:refs/heads/b{n}")
            _git(repos[n], "fetch", "-q")
    _write(repos[3] / "loose.txt", "x")
    _git(repos[4], "worktree", "add", "-q", "--detach", str(box.tmp / "elsewhere"))
    _git(repos[5], "worktree", "add", "-q", "--detach", str(box.draft("demo-6", files=()) / "tree"))
    got = {n: box.codes(f"demo-{n}")[1][0] for n in (2, 3, 4, 5, 6)}
    assert got == {2: "git_unpushed", 3: "git_dirty", 4: "git_has_worktrees", 5: "git_has_worktrees", 6: "git_worktree"}
    _git(repos[4], "worktree", "remove", str(box.tmp / "elsewhere"))
    assert box.codes("demo-4") == ("pending", ["content_kept", "closed"]), "干净且已推送的仓不拦, 但里面是源码(AIPOS-F340): 归档或 Owner 点名"


def test_item5_incomplete_list_cannot_delete(box, monkeypatch):
    box.card("DEMO-1")
    path = box.draft("demo-1")
    digest = box.plan()["digest"]
    report = sl.assess(box.gov, now=NOW, seconds=0)
    assert not report["complete"] and sl.text("incomplete.time") in "".join(sl.render_list(report, workspace="w"))
    monkeypatch.setattr(sl, "collect_references", lambda *a, **k: (_ for _ in ()).throw(OSError("检索失败")))
    assert box.plan()["digest"] is None
    with pytest.raises(sl.ScratchRefused) as exc:
        box.confirm(digest)
    assert exc.value.code == "incomplete" and path.is_dir() and not box.records()


def test_item5_unreadable_is_listed_not_deleted(box):
    """文件系统读不出的(这里用非 UTF-8 名字)如实列出, 点名也删不了; 引用它的文本同样不挡清单。"""
    odd = os.fsencode(box.drafts) + b"/bad-\xff"
    os.mkdir(odd)
    _write(box.gov / "x.md", f"{box.drafts}/other\n")
    report = box.list()
    view = sl.item_view(report["items"][0])
    print("\n".join(sl.render_list(report, workspace="w")), json.dumps(view, ensure_ascii=False))
    assert view["verdict"] == "unreadable" and box.plan()["digest"] is None
    with pytest.raises(sl.ScratchRefused) as exc:
        box.plan(paths=[view["path"]], owner_ref="o")
    assert exc.value.code == "path_protected" and os.path.isdir(odd)


# --- 件⑥ 确认删除 ------------------------------------------------------------

def test_item6_changed_item_is_skipped_others_proceed(box):
    for n in (1, 2, 3):
        box.card(f"DEMO-{n}")
    one, two, three = (box.draft(f"demo-{n}") for n in (1, 2, 3))
    digest = box.plan()["digest"]
    _write(one / "late.txt", "预演后新写")
    _write(box.gov / "late.md", f"证据 {two}\n")
    result = box.confirm(digest)
    _show("\n".join(sl.render_results(result)))
    got = {Path(r["path"]).name: r["result"] for r in result["results"]}
    assert got == {"demo-1": "skipped", "demo-2": "skipped", "demo-3": "deleted"} and one.is_dir() and two.is_dir() and not three.exists()


def test_item6_digest_must_match(box):
    box.card("DEMO-1")
    path = box.draft("demo-1")
    digest = box.plan()["digest"]
    bad = [digest[:-3] + ("AAA" if digest[-3:] != "AAA" else "BBB"), "", "sc1.x.y", digest.replace("sc1.", "sc2.")]
    for value, kw in [*((b, {}) for b in bad), (digest, {"paths": [str(path)]}), (digest, {"owner_ref": "o"})]:
        with pytest.raises(sl.ScratchRefused) as exc:
            box.confirm(value, **kw)
        assert exc.value.code == "digest_mismatch"
    assert path.is_dir() and not box.records()


def test_item6_pending_needs_name_and_owner_basis(box):
    box.card("DEMO-1", "claimed", None)
    live, scrap = box.draft("demo-1"), box.draft("scrap")
    for paths, ref, code in [([str(scrap)], None, "owner_ref_required"), ([str(box.drafts / "*")], "o", "path_not_listed"),
                             (["全部"], "o", "path_not_listed"), ([str(live)], "o", "path_protected"), ([str(box.drafts)], "o", "path_not_listed"),
                             ([f"{scrap}/../scrap"], "o", "path_not_listed"), (["/etc"], "o", "path_not_listed")]:
        with pytest.raises(sl.ScratchRefused) as exc:
            box.plan(paths=paths, owner_ref=ref)
        assert exc.value.code == code
    kw = {"paths": [str(scrap)], "owner_ref": "OWNER-2030-06-30"}
    result = box.confirm(box.plan(**kw)["digest"], **kw)
    assert result["done"] and not scrap.exists() and live.is_dir()
    assert require_frontmatter(box.records()[0])[0]["owner_ref"] == "OWNER-2030-06-30"


def test_item6_links_out_of_root_never_followed(box):
    """条目本身 / 条目内的符号链接指向根外, 以及检查后被换成符号链接: 根外文件前后校验和一致。"""
    outside = box.tmp / "outside"
    _write(outside / "precious.txt", "根外")
    before = _tree_digest(outside)
    box.card("DEMO-1")
    box.card("DEMO-2")
    box.card("DEMO-3")
    one = box.draft("demo-1", files=())  # 只有链接、没有缓存: 待确认, 点名加 Owner 依据整个删(AIPOS-F340)
    (one / "link").symlink_to(outside)
    (box.drafts / "demo-2").symlink_to(outside)
    swapped = box.draft("demo-3")
    assert box.codes("demo-2")[0] == "keep"
    named = {"paths": [str(one), str(swapped)], "owner_ref": "o"}
    outcome = box.plan(**named)
    report = sl.assess(box.gov, now=NOW)
    rows = {r["rel"]: r for r in report["items"]}
    root = report["scope"]["roots"][0]["scan"]
    want = {"root": str(box.drafts), "rel": "demo-3", "fp": rows["demo-3"]["fp"], "keep": [], **{k: root[k] for k in ("real", "dev", "ino")}}
    shutil.move(swapped, box.tmp / "moved")
    swapped.symlink_to(outside)
    assert helper.scratch_delete_one(want, time.monotonic() + 60)["result"] == "skipped"
    inner = box.tmp / "moved"
    swapped.unlink()
    shutil.move(inner, swapped)
    shutil.rmtree(swapped / ".pytest_cache")
    (swapped / ".pytest_cache").symlink_to(outside)
    result = box.confirm(outcome["digest"], **named)
    assert {Path(r["path"]).name: r["result"] for r in result["results"]} == {"demo-1": "deleted", "demo-3": "skipped"}
    _show(f"[件⑥ 根外文件] 前 {before}\n           后 {_tree_digest(outside)}")
    assert _tree_digest(outside) == before and not one.exists()


def test_item6_swap_during_deletion_leaves_outside_intact(box, monkeypatch):
    """复核之后、动手之前把子目录换成指向根外的链接: 停在那里, 根外完好。"""
    outside = box.tmp / "outside"
    _write(outside / "CACHEDIR.TAG", "根外")
    before = _tree_digest(outside)
    box.card("DEMO-1")
    path = box.draft("demo-1", files=(".mypy_cache/CACHEDIR.TAG", *DRAFT_FILES))
    digest = box.plan()["digest"]
    real = helper._attach_blocks
    fired = []

    def swap(node, rel, sizes):  # noqa: ANN001, ANN202
        if not fired:
            fired.append(1)
            (path / ".pytest_cache").rename(box.tmp / "aside")
            (path / ".pytest_cache").symlink_to(outside)
        return real(node, rel, sizes)

    monkeypatch.setattr(helper, "_attach_blocks", swap)
    result = box.confirm(digest)
    _show("\n".join(sl.render_results(result)))
    assert result["results"][0]["result"] == "partial" and _tree_digest(outside) == before and (box.tmp / "aside" / "CACHEDIR.TAG").is_file()


def test_item6_helper_refuses_bad_paths(box):
    box.draft("scrap")
    _write(box.tmp / "outside.txt", "x")
    st = os.stat(box.drafts)
    base = {"root": str(box.drafts), "real": str(box.drafts), "dev": st.st_dev, "ino": st.st_ino, "fp": "0" * 64, "keep": []}
    for change in ({"rel": ""}, {"rel": "."}, {"rel": ".."}, {"rel": "../outside.txt"}, {"rel": "scrap/../scrap"}, {"rel": "/etc"},
                   {"root": "/", "rel": "etc"}, {"rel": "scrap"}, {"rel": "scrap", "ino": 1}, {"rel": "scrap", "real": "/"}):
        got = helper.scratch_delete_one({**base, **change}, time.monotonic() + 60)
        assert got["result"] == "skipped", (change, got)
    assert (box.drafts / "scrap" / DRAFT_FILES[0]).is_file() and (box.tmp / "outside.txt").is_file()


def test_item6_forbidden_root_is_never_cleaned(box, monkeypatch):
    """草稿根落在禁区(roles.schema forbidden_bases, 如 ~/.claude 下): 只列不删, 自动清理也不动。"""
    monkeypatch.setenv("HOME", str(box.tmp))
    box.drafts = box.tmp / ".claude" / "scratch"
    box.drafts.mkdir(parents=True)
    box.project["paths"]["scratch_root"] = str(box.drafts)
    box.save()
    box.card("DEMO-1")
    path = box.draft("demo-1", marker=True)
    assert box.codes("demo-1") == ("keep", ["root_forbidden", "closed"]) and box.plan()["digest"] is None
    assert sl.auto_clean(box.gov, "DEMO-1", trigger="close", actor="a", now=NOW)["records"] == [] and path.is_dir()


def test_item6_no_record_no_deletion(box):
    box.card("DEMO-1")
    path = box.draft("demo-1")
    digest = box.plan()["digest"]
    _write(box.gov / "5_tasks" / "records", "占位: 记录目录建不成")
    with pytest.raises(OSError):
        box.confirm(digest)
    assert path.is_dir() and _tree_digest(path)


def test_item6_interrupted_run_shows_where_it_stopped_and_resumes(box, monkeypatch):
    for n in (1, 2, 3):
        box.card(f"DEMO-{n}")
        box.draft(f"demo-{n}")
    digest = box.plan()["digest"]
    real = sl._RunRecord.add
    count = []

    def fail_second(self, row, outcome):  # noqa: ANN001, ANN202
        count.append(1)
        if len(count) == 2:
            raise sl._RecordFailed("磁盘满")
        return real(self, row, outcome)

    monkeypatch.setattr(sl._RunRecord, "add", fail_second)
    first = box.confirm(digest)
    monkeypatch.setattr(sl._RunRecord, "add", real)
    left = sorted(p.name for p in box.drafts.iterdir())
    assert not first["done"] and len(left) == 1, "第二项结果落不了记录 = 第三项不动"
    again = box.plan()
    _show("\n".join(sl.render_plan(again, workspace="w", paths=None, owner_ref=None)))
    assert again["interrupted"][0]["planned"] == 3 and again["interrupted"][0]["deleted"] == 1
    assert box.confirm(again["digest"])["done"] and not list(box.drafts.iterdir()) and box.plan()["interrupted"] == []


# --- 件⑦ 跨机(假 ssh) ----------------------------------------------------------

def _remote_box(box: Box) -> tuple[Path, Path, Path]:
    for tid, runs in (("DEMO-1", [("run-1", True), ("run-2", False)]), ("DEMO-2", [("run-1", True)])):
        box.card(tid)
        box.run_decl(tid, runs)
    for rel in ("DEMO-1/run-1", "DEMO-1/run-2", "DEMO-2/run-1", "DEMO-2/stray", "leftover"):
        for name in DRAFT_FILES:
            _write(box.base / rel / name, "x" * 9000)
    (box.base / "DEMO-2/run-1" / DRAFT_FILES[1]).unlink()
    return box.base / "DEMO-1" / "run-1", box.base / "DEMO-1" / "run-2", box.base / "DEMO-2" / "run-1"


def test_item7_remote_full_chain(box, ssh):
    done, open_run, other = _remote_box(box)
    _write(box.gov / "ret.md", f"fake-mac:{other}/{DRAFT_FILES[0]}\n")
    report = box.list("fake-mac")
    _show("\n".join(sl.render_list(report, workspace=str(box.gov))))
    got = {r["rel"]: (r["verdict"], r["reasons"][0][1]) for r in report["items"]}
    assert got == {"DEMO-1/run-1": ("clearable", "closed"), "DEMO-1/run-2": ("keep", "run_open"), "DEMO-2/run-1": ("keep", "only_evidence_left"),
                   "DEMO-2/stray": ("pending", "owner_unknown"), "leftover": ("pending", "owner_unknown")}
    result = box.confirm(box.plan("fake-mac")["digest"], "fake-mac")
    _show("\n".join(sl.render_results(result)))
    assert result["done"] and not done.exists() and (open_run / DRAFT_FILES[0]).is_file() and (other / DRAFT_FILES[0]).is_file()
    assert any("validation_root_helpers" in p for p in result["records"]), "送入的 helper 原文留底随同落账"
    assert "fake-alias" in ssh.read_text()


@pytest.mark.parametrize("mode", ["down", "tamper", "fingerprint"])
def test_item7_refuses_when_host_cannot_be_trusted(box, ssh, monkeypatch, mode):
    done, *_ = _remote_box(box)
    digest = box.plan("fake-mac")["digest"]
    if mode == "fingerprint":
        for entry in box.project["validation_roots"]["declarations"]:
            entry["host_fingerprint"] = "hfp1:" + "0" * (len(entry["host_fingerprint"]) - 5)
        box.save()
    else:
        monkeypatch.setenv("FAKE_SSH", mode)
    with pytest.raises(sl.ScratchRefused) as exc:
        box.plan("fake-mac")
    _show(f"[件⑦ {mode}] {exc.value}")
    assert exc.value.code == "remote_failed"
    with pytest.raises(sl.ScratchRefused):
        box.confirm(digest, "fake-mac")
    assert (done / DRAFT_FILES[0]).is_file()


def test_item7_disconnect_never_claims_deleted(box, ssh, monkeypatch):
    box.card("DEMO-3")
    _remote_box(box)
    box.run_decl("DEMO-3", [("run-1", True), ("run-2", True)])
    for rel in ("DEMO-3/run-1", "DEMO-3/run-2"):
        for name in DRAFT_FILES:
            _write(box.base / rel / name, "x")
    digest = box.plan("fake-mac")["digest"]
    monkeypatch.setenv("FAKE_SSH", "cut")
    result = box.confirm(digest, "fake-mac")
    _show("\n".join(sl.render_results(result)))
    kinds = [r["result"] for r in result["results"]]
    assert not result["done"] and result["error"] and kinds.count("deleted") == 1 and set(kinds) == {"deleted", "unknown"}
    assert require_frontmatter(box.records()[-1])[0]["status"] == "incomplete"


def test_item7_only_declared_hosts(box):
    for host in ("nobody", "evil;rm", "-oProxyCommand=x"):
        with pytest.raises(sl.ScratchRefused) as exc:
            box.list(host)
        assert exc.value.code == "host_undeclared"


def test_item7_case_insensitive_and_private_prefix_forms():
    forms = sl._path_forms("/tmp/scratch/x", "/private/tmp/scratch/x", "/Users/u", True)
    assert set(forms) == {"/tmp/scratch/x", "/private/tmp/scratch/x"}
    refs = sl._References()
    sl._match_reference(refs, "/r", helper.path_norm("DEMO-1/RUN-1/Out.log", True), {"demo-1/run-1": "Demo-1/run-1"}, {"demo-1"}, "f")
    assert refs.hits == {("/r", "Demo-1/run-1"): {"out.log": "f"}}


# --- 件⑧ 自动清理 -------------------------------------------------------------

def test_item8_auto_clean_own_caches_and_expired_marked_local_drafts(box):
    """刚结案的卡只清自己目录里的缓存(AIPOS-F340); 别的卡只清到期、带标记的草稿(AIPOS-F342 恢复件⑧): 近期、无标记、被引用的草稿, 登记到期的目录与运行目录一概不动。"""
    for n, closed in ((1, OLD), (2, RECENT), (3, OLD), (4, OLD), (9, RECENT)):
        box.card(f"DEMO-{n}", closed=closed)
    own = box.draft("demo-9", marker=True, files=(*DRAFT_FILES, "run.log"))
    expired = box.draft("demo-1", marker=True)
    others = [box.draft("demo-2", marker=True), box.draft("demo-3"), box.draft("demo-4", marker=True), box.draft("trial")]
    _write(box.gov / "x.md", f"见 {others[2]}\n")
    box.run_decl("DEMO-1", [("run-1", True)], host=vr.local_host_label())
    _write(box.base / "DEMO-1" / "run-1" / DRAFT_FILES[0], "x")
    sl.apply_scratch_change(box.gov, "register", dry_run=False, actor="a", path=str(others[-1]), purpose="p", expires_at="2030-06-02",
                            now=datetime(2030, 6, 1, tzinfo=timezone.utc))
    before = [_tree_digest(p) for p in (*others, box.base)]
    out = sl.auto_clean(box.gov, "DEMO-9", trigger="close", actor="a", now=NOW)
    _show(f"[件⑧] {out}")
    assert out["deleted"] == [f"{own}/.pytest_cache", str(expired)] and out["error"] is None and "1" in out["line"] and (own / "run.log").is_file()
    assert not expired.exists()
    assert [_tree_digest(p) for p in (*others, box.base)] == before
    assert all("/events/DEMO-9/" in p for p in out["records"]) and len(out["records"]) == 4
    assert sl.auto_clean(box.gov, "DEMO-9", trigger="close", actor="a", now=NOW) == {"line": "", "records": [], "deleted": [], "error": None}


def test_item8_failure_and_time_cap_speak_and_never_raise(box, monkeypatch):
    box.card("DEMO-1")
    path = box.draft("demo-1", marker=True)
    monkeypatch.setattr(sl, "collect_references", lambda *a, **k: (_ for _ in ()).throw(OSError("到时限")))
    out = sl.auto_clean(box.gov, "DEMO-1", trigger="close", actor="a", now=NOW)
    assert path.is_dir() and out["error"] and out["line"] and out["records"]
    assert require_frontmatter(box.gov / out["records"][-1])[0]["status"] == "incomplete"


def test_item8_close_hook_triggers_auto_clean(qrig):
    """真实结案路径(cleanup_after): 本卡自己草稿里的缓存(AIPOS-F340)与别的卡到期的草稿(AIPOS-F342)随手清掉, 结果进 line 与 scratch。"""
    from tools.aipos_cli import worktree_cleanup as wc

    gov, _tree, own = _terminal_tree(qrig, "AIPOS-T9")
    old = own.parent / "aipos-t8"
    _q_card(gov, "AIPOS-T8", "completed", extra={"completed_at": "2020-01-01T00:00:00Z"})
    sl.ensure_card_draft_dir(gov, "AIPOS-T8", role="exec.x")
    for name in DRAFT_FILES:
        _write(own / name, "x")
        _write(old / name, "x")
    out = wc.cleanup_after(gov, "AIPOS-T9", trigger="close", actor="advisor.x")
    _show(f"[件⑧ 结案] {out['line']}")
    assert out["scratch"]["deleted"] == [str(own / ".pytest_cache"), str(old)] and out["scratch"]["line"] in out["line"]
    assert own.is_dir() and not (own / ".pytest_cache").exists() and not old.exists()


# --- 命令与文案 ---------------------------------------------------------------

def test_cli_list_clean_json_and_texts(box):
    box.card("DEMO-1", closed="2020-01-01T00:00:00Z")
    path = box.draft("demo-1")
    _git(box.tmp, "init", "-q", "--bare", str(box.tmp / "origin.git"))
    _git(box.gov, "remote", "add", "origin", str(box.tmp / "origin.git"))
    _commit_all(box.gov, "init")
    rc, out, err = _cli("project", "scratch", "list", "--workspace-root", str(box.gov), "--json")
    view = json.loads(out)
    assert rc == 0 and view["complete"] and view["items"][0]["path"] == str(path) and view["totals"]["clearable"]["count"] == 1, err
    rc, out, err = _cli("project", "scratch", "clean", "--workspace-root", str(box.gov))
    digest = re.search(r"--confirm (\S+)", out).group(1)
    rc, out, err = _cli("project", "scratch", "clean", "--workspace-root", str(box.gov), "--confirm", digest, "--actor", "advisor.x")
    _show(f"[clean --confirm] exit {rc}\n{out}{err}")
    assert not path.exists() and _git(box.gov, "log", "-1", "--format=%s").strip().endswith(vr.local_host_label())
    rc, out, err = _cli("project", "scratch", "set-retention", "--workspace-root", str(box.gov), "--days", "30", "--confirm")
    assert json.loads((box.gov / "project.json").read_text())["scratch"]["retention_days"] == 30, err


def test_texts_english_has_no_chinese_and_codes_are_declared():
    from tools.aipos_cli.i18n import has_cjk

    decl = sl._verb_declaration()["texts"]
    assert not has_cjk(json.dumps(decl["en"], ensure_ascii=False))
    source = Path(sl.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'(?:KEEP|PENDING|CLEARABLE|UNREADABLE|add\(\w+), "([a-z_]+)"', source))
    assert used - set(decl["zh"]["reasons"]) == set()
    assert set(re.findall(r'ScratchRefused\("([a-z_]+)"', source)) == set(decl["zh"]["refusals"])
