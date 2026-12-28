"""AIPOS-F348: one silent command inside a session is named and can be ended alone (run-long is exempt), and a continued session on another
machine survives a dropped ssh link. Same rig as test_aipos_f348_continued_session_lifecycle.py plus the fake ssh of F110."""
from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f95_harness_launch as f95  # noqa: E402
import test_aipos_f110_remote_launch as f110  # noqa: E402
import test_aipos_f298_session_continue as f298  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import EXEC  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401
from test_aipos_f95_harness_launch import lrig  # noqa: E402,F401
from test_aipos_f348_continued_session_lifecycle import (  # noqa: E402,F401
    ALIVE, TASK, _alive, _continue, _ended, _inspect, _loop, _records, _stopped_session, _wait_for, scene,
)
from tools.aipos_cli import harness_launch as hl  # noqa: E402
from tools.aipos_cli import loop_driver  # noqa: E402
from tools.aipos_cli import loop_run_record as lrr  # noqa: E402
from tools.aipos_cli import session_control as sc  # noqa: E402
from tools.aipos_cli import stuck_command as stuck  # noqa: E402
from tools.aipos_cli.loop_driver import load_loop_contract  # noqa: E402
from tools.aipos_cli.verb_contract import declared_exit_code  # noqa: E402


# ---------------------------------------------------------------------------
# R4 one silent command
# ---------------------------------------------------------------------------

def _stuck_child(meta: dict) -> dict:
    return stuck.find(meta["launches"][-1], stuck.stuck_declaration())


def _cli(argv: list[str]) -> tuple[int, str, str]:
    return f298._cli(argv)


def test_only_the_silent_command_is_ended_and_the_session_goes_on(scene, monkeypatch):  # noqa: F811
    _stopped_session(scene, monkeypatch)
    monkeypatch.setenv("FAKE_COMMAND", "sleep 300; true")
    res = _continue(scene, monkeypatch, "slow_stuck", wait=1.0, slow=4.0)
    pid = res["pid"]
    found = _wait_for(lambda: (f := _stuck_child(_records(scene.gov, continued=True)[-1]))["found"] and f, what="the command")
    assert "sleep 300" in found["command"] and pid not in found["pids"] and found["tool"] == "bash"
    argv = ["loop", "stop", "--task-id", TASK, "--command-only", "--workspace-root", str(scene.gov)]
    rc, out, _ = _cli([*argv, "--dry-run"])
    assert rc == 0 and "sleep 300" in out and _alive(found["pid"])
    rc, out, err = _cli(argv)
    assert rc == declared_exit_code("lybra_loop_stop", "stopped"), (out, err)
    meta = _wait_for(lambda: _ended(scene.gov), what="the session to carry on and finish")
    assert meta["launches"][0]["pid"] == pid and meta["launches"][0]["returncode"] == 0 and meta["continuation"]["report_ready"]
    for path in (Path(meta["_path"]) if meta.get("_path") else Path(res["session_run"]["record"]), Path(meta["log_path"])):
        text = path.read_text(encoding="utf-8")
        assert "secret-argument" not in text and "sleep 300" not in text  # records keep program names only
    rc, out, _ = _cli(argv)
    assert rc == declared_exit_code("lybra_loop_stop", "no_live_run")


def test_run_long_inside_a_session_is_neither_reported_nor_ended(scene, monkeypatch):  # noqa: F811
    _stopped_session(scene, monkeypatch)
    monkeypatch.setenv("FAKE_COMMAND", "sh -c 'sleep 6; true' lybra run-long wait --name suite")
    res = _continue(scene, monkeypatch, "slow_stuck", wait=1.0, slow=3.0)
    found = _wait_for(lambda: (f := _stuck_child(_records(scene.gov, continued=True)[-1]))["exempt"] and f, what="the run-long")
    assert not found["found"]
    rc, out, _ = _cli(["loop", "stop", "--task-id", TASK, "--command-only", "--workspace-root", str(scene.gov)])
    assert rc == declared_exit_code("lybra_loop_stop", "no_live_run") and "run-long" in out and _alive(res["pid"])
    assert _wait_for(lambda: _ended(scene.gov), what="the session to finish")["launches"][0]["returncode"] == 0


def test_loop_names_the_silent_command_then_ends_only_it_at_the_limit(scene, monkeypatch):  # noqa: F811
    """The loop's own launch: a notice naming the command, and at the limit the command goes, not the whole session."""
    f90._card(scene.gov, TASK, "pending", harness="pi")
    init_governance_repo(scene.gov)
    monkeypatch.setenv("FAKE_EXEC_MODE", "slow_stuck")
    monkeypatch.setenv("FAKE_SLOW_SECONDS", "4")
    monkeypatch.setenv("FAKE_COMMAND", "sleep 300; true")
    quick = {**stuck.stuck_declaration(), "notice_after_seconds": 1, "recheck_seconds": 0.5}
    monkeypatch.setattr(stuck, "stuck_declaration", lambda contract=None: quick)
    limits = loop_driver.wait_limits_declaration(load_loop_contract())
    monkeypatch.setattr(loop_driver, "wait_limits_declaration", lambda c: {**limits, "extension": {**limits["extension"], "activity_window_seconds": 0.5}})
    res, text = _loop(scene, max_wait=9)
    assert res.outcome == "completed", text
    assert "秒没有输出(工具 bash" in text and "只结束这条命令, 会话接着干" in text and "sleep 300" in text, text
    launches = [x for x in _records(scene.gov)[0]["launches"] if x["card"] == TASK]
    assert len(launches) == 1 and launches[0]["outcome"] == "artifact_ready" and launches[0]["commands_ended"][0]["by"] == "loop", launches
    assert "sleep 300" not in json.dumps(launches)


def test_find_spares_the_sessions_own_helpers_and_the_cap_holds():
    decl = stuck.stuck_declaration()
    now = lrr._parse_iso("2026-12-28T00:20:00Z")
    launch = {"pid": 10, "activity": {"open_tool": {"name": "bash", "since": "2026-12-28T00:10:00Z"}, "last_event_at": "2026-12-28T00:10:00Z"}}
    table = [{"pid": 10, "ppid": 1, "age": 1200, "command": "pi"}, {"pid": 11, "ppid": 10, "age": 1199, "command": "helper"},
             {"pid": 12, "ppid": 10, "age": 600, "command": "bash -c find /"}, {"pid": 13, "ppid": 12, "age": 600, "command": "find /"}]
    found = stuck.find(launch, decl, now=now, table=table)
    assert found["pid"] == 12 and found["pids"] == [12, 13] and found["programs"] == "bash > find" and found["silent_seconds"] == 600
    assert not stuck.find(launch, decl, now=now, table=table[:2])["found"]
    assert not stuck.find({**launch, "activity": {}}, decl, now=now, table=table)["found"]
    assert stuck.end_stuck(launch, decl, already_ended=decl["end_max_per_launch"]) is None


# ---------------------------------------------------------------------------
# another machine
# ---------------------------------------------------------------------------

@pytest.fixture
def remote_scene(scene, monkeypatch):  # noqa: F811
    f110._remote_rig(scene, monkeypatch)
    f110._declare_material(scene.gov)
    f95._land(scene.gov, EXEC, "executor", scene.remote_ws, host=f110.REMOTE_HOST)
    monkeypatch.setenv("TMPDIR", str(scene.home / "remote-tmp"))
    (scene.home / "remote-tmp").mkdir()
    yield scene


@pytest.mark.parametrize("cut", [False, True])
def test_session_on_another_machine_survives_a_dropped_link(remote_scene, monkeypatch, cut):
    r = remote_scene
    _stopped_session(r, monkeypatch)
    res = _continue(r, monkeypatch, "slow_work", wait=2.0, slow=6.0)
    assert res["ok"] and res["delivery_status"] == "delivered_active", res
    meta = _records(r.gov, continued=True)[-1]
    launch = meta["launches"][0]
    group = launch["remote_pgid"]
    assert launch["transport"] == "remote" and launch["host"] == f110.REMOTE_HOST and group
    assert _inspect(r)["state"] in ALIVE
    assert _continue(r, monkeypatch, "slow_work", request="req-other")["ok"] is False
    if cut:
        os.kill(int(launch["pid"]), signal.SIGKILL)  # the ssh process on this side is gone
        assert f95._group_alive(group)
    done, text = _loop(r)
    assert done.outcome == "completed", text
    meta = _ended(r.gov)
    assert meta["launches"][0]["returncode"] == 0 and meta["continuation"]["report_ready"] is True, meta
    assert not f95._group_alive(group) and not list((r.home / "remote-tmp").glob("lybra-continue-*"))
    assert ("following process group" in Path(meta["log_path"]).read_text(encoding="utf-8")) is cut


def test_silent_command_on_another_machine_is_ended_there(remote_scene, monkeypatch):
    r = remote_scene
    _stopped_session(r, monkeypatch)
    monkeypatch.setenv("FAKE_COMMAND", "sleep 300; true")
    _continue(r, monkeypatch, "slow_stuck", wait=1.0, slow=4.0)
    found = _wait_for(lambda: (f := _stuck_child(_records(r.gov, continued=True)[-1]))["found"] and f, what="the command")
    assert "sleep 300" in found["command"]
    rc, out, err = _cli(["loop", "stop", "--task-id", TASK, "--command-only", "--workspace-root", str(r.gov)])
    assert rc == 0, (out, err)
    meta = _wait_for(lambda: _ended(r.gov), what="the session to finish")
    assert meta["launches"][0]["returncode"] == 0 and meta["continuation"]["report_ready"]


# ---------------------------------------------------------------------------
# declarations
# ---------------------------------------------------------------------------

def test_declared_texts_are_complete_in_both_languages_and_kickoff_has_one_search_line():
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = stuck.stuck_declaration()
    zh, en = stuck.stuck_texts(decl, "zh"), stuck.stuck_texts(decl, "en")
    assert set(zh) == set(en) and set(zh["why"]) == set(en["why"])
    assert not f298.CJK_RE.search(json.dumps(en, ensure_ascii=False))
    assert set(sc.continue_texts("zh")) == set(sc.continue_texts("en"))
    broken = {**load_loop_contract(), "stuck_command": {k: v for k, v in decl.items() if k != "recheck_seconds"}}
    with pytest.raises(SchemaLoadError):
        stuck.stuck_declaration(broken)
    kickoff = load_schema("verbs")["verbs"]["lybra_kickoff"]
    assert all(kickoff["layout"][role].count("search_bounds") == 1 for role in ("executor", "auditor", "station"))
    assert "无界搜索" in kickoff["texts"]["search_bounds"]


def test_process_table_reads_elapsed_time():
    assert [hl._etime_seconds(t) for t in ("00:07", "02:03:04", "3-00:00:01", "x", "-")] == [7, 7384, 259201, None, None]
    table, why = hl.process_table()
    assert why == "" and any(row["pid"] == os.getpid() for row in table)
