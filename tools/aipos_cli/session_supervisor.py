"""AIPOS-F348: the process that owns a continued session until the session ends by itself (`lybra session continue`).

`lybra session continue` hands the resumed session to this detached process (own session, spawned through the one detached-spawn point
post_merge_regression._popen_group like run-long) and returns after a short check. The command may return, be interrupted or lose its
terminal: the session keeps its output pipe and runs to its own end. This process
  - holds the continuation lock for the whole life of the session,
  - writes an ordinary loop run record (run_kind = session_continue) with its log, so loop status / session inspect / lybra loop see it,
  - writes the immutable delivery receipt, and records when the session exited, its exit code and whether the report is ready.
Launching and output reading are harness_launch.LaunchedHarness; recording is loop_run_record.LoopRunRecorder; nothing is re-implemented.
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

RUN_KIND = "session_continue"
EVENT_PREFIX = "@lybra-session "  # one JSON event per line on the pipe back to the command; anything else is diagnostics


def supervisor_declaration() -> dict[str, Any]:
    from tools.aipos_cli.session_control import continue_declaration
    from tools.schema_loader import SchemaLoadError

    decl = continue_declaration().get("supervisor")
    numbers = ("result_grace_seconds", "slice_seconds", "link_check_seconds")
    if not isinstance(decl, dict) or any(isinstance(decl.get(k), bool) or not isinstance(decl.get(k), (int, float)) or decl[k] <= 0
                                         for k in numbers) or not isinstance(decl.get("end_reasons"), dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.lybra_session_continue.supervisor 未声明齐 {list(numbers)} / end_reasons")
    return decl


# ---------------------------------------------------------------------------
# command side
# ---------------------------------------------------------------------------

class SupervisorLink:
    """The command's end of the pipe: read events for a bounded time, then let go."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc, self._buf, self.noise = proc, b"", []

    def events(self, seconds: float) -> Any:
        """Yield events until `seconds` pass or the pipe closes."""
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([fd], [], [], left)[0]:
                return
            chunk = os.read(fd, 65536)
            *lines, self._buf = (self._buf + chunk).split(b"\n")
            for raw in lines:
                line = raw.decode("utf-8", errors="replace")
                if line.startswith(EVENT_PREFIX):
                    yield json.loads(line[len(EVENT_PREFIX):])
                elif line.strip():
                    self.noise = [*self.noise, line.strip()][-5:]
            if not chunk:
                return

    def close(self) -> None:
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        self.proc.poll()


def start(request: dict[str, Any]) -> SupervisorLink:
    """Spawn the supervisor; the request (including the prompt) goes over stdin, never on a command line or into a file."""
    from tools.aipos_cli.post_merge_regression import _popen_group

    package_root = Path(__file__).resolve().parents[2]
    proc = _popen_group([sys.executable, "-m", "tools.aipos_cli.session_supervisor", "supervise"], cwd=package_root,
                        env={**os.environ, "PYTHONPATH": str(package_root)}, stdout=subprocess.PIPE, stdin=subprocess.PIPE)
    link = SupervisorLink(proc)
    assert proc.stdin is not None
    try:
        proc.stdin.write(json.dumps({**request, "pythonpath": os.environ.get("PYTHONPATH")}, ensure_ascii=True))
        proc.stdin.close()
    except OSError as exc:  # it died before reading: the caller sees the closed pipe and link.noise
        link.noise.append(f"{type(exc).__name__}: {exc}")
    return link


# ---------------------------------------------------------------------------
# supervisor side
# ---------------------------------------------------------------------------

class _Output:
    """say for LaunchedHarness / LoopRunRecorder: own lines go to the run log, session lines only as activity categories (F131)."""

    def __init__(self) -> None:
        self.recorder: Any = None
        self.activities: list[str] = []

    def __call__(self, line: str) -> None:
        if self.recorder is not None:
            self.recorder.log(line)

    def progress(self, line: str) -> None:  # speech / tool arguments stay out of the log; the session file has them
        return

    def activity(self, category: str) -> None:
        if len(self.activities) < 200:
            self.activities.append(category)
        if self.recorder is not None:
            self.recorder.activity(category)


class _Emitter:
    def __init__(self) -> None:
        from tools.aipos_cli.harness_launch import TolerantOutput

        self._out: Callable[[str], None] | None = TolerantOutput(sys.stdout)
        self.last: dict[str, Any] | None = None  # result held back until the record is closed and the lock is free

    def __call__(self, event: dict[str, Any]) -> None:
        if self._out is not None:
            self._out(EVENT_PREFIX + json.dumps(event, ensure_ascii=True))

    def finish(self) -> None:
        """Nothing more to say: give the pipe back so the command (or whoever inherited it) sees the end."""
        self._out = None
        sys.stdout.flush()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.close(null)


def supervise() -> int:
    request = json.loads(sys.stdin.read())
    os.environ.pop("PYTHONPATH", None)  # ours was only for finding this module: the session gets the caller's, or none
    if request.get("pythonpath") is not None:
        os.environ["PYTHONPATH"] = str(request["pythonpath"])
    emit = _Emitter()
    signals: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda signum, _frame: signals.append(signum))
    signal.signal(signal.SIGHUP, lambda _signum, _frame: None)  # a handler, not SIG_IGN: the session keeps the default disposition

    from tools.aipos_cli.session_control import _release_continue_lock, take_over_continue_lock

    lock = Path(request["lock"]["path"])
    token = take_over_continue_lock(lock, str(request["lock"]["token"]))
    if token is None:  # the command is gone or somebody else owns the session now: launch nothing
        emit({"event": "result", "launch_error": "continuation lock was lost before launch"})
        return 1
    try:
        return _supervise(request, emit, signals)
    finally:
        _release_continue_lock(lock, token)
        if emit.last is not None:
            emit(emit.last)


def _supervise(request: dict[str, Any], emit: _Emitter, signals: list[int]) -> int:
    from tools.aipos_cli.deploy_runtime import DeployGuard
    from tools.aipos_cli.harness_launch import LaunchedHarness, redact_progress
    from tools.aipos_cli.loop_driver import LaunchPlan, launch_declaration, load_loop_contract
    from tools.aipos_cli.loop_run_record import LoopRunRecorder
    from tools.aipos_cli.next_resolver import current_env
    from tools.aipos_cli.session_control import continuation_baseline, deliver_receipt
    from tools.aipos_cli.stuck_command import StuckWatch

    contract = load_loop_contract()
    decl, launch_decl = supervisor_declaration(), launch_declaration(contract)
    root, facts = Path(request["governance_root"]), request["facts"]
    plan = LaunchPlan(**request["plan"])
    out = _Output()
    recorder = LoopRunRecorder(root, facts["parent_task_id"], driver=facts["actor"], contract=contract, warn=lambda _line: None, extra={
        "host": request["host"], "run_kind": RUN_KIND,
        "continuation": {"request_id": facts["request_id"], "session_id": plan.session_id, "card": plan.card, "role": facts["role"],
                         "round": facts["round"], "receipt": None, "report_ready": None, "report_path": None}})
    out.recorder = recorder
    guard = DeployGuard.for_running_process()  # same baseline fields a loop run records (auto re-audit compares them)
    recorder.set_deploy(guard.describe())
    recorder.set_env({"validation_roots_digest": current_env(root, guard.describe())["validation_roots_digest"]})
    before = continuation_baseline(root, facts)
    run = {"run_id": recorder.run_id, "run_record": str(recorder.path), "run_log": str(recorder.log_path)}
    harness: LaunchedHarness | None = None
    try:
        launch_error = ""
        try:
            harness = LaunchedHarness(plan, launch_decl, out)
        except OSError as exc:  # includes RemoteLaunchError / PrivilegeGuardError
            launch_error = redact_progress(f"{type(exc).__name__}: {exc}")[:400]
        if harness is None:
            result = deliver_receipt(root, facts, before, run=run, launch_error=launch_error)
            recorder.set_continuation(receipt=result.get("receipt_path"), report_ready=False)
            recorder.end(outcome="launch_failed", exit_code=1, reason="launch_failed", message=launch_error)
            emit({"event": "result", **run, **result})
            return 1
        running = harness
        recorder.launch_started(plan, harness)
        emit({"event": "started", **run, "pid": harness.pid})
        watch = StuckWatch(recorder, governance_root=root, task_id=facts["parent_task_id"], say=out, contract=contract)
        window = time.monotonic() + float(request["wait_seconds"])
        delivered = False

        def deliver(session_exited: bool) -> None:
            result = deliver_receipt(root, facts, before, run=run, pid=running.pid, exited=session_exited,
                                     returncode=running.proc.returncode if session_exited else None,
                                     stderr_tail=list(running.stderr_tail), events=sum(running.counts.values()), activities=out.activities)
            recorder.set_continuation(receipt=result.get("receipt_path"))
            if session_exited:  # nothing left to supervise: report once the run record says so too
                emit.last = {"event": "result", **run, **result}
                return
            emit({"event": "result", **run, **result})
            emit.finish()

        slice_seconds, drain = float(decl["slice_seconds"]), float(launch_decl["terminate_wait_seconds"])
        while True:
            left = slice_seconds if delivered else min(slice_seconds, max(0.0, window - time.monotonic()))
            harness.pump(left)
            recorder.flush()
            exited = harness.exited()
            if exited:
                harness.pump(drain)
            lost = exited and _link_lost(harness, plan)
            if not delivered and (exited or signals or time.monotonic() >= window):
                delivered = True
                deliver(exited and not lost)
            if lost:
                exited = _follow_remote(harness, plan, recorder, out, launch_decl, decl, signals)
            if exited or signals or recorder.stop_request() is not None:
                break
            watch.check()
        return _finish(root, facts, contract, decl, recorder, harness, plan, out, signals=signals, exited=exited, drain=drain)
    except BaseException as exc:
        recorder.log(redact_progress(f"[supervisor] {type(exc).__name__}: {exc}"))
        if harness is not None:
            how = harness.terminate_group(float(launch_decl["terminate_wait_seconds"]))
            harness.close()
            recorder.launch_ended("error", harness.proc.returncode, how)
        recorder.end(outcome="crashed", exit_code=1, reason="crashed", message=f"{type(exc).__name__}: {exc}")
        raise


def _finish(root: Path, facts: dict[str, Any], contract: dict[str, Any], decl: dict[str, Any], recorder: Any, harness: Any, plan: Any,
            out: _Output, *, signals: list[int], exited: bool, drain: float) -> int:
    """The session ended (by itself, by a stop request, or because the loop collected a finished report): close the record."""
    from tools.aipos_cli.harness_launch import remote_declaration, remote_forget
    from tools.aipos_cli.loop_driver import LoopResult, _stop_requested_end, early_exit_declaration, launch_declaration
    from tools.aipos_cli.loop_run_record import diagnosis_line, session_diagnosis
    from tools.aipos_cli.session_control import continue_texts, report_readiness

    stopping = recorder.stop_request() is not None and not exited
    returncode = harness.proc.returncode if exited else None
    how = harness.terminate_group(drain)  # after a normal exit this only clears leftovers of its process group
    harness.close()
    ready, report_path = report_readiness(root, facts)
    outcome = "stopped" if stopping else "artifact_ready" if ready else "early_exit" if exited else "terminated"
    recorder.launch_ended(outcome, returncode, "" if exited else how)
    ended_at = recorder.meta["launches"][-1]["ended_at"]
    recorder.set_continuation(report_ready=ready, report_path=report_path, exited_at=ended_at)
    if plan.remote:
        why = remote_forget(remote_declaration(launch_declaration(contract)), str(plan.remote["host"]), str(plan.remote["output_name"]))
        if why:
            out(f"[remote] {why}")
    if stopping:
        result = LoopResult(facts["parent_task_id"], "stopped", 0, "")
        _stop_requested_end(1, root, result, contract=contract, recorder=recorder, say=out)
        recorder.end(outcome=result.outcome, exit_code=result.exit_code, reason=result.reason, message=result.message)
        return 0
    if not ready:
        for line in harness.stderr_tail:
            recorder.log(f"  stderr: {line}")
        if exited:
            early = early_exit_declaration(contract)
            diag = session_diagnosis(plan.harness, plan.session_id, early)
            recorder.launch_diagnosis({**diag, "line": diagnosis_line(diag, early)})
    texts = continue_texts("zh")  # run records are written in the default language, like every other loop run
    shown = returncode if returncode is not None else f"signal {signals[0]}" if signals else "?"
    message = str(texts["run_end"]).format(ended_at=ended_at, returncode=shown, report=texts["report_ready" if ready else "report_missing"])
    recorder.end(outcome=RUN_KIND, exit_code=returncode if isinstance(returncode, int) else 0 if ready else 1,
                 reason=str(decl["end_reasons"]["ready" if ready else "exited"]), message=message)
    return 0


# ---------------------------------------------------------------------------
# session on another machine: the ssh link may drop while the session keeps running there
# ---------------------------------------------------------------------------

def _link_lost(harness: Any, plan: Any) -> bool:
    from tools.aipos_cli.harness_launch import _SSH_UNREACHABLE

    return bool(plan.remote) and harness.proc.returncode in (_SSH_UNREACHABLE, -signal.SIGPIPE, -signal.SIGHUP, -signal.SIGTERM, -signal.SIGKILL)


def _follow_remote(harness: Any, plan: Any, recorder: Any, out: _Output, launch_decl: dict[str, Any], decl: dict[str, Any],
                   signals: list[int]) -> bool:
    """Link lost: ask the other machine whether the session is still there and wait until it is gone. True = it ended (its exit code is
    now harness.proc.returncode). Unreachable = keep asking; a stop request or a signal ends the wait = False."""
    from tools.aipos_cli.agent_watch_fs import run_fs_watch
    from tools.aipos_cli.harness_launch import remote_declaration, remote_follow
    from tools.aipos_cli.loop_driver import _watch_args

    remote = remote_declaration(launch_decl)
    host, name = str(plan.remote["host"]), str(plan.remote["output_name"])
    out(f"[remote] ssh link to {host} ended (exit {harness.proc.returncode}); following process group {harness.remote_pgid} there")
    seen = -1
    unreachable = ""
    while True:
        state, why = remote_follow(remote, host, int(harness.remote_pgid or 0), name)
        if state is None:
            if why != unreachable:
                out(f"[remote] {why}")
            unreachable = why
        else:
            unreachable = ""
            if state["output_bytes"] != seen:  # new output there = the session is alive and working
                seen = state["output_bytes"]
                recorder.activity(str(recorder.decl["background_category"]))
            if not state["alive"]:
                harness.proc.returncode = state["returncode"] if state["returncode"] is not None else 128 + signal.SIGTERM
                return True
        if signals or recorder.stop_request() is not None:  # asked to end: the check above was the last one
            return False
        recorder.flush(force=True)
        # the one waiting primitive; wakes early on a stop request file next to the run record
        run_fs_watch(_watch_args(recorder.path.parent, [recorder.path.name], max_wait=float(decl["link_check_seconds"]), interval=1.0),
                     expect_ready=lambda _m: bool(signals) or recorder.stop_request() is not None)


def _main(argv: list[str]) -> int:
    if argv != ["supervise"]:
        print("usage: python -m tools.aipos_cli.session_supervisor supervise (request on stdin; started by `lybra session continue`)",
              file=sys.stderr)
        return 2
    return supervise()


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
