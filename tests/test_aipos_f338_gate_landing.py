"""AIPOS-F338 — 门应答超时不再停住循环: 先核实是否已完成, 再续等或重试; 同一次动作只有一份正式记录。

门 = 真 HTTP 门(http_sse 服务, 自启、临时端口、临时治理根); 夹具只在传输口(_rpc_response)或写动作内部插入延迟 / 断线 / 进程被杀。
等待一律由事件驱动(客户端核实到某个状态才放行), 不靠固定时长; 时间上限取小值。靶场其余部分与 F90 同一份。
"""
from __future__ import annotations

import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402
from test_aipos_f90_loop_one_stage import AUDIT, CAP, DRIVER, EXEC, POLICY, TASK, _records, rig  # noqa: E402,F401
from tools.aipos_cli import confirm_client, controlled_execute, loop_driver, two_phase_shell_factory  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.loop_driver import exit_code_for, load_loop_contract, run_loop  # noqa: E402
from tools.aipos_cli.tests import fixture_procs  # noqa: E402
from tools.mcp_server import http_sse  # noqa: E402
from tools.mcp_server import tools as gate_tools  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
WRITES = ("lybra_queue_claim_dry_run", "lybra_queue_return_dry_run", "lybra_audit_verdict_dry_run", "lybra_queue_close_dry_run")
FORMAL = (("claims", TASK), ("claims", AUDIT), ("returns", TASK), ("audit_verdicts", TASK), ("finalizations", TASK), ("closures", TASK))
WAIT = 60  # 事件等不到时让用例失败的上限, 正常几毫秒到几秒


def _limits(monkeypatch, **over):
    decl = {**controlled_execute.gate_landing_declaration(), "total_seconds": 60, "poll_seconds": 0.05, "reconnect_seconds": 30,
            "lock_wait_seconds": 0.1, **over}
    for module in (controlled_execute, two_phase_shell_factory, loop_driver):
        monkeypatch.setattr(module, "gate_landing_declaration", lambda: decl)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _connect_to(rig, port: int) -> Path:
    path = rig.gov / ".lybra" / "connection.json"
    path.write_text(json.dumps({"mcp": {"rpc_url": f"http://127.0.0.1:{port}/mcp"}, "tokens": [
        {"role": "advisor", "role_class": "advisor", "agent_instance": DRIVER, "token": "fixture-not-a-secret", "token_ref": "fixture-ref",
         "scopes": []}]}))
    return path


class HttpGate:
    """自启的真 HTTP 门。trouble(动词, 调用序号) 给出这一次请求遇到的情况; states = 客户端每次核实得到的状态。"""

    def __init__(self, rig, monkeypatch, *, client_timeout: float = 0.6) -> None:
        self.port = _free_port()
        self.calls: list[tuple[str, dict]] = []
        self.states: list[tuple[str, str]] = []
        self.met: list[tuple[str, str]] = []
        self.trouble = lambda verb, nth: ""
        self.changed = threading.Condition()
        self.held: dict[str, threading.Event] = {}
        self.release = threading.Event()
        conn = _connect_to(rig, self.port)
        real_rpc, real_state = http_sse._rpc_response, controlled_execute.landing_state
        monkeypatch.setattr(two_phase_shell_factory, "GateClient", confirm_client.GateClient)
        monkeypatch.setattr(two_phase_shell_factory, "client_timeout_seconds", lambda verb: client_timeout)

        def rpc(message, *, capability=None):
            params = message.get("params") or {}
            verb = str(params.get("name") or "")
            if message.get("method") != "tools/call" or verb not in WRITES:
                return real_rpc(message, capability=capability)
            with self.changed:
                self.calls.append((verb, dict(params["arguments"])))
                nth = sum(1 for name, _a in self.calls if name == verb)
            kind = self.trouble(verb, nth)
            request_id = str(params["arguments"].get("request_id"))
            if kind:
                self.met.append((verb, kind))
            if kind == "never_received":  # 请求丢在路上: 门没有处理, 客户端核实到「没有收到」后重发
                self.wait_state(request_id, "absent")
                raise ConnectionAbortedError("fixture: request lost")
            if kind == "cut_before":
                raise ConnectionAbortedError("fixture: cut before processing")
            if kind in ("slow", "stuck"):
                self.held[request_id] = threading.Event()
            answer = real_rpc(message, capability=capability)
            if kind == "answer_late":
                self.wait_state(request_id, "landed")
            if kind == "cut_after":
                raise ConnectionAbortedError("fixture: cut after processing")
            return answer

        def state(root, task_id, request_id):
            found = real_state(root, task_id, request_id)
            with self.changed:
                self.states.append((request_id, found["state"]))
                self.changed.notify_all()
            return found

        def hold(verb_args_id: str) -> None:
            """在写动作内部(锁已持有, 记录未写)停住, 直到客户端核实到「仍在处理」(stuck = 直到用例放行)。"""
            if self.held.get(verb_args_id) is None:
                return
            self.held[verb_args_id].set()
            if self.met and self.met[-1][1] == "stuck":
                assert self.release.wait(WAIT)
            else:
                self.wait_state(verb_args_id, "processing")

        real_run = controlled_execute.land_once

        def land_once(repo_root, *, request_id, run, **kwargs):
            def held_run():
                hold(str(request_id))
                return run()
            return real_run(repo_root, request_id=request_id, run=held_run, **kwargs)

        monkeypatch.setattr(http_sse, "_rpc_response", rpc)
        monkeypatch.setattr(gate_tools, "landing_state", state)
        monkeypatch.setattr(gate_tools, "land_once", land_once)
        monkeypatch.setattr(http_sse.LybraMcpHttpSseServer, "handle_error", lambda *a: None)
        self.config = http_sse.service_config_from_connection("127.0.0.1", self.port, 1.0, conn)
        self.server: http_sse.LybraMcpHttpSseServer | None = None

    def wait_state(self, request_id: str, state: str) -> None:
        with self.changed:
            assert self.changed.wait_for(lambda: (request_id, state) in self.states, WAIT), (state, self.states)

    def start(self) -> "HttpGate":
        self.server = http_sse.build_http_server(self.config)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def stop(self) -> None:
        self.release.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


@pytest.fixture
def gate(rig, monkeypatch):  # noqa: F811
    _limits(monkeypatch)
    http_gate = HttpGate(rig, monkeypatch)
    f90._card(rig.gov, TASK, "pending")
    yield http_gate
    http_gate.stop()


def _loop(rig, *, watch=None, steps: int = 30):
    out = io.StringIO()
    res = run_loop(TASK, rig.gov, actor=DRIVER, policy_id=POLICY, out=out, watch=watch or f90._agent_watch(rig, []), interval=0.02,
                   max_wait=5, max_steps=steps)
    return res, out.getvalue()


def _rejections(gov: Path) -> list[Path]:
    return sorted((gov / "5_tasks" / "records" / "events").rglob("return_rejected*"))


def _one_of_each(gov: Path) -> None:
    counts = {f"{kind}/{card}": len(_records(gov, kind, card)) for kind, card in FORMAL}
    assert set(counts.values()) == {1}, counts
    assert _rejections(gov) == []


# --- R1 / R2: 认领、交回、派审、裁决、结案每步都遇到一次, 循环走到结案, 正式记录各一份 ---

@pytest.mark.parametrize("kind, seen", [("answer_late", "landed"), ("slow", "processing"), ("never_received", "absent"),
                                        ("cut_after", "landed"), ("cut_before", "absent")])
def test_every_step_survives_a_lost_answer(rig, gate, kind, seen):  # noqa: F811
    f90.init_governance_repo(rig.gov)
    ids: list[str] = []

    def once_per_action(verb, nth):
        request_id = gate.calls[-1][1]["request_id"]
        first = request_id not in ids
        ids.append(request_id)
        return kind if first else ""

    gate.trouble = once_per_action
    gate.start()
    res, text = _loop(rig)
    assert res.exit_code == 0 and res.outcome == "completed", text
    assert sorted(verb for verb, _k in gate.met) == sorted([WRITES[0], *WRITES]), gate.met  # 两次认领(本卡、审计卡)+ 交回 + 裁决 + 结案
    assert [s for _r, s in gate.states].count(seen) >= 5, gate.states
    _one_of_each(rig.gov)
    assert all(step.ok for step in res.steps), text
    resent = len(ids) - len(set(ids))
    assert resent == (5 if kind in ("never_received", "cut_before") else 0), ids  # 只有核实「没有完成」才重发


@pytest.mark.parametrize("ran", [True, False])
def test_dispatch_stopped_at_the_step_limit_is_checked_then_redone(rig, monkeypatch, ran):  # noqa: F811
    """派审在本机子进程执行: 到步长上限 = 进程已停, 先看记录; 已落就继续, 没落就重做(有上限)。"""
    f90._card(rig.gov, TASK, "pending")
    derived = {"task_id": TASK, "derivable": True, "current_node": "N3", "current_state": "returned", "suggested_action": "派审",
               "command": f"lybra audit dispatch --source-task-id {TASK} --actor {DRIVER}"}
    folder = rig.gov / "5_tasks/records/audit_dispatches" / TASK
    runs: list[str] = []

    def record():
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"dispatch_{TASK}_1_x.md").write_text(f"---\nrecord_type: audit_dispatch_record\ndispatch_id: dispatch_{TASK}_1_x\n"
                                                        f"task_id: {TASK}\naudit_task_id: {AUDIT}\ndispatched_at: '2026-12-26T00:00:00Z'\n---\n")

    def execute(derivation, root, connection_json=None):
        runs.append(derivation["command"])
        if ran or len(runs) > 1:
            record()
        return {"ok": len(runs) > 1, "exit_code": 0 if len(runs) > 1 else nr.STEP_TIMEOUT_EXIT, "message": "dispatch", "output": ""}

    def derive(task_id, root):
        return {**derived, "derivable": False, "missing_records": ["stop"]} if folder.is_dir() else derived

    out = io.StringIO()
    res = run_loop(TASK, rig.gov, actor=DRIVER, policy_id=POLICY, out=out, derive=derive, execute=execute, watch=lambda *a: 3, max_steps=6)
    assert len(runs) == (1 if ran else 2) and len(list(folder.iterdir())) == 1, out.getvalue()
    assert res.reason not in ("gate_unsettled", "gate_rejected"), out.getvalue()


def test_finalize_stopped_at_the_step_limit_is_never_repeated(rig, monkeypatch):  # noqa: F811
    """合入发布不可逆且可能仍有部分在继续: 不重试, 交顾问并说清。"""
    f90.init_governance_repo(rig.gov)
    f90._card(rig.gov, TASK, "pending")
    finalize: list[list[str]] = []

    def timed_out(gov, repo, argv):
        finalize.append(argv)
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(f90, "_finalize_double", timed_out)
    res, text = _loop(rig)
    assert len(finalize) == 1 and res.reason == "gate_unsettled" and res.exit_code == exit_code_for(load_loop_contract(), "wait_timeout"), text
    assert res.message.startswith("GATE_UNSETTLED: 合入发布") and "没有重试" in res.message and "不是门拒" in res.message


# --- R2: 真实并发 ---

def _http(gate: HttpGate, name: str, args: dict, timeout: float = WAIT) -> dict:
    client = confirm_client.GateClient(f"http://127.0.0.1:{gate.port}", "fixture-not-a-secret")
    client.initialize()
    return client.call_tool(name, args, timeout=timeout)


def _return_args() -> dict:
    return {"task_id": TASK, "actor": EXEC, "agent_instance": EXEC, "autonomy_mode": "PreAuthorized", "owner_policy_ref": POLICY,
            "result_summary": "done", "executor_status": "completed", "audit_readiness": "ready",
            "completion_report_ref": f"task_cards/{TASK}/RETURN.md", "artifact_refs": [f"task_cards/{TASK}/RETURN.md"]}


def _claimed_and_worked(rig, gate) -> None:
    res, text = _loop(rig, watch=lambda args, expect_ready: 3)
    assert len(_records(rig.gov, "claims", TASK)) == 1, text
    f90._executor_work(rig)


@pytest.mark.parametrize("same_id", [True, False])
def test_requests_arriving_together_write_one_record(rig, gate, same_id):  # noqa: F811
    """第一次请求还在门里跑, 重试与别的请求同时到达(6 路真 HTTP): 只写一份; 之后同一请求号再来取回第一次的结果。"""
    gate.start()
    _claimed_and_worked(rig, gate)
    gate.trouble = lambda verb, nth: "stuck" if len(gate.held) == 0 else ""
    answers: dict[str, dict] = {}
    first_id = "f338-first-request"

    def send(name: str, request_id: str) -> None:
        answers[name] = _http(gate, WRITES[1], {**_return_args(), "request_id": request_id})

    first = threading.Thread(target=send, args=("first", first_id))
    first.start()
    while first_id not in gate.held:
        time.sleep(0.01)
    assert gate.held[first_id].wait(WAIT)
    others = [threading.Thread(target=send, args=(f"other{i}", first_id if same_id else f"f338-other-{i}")) for i in range(6)]
    for thread in others:
        thread.start()
    for thread in others:
        thread.join(WAIT)
    assert _records(rig.gov, "returns", TASK) == []  # 第一次仍停在写之前
    busy = [answers[f"other{i}"] for i in range(6)]
    assert {a["error_code"] for a in busy} == {"ACTION_IN_PROGRESS"} and {a["running_request_id"] for a in busy} == {first_id}
    gate.release.set()
    first.join(WAIT)
    assert answers["first"]["ok"] is True, answers["first"]
    send("again", first_id)
    assert answers["again"]["ok"] is True and answers["again"]["already_processed"] is True
    assert len(_records(rig.gov, "returns", TASK)) == 1
    changed = _http(gate, WRITES[1], {**_return_args(), "result_summary": "other content", "request_id": first_id})
    assert changed["error_code"] == "REQUEST_ID_REUSED" and len(_records(rig.gov, "returns", TASK)) == 1


def test_a_second_client_waits_for_the_running_one_instead_of_writing_again(rig, gate):  # noqa: F811
    """循环被重启: 新一次循环的交回撞上旧请求仍在处理 → 续等, 旧请求落地后按已完成继续, 不写第二份。"""
    gate.start()
    _claimed_and_worked(rig, gate)
    gate.trouble = lambda verb, nth: "stuck" if len(gate.held) == 0 else ""
    old = threading.Thread(target=_http, args=(gate, WRITES[1], {**_return_args(), "request_id": "f338-old-loop"}))
    old.start()
    while "f338-old-loop" not in gate.held:
        time.sleep(0.01)
    done: list = []
    new = threading.Thread(target=lambda: done.append(two_phase_shell_factory.execute_two_phase_verb(
        verb_base="lybra_queue_return", args_dict=_return_args(), connection_json_path=str(rig.gov / ".lybra/connection.json"), role="advisor")))
    new.start()
    with gate.changed:
        assert gate.changed.wait_for(lambda: len([s for _r, s in gate.states if s == "absent"]) >= 2, WAIT)
    gate.release.set()
    old.join(WAIT), new.join(WAIT)
    assert done[0][0] == 0 and done[0][1]["readback_landed"] is True, done
    assert len(_records(rig.gov, "returns", TASK)) == 1


def test_supervised_confirm_is_recorded_once(rig, monkeypatch):  # noqa: F811
    """两跳协议的确认同样按请求号去重; 预演不写, 不占锁。"""
    f90._card(rig.gov, TASK, "pending")
    cap = {**CAP, "role": "owner", "role_class": "owner", "agent_instance": "", "operations": ["queue_claim", "owner_confirm"]}
    args = {"task_id": TASK, "actor": EXEC, "agent_instance": EXEC, "autonomy_mode": "Supervised", "owner_policy_ref": POLICY}
    with gate_tools.request_capability_scope({k: v for k, v in cap.items() if k not in ("role", "role_class")}):
        preview = gate_tools.lybra_queue_claim_dry_run(args)["structuredContent"]
        assert preview.get("dry_run_token") and not (rig.gov / ".lybra/local/gate_actions").exists(), preview
        confirm = {"dry_run_token": preview["dry_run_token"], "actor": EXEC, "agent_instance": EXEC, "owner_policy_ref": POLICY,
                   "owner_confirmation_token": "OWNER_CONFIRMED", "request_id": "f338-confirm"}
        one = gate_tools.lybra_queue_claim_confirm(confirm)["structuredContent"]
        two = gate_tools.lybra_queue_claim_confirm(confirm)["structuredContent"]
    assert one["ok"] and two["ok"] and two["already_processed"] and len(_records(rig.gov, "claims", TASK)) == 1, (one, two)


# --- 门进程中途被杀 / 重启、连接被拒 ---

GATE_PROCESS = '''
import sys, time
from pathlib import Path
port, conn, hold, mark = int(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
from tools.aipos_cli import board_adapter
from tools.mcp_server import http_sse, tools
def stop_here(*a, **k):
    mark.write_text("held")
    time.sleep(600)
if hold == "before_record":
    tools._match_driver_envelope = stop_here
if hold == "after_record":
    board_adapter.derive_audit_after_return = stop_here
http_sse.run_http_server(http_sse.service_config_from_connection("127.0.0.1", port, 1.0, conn))
'''


@pytest.mark.parametrize("hold, seen", [("before_record", "interrupted"), ("after_record", "landed")])
def test_gate_killed_halfway_and_restarted(rig, monkeypatch, hold, seen):  # noqa: F811
    """交回处理到一半门进程被 SIGKILL 再重启: 记录没写 = 重发后写一份; 记录已写 = 按已完成继续, 不写第二份。之后循环照常走到结案。"""
    _limits(monkeypatch)
    f90.init_governance_repo(rig.gov)
    f90._card(rig.gov, TASK, "pending")
    port = _free_port()
    conn, mark = _connect_to(rig, port), rig.gov.parent / "held"
    monkeypatch.setattr(two_phase_shell_factory, "GateClient", confirm_client.GateClient)
    states: list[str] = []
    real = two_phase_shell_factory.readback_after_timeout

    def readback(*args, **kwargs):
        found = real(*args, **kwargs)
        states.append(found[0])
        return found

    monkeypatch.setattr(two_phase_shell_factory, "readback_after_timeout", readback)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}

    def spawn(mode: str) -> subprocess.Popen:
        return fixture_procs.spawn([sys.executable, "-c", GATE_PROCESS, str(port), str(conn), mode, str(mark)], env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    gates = [spawn("none")]  # 认领在正常的门上走完, 交回前换成会停在半路的门

    def killer() -> None:
        while not mark.exists():
            time.sleep(0.02)
        gates[-1].send_signal(signal.SIGKILL)
        gates[-1].wait()
        gates.append(spawn("none"))

    agent = f90._agent_watch(rig, [])

    def watch(args, expect_ready):
        if len(gates) == 1:
            gates[-1].kill()
            gates[-1].wait()
            gates.append(spawn(hold))
            threading.Thread(target=killer, daemon=True).start()
        return agent(args, expect_ready)

    try:
        res, text = _loop(rig, watch=watch)
    finally:
        for process in gates:
            fixture_procs.reap(process)
    assert len(gates) == 3 and seen in states, (states, text)
    assert res.exit_code == 0 and res.outcome == "completed", text
    _one_of_each(rig.gov)


def test_gate_down_then_up_continues(rig, gate):  # noqa: F811
    """连接被拒 = 请求没有送到: 等门恢复后只发一次。"""
    timer = threading.Timer(0.5, gate.start)
    timer.start()
    res, text = _loop(rig, watch=lambda args, expect_ready: 3)
    timer.join()
    assert res.steps[0].ok and [v for v, _a in gate.calls] == [WRITES[0]], text
    assert len(_records(rig.gov, "claims", TASK)) == 1


def test_gate_stays_down_goes_to_the_advisor(rig, gate, monkeypatch):  # noqa: F811
    _limits(monkeypatch, reconnect_seconds=0.3)
    res, text = _loop(rig)
    assert res.outcome == "wait_timeout" and res.reason == "gate_unsettled" and "门连不上" in res.message and "发送 0 次" in res.message, text
    assert _records(rig.gov, "claims", TASK) == [] and (rig.gov / f"5_tasks/queue/pending/{TASK.lower()}.md").is_file()


# --- R3: 真门拒照旧立即停; 上限用尽与不确定交顾问 ---

@pytest.mark.parametrize("late", [False, True])
def test_a_real_refusal_stops_at_once(rig, gate, monkeypatch, late):  # noqa: F811
    """门拒 = 停, 不重试; 拒得比客户端上限还晚时, 取回同一份拒因再停, 不当成没有完成去重做。"""
    not_git = rig.gov.parent / "plain-dir"
    not_git.mkdir()
    (rig.gov / "project.json").write_text(json.dumps({"project": "lybra", "code_repo": str(not_git), "config_version": 1}))
    gate.trouble = lambda verb, nth: "slow" if late and nth == 1 else ""
    ran: list[str] = []
    real = gate_tools._preauthorized_claim_autorelease
    monkeypatch.setattr(gate_tools, "_preauthorized_claim_autorelease", lambda **kwargs: (ran.append("ran"), real(**kwargs))[1])
    gate.start()
    res, text = _loop(rig)
    assert res.outcome == "gate_rejected" and res.exit_code == exit_code_for(load_loop_contract(), "gate_rejected"), text
    assert "WORKTREE_CREATE_FAILED" in res.message and ran == ["ran"], text
    assert len(gate.calls) == (2 if late else 1) and _records(rig.gov, "claims", TASK) == []


def test_limits_used_up_goes_to_the_advisor_and_rerun_continues(rig, gate, monkeypatch):  # noqa: F811
    """交回一直没有答复: 到上限停, 说清在等什么、等了多久; 不写拒收记录; 门后来写完, 原命令重跑从已落的记录继续。"""
    f90.init_governance_repo(rig.gov)
    gate.trouble = lambda verb, nth: "stuck" if verb == WRITES[1] and nth == 1 else ""
    gate.start()
    agent = f90._agent_watch(rig, [])

    def watch(args, expect_ready):
        _limits(monkeypatch, total_seconds=2)
        return agent(args, expect_ready)

    res, text = _loop(rig, watch=watch)
    assert res.outcome == "wait_timeout" and res.reason == "gate_unsettled", text
    first_line = res.message.splitlines()[0]
    assert first_line.startswith("GATE_UNSETTLED: 交回") and "门仍在处理" in first_line and "已等 2 秒(上限 2 秒)" in first_line, first_line
    assert "发送 1 次, 其中重试 0 次" in first_line and "lybra next --task-id" in res.message
    assert _rejections(rig.gov) == [] and _records(rig.gov, "returns", TASK) == []
    run = nr._read_frontmatter(sorted((rig.gov / "5_tasks/records/loop_runs" / TASK).glob("*.md"))[-1])
    assert run["end_reason"] == "gate_unsettled" and run["end_message"].startswith("GATE_UNSETTLED")
    from tools.aipos_cli import loop_run_record as lrr

    action = lrr.next_action({"task_id": TASK, "run_id": "r", "state": "ended", "end_reason": "gate_unsettled", "end_message": first_line},
                             lrr.status_contract()["next_action"], governance_root=rig.gov)
    assert action["action"] == "advisor_fix", action
    before = len(gate.calls)
    _limits(monkeypatch, total_seconds=0.3)
    res, text = _loop(rig)
    assert res.reason == "gate_unsettled" and "门仍在处理" in res.message and len(gate.calls) == before, text  # 旧请求没完, 重跑不再发请求
    _limits(monkeypatch)
    threading.Timer(0.3, gate.release.set).start()  # 重跑时旧请求仍在门里: 等它写完再推导, 不与它抢写
    res, text = _loop(rig)
    assert res.outcome == "completed" and "更早的一个动作" in text, text
    _one_of_each(rig.gov)


def test_never_completing_stops_after_the_declared_retries(rig, gate, monkeypatch):  # noqa: F811
    _limits(monkeypatch, max_retries=2)
    gate.trouble = lambda verb, nth: "cut_before"
    gate.start()
    res, text = _loop(rig)
    assert res.reason == "gate_unsettled" and len(gate.calls) == 3 and "其中重试 2 次" in res.message, text
    assert len({a["request_id"] for _v, a in gate.calls}) == 1 and _records(rig.gov, "claims", TASK) == []


def test_gate_that_cannot_tell_is_not_retried(rig, gate, monkeypatch):  # noqa: F811
    """旧版门不报告请求状态 = 无法确认: 交回只发一次, 交顾问。认领仍可按卡面确认(已由本实例认领)。"""
    real = gate_tools._queue_card
    monkeypatch.setattr(gate_tools, "_queue_card", lambda root, task_id, request_id: real(root, task_id, ""))
    gate.trouble = lambda verb, nth: "cut_after" if verb == WRITES[0] else "cut_before"
    gate.start()
    res, text = _loop(rig)
    assert res.steps[0].action_type == "claim" and res.steps[0].ok, text
    assert res.reason == "gate_unsettled" and "无法确认门是否已经完成, 所以没有重试" in res.message, text
    assert [v for v, _a in gate.calls] == [WRITES[0], WRITES[1]]


def test_journal_survives_a_torn_line_and_a_dead_owner(rig):  # noqa: F811
    f90._card(rig.gov, TASK, "pending")
    kw = dict(verb="v", task_id=TASK, record_kind="returns", fingerprint="x")
    with pytest.raises(RuntimeError):
        controlled_execute.land_once(rig.gov, request_id="f338-broken", run=lambda: (_ for _ in ()).throw(RuntimeError("boom")), **kw)
    assert controlled_execute.landing_state(rig.gov, TASK, "f338-broken")["state"] == "interrupted"
    path = rig.gov / f".lybra/local/gate_actions/{TASK}.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"event": "end", "request_id": "f338-bro')
    runs: list[int] = []
    answer = controlled_execute.land_once(rig.gov, request_id="f338-broken", run=lambda: (runs.append(1), {"ok": True, "verdict": "PASS"})[1], **kw)
    assert answer["ok"] and runs == [1] and controlled_execute.landing_state(rig.gov, TASK, "f338-broken")["state"] == "landed"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


# --- R4: 交回只读本卡 ---

class _Reads:
    """治理根内文件读取计数(解释器审计事件, 进程内只装一次)。"""
    root, names, installed = "", [], False

    @classmethod
    def hook(cls, event, args):
        if cls.root and event == "open" and isinstance(args[0], str) and args[0].startswith(cls.root) and str(args[1] or "r")[:1] == "r":
            cls.names.append(args[0][len(cls.root) + 1:])

    @classmethod
    def count(cls, root: Path, action) -> list[str]:
        from tools.aipos_cli.frontmatter import clear_frontmatter_memo
        from tools.aipos_cli.records import clear_records_cache

        if not cls.installed:
            sys.addaudithook(cls.hook)
            cls.installed = True
        clear_frontmatter_memo(), clear_records_cache()
        cls.root, cls.names = str(root), []
        try:
            action()
        finally:
            cls.root = ""
        return cls.names


def _unrelated(gov: Path, count: int) -> None:
    kinds = {"claims": ("claim_record", "claim_id"), "sessions": ("session_record", "session_id"), "publishes": ("publish_record", "publish_id"),
             "returns": ("return_record", "return_id"), "audit_verdicts": ("audit_verdict_record", "verdict_id")}
    for i in range(count):
        card = f"OTHER-{i}"
        (gov / f"5_tasks/queue/completed/{card.lower()}.md").write_text(f"---\ntask_id: {card}\nstatus: completed\n---\n")
        for kind, (record_type, id_key) in kinds.items():
            folder = gov / "5_tasks/records" / kind / card
            folder.mkdir(parents=True)
            (folder / f"{kind}_{i}.md").write_text(f"---\nrecord_type: {record_type}\n{id_key}: {kind}_{i}\ntask_id: {card}\n---\n")


def test_return_reads_do_not_grow_with_unrelated_cards(rig):  # noqa: F811
    f90._card(rig.gov, TASK, "pending")
    _loop(rig, watch=lambda args, expect_ready: 3)
    f90._executor_work(rig)
    _unrelated(rig.gov, 120)
    with nr.driver_scope(actor=DRIVER, policy_id=POLICY):
        step = nr.derive_next_step(TASK, rig.gov)
        assert "--kind return" in step["command"], step
        done: list[dict] = []
        reads = _Reads.count(rig.gov, lambda: done.append(nr.execute_derived_action(step, rig.gov, None)))
    assert done[0]["ok"] and len(_records(rig.gov, "returns", TASK)) == 1, done
    assert [name for name in reads if "other-" in name.lower()] == []


def test_card_lookup_keeps_finding_oddly_named_and_duplicate_cards(rig):  # noqa: F811
    """按文件名先筛只是少读, 判断不变: 文件名带后缀 / 与卡号无关都找得到, 同卡号两份照旧拒。"""
    from tools.aipos_cli.board_adapter import return_task
    from tools.aipos_cli.task_loader import find_task_card_matches, one_card_scope

    queue = rig.gov / "5_tasks/queue"
    _unrelated(rig.gov, 3)
    files = {"ODD-1": "odd-1-with-a-slug.md", "ODD-2": "legacy-note.md", "OTHER-NEW": "other-1-renamed.md"}
    for card, name in files.items():
        (queue / "claimed" / name).write_text(f"---\ntask_id: {card}\nstatus: claimed\n---\n")
        (rig.gov / "5_tasks/records/publishes" / card).mkdir(parents=True)
    with one_card_scope():
        for card, name in files.items():
            assert [p.name for p in find_task_card_matches(rig.gov, card)] == [name]
        (queue / "pending" / "copy-of-something.md").write_text("---\ntask_id: ODD-1\nstatus: pending\n---\n")
        assert len(find_task_card_matches(rig.gov, "ODD-1")) == 2
        blocked = return_task(task_id="ODD-1", path=None, actor=EXEC, agent_instance=EXEC, owner_policy_ref=POLICY, result_summary="done", dry_run=True,
                              repo_root=rig.gov)
    assert not blocked["ok"] and "Duplicate task_id" in str(blocked["blocking_reasons"]), blocked


def test_own_claim_shortcut_gives_the_same_release_answer(rig):  # noqa: F811
    from tools.aipos_cli.autonomy_policy import envelope_quota_state

    f90._card(rig.gov, TASK, "pending")
    f90._card(rig.gov, "PROBE-F338-9", "pending")
    _loop(rig, watch=lambda args, expect_ready: 3)
    for card, policy in ((TASK, POLICY), (TASK, "pol_other"), ("PROBE-F338-9", POLICY)):
        full, quick = envelope_quota_state(rig.gov, policy, card), envelope_quota_state(rig.gov, policy, card, count=False)
        assert (full["card_released"], full["root"]) == (quick["card_released"], quick["root"])
        assert full["card_released"] is (card == TASK and policy == POLICY)


def test_declaration_limits_and_texts():
    from tools.schema_loader import code_repo_schema_root, load_schema

    decl = controlled_execute.gate_landing_declaration()
    verbs = load_schema("verbs", code_repo_schema_root())["verbs"]
    readback = confirm_client.default_gate_timeout_seconds()
    assert decl["total_seconds"] + readback + 30 <= verbs["lybra_loop"]["step_timeout_seconds"]
    assert decl["total_seconds"] > max(two_phase_shell_factory.client_timeout_seconds(v) for v in WRITES)
    zh, en = decl["texts"]["zh"], decl["texts"]["en"]
    assert zh.keys() == en.keys() and zh["action"].keys() == en["action"].keys()
    assert zh["waiting_for"].keys() == en["waiting_for"].keys() == (set(decl["states"]) - {"landed"}) | {"unreachable"}
    for verb in WRITES:
        landing = verbs[verb]["stage_contract"]["landing"]
        assert landing == verbs[verb.replace("dry_run", "confirm")]["stage_contract"]["landing"]
        assert landing["task_id_arg"] in verbs[verb]["parameters"]["properties"]
        assert verbs[verb]["stage_contract"]["timeout_readback"]["read_verb"] == "lybra_queue_list"
