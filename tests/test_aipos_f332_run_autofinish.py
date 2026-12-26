"""AIPOS-F332 — 验证运行收口: 结案 / 撤回 / 撤换时自动收口, 存量批量收口(预演 → 摘要 → 确认), 点名清理只扫点到的目录。

靶场: 全部在 tmp_path; 治理仓 / 验证根都是本用例自建; 跨机走假 ssh(复用 F331 夹具, 本机起同一份 helper 源码)。
件① 四条真实结案路径各触发收口, 审计轮一并; 在途 / 进程占用 / 看不到进程 / 连不上 / 指纹不符 / 模拟器无证据 / 查不到卡 = 保持未收口且有原因;
     收口失败、主机卡住都不影响结案。
件② 预演零写入、按原因分类、按主机与卡筛选; 摘要不符即拒; 预演后有变只跳过那一项; 一批只写一次、只提交一次; 并发写入不丢更新。
件③ 点名与全量判定一致, 且不遍历未点名的目录。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f187_kickoff_worktree_cleanup as f187  # noqa: E402
from test_aipos_f184_queue_landing_supersede import DRIVER as Q_DRIVER, _card as _q_card, _commit_all, _head_files, rig as qrig  # noqa: E402,F401
from test_aipos_f187_kickoff_worktree_cleanup import _cli, _git, _q_claim, _show, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import rig as lrig  # noqa: E402,F401
from test_aipos_f331_scratch_lifecycle import NOW, OLD, Box, box, ssh  # noqa: E402,F401
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root as vr  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402
from tools.aipos_cli import validation_run_finish as vf  # noqa: E402
from tools.aipos_cli import workspace_config as wc  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402

UDID = "0A1B2C3D-0000-4000-8000-00000000F332"


def _declare(gov: Path, base: Path, task_id: str, runs: list[str], *, host: str | None = None, role_class: str = "executor", **run_extra) -> str:
    """在 project.json 里登记一条声明与若干未收口 run(不经命令, 只造存量); 返回声明 id。"""
    path = gov / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    section = data.setdefault("validation_roots", {"declarations": [], "hosts": {}})
    decl_id = f"vr-{task_id.lower()}"
    if host:
        section["hosts"][host] = {"ssh_alias": "fake-alias", "owner_ref": "o", "declared_by": "a", "declared_at": OLD}
    section["declarations"].append({
        **{k: None for k in vr.entry_key_table()["entry"]}, "id": decl_id, "host": host or vr.local_host_label(), "base": str(base), "task_id": task_id,
        "instance": "exec.x", "role_class": role_class, "owner_ref": "o", "declared_by": "a", "declared_at": OLD, "expires_at": "2031-01-01T00:00:00Z",
        "host_fingerprint": helper.host_fingerprint(),
        "runs": [{**{k: None for k in vr.entry_key_table()["run"]}, "run_id": rid, "started_at": OLD, "started_by": "a", "candidate": "0" * 40, **run_extra}
                 for rid in runs]})
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for rid in runs:
        _write(base / task_id / rid / "out.log", "x\n")
    return decl_id


def _run(gov: Path, name: str) -> dict:
    decl_id, run_id = name.split("/")
    entry = next(e for e in vr.project_validation_roots(gov) if e["id"] == decl_id)
    return next(r for r in entry["runs"] if r["run_id"] == run_id)


def _open(gov: Path) -> set[str]:
    return {f"{e['id']}/{r['run_id']}" for e in vr.project_validation_roots(gov) for r in e["runs"] if not r["finished_at"]}


def _auto(gov: Path, task_id: str, trigger: str = "close") -> dict:
    return vf.auto_finish(gov, task_id, trigger=trigger, actor="advisor.x")


def _plan(gov: Path, **kw) -> dict:
    return vf.plan(gov, **{"hosts": [], "tasks": [], "picks": [], "owner_ref": None, "actor": "advisor.x", **kw})


def _confirm(gov: Path, digest: str | None, **kw) -> dict:
    return vf.execute(gov, **{"digest": digest, "hosts": [], "tasks": [], "picks": [], "owner_ref": None, "actor": "advisor.x", **kw})


def _codes(outcome: dict) -> dict[str, str | None]:
    return {r["name"]: r["reason"][0] if r["reason"] else None for r in outcome["items"]}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _with_origin(box: Box) -> None:
    _git(box.tmp, "init", "-q", "--bare", str(box.tmp / "origin.git"))
    _git(box.gov, "remote", "add", "origin", str(box.tmp / "origin.git"))
    _commit_all(box.gov, "init")


# ===========================================================================
# 件① 随卡自动收口: 真实结案路径
# ===========================================================================

@pytest.mark.parametrize("path", ["withdraw", "supersede", "conclude", "close"])
def test_item1_every_terminal_path_finishes_runs(qrig, tmp_path, path):
    """撤回 / 撤换 / 顾问复核结案走真实命令; close 走共用入口(完整 close 链见下一条)。卡与审计轮一并收口, 别的卡不动。"""
    from tools.aipos_cli.worktree_cleanup import cleanup_after

    repo, gov, base = qrig["repo"], qrig["gov"], tmp_path / "vr"
    for tid in ("PROJ-T1", "PROJ-T1B", "PROJ-OTHER"):
        _q_card(gov, tid, "pending")
    _q_card(gov, "PROJ-T1R", "completed", extra={"task_mode": "audit", "reviewed_task_id": "PROJ-T1", "completed_at": OLD})
    _commit_all(repo, "publish")
    _q_claim(gov, "PROJ-T1")
    own = _declare(gov, base, "PROJ-T1", ["run-1", "run-2"])
    audit = _declare(gov, base, "PROJ-T1R", ["run-1"], role_class="auditor")
    other = _declare(gov, base, "PROJ-OTHER", ["run-1"])
    _commit_all(repo, "claimed")
    if path == "withdraw":
        rc, out, err = _cli("--workspace-root", str(gov), "queue", "withdraw", "--task-id", "PROJ-T1", "--actor", Q_DRIVER, "--reason", "方向变了")
    elif path == "supersede":
        rc, out, err = _cli("--workspace-root", str(gov), "queue", "supersede", "--task-id", "PROJ-T1", "--by", "PROJ-T1B", "--actor", Q_DRIVER,
                            "--owner-words", "改目标", "--confirm", "--json")
    elif path == "conclude":
        rc, out, err = _cli("--workspace-root", str(gov), "mark-concluded", "--task-id", "PROJ-T1", "--actor", Q_DRIVER, "--conclusion-note", "已核对",
                            "--outcome", "pass")
    else:
        source = gov / "5_tasks" / "queue" / "claimed" / "proj-t1.md"
        source.rename(gov / "5_tasks" / "queue" / "completed" / source.name)
        rc, out, err = 0, cleanup_after(gov, "PROJ-T1", trigger="close", actor=Q_DRIVER)["line"], ""
    assert rc == 0, (out, err)
    assert _open(gov) == {f"{other}/run-1"}, out
    for name in (f"{own}/run-1", f"{own}/run-2", f"{audit}/run-1"):
        run = _run(gov, name)
        assert run["finished_by"] == Q_DRIVER
        assert run["finish_basis"] == {"mode": "auto", "trigger": path, "task_id": "PROJ-T1", "owner_ref": None}
    record = next((gov / "5_tasks" / "records" / "events" / "PROJ-T1").glob("validation_run_finish_*.md"))
    fm, body = require_frontmatter(record)
    _show(f"[件① {path}] {record.name}\n{body}")
    assert fm["trigger"] == path and set(fm["finished"]) == {f"{own}/run-1", f"{own}/run-2", f"{audit}/run-1"} and fm["kept"] == []
    assert str(base) not in record.read_text(encoding="utf-8"), "写了目录路径就会被当成引用, 目录永远不能清"
    assert "随卡收口 3 次" in out
    assert _git(repo, "status", "--porcelain", "--", str(gov / "project.json"), str(record)) == "", "登记与记录已落账"
    assert (base / "PROJ-T1" / "run-1" / "out.log").is_file(), "收口不删文件"


def test_item1_real_loop_close_finishes_card_and_audit_runs(lrig, tmp_path):
    """真实 loop 从认领跑到结案: 卡与派生审计卡的运行都已收口, 登记随该卡落账并已推送。"""
    from tools.aipos_cli.loop_driver import run_loop

    f187._lybra_shape(lrig, tmp_path)
    gov, base = lrig.gov, tmp_path / "vr"
    names = {f"{_declare(gov, base, f187.TASK, ['run-1'])}/run-1", f"{_declare(gov, base, f187.AUDIT, ['run-1'], role_class='auditor')}/run-1"}
    _git(gov, "add", "--", "project.json")
    _git(gov, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "runs")
    _git(gov, "push", "-q", "origin", "HEAD")
    res = run_loop(f187.TASK, gov, actor=f187.DRIVER, policy_id=f187.POLICY, watch=f187._kickoff_watch(lrig, {}), interval=0.05, max_wait=5, max_steps=30)
    assert res.outcome == "completed" and _open(gov) == set()
    assert {_run(gov, n)["finish_basis"]["trigger"] for n in names} == {"close"}
    log = _git(gov, "log", "--format=%s", "--", "project.json").splitlines()
    _show(f"[件① 真实结案] project.json 提交: {log}")
    assert log[0].startswith("chore(governance): 验证运行随卡收口") and _git(gov, "status", "--porcelain", "--", "project.json") == ""
    assert _git(gov, "rev-list", "--count", "@{u}..HEAD") == "0", "自动收口的提交已随该卡落账推送"


def test_item1_runs_before_scratch_auto_clean(qrig, tmp_path, monkeypatch):
    from tools.aipos_cli import worktree_cleanup

    order = []
    monkeypatch.setattr(vf, "auto_finish", lambda *a, **k: order.append("runs") or {"line": ""})
    monkeypatch.setattr(sl, "auto_clean", lambda *a, **k: order.append("scratch") or {"line": ""})
    worktree_cleanup.cleanup_after(qrig["gov"], "PROJ-X", trigger="close", actor="a")
    assert order == ["runs", "scratch"]


def test_item1_finished_run_follows_retention_in_scratch_list(box):
    """收口前清单判「保留(运行未收口)」, 收口后按保留期与内容判定(AIPOS-F340: 过了保留期但只有日志 = 待确认)。"""
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"])
    assert box.codes("DEMO-1/run-1")[0] == "keep" and "run_open" in box.codes("DEMO-1/run-1")[1]
    assert _auto(box.gov, "DEMO-1")["finished"] == ["vr-demo-1/run-1"]
    assert box.codes("DEMO-1/run-1") == ("pending", ["content_kept", "closed"]), box.row("DEMO-1/run-1")


def test_item1_silent_without_open_runs(box):
    box.card("DEMO-1")
    empty = {"line": "", "finished": [], "kept": [], "record": None, "landing": None, "error": None}
    assert _auto(box.gov, "DEMO-1") == empty, "没有 validation_roots 的项目无感"
    _declare(box.gov, box.base, "DEMO-2", ["run-1"])
    before = _sha(box.gov / "project.json")
    assert _auto(box.gov, "DEMO-1") == empty and _sha(box.gov / "project.json") == before, "别的卡的存量不顺带处理"
    assert not list((box.gov / "5_tasks").rglob("validation_run_finish_*"))


def _kept(box: Box, task_id: str = "DEMO-1") -> tuple[str, str]:
    """自动收口一次, 断言没收口且 project.json 未动; 返回 (原因码, 出声行)。"""
    before = _sha(box.gov / "project.json")
    out = _auto(box.gov, task_id)
    _show(f"[件① 保持未收口] {out['line']}")
    assert out["finished"] == [] and out["error"] is None and len(out["kept"]) == 1 and out["kept"][0]["reason"] in out["line"]
    assert _sha(box.gov / "project.json") == before
    fm, _ = require_frontmatter(Path(box.gov / out["record"]))
    assert fm["kept"] == [f"{out['kept'][0]['run']} ({out['kept'][0]['code']})"]
    return out["kept"][0]["code"], out["line"]


def test_item1_keeps_when_card_in_flight_or_unreadable_or_ambiguous(box):
    box.card("DEMO-1", "claimed", None)
    _declare(box.gov, box.base, "DEMO-1", ["run-1"])
    assert _kept(box)[0] == "in_flight"
    box.card("DEMO-1")
    assert _kept(box)[0] == "card_ambiguous", "同一卡号两张卡: 分不清哪张算数"
    (box.gov / "5_tasks" / "queue" / "claimed" / "demo-1.md").write_text("坏卡面", encoding="utf-8")
    assert _kept(box)[0] == "card_unreadable"


def test_item1_keeps_when_process_uses_directory(box):
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"])
    proc = subprocess.Popen(["sleep", "60"], cwd=box.base / "DEMO-1" / "run-1")
    try:
        code, line = _kept(box)
        assert code == "in_use" and str(proc.pid) in line
    finally:
        proc.terminate()
        proc.wait()
    assert _auto(box.gov, "DEMO-1")["finished"] == ["vr-demo-1/run-1"], "进程结束后可收口"


def test_item1_keeps_when_processes_hidden(box, monkeypatch):
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"])
    monkeypatch.setattr(helper, "process_paths", lambda *a, **k: None)
    assert _kept(box)[0] == "processes_hidden"


@pytest.mark.parametrize("trouble, code", [("down", "host_unreachable"), ("fingerprint", "host_unreachable"), ("undeclared", "host_unreachable"),
                                           ("second_machine", "fingerprint_differs")])
def test_item1_keeps_when_remote_host_cannot_be_trusted(box, ssh, monkeypatch, trouble, code):
    """连不上 / 主机现在的指纹与登记不符 / 主机未登记 ssh 别名 / 同名主机后来换了机器(旧声明是另一台)。"""
    box.card("DEMO-1")
    box.card("DEMO-2", "claimed", None)
    _declare(box.gov, box.base, "DEMO-1", ["run-1"], host="fake-mac")
    _declare(box.gov, box.base, "DEMO-2", ["run-1"], host="fake-mac")
    path = box.gov / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    one, two = data["validation_roots"]["declarations"]
    wrong = "hfp1:" + "0" * (len(one["host_fingerprint"]) - 5)
    if trouble == "down":
        monkeypatch.setenv("FAKE_SSH", "down")
    elif trouble == "fingerprint":
        one["host_fingerprint"] = two["host_fingerprint"] = wrong
    elif trouble == "undeclared":
        data["validation_roots"]["hosts"] = {}
    else:
        one["host_fingerprint"], two["declared_at"] = wrong, "2030-06-01T00:00:00Z"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert _kept(box)[0] == code


def test_item1_remote_run_finishes_over_ssh(box, ssh):
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"], host="fake-mac")
    assert _auto(box.gov, "DEMO-1")["finished"] == ["vr-demo-1/run-1"] and "fake-alias" in ssh.read_text()


def test_item1_hanging_host_is_cut_at_the_time_limit(box, monkeypatch):
    """主机连上不回话: 到时限即放弃, 保持未收口, 不留下子进程。"""
    pidfile = box.tmp / "hang.pid"
    _write(box.tmp / "bin" / "ssh", f"#!/bin/sh\necho $$ > '{pidfile}'\nexec sleep 300\n")
    (box.tmp / "bin" / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{box.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}")
    real = vf.declaration()
    monkeypatch.setattr(vf, "declaration", lambda: {**real, "auto_seconds": 2})
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"], host="fake-mac")
    started = time.monotonic()
    code, _line = _kept(box)
    took = time.monotonic() - started
    _show(f"[件① 主机卡住] 时限 2 秒, 实际 {took:.1f} 秒")
    assert code == "host_unreachable" and took < 15
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def _sim_evidence(run_dir: Path, *, deleted: bool) -> dict:
    name = helper.sim_name(str(run_dir))
    listing = lambda *udids: {"udids": list(udids), "entries": {}}  # noqa: E731
    data = {"schema": helper.SIM_EVIDENCE_SCHEMA, "run_dir": str(run_dir), "name": name, "udid": UDID,
            "create": {"exit": 0, "before": listing(), "after": listing(UDID), "device_name": name}}
    if deleted:
        data["delete"] = {"exit": 0, "before": listing(UDID), "after": listing()}
    return data


def test_item1_simulator_needs_deletion_evidence(box):
    box.card("DEMO-1")
    run_dir = box.base / "DEMO-1" / "run-1"
    sim = {**{k: None for k in vr.entry_key_table()["simulator"]}, "udid": UDID, "name": helper.sim_name(str(run_dir)), "bound_at": OLD, "bound_by": "a"}
    _declare(box.gov, box.base, "DEMO-1", ["run-1"], simulator=sim)
    assert _kept(box)[0] == "simulator"
    evidence = run_dir / vr.ios_simulator_declaration()["evidence_file"]
    _write(evidence, json.dumps(_sim_evidence(run_dir, deleted=False)))
    assert _kept(box)[0] == "simulator", "有证据但没删除"
    _write(evidence, json.dumps(_sim_evidence(run_dir, deleted=True)))
    out = _auto(box.gov, "DEMO-1")
    assert out["finished"] == ["vr-demo-1/run-1"], out
    assert _run(box.gov, "vr-demo-1/run-1")["simulator"]["evidence_sha256"] == _sha(evidence)


@pytest.mark.parametrize("failure", ["write", "lock", "record", "declaration"])
def test_item1_failure_never_blocks_withdraw(qrig, tmp_path, monkeypatch, failure):
    """收口写不进 / 等不到锁 / 记录写不成 / 声明读不出: 撤回照常完成, 出声一句。"""
    repo, gov = qrig["repo"], qrig["gov"]
    _q_card(gov, "PROJ-F1", "pending")
    decl_id = _declare(gov, tmp_path / "vr", "PROJ-F1", ["run-1"])
    _commit_all(repo, "publish")
    boom = lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘写不进"))  # noqa: E731
    holder = None
    if failure == "write":
        monkeypatch.setattr(vr, "finish_runs", boom)
    elif failure == "record":
        monkeypatch.setattr(vf, "_write_record", boom)
    elif failure == "declaration":
        monkeypatch.setattr(vf, "declaration", boom)
    else:
        real = vf.declaration()
        monkeypatch.setattr(vf, "declaration", lambda: {**real, "lock_seconds": 1})
        holder = open(gov / "project.json", "r+", encoding="utf-8")
        import fcntl

        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        rc, out, err = _cli("--workspace-root", str(gov), "queue", "withdraw", "--task-id", "PROJ-F1", "--actor", Q_DRIVER, "--reason", "方向变了")
    finally:
        if holder:
            holder.close()
    data = json.loads(out[:out.rindex("}") + 1])["data"]["worktree_cleanup"]["validation_runs"]
    _show(f"[件① 失败不挡 {failure}] rc={rc} {data['line']}")
    assert rc == 0 and (gov / "5_tasks" / "queue" / "withdrawn" / "proj-f1.md").is_file(), (out, err)
    assert data["error"] and "不影响本次结案" in data["line"]
    assert _open(gov) == (set() if failure == "record" else {f"{decl_id}/run-1"})
    if failure == "record":
        assert _git(repo, "status", "--porcelain", "--", str(gov / "project.json")) == "", "记录写不成, 已改的登记仍落账"


def test_item1_undeclared_trigger_and_reopened_card(box):
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"])
    assert _auto(box.gov, "DEMO-1", trigger="undeclared")["error"] and _open(box.gov)
    assert _auto(box.gov, "DEMO-1")["finished"]
    closed = _run(box.gov, "vr-demo-1/run-1")
    (box.gov / "5_tasks" / "queue" / "completed" / "demo-1.md").unlink()
    box.card("DEMO-1", "claimed", None)
    _declare(box.gov, box.base, "DEMO-1B", ["run-1"])
    assert _run(box.gov, "vr-demo-1/run-1") == closed, "重开后旧运行不复活"


def test_run_finish_basis_shape_is_checked(box):
    box.card("DEMO-1")
    _declare(box.gov, box.base, "DEMO-1", ["run-1"], finish_basis={"mode": "auto", "trigger": None, "task_id": None, "owner_ref": None})
    with pytest.raises(vr.ValidationRootError, match="finish_basis"):
        vr.project_validation_roots(box.gov)


# ===========================================================================
# 件② 批量收口
# ===========================================================================

def _stock(box: Box) -> None:
    """可收口 2(DEMO-1)+ 在途 1(DEMO-2)+ 查不到卡 1(GONE-9)+ 另一主机 1(DEMO-3)。"""
    box.card("DEMO-1")
    box.card("DEMO-2", "claimed", None)
    box.card("DEMO-3", "withdrawn")
    for tid, runs in (("DEMO-1", ["run-1", "run-2"]), ("DEMO-2", ["run-1"]), ("GONE-9", ["run-1"])):
        _declare(box.gov, box.base, tid, runs)
    _declare(box.gov, box.base, "DEMO-3", ["run-1"], host="fake-mac")


def test_item2_preview_confirm_single_commit(box, ssh):
    """全链(真实命令): 预演零写入 → 用给出的命令确认 → 一次写入、一次提交; 首屏先给次数。"""
    _stock(box)
    _with_origin(box)
    project, head = box.gov / "project.json", _git(box.gov, "rev-parse", "HEAD")
    before = (_sha(project), project.stat().st_mtime_ns, _git(box.gov, "status", "--porcelain"))
    argv = ["project", "validation-root", "run-finish", "--batch", "--workspace-root", str(box.gov), "--actor", "advisor.x", "--host", vr.local_host_label()]
    rc, out, err = _cli(*argv)
    _show(f"---- 件② 批量预演 exit {rc} ----\n{out}{err}")
    assert rc == 0 and before == (_sha(project), project.stat().st_mtime_ns, _git(box.gov, "status", "--porcelain")), "预演零写入"
    assert not ssh.exists(), "只选本机时不联系其他主机"
    assert "未收口的验证运行 4 次, 可收口 2 次, 不可收口 2 次" in "\n".join(out.splitlines()[:4])
    assert "不在本次范围内的未收口运行还有 1 次(fake-mac 1)" in out and "队列里查不到卡 GONE-9" in out and "卡 DEMO-2 还没结束(claimed)" in out
    digest = re.search(r"--digest (\S+)", out).group(1)
    rc, out, err = _cli(*argv, "--confirm", "--digest", digest)
    _show(f"---- 件② 批量确认 exit {rc} ----\n{out}{err}")
    assert rc == 0 and "已收口 2 次, 跳过 0 次" in out, err
    assert _git(box.gov, "rev-list", "--count", f"{head}..HEAD") == "1" and _head_files(box.gov) == {"project.json"}
    assert _open(box.gov) == {"vr-demo-2/run-1", "vr-gone-9/run-1", "vr-demo-3/run-1"}
    run = _run(box.gov, "vr-demo-1/run-1")
    assert run["finished_by"] == "advisor.x" and run["finish_basis"] == {"mode": "batch", "trigger": None, "task_id": None, "owner_ref": None}
    rc, out, err = _cli(*argv, "--confirm", "--digest", digest)
    assert rc == 0 and out.count("已由 advisor.x 于") == 2 and _git(box.gov, "rev-list", "--count", f"{head}..HEAD") == "1", (out, err)


def test_item2_filters_json_and_all_hosts(box, ssh):
    _stock(box)
    assert _codes(_plan(box.gov)) == {"vr-demo-1/run-1": None, "vr-demo-1/run-2": None, "vr-demo-2/run-1": "in_flight",
                                      "vr-gone-9/run-1": "card_unknown", "vr-demo-3/run-1": None}
    assert set(_codes(_plan(box.gov, tasks=["demo-*"]))) == {"vr-demo-1/run-1", "vr-demo-1/run-2", "vr-demo-2/run-1", "vr-demo-3/run-1"}
    assert set(_codes(_plan(box.gov, tasks=["GONE-9"], hosts=["FAKE-MAC"]))) == set()
    rc, out, _err = _cli("project", "validation-root", "run-finish", "--batch", "--workspace-root", str(box.gov), "--actor", "a", "--task-id", "DEMO-1",
                         "--json")
    view = json.loads(out)
    assert rc == 0 and (view["total"], view["finishable"], view["written"]) == (2, 2, False) and view["outside"] == {vr.local_host_label(): 2, "fake-mac": 1}


def test_item2_changes_after_preview_are_skipped(box):
    """预演后: 一条被人工收口, 一条有进程进来, 一条的卡重开 —— 各自跳过并说明, 其余照常。"""
    for n in range(1, 5):
        box.card(f"DEMO-{n}")
        _declare(box.gov, box.base, f"DEMO-{n}", ["run-1"])
    digest = _plan(box.gov)["digest"]
    vr.apply_validation_root_change(box.gov, "run-finish", dry_run=False, actor="someone", decl_id="vr-demo-1", run_id="run-1")
    (box.gov / "5_tasks" / "queue" / "completed" / "demo-3.md").unlink()
    box.card("DEMO-3", "claimed", None)
    proc = subprocess.Popen(["sleep", "60"], cwd=box.base / "DEMO-2" / "run-1")
    try:
        done = _confirm(box.gov, digest)
    finally:
        proc.terminate()
        proc.wait()
    got = {r["name"]: r["reason"][0] for r in done["skipped"]}
    _show(f"[件② 跳过] {[vf.reason_text(r) for r in done['skipped']]}")
    assert got == {"vr-demo-1/run-1": "already_finished", "vr-demo-2/run-1": "in_use", "vr-demo-3/run-1": "in_flight"}
    assert [r["name"] for r in done["finished"]] == ["vr-demo-4/run-1"] and _run(box.gov, "vr-demo-1/run-1")["finished_by"] == "someone"
    assert "finish_basis" not in _run(box.gov, "vr-demo-1/run-1"), "逐项人工收口形不变"


def test_item2_digest_must_match(box):
    _stock(box)
    digest = _plan(box.gov, tasks=["DEMO-1"])["digest"]
    before = _sha(box.gov / "project.json")
    for value, kw, code in ((None, {}, "digest_required"), (digest, {}, "digest_mismatch"), (digest[:-4] + "AAAA", {"tasks": ["DEMO-1"]}, "digest_mismatch"),
                            ("nonsense", {"tasks": ["DEMO-1"]}, "digest_mismatch")):
        with pytest.raises(vf.FinishRefused) as exc:
            _confirm(box.gov, value, **kw)
        assert exc.value.code == code
    assert _sha(box.gov / "project.json") == before


def test_item2_unknown_card_needs_pick_and_owner_basis(box):
    _stock(box)
    pick = ["vr-gone-9/run-1"]
    for kw, code in (({"picks": pick}, "owner_ref_required"), ({"owner_ref": "Owner 原话"}, "owner_ref_needs_pick"),
                     ({"picks": ["vr-demo-2/run-1"], "owner_ref": "Owner 原话"}, "pick_protected"), ({"picks": ["vr-x/run-1"]}, "pick_not_found")):
        with pytest.raises(vf.FinishRefused) as exc:
            _plan(box.gov, **kw)
        assert exc.value.code == code
    proc = subprocess.Popen(["sleep", "60"], cwd=box.base / "GONE-9" / "run-1")
    try:
        with pytest.raises(vf.FinishRefused) as exc:
            _plan(box.gov, picks=pick, owner_ref="Owner 原话")
        assert exc.value.code == "pick_protected", "有 Owner 依据也不绕过进程检查"
    finally:
        proc.terminate()
        proc.wait()
    digest = _plan(box.gov, picks=pick, owner_ref="Owner 原话")["digest"]
    with pytest.raises(vf.FinishRefused):
        _confirm(box.gov, digest, picks=pick, owner_ref="换了依据")
    done = _confirm(box.gov, digest, picks=pick, owner_ref="Owner 原话")
    assert [r["name"] for r in done["finished"]] == pick and _run(box.gov, pick[0])["finish_basis"]["owner_ref"] == "Owner 原话"


def test_item2_cli_usage_and_refusal_exit_codes(box):
    from tools.aipos_cli.verb_contract import declared_exit_code

    _stock(box)
    common = ["project", "validation-root", "run-finish", "--workspace-root", str(box.gov), "--actor", "a"]
    usage, refused = (declared_exit_code("lybra_project_validation_root", k) for k in ("usage", "refused"))
    before = _sha(box.gov / "project.json")
    for argv, code in ((["--id", "vr-demo-1"], usage), ([], usage), (["--batch", "--id", "x"], usage), (["--id", "x", "--run-id", "y", "--host", "h"], usage),
                       (["--batch", "--confirm"], refused), (["--batch", "--confirm", "--digest", "bad"], refused)):
        rc, _out, err = _cli(*common, *argv)
        assert rc == code and "project.json 未改动" in err, (argv, rc, err)
    assert _sha(box.gov / "project.json") == before
    rc, out, err = _cli(*common, "--id", "vr-demo-2", "--run-id", "run-1", "--confirm")  # 原有逐项用法: 不看卡状态, 行为不变
    assert _run(box.gov, "vr-demo-2/run-1")["finished_at"] and "finish_basis" not in _run(box.gov, "vr-demo-2/run-1"), err


# --- 并发 ---------------------------------------------------------------------

def test_item2_concurrent_writers_lose_nothing(box):
    """两位顾问各自批量收口自己的卡, 同时另有人逐项收口与改别的键: 全部生效。"""
    for n in range(1, 9):
        box.card(f"A-{n}")
        box.card(f"B-{n}")
        _declare(box.gov, box.base, f"A-{n}", ["run-1"])
        _declare(box.gov, box.base, f"B-{n}", ["run-1", "run-2"])
    digests = {who: _plan(box.gov, tasks=[f"{who}-*"])["digest"] for who in "AB"}
    errors: list[BaseException] = []

    def work(fn) -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - 线程里的失败带回主线程断言
            errors.append(exc)

    def bump(n: int) -> None:
        wc.update_project_json(box.gov, lambda data: data.setdefault("notes", {}).update({str(n): n}))

    threads = [threading.Thread(target=work, args=(lambda w=who: _confirm(box.gov, digests[w], tasks=[f"{w}-*"]),)) for who in "AB"]
    threads += [threading.Thread(target=work, args=(lambda i=n: bump(i),)) for n in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and _open(box.gov) == set()
    assert json.loads((box.gov / "project.json").read_text(encoding="utf-8"))["notes"] == {str(n): n for n in range(20)}


def test_item2_reader_waits_out_a_half_written_file(box):
    """读到别人正在原地改写的半截: 等写者放锁再读; 文件真坏了照旧报错。"""
    path = box.gov / "project.json"
    good = path.read_text(encoding="utf-8")
    with open(path, "r+", encoding="utf-8") as handle, wc.exclusive_flock(handle):
        handle.truncate(5)
        got: list = []
        reader = threading.Thread(target=lambda: got.append(wc.read_project_json(box.gov)))
        reader.start()
        time.sleep(0.3)
        assert got == []
        handle.write(good)
        handle.flush()
    reader.join()
    assert got == [json.loads(good)]
    path.write_text("{坏", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid Lybra workspace config JSON"):
        wc.read_project_json(box.gov)


def test_item2_entry_changed_between_read_and_lock(box, monkeypatch):
    """读出之后、拿到锁之前别人改了同一条声明: 批量只跳过那一条; 逐项命令拒绝并保住对方的写入。"""
    for n in (1, 2):
        box.card(f"DEMO-{n}")
        _declare(box.gov, box.base, f"DEMO-{n}", ["run-1", "run-2"])
    real = wc.update_project_json

    def race(root, mutate, **kw):
        monkeypatch.setattr(wc, "update_project_json", real)
        vr.apply_validation_root_change(box.gov, "run-finish", dry_run=False, actor="other", decl_id="vr-demo-1", run_id="run-1")
        return real(root, mutate, **kw)

    digest = _plan(box.gov)["digest"]
    monkeypatch.setattr(wc, "update_project_json", race)
    done = _confirm(box.gov, digest)
    assert {r["name"] for r in done["finished"]} == {"vr-demo-1/run-2", "vr-demo-2/run-1", "vr-demo-2/run-2"}
    assert [(r["name"], r["reason"][0]) for r in done["skipped"]] == [("vr-demo-1/run-1", "already_finished")]
    assert _run(box.gov, "vr-demo-1/run-1")["finished_by"] == "other"

    box.card("DEMO-3")
    _declare(box.gov, box.base, "DEMO-3", ["run-1", "run-2"])

    def race_single(root, mutate, **kw):
        monkeypatch.setattr(wc, "update_project_json", real)
        vr.apply_validation_root_change(box.gov, "run-finish", dry_run=False, actor="other", decl_id="vr-demo-3", run_id="run-1")
        return real(root, mutate, **kw)

    monkeypatch.setattr(wc, "update_project_json", race_single)
    with pytest.raises(vr.ValidationRootError, match="VR_STATE_CONFLICT"):
        vr.apply_validation_root_change(box.gov, "run-finish", dry_run=False, actor="me", decl_id="vr-demo-3", run_id="run-2")
    assert _run(box.gov, "vr-demo-3/run-1")["finished_by"] == "other" and _open(box.gov) == {"vr-demo-3/run-2"}


# ===========================================================================
# 件③ 点名只扫点到的目录
# ===========================================================================

def _mixed(box: Box) -> None:
    for n in range(1, 6):
        box.card(f"DEMO-{n}")
    box.card("DEMO-6", "claimed", None)
    for name in ("demo-1", "demo-2", "demo-3", "demo-4", "demo-5", "demo-6", "demo-1-old", "scrap"):
        box.draft(name)
    _write(box.gov / "a.md", f"整目录 {box.drafts}/demo-2 , 单个文件 {box.drafts}/demo-3/run.log , 通配 {box.drafts}/demo-1-*\n")
    _git(box.drafts / "demo-4", "init", "-q")


def test_item3_named_verdict_equals_full_scan(box):
    _mixed(box)
    proc = subprocess.Popen(["sleep", "60"], cwd=box.drafts / "demo-5")
    try:
        full = {r["path"]: r for r in box.list()["items"]}
        scope = sl.resolve_scope(box.gov)
        for path, row in full.items():
            one = sl.assess(box.gov, now=NOW, scope=scope, only_keys=sl._named_keys(scope, [path]))
            assert [r["path"] for r in one["items"]] == [path]
            got = one["items"][0]
            assert {k: got[k] for k in ("verdict", "reasons", "keep_files", "key")} == {k: row[k] for k in ("verdict", "reasons", "keep_files", "key")}, path
            if row["verdict"] == "clearable":
                assert box.plan(paths=[path])["items"][0]["keep_files"] == row["keep_files"]
            elif row["verdict"] == "keep":
                with pytest.raises(sl.ScratchRefused) as exc:
                    box.plan(paths=[path])
                assert exc.value.code == "path_protected"
        assert {r["verdict"] for r in full.values()} == {"clearable", "pending", "keep"}
    finally:
        proc.terminate()
        proc.wait()


def test_item3_unnamed_directories_are_not_walked(box, monkeypatch):
    _mixed(box)
    walked: list[str] = []
    real = helper._scratch_item
    monkeypatch.setattr(helper, "_scratch_item", lambda fd, name, *a: walked.append(name) or real(fd, name, *a))
    target = str(box.drafts / "demo-1")
    digest = box.plan(paths=[target])["digest"]
    assert set(walked) == {"demo-1"}, walked
    result = box.confirm(digest, paths=[target])
    assert result["done"] and not Path(target).exists() and (box.drafts / "demo-3").is_dir() and set(walked) == {"demo-1"}


def test_texts_english_has_no_chinese_and_codes_are_declared():
    from tools.aipos_cli.i18n import has_cjk

    decl = sl._verb_declaration(vf.VERB)["texts"]
    assert not has_cjk(json.dumps(decl["en"], ensure_ascii=False))

    def keys(node, at="") -> set[str]:
        return {at} if not isinstance(node, dict) else {k for name, value in node.items() for k in keys(value, f"{at}.{name}")}

    assert keys(decl["zh"]) == keys(decl["en"]) and set(decl["zh"]["reasons"]) == set(decl["zh"]["labels"])
    source = Path(vf.__file__).read_text(encoding="utf-8") + (REPO_ROOT / "tools" / "aipos_cli" / "aipos_cli.py").read_text(encoding="utf-8")
    assert set(re.findall(r'FinishRefused\("([a-z_]+)"', source)) | {"owner_ref_required", "pick_protected"} == set(decl["zh"]["refusals"])
