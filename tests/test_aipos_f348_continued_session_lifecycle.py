"""AIPOS-F348: a continued session (`lybra session continue`) runs to its own end, its state is reported as it really is, the loop recognises
it and collects its report. Silent commands and other machines: test_aipos_f348_silent_command_and_remote.py (same rig).

Rig: the F90 / F95 / F171B launch rig (temporary governance root + fake gate + temporary workstations) with the fake `pi` (tests/fake_pi.py).
No real pi, no real session, no real host; every process is started by the test.
"""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f95_harness_launch as f95  # noqa: E402
import test_aipos_f171b_loop_single_instance_resume as f171b  # noqa: E402
import test_aipos_f298_session_continue as f298  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import DRIVER  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401
from test_aipos_f95_harness_launch import lrig  # noqa: E402,F401
from tools.aipos_cli import loop_driver  # noqa: E402
from tools.aipos_cli import loop_run_record as lrr  # noqa: E402
from tools.aipos_cli import session_control as sc  # noqa: E402
from tools.aipos_cli.loop_driver import load_loop_contract, run_loop  # noqa: E402

TASK, AUDIT = f95.TASK, f95.AUDIT
ALIVE = ("running", "waiting_model")  # the fake session writes no transcript while it works
POLICY = "pol_probe_continue_1"  # names the driver instance: continuing a session needs that, launching by role does not


def _records(gov: Path, *, continued: bool | None = None) -> list[dict]:
    return [m for m in f171b._records(gov) if continued is None or lrr.is_continuation(m) is continued]


def _wait_for(check, seconds: float = 30, what: str = "condition") -> object:
    """Bounded wait of the test itself."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _alive(pid: int) -> bool:
    return lrr.process_alive(pid, lrr.process_fingerprint(pid)) if lrr.process_fingerprint(pid) else False


def _ended(gov: Path) -> dict | None:
    last = _records(gov, continued=True)[-1:]
    return last[0] if last and last[0]["status"] == "ended" else None


@pytest.fixture
def scene(lrig, monkeypatch):  # noqa: F811
    """The card was launched by the loop and its session stopped without a report: ready to be continued."""
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    f171b._launch_rig(lrig, monkeypatch)
    (lrig.gov / "5_tasks" / "policies" / f"{POLICY}.md").write_text(build_autonomy_policy_markdown(
        policy_id=POLICY, agent_or_role=DRIVER, active_from="2026-01-01T00:00:00Z", expires_at="2999-01-01T00:00:00Z", max_tasks=20,
        owner_approval_ref="fixture-envelope-continue", task_selector_task_mode="code", launch_harnesses=["pi"]), encoding="utf-8")
    yield lrig
    for meta in _records(lrig.gov, continued=True):  # only processes these tests started (recorded with their start fingerprint)
        if meta["status"] != "ended":
            for item in [*(meta.get("launches") or []), meta]:
                if lrr.process_alive(item.get("pid"), item.get("process_fingerprint")):
                    os.kill(int(item["pid"]), signal.SIGKILL)


def _write_transcript(sid: str) -> None:
    sessions = Path(os.environ["HOME"]) / ".pi" / "agent" / "sessions" / "--fixture--"
    sessions.mkdir(parents=True, exist_ok=True)
    f298._write_session_jsonl(sessions, sid, [{"type": "session", "id": sid}, {"type": "message", "message": {
        "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "let me poll"}]}}])


def _stopped_session(r, monkeypatch) -> str:
    f90._card(r.gov, TASK, "pending", harness="pi")
    init_governance_repo(r.gov)
    data = json.loads((r.gov / "project.json").read_text(encoding="utf-8"))
    data["launch_resume_max"] = 0
    (r.gov / "project.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_EXEC_MODE", "stop")
    res, text = f171b._run(r)
    assert res.reason == "launch_early_exit", text
    sid = _records(r.gov)[-1]["launches"][-1]["session_id"]
    _write_transcript(sid)
    return sid


def _continue(r, monkeypatch, mode: str, *, wait: float = 1.0, slow: float = 4.0, request: str = "req-f348", **kw) -> dict:
    monkeypatch.setenv("FAKE_EXEC_MODE", mode)
    monkeypatch.setenv("FAKE_SLOW_SECONDS", str(slow))
    return sc.continue_session(r.gov, TASK, message="Carry on and write the report", actor=DRIVER, envelope=POLICY, confirm=True,
                               wait_seconds=wait, request_id=request, **kw)


def _inspect(r) -> dict:
    return sc.inspect_session(r.gov, TASK)


def _loop(r, **kw):
    out = io.StringIO()
    res = run_loop(TASK, r.gov, actor=DRIVER, policy_id=f95.POLICY_LAUNCH, out=out, interval=0.05, max_wait=kw.pop("max_wait", 60),
                   max_steps=kw.pop("max_steps", 30), **kw)
    return res, out.getvalue()


# ---------------------------------------------------------------------------
# R1 the session outlives the command
# ---------------------------------------------------------------------------

def test_session_outlives_the_wait_and_every_view_follows_the_process(scene, monkeypatch):
    sid = _stopped_session(scene, monkeypatch)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    began = time.monotonic()
    res = _continue(scene, monkeypatch, "slow_work", wait=1.0, slow=5.0)
    assert time.monotonic() - began < 5.0, "the command returns after its own wait, not after the session"
    assert res["ok"] and res["delivery_status"] == "delivered_active" and res["session_run"]["live"], (res["reason"], res)
    pid = res["pid"]
    assert _alive(pid)
    assert (scene.log / f"{TASK}.pythonpath").read_text() == "(unset)", "the supervisor's own import path must not reach the session"
    now = _inspect(scene)
    assert now["state"] in ALIVE and not now["can_continue"] and now["evidence"]["pid"] == pid, now
    status = lrr.loop_status(scene.gov, TASK)
    assert status["runs"][-1]["session_continuation"]["live"] and status["next_action"]["action"] == "continue_wait"
    assert "lybra loop --task-id" in status["next_action"]["hint"]

    meta = _wait_for(lambda: _ended(scene.gov), what="the session to end by itself")
    launch, info = meta["launches"][0], meta["continuation"]
    assert launch["returncode"] == 0 and launch["outcome"] == "artifact_ready" and not launch["termination"], launch
    assert info["report_ready"] is True and info["exited_at"] and meta["end_reason"] == "session_continue_done", meta
    assert Path(info["receipt"]).is_file() and not _alive(pid)
    assert (scene.gov / "task_cards" / TASK / "RETURN.md").is_file()
    log = Path(meta["log_path"]).read_text(encoding="utf-8")
    assert f"[launch] pi {TASK} pid={pid}" in log and "第二行不应上屏" not in log and "先读卡面" not in log
    after = _inspect(scene)
    assert after["evidence"]["process_alive"] is False and after["evidence"]["exited_at"] and after["evidence"]["run_log"] == meta["log_path"]
    assert after["state"] == "completed" and after["evidence"]["returncode"] == 0
    # the receipt is immutable and stays what it was; asking again reports what became of the session
    receipt = Path(res["receipt_path"]).read_text(encoding="utf-8")
    again = _continue(scene, monkeypatch, "slow_work")
    assert again["idempotent_replay"] and again["delivery_status"] == "delivered_exited" and again["returncode"] == 0
    assert again["session_run"]["report_ready"] and Path(res["receipt_path"]).read_text(encoding="utf-8") == receipt
    for lang, word in (("zh", "已退出"), ("en", "has exited")):
        assert word in sc.render_session_continue(again, lang=lang)
    assert not sc.session_continue_lock_path(scene.gov, TASK, sid).exists()


_COMMAND = [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "session", "continue"]


@pytest.mark.parametrize("how", ["interrupt", "hangup"])
def test_interrupted_command_or_lost_terminal_does_not_end_the_session(scene, monkeypatch, how):
    _stopped_session(scene, monkeypatch)
    monkeypatch.setenv("FAKE_EXEC_MODE", "slow_work")
    monkeypatch.setenv("FAKE_SLOW_SECONDS", "5")
    proc = subprocess.Popen([*_COMMAND, "--task-id", TASK, "--message", "Carry on", "--actor", DRIVER, "--envelope", POLICY,
                             "--workspace-root", str(scene.gov), "--wait", "60", "--confirm"], cwd=REPO_ROOT, start_new_session=True,
                            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL))  # the test runner may ignore SIGHUP
    launched = _wait_for(lambda: [x for m in _records(scene.gov, continued=True) for x in m["launches"]], what="the session to start")
    os.killpg(proc.pid, signal.SIGINT if how == "interrupt" else signal.SIGHUP)  # the whole terminal group, as a terminal does
    _out, err = proc.communicate(timeout=20)
    assert proc.returncode != 0 and _alive(launched[0]["pid"]), err
    if how == "interrupt":
        assert "Traceback" not in err and str(launched[0]["pid"]) in err, err
    meta = _wait_for(lambda: _ended(scene.gov), what="the session to end by itself")
    assert meta["launches"][0]["returncode"] == 0 and meta["continuation"]["report_ready"] is True and meta["continuation"]["receipt"]


def test_exit_after_the_receipt_is_reported_and_the_loop_stops_at_once(scene, monkeypatch):
    _stopped_session(scene, monkeypatch)
    res = _continue(scene, monkeypatch, "slow_die", wait=1.0, slow=3.0)
    assert res["delivery_status"] == "delivered_active" and _alive(res["pid"])
    began = time.monotonic()
    done, text = _loop(scene)  # attaches while the session is alive, wakes when it dies
    assert time.monotonic() - began < 30 and done.reason == "session_continue_exited" and done.exit_code == 3, text
    assert "不另起" in text and "退出码 9" in done.message and "launch: pi" not in text, text
    meta = _ended(scene.gov)
    assert meta["end_reason"] == "session_continue_exited" and meta["launches"][0]["returncode"] == 9
    assert "fatal: fake session died" in Path(meta["log_path"]).read_text(encoding="utf-8")
    status = lrr.loop_status(scene.gov, TASK)
    assert status["next_action"]["action"] == "advisor_fix" and "session continue" in status["next_action"]["hint"]
    assert "退出码 9" in lrr.render_status(status, lrr.run_record_declaration(load_loop_contract())["states"])
    after = _inspect(scene)
    assert after["state"] == "stalled" and after["evidence"]["returncode"] == 9 and after["can_continue"]
    again = _continue(scene, monkeypatch, "slow_die")
    assert again["idempotent_replay"] and again["delivery_status"] == "delivered_exited" and again["returncode"] == 9
    # a session that is gone is not waited for in manual mode either; the loop said so once, so a second run waits for the workstation
    second, text = _loop(scene, no_launch=True, max_wait=1)
    assert second.reason == "wait_timeout" and "上一次 loop 已提示过" in text


def test_dead_continuation_stops_a_manual_loop_before_it_waits(scene, monkeypatch):
    _stopped_session(scene, monkeypatch)
    _continue(scene, monkeypatch, "slow_die", wait=0.5, slow=1.0)
    _wait_for(lambda: _ended(scene.gov), what="the session to die")
    began = time.monotonic()
    res, text = _loop(scene, no_launch=True, max_wait=60)
    assert res.reason == "session_continue_exited" and time.monotonic() - began < 20, text


# ---------------------------------------------------------------------------
# R3 the loop waits for the session, collects, and never launches a second one
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("no_launch", [False, True])
def test_loop_waits_for_the_continued_session_and_finishes_the_card(scene, monkeypatch, no_launch):
    _stopped_session(scene, monkeypatch)
    res = _continue(scene, monkeypatch, "slow_work", wait=1.0, slow=4.0)
    assert res["delivery_status"] == "delivered_active"
    if no_launch:  # the audit after it is manual too: only the hand-over of this card is checked
        done, text = _loop(scene, no_launch=True, max_wait=20)
        assert done.reason == "wait_timeout" and AUDIT in done.message, text
    else:
        done, text = _loop(scene)
        assert done.outcome == "completed", text
    assert "等接续的会话写完" in text and "已自己退出" in text, text
    launched = [x["card"] for m in _records(scene.gov, continued=False)[1:] for x in m["launches"]]
    assert TASK not in launched, launched
    assert _ended(scene.gov)["launches"][0]["returncode"] == 0


def test_audit_session_is_continued_read_only_and_its_verdict_collected(scene, monkeypatch):
    """The shape that was reported: the audit session stopped, was continued, and its report never came."""
    f90._card(scene.gov, TASK, "pending", harness="pi")
    init_governance_repo(scene.gov)
    monkeypatch.setenv("FAKE_AUDIT_MODE", "early")
    res, text = f171b._run(scene)
    assert res.reason == "launch_early_exit" and AUDIT in text, text
    sid = _records(scene.gov)[-1]["launches"][-1]["session_id"]
    _write_transcript(sid)
    monkeypatch.setenv("FAKE_AUDIT_MODE", "slow_work")
    monkeypatch.setenv("FAKE_SLOW_SECONDS", "4")
    res = sc.continue_session(scene.gov, AUDIT, message="Finish the audit report", actor=DRIVER, envelope=POLICY, confirm=True, wait_seconds=1)
    assert res["ok"] and res["delivery_status"] == "delivered_active" and res["boundary_shell_applied"], res
    assert f"lybra loop --task-id {TASK}" in sc.render_session_continue(res, lang="en")
    done, text = _loop(scene)
    assert done.outcome == "completed" and "等接续的会话写完" in text, text
    launched = [x["card"] for m in _records(scene.gov, continued=False)[1:] for x in m["launches"]]
    assert launched == [], launched


def test_continuation_started_while_a_manual_loop_is_waiting(scene, monkeypatch):
    _stopped_session(scene, monkeypatch)
    box: dict = {}

    def drive() -> None:
        box["res"], box["text"] = _loop(scene, no_launch=True, max_wait=25)

    worker = threading.Thread(target=drive)
    worker.start()
    try:
        _wait_for(lambda: any((m.get("current_step") or {}).get("mode") == "manual" for m in _records(scene.gov)), what="the loop to wait")
        res = _continue(scene, monkeypatch, "slow_work", wait=1.0, slow=3.0)
    finally:
        worker.join(60)
    assert res["delivery_status"] == "delivered_active", res
    assert "等接续的会话写完" in box["text"] and "ready: 报告已写好" in box["text"], box["text"]


def test_loop_limit_leaves_a_continued_session_running_and_stop_ends_it(scene, monkeypatch):
    _stopped_session(scene, monkeypatch)
    res = _continue(scene, monkeypatch, "hang", wait=1.0)
    limits = loop_driver.wait_limits_declaration(load_loop_contract())
    real = loop_driver.wait_limits_declaration
    monkeypatch.setattr(loop_driver, "wait_limits_declaration", lambda c: {**real(c), "extension": {**limits["extension"], "activity_window_seconds": 0.5}})
    done, text = _loop(scene, max_wait=2)
    assert done.reason == "session_continue_waiting" and _alive(res["pid"]), text
    assert lrr.loop_status(scene.gov, TASK)["next_action"]["action"] in ("continue_wait", "advisor_fix")
    report = lrr.stop_run(scene.gov, TASK, requested_by=DRIVER, reason="test")
    assert report["outcome"] == "stopped", report
    assert not _alive(res["pid"])
    meta = _ended(scene.gov)
    assert meta["end_reason"] == "stop_requested" and meta["launches"][0]["outcome"] == "stopped", meta


def test_continuing_twice_starts_one_process(scene, monkeypatch):
    _stopped_session(scene, monkeypatch)
    first = _continue(scene, monkeypatch, "slow_work", wait=0.5, slow=4.0, request="req-1")
    second = _continue(scene, monkeypatch, "slow_work", wait=0.5, request="req-2")
    assert first["ok"] and not second["ok"], second
    assert second["binding"]["session_id"] == first["binding"]["session_id"] and second["receipt_path"] is None
    replay = _continue(scene, monkeypatch, "slow_work", wait=0.5, request="req-1")
    assert replay["idempotent_replay"] and replay["delivery_status"] == "delivered_active" and replay["pid"] == first["pid"]
    assert len(_records(scene.gov, continued=True)) == 1
    _wait_for(lambda: _ended(scene.gov), what="the session to end")


def test_supervisor_without_the_lock_launches_nothing(tmp_path):
    from tools.aipos_cli import session_supervisor as sup

    lock = tmp_path / "x.lock"
    link = sup.start({"lock": {"path": str(lock), "token": "not-there"}})
    events = list(link.events(30))
    link.close()
    assert [e["event"] for e in events] == ["result"] and "lock" in events[0]["launch_error"]
    link.proc.wait(10)
