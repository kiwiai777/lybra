"""AIPOS-F297 (P1-2, P0-D foundation): Read-only session truth diagnosis (`lybra session inspect`).

All tests run strictly inside temporary governance roots and temporary HOME/Pi session directories.
Zero access to real projects, real sessions, real credentials, or live gate services.

Coverage:
- All 6 deterministic states & `--json` schema (`running`, `waiting_model`, `waiting_input`
  [including Lapis post-compaction awaiting-input shape & normal assistant stop], `stalled`
  [both alive-past-stall-threshold via `judge_run` & abnormal early-exit/error/overflow],
  `completed` [valid non-skeleton report on disk & concluded card; rejects claim skeletons],
  `uncertain` [no records, remote host `unprobeable`, missing session file, corrupted JSONL]).
- `can_continue` & `continue_refusal_reason` across all states (False for `running`,
  `waiting_model`, `completed`, `uncertain`, and alive `stalled`; True for `waiting_input`
  and exited recoverable `stalled`).
- Strict binding enforcement: missing `task_id` (`SESSION_TASK_NOT_FOUND`), cross-card /
  cross-role / unknown `--session-id` (`SESSION_BINDING_MISMATCH`), `--role auditor` locating
  associated `<ID>R` audit card, and role conflict rejection.
- Strict read-only verification: byte-for-byte sha256 + mtime + file-tree invariance of both
  the temporary governance root and temporary session directory.
- Bilingual CLI rendering (`--lang zh|en`), zero CJK in `--lang en` text output (all 6 states
  and error paths) and zero CJK across `schema/verbs.schema.json` `lybra_session_inspect.texts.en`.
- Zero sensitive session body / credential leakage in `--json` or text output.
- Project/card-prefix agnosticism (non-lybra project name & non-AIPOS task prefix).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tools.aipos_cli import loop_run_record as lrr  # noqa: E402
from tools.aipos_cli import session_control as sc  # noqa: E402
from tools.aipos_cli.record_writer import render_markdown  # noqa: E402
from tools.aipos_cli.tests import fixture_procs  # noqa: E402
from tools.aipos_cli.verb_contract import declared_exit_code  # noqa: E402

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

PROJECT = "demo-client"
TASK = "DEMO-42"
AUDIT = "DEMO-42R"
OTHER_TASK = "DEMO-99"
EXEC_INSTANCE = "exec.demo-client.workstation1"
AUDIT_INSTANCE = "audit.demo-client.workstation1"
DRIVER_INSTANCE = "advisor.demo-client.workstation1"

EXPECTED_BINDING_KEYS = {
    "project",
    "task_id",
    "card_id",
    "role",
    "instance",
    "harness",
    "workstation",
    "host",
    "session_id",
    "run_id",
    "round",
    "loop_run_record",
}
EXPECTED_EVIDENCE_KEYS = {
    "process_alive",
    "pid",
    "pgid",
    "last_event_at",
    "last_activity_kind",
    "idle_seconds",
    "stall_threshold_seconds",
    "session_file",
    "session_mtime",
    "last_entry_type",
    "last_entry_role",
    "stop_reason",
    "diagnosis_kind",
    "compaction_count",
    "has_pending_tool_call",
    "returncode",
    "artifact_ready",
    "artifact_path",
    "card_concluded",
    "card_queue_state",
    "loop_run_state",
    "transport",  # AIPOS-F348: how it was launched / when it exited / its log / a silent command inside it
    "exited_at",
    "run_log",
    "stuck_command",
    "uncertainty_reasons",
}


def _cli(argv: list[str]) -> tuple[int, str, str]:
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return int(rc or 0), out.getvalue(), err.getvalue()


def _init_gov(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Create an isolated temporary governance root and isolated HOME with Pi session dir."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_LANG", "LYBRA_ACTIVE_PROJECT"):
        monkeypatch.delenv(var, raising=False)

    gov = tmp_path / "gov"
    for state in ("pending", "claimed", "blocked", "completed"):
        (gov / "5_tasks" / "queue" / state).mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records" / "loop_runs").mkdir(parents=True, exist_ok=True)
    (gov / "task_cards").mkdir(parents=True, exist_ok=True)
    (gov / "project.json").write_text(
        json.dumps(
            {
                "project": PROJECT,
                "schema_version": "1.0",
                "paths": {
                    "queue_root": "5_tasks/queue",
                    "records_root": "5_tasks/records",
                    "return_root": "task_cards",
                    "verdict_root": "task_cards",
                    "loop_runs_root": "5_tasks/records/loop_runs",
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    sessions_dir = home / ".pi" / "agent" / "sessions" / "--demo-ws--"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return gov, sessions_dir


def _write_card(
    gov: Path,
    card_id: str,
    queue_state: str = "claimed",
    *,
    task_mode: str = "code",
    instance: str = EXEC_INSTANCE,
    harness: str = "pi",
    extra: dict[str, Any] | None = None,
) -> Path:
    fm: dict[str, Any] = {
        "task_id": card_id,
        "title": f"Fixture card {card_id}",
        "project": PROJECT,
        "task_mode": task_mode,
        "task_class": "standard",
        "status": queue_state,
        "assigned_to": instance,
        "agent_instance": instance,
        "claimed_by": instance,
        "harness": harness,
    }
    if extra:
        fm.update(extra)
    path = gov / "5_tasks" / "queue" / queue_state / f"{card_id.lower()}.md"
    path.write_text(render_markdown(fm, f"# {card_id}\n"), encoding="utf-8")
    return path


def _write_run_record(
    gov: Path,
    task_id: str,
    run_id: str,
    *,
    status: str = "running",
    host: str | None = None,
    pid: int | None = None,
    process_fingerprint: str | None = None,
    started_at: str = "2026-12-10T10:00:00Z",
    ended_at: str | None = None,
    launches: list[dict[str, Any]] | None = None,
    outcome: str | None = None,
    end_reason: str | None = None,
) -> Path:
    local_host = host or socket.gethostname()
    use_pid = os.getpid() if pid is None else pid
    use_fp = lrr.process_fingerprint(use_pid) if process_fingerprint is None else process_fingerprint
    meta: dict[str, Any] = {
        "record_type": "loop_run",
        "run_id": run_id,
        "task_id": task_id,
        "host": local_host,
        "driver": DRIVER_INSTANCE,
        "pid": use_pid,
        "process_fingerprint": use_fp,
        "status": status,
        "started_at": started_at,
        "updated_at": started_at,
        "ended_at": ended_at,
        "outcome": outcome,
        "end_reason": end_reason,
        "steps": [],
        "launches": launches or [],
    }
    run_dir = gov / "5_tasks" / "records" / "loop_runs" / task_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / f"{run_id}.md"
    path.write_text(render_markdown(meta, f"# {run_id}\n"), encoding="utf-8")
    return path


def _make_launch(
    card_id: str,
    session_id: str,
    *,
    harness: str = "pi",
    transport: str = "local",
    host: str | None = None,
    workstation: str = "/tmp/demo-ws",
    pid: int | None = None,
    pgid: int | None = None,
    process_fingerprint: str | None = None,
    started_at: str = "2026-12-10T10:00:00Z",
    ended_at: str | None = None,
    outcome: str | None = None,
    returncode: int | None = None,
    termination: str | None = None,
    last_event_at: str | None = "2026-12-10T10:05:00Z",
    last_activity_kind: str | None = None,
    events: int = 5,
) -> dict[str, Any]:
    use_pid = os.getpid() if pid is None else pid
    use_pgid = os.getpgrp() if pgid is None else pgid
    use_fp = lrr.process_fingerprint(use_pid) if (process_fingerprint is None and ended_at is None and use_pid) else process_fingerprint
    return {
        "card": card_id,
        "harness": harness,
        "transport": transport,
        "host": host or socket.gethostname(),
        "workstation": workstation,
        "pid": use_pid,
        "pgid": use_pgid,
        "remote_pgid": None,
        "process_fingerprint": use_fp,
        "session_id": session_id,
        "resume": 0,
        "resume_max": 2,
        "resume_kind": None,
        "started_at": started_at,
        "ended_at": ended_at,
        "outcome": outcome,
        "returncode": returncode,
        "termination": termination,
        "activity": {
            "events": events,
            "last_event_at": last_event_at,
            "last_activity_at": last_event_at,
            "last_activity_kind": last_activity_kind,
            "counts": {},
        },
    }


def _write_session_jsonl(sessions_dir: Path, session_id: str, entries: list[dict[str, Any]]) -> Path:
    path = sessions_dir / f"2026-12-10T10-00-00-000Z_{session_id}.jsonl"
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int]]:
    """Capture `{rel_path: (sha256, mtime_ns)}` for every file under `root`."""
    snap: dict[str, tuple[str, int]] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            rel = str(p.relative_to(root))
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            snap[rel] = (digest, p.stat().st_mtime_ns)
    return snap


def _assert_payload_shape(payload: dict[str, Any]) -> None:
    assert payload["ok"] is True
    assert payload["state"] in ("running", "waiting_model", "waiting_input", "stalled", "completed", "uncertain")
    assert isinstance(payload["can_continue"], bool)
    assert set(payload["binding"]) == EXPECTED_BINDING_KEYS
    assert set(payload["evidence"]) == EXPECTED_EVIDENCE_KEYS


# ===========================================================================
# 1. All 6 deterministic states + can_continue + --json shape
# ===========================================================================

def test_state_running_with_real_child_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")
    sid = "lybra-demo-42-run001"
    _write_session_jsonl(
        sessions_dir,
        sid,
        [
            {"type": "session", "id": sid},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "SECRET_USER_BODY_RUN"}]}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "toolUse",
                    "content": [{"type": "toolCall", "name": "bash", "arguments": {"command": "echo SECRET_ARG"}}],
                },
            },
        ],
    )
    now = datetime(2026, 12, 10, 10, 6, 0, tzinfo=timezone.utc)
    with fixture_procs.running([sys.executable, "-c", "import time; time.sleep(30)"]) as proc:
        fp = lrr.process_fingerprint(proc.pid)
        _write_run_record(
            gov,
            TASK,
            "looprun_DEMO-42_20261210_100000_1",
            status="running",
            launches=[
                _make_launch(
                    TASK,
                    sid,
                    pid=proc.pid,
                    pgid=os.getpgid(proc.pid),
                    process_fingerprint=fp,
                    last_event_at="2026-12-10T10:05:30Z",
                    last_activity_kind="tool:bash",
                )
            ],
        )
        res = sc.inspect_session(gov, TASK, now=now)
        _assert_payload_shape(res)
        assert res["state"] == "running"
        assert res["can_continue"] is False
        assert res["continue_refusal_reason"] == "SESSION_ACTIVE_RUNNING"
        assert res["binding"]["project"] == PROJECT
        assert res["binding"]["task_id"] == TASK
        assert res["binding"]["card_id"] == TASK
        assert res["binding"]["role"] == "executor"
        assert res["binding"]["session_id"] == sid
        assert res["evidence"]["process_alive"] is True
        assert res["evidence"]["pid"] == proc.pid
        assert res["evidence"]["idle_seconds"] == 30
        assert res["evidence"]["last_activity_kind"] == "tool:bash"
        assert res["evidence"]["has_pending_tool_call"] is True
        assert res["evidence"]["uncertainty_reasons"] == []
        dumped = json.dumps(res, ensure_ascii=False)
        assert "SECRET_USER_BODY_RUN" not in dumped
        assert "SECRET_ARG" not in dumped


def test_state_waiting_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")
    sid = "lybra-demo-42-wm001"
    _write_session_jsonl(
        sessions_dir,
        sid,
        [
            {"type": "session", "id": sid},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "prompt body"}]}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "toolUse",
                    "content": [{"type": "toolCall", "name": "read", "arguments": {"path": "a.py"}}],
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "toolResult",
                    "toolName": "read",
                    "content": [{"type": "text", "text": "SENSITIVE_FILE_CONTENT"}],
                },
            },
        ],
    )
    now = datetime(2026, 12, 10, 10, 6, 0, tzinfo=timezone.utc)
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_2",
        status="running",
        launches=[
            _make_launch(
                TASK,
                sid,
                last_event_at="2026-12-10T10:05:40Z",
                last_activity_kind="tool_end:read",
            )
        ],
    )
    res = sc.inspect_session(gov, TASK, now=now)
    _assert_payload_shape(res)
    assert res["state"] == "waiting_model"
    assert res["can_continue"] is False
    assert res["continue_refusal_reason"] == "SESSION_WAITING_MODEL"
    assert res["evidence"]["process_alive"] is True
    assert res["evidence"]["last_entry_role"] == "toolResult"
    assert res["evidence"]["idle_seconds"] == 20
    assert "SENSITIVE_FILE_CONTENT" not in json.dumps(res, ensure_ascii=False)


def test_state_waiting_input_lapis_compaction_and_normal_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Covers Lapis LAPIS-CUSTOMERINCREMENTALREADY1 shape: session JSONL ends with `compaction` awaiting input."""
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")

    # Also plant a claim skeleton RETURN.md (with placeholder) to verify it is NOT mistaken for completed!
    ret_path = gov / "task_cards" / TASK / "RETURN.md"
    ret_path.parent.mkdir(parents=True, exist_ok=True)
    ret_path.write_text("---\ntask_id: DEMO-42\n---\n## 一句话结论\n(待填写)\n", encoding="utf-8")

    sid_compact = "lybra-demo-42-lapis01"
    _write_session_jsonl(
        sessions_dir,
        sid_compact,
        [
            {"type": "session", "id": sid_compact},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "run check"}]}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "SECRET_ASSISTANT_TEXT"}],
                },
            },
            {
                "type": "compaction",
                "summary": "SECRET_COMPACTION_SUMMARY_fixture-not-a-secret",
                "tokensBefore": 88000,
            },
        ],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_3",
        status="ended",
        ended_at="2026-12-10T10:15:00Z",
        outcome="wait_timeout",
        end_reason="launch_early_exit",
        launches=[
            _make_launch(
                TASK,
                sid_compact,
                ended_at="2026-12-10T10:14:55Z",
                outcome="early_exit",
                returncode=0,
                last_event_at="2026-12-10T10:14:50Z",
                last_activity_kind="agent_end",
            )
        ],
    )

    rc, out, err = _cli(["session", "inspect", "--task-id", TASK, "--workspace-root", str(gov), "--json"])
    assert rc == 0, err
    res = json.loads(out)
    _assert_payload_shape(res)
    assert res["state"] == "waiting_input"
    assert res["can_continue"] is True
    assert res["continue_refusal_reason"] is None
    assert res["evidence"]["last_entry_type"] == "compaction"
    assert res["evidence"]["compaction_count"] == 1
    assert res["evidence"]["artifact_ready"] is False
    assert "SECRET_COMPACTION_SUMMARY" not in out
    assert "SECRET_ASSISTANT_TEXT" not in out

    # Also verify normal assistant stopReason="stop" without pending tool calls -> waiting_input
    sid_normal = "lybra-demo-42-norm01"
    _write_session_jsonl(
        sessions_dir,
        sid_normal,
        [
            {"type": "session", "id": sid_normal},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "Waiting for clarification"}],
                },
            },
        ],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_102000_4",
        status="ended",
        ended_at="2026-12-10T10:25:00Z",
        launches=[
            _make_launch(
                TASK,
                sid_normal,
                ended_at="2026-12-10T10:24:55Z",
                outcome="early_exit",
                returncode=0,
                last_event_at="2026-12-10T10:24:50Z",
                last_activity_kind="assistant",
            )
        ],
    )
    res2 = sc.inspect_session(gov, TASK, session_id=sid_normal)
    _assert_payload_shape(res2)
    assert res2["state"] == "waiting_input"
    assert res2["can_continue"] is True
    assert res2["continue_refusal_reason"] is None
    assert res2["evidence"]["stop_reason"] == "stop"
    assert res2["evidence"]["has_pending_tool_call"] is False


def test_state_stalled_alive_over_threshold_and_abnormal_early_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")

    # Case A: process alive, silent past stall_after_seconds (900s) -> stalled, can_continue=False
    sid_hang = "lybra-demo-42-hang01"
    _write_session_jsonl(
        sessions_dir,
        sid_hang,
        [
            {"type": "session", "id": sid_hang},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "work"}]}},
        ],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_5",
        status="running",
        started_at="2026-12-10T10:00:00Z",
        launches=[
            _make_launch(
                TASK,
                sid_hang,
                started_at="2026-12-10T10:00:00Z",
                last_event_at="2026-12-10T10:01:00Z",
                last_activity_kind="assistant",
            )
        ],
    )
    now_stalled = datetime(2026, 12, 10, 10, 30, 0, tzinfo=timezone.utc)  # 1740s > 900s
    res_alive_stalled = sc.inspect_session(gov, TASK, session_id=sid_hang, now=now_stalled)
    _assert_payload_shape(res_alive_stalled)
    assert res_alive_stalled["state"] == "stalled"
    assert res_alive_stalled["evidence"]["process_alive"] is True
    assert res_alive_stalled["evidence"]["loop_run_state"] == "stalled"
    assert res_alive_stalled["evidence"]["idle_seconds"] == 1740
    assert res_alive_stalled["can_continue"] is False
    assert res_alive_stalled["continue_refusal_reason"] == "SESSION_STALLED_PROCESS_ALIVE"

    # Case B: process exited abnormally with error stopReason -> stalled, can_continue=True (recoverable)
    sid_err = "lybra-demo-42-err01"
    _write_session_jsonl(
        sessions_dir,
        sid_err,
        [
            {"type": "session", "id": sid_err},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "error",
                    "errorMessage": "429 Too Many Requests SECRET_ERROR_DETAIL",
                    "content": [],
                },
            },
        ],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_110000_6",
        status="ended",
        ended_at="2026-12-10T11:02:00Z",
        outcome="wait_timeout",
        end_reason="launch_provider_error",
        launches=[
            _make_launch(
                TASK,
                sid_err,
                ended_at="2026-12-10T11:01:55Z",
                outcome="early_exit",
                returncode=1,
                last_event_at="2026-12-10T11:01:50Z",
                last_activity_kind="error",
            )
        ],
    )
    res_exited_stalled = sc.inspect_session(gov, TASK, session_id=sid_err)
    _assert_payload_shape(res_exited_stalled)
    assert res_exited_stalled["state"] == "stalled"
    assert res_exited_stalled["evidence"]["process_alive"] is False
    assert res_exited_stalled["evidence"]["stop_reason"] == "error"
    assert res_exited_stalled["evidence"]["diagnosis_kind"] == "quota"
    assert res_exited_stalled["can_continue"] is True
    assert res_exited_stalled["continue_refusal_reason"] is None
    assert "SECRET_ERROR_DETAIL" not in json.dumps(res_exited_stalled, ensure_ascii=False)


def test_state_completed_valid_artifact_and_concluded_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, _sessions_dir = _init_gov(tmp_path, monkeypatch)

    # Case A: claimed card with valid non-skeleton RETURN.md on disk and no active launch
    _write_card(gov, TASK, "claimed")
    ret_path = gov / "task_cards" / TASK / "RETURN.md"
    ret_path.parent.mkdir(parents=True, exist_ok=True)
    ret_path.write_text(
        "---\ntask_id: DEMO-42\ncommit_sha: 0123456789abcdef0123456789abcdef01234567\n"
        "tree_hash: 0123456789abcdef0123456789abcdef01234567\nbranch: card/DEMO-42\n---\n"
        "## 一句话结论\nImplemented the feature and passed all tests.\n",
        encoding="utf-8",
    )
    res_art = sc.inspect_session(gov, TASK)
    _assert_payload_shape(res_art)
    assert res_art["state"] == "completed"
    assert res_art["can_continue"] is False
    assert res_art["continue_refusal_reason"] == "SESSION_ALREADY_COMPLETED"
    assert res_art["evidence"]["artifact_ready"] is True
    assert res_art["evidence"]["artifact_path"] == str(ret_path)

    # Case B: concluded card in completed/ queue state
    _write_card(gov, OTHER_TASK, "completed")
    res_done = sc.inspect_session(gov, OTHER_TASK)
    _assert_payload_shape(res_done)
    assert res_done["state"] == "completed"
    assert res_done["can_continue"] is False
    assert res_done["continue_refusal_reason"] == "SESSION_ALREADY_COMPLETED"
    assert res_done["evidence"]["card_concluded"] is True


def test_state_uncertain_no_record_remote_unprobeable_missing_and_corrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)

    # Case A: no loop run record / no session record
    _write_card(gov, TASK, "claimed")
    res_none = sc.inspect_session(gov, TASK)
    _assert_payload_shape(res_none)
    assert res_none["state"] == "uncertain"
    assert res_none["can_continue"] is False
    assert res_none["continue_refusal_reason"] == "SESSION_STATE_UNCERTAIN"
    assert "no_run_or_session_record" in res_none["evidence"]["uncertainty_reasons"]

    # Case B: remote cross-host unprobeable
    sid_remote = "lybra-demo-42-rem01"
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_7",
        status="running",
        host="remote-host.example.invalid",
        launches=[
            _make_launch(
                TASK,
                sid_remote,
                transport="ssh",
                host="remote-host.example.invalid",
                last_activity_kind="tool:bash",
            )
        ],
    )
    res_remote = sc.inspect_session(gov, TASK, session_id=sid_remote)
    _assert_payload_shape(res_remote)
    assert res_remote["state"] == "uncertain"
    assert res_remote["can_continue"] is False
    assert res_remote["continue_refusal_reason"] == "SESSION_STATE_UNCERTAIN"
    assert res_remote["evidence"]["loop_run_state"] == "unprobeable"
    assert res_remote["evidence"]["process_alive"] is None
    assert "remote_host_unprobeable" in res_remote["evidence"]["uncertainty_reasons"]

    # Case C: session file missing on disk (process exited)
    sid_missing = "lybra-demo-42-miss01"
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_101000_8",
        status="ended",
        ended_at="2026-12-10T10:15:00Z",
        launches=[
            _make_launch(
                TASK,
                sid_missing,
                ended_at="2026-12-10T10:14:55Z",
                outcome="early_exit",
                returncode=0,
            )
        ],
    )
    res_missing = sc.inspect_session(gov, TASK, session_id=sid_missing)
    _assert_payload_shape(res_missing)
    assert res_missing["state"] == "uncertain"
    assert res_missing["can_continue"] is False
    assert res_missing["continue_refusal_reason"] == "SESSION_STATE_UNCERTAIN"
    assert res_missing["evidence"]["session_file"] is None
    assert "session_file_missing" in res_missing["evidence"]["uncertainty_reasons"]

    # Case D: session file exists but is corrupted (non-empty unparseable JSON)
    sid_bad = "lybra-demo-42-corrupt01"
    bad_path = sessions_dir / f"2026-12-10T10-20-00-000Z_{sid_bad}.jsonl"
    bad_path.write_text("NOT VALID JSON LINE 1\n{{{broken\n", encoding="utf-8")
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_102000_9",
        status="ended",
        ended_at="2026-12-10T10:25:00Z",
        launches=[
            _make_launch(
                TASK,
                sid_bad,
                ended_at="2026-12-10T10:24:55Z",
                outcome="early_exit",
                returncode=0,
            )
        ],
    )
    res_bad = sc.inspect_session(gov, TASK, session_id=sid_bad)
    _assert_payload_shape(res_bad)
    assert res_bad["state"] == "uncertain"
    assert res_bad["can_continue"] is False
    assert "session_file_corrupted" in res_bad["evidence"]["uncertainty_reasons"]


# ===========================================================================
# 2. Binding enforcement & --role auditor localization
# ===========================================================================

def test_binding_guard_and_role_auditor_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed", instance=EXEC_INSTANCE)
    _write_card(
        gov,
        AUDIT,
        "claimed",
        task_mode="audit",
        instance=AUDIT_INSTANCE,
        extra={"reviewed_task_id": TASK, "derived_from": TASK},
    )
    _write_card(gov, OTHER_TASK, "claimed", instance=EXEC_INSTANCE)

    sid_exec = "lybra-demo-42-exec01"
    sid_audit = "lybra-demo-42r-aud01"
    sid_other = "lybra-demo-99-oth01"
    for sid in (sid_exec, sid_audit, sid_other):
        _write_session_jsonl(
            sessions_dir,
            sid,
            [{"type": "session", "id": sid}, {"type": "compaction", "summary": "ok", "tokensBefore": 50000}],
        )

    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_10",
        status="ended",
        ended_at="2026-12-10T10:30:00Z",
        launches=[
            _make_launch(TASK, sid_exec, ended_at="2026-12-10T10:10:00Z", returncode=0),
            _make_launch(AUDIT, sid_audit, ended_at="2026-12-10T10:29:00Z", returncode=0),
        ],
    )
    _write_run_record(
        gov,
        OTHER_TASK,
        "looprun_DEMO-99_20261210_100000_11",
        status="ended",
        ended_at="2026-12-10T10:10:00Z",
        launches=[_make_launch(OTHER_TASK, sid_other, ended_at="2026-12-10T10:09:00Z", returncode=0)],
    )

    # --role auditor on executor task ID automatically resolves associated audit card DEMO-42R!
    rc, out, err = _cli(["session", "inspect", "--task-id", TASK, "--role", "auditor", "--workspace-root", str(gov), "--json"])
    assert rc == 0, err
    aud = json.loads(out)
    assert aud["state"] == "waiting_input"
    assert aud["binding"]["task_id"] == TASK
    assert aud["binding"]["card_id"] == AUDIT
    assert aud["binding"]["role"] == "auditor"
    assert aud["binding"]["instance"] == AUDIT_INSTANCE
    assert aud["binding"]["session_id"] == sid_audit
    assert aud["binding"]["round"] == 1

    # Non-existent task_id -> fail-closed SESSION_TASK_NOT_FOUND
    rc_nf, out_nf, _err_nf = _cli(["session", "inspect", "--task-id", "DEMO-NOPE", "--workspace-root", str(gov), "--json"])
    assert rc_nf == declared_exit_code(sc.INSPECT_VERB, "not_found")
    assert json.loads(out_nf)["error_code"] == "SESSION_TASK_NOT_FOUND"

    # Explicit --session-id belonging to OTHER_TASK -> fail-closed SESSION_BINDING_MISMATCH
    rc_mm1, out_mm1, _ = _cli([
        "session", "inspect", "--task-id", TASK, "--session-id", sid_other, "--workspace-root", str(gov), "--json"
    ])
    assert rc_mm1 == declared_exit_code(sc.INSPECT_VERB, "binding_mismatch")
    assert json.loads(out_mm1)["error_code"] == "SESSION_BINDING_MISMATCH"

    # Explicit executor session_id queried under --role auditor -> fail-closed SESSION_BINDING_MISMATCH
    rc_mm2, out_mm2, _ = _cli([
        "session", "inspect", "--task-id", TASK, "--role", "auditor", "--session-id", sid_exec,
        "--workspace-root", str(gov), "--json",
    ])
    assert rc_mm2 == declared_exit_code(sc.INSPECT_VERB, "binding_mismatch")
    assert json.loads(out_mm2)["error_code"] == "SESSION_BINDING_MISMATCH"

    # Explicit audit card ID with --role executor -> fail-closed SESSION_BINDING_MISMATCH
    rc_mm3, out_mm3, _ = _cli([
        "session", "inspect", "--task-id", AUDIT, "--role", "executor", "--workspace-root", str(gov), "--json"
    ])
    assert rc_mm3 == declared_exit_code(sc.INSPECT_VERB, "binding_mismatch")
    assert json.loads(out_mm3)["error_code"] == "SESSION_BINDING_MISMATCH"


# ===========================================================================
# 3. Strict read-only invariance (governance root + session dir byte/mtime 0 diff)
# ===========================================================================

def test_strictly_read_only_zero_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")
    sid = "lybra-demo-42-ro01"
    _write_session_jsonl(
        sessions_dir,
        sid,
        [{"type": "session", "id": sid}, {"type": "compaction", "summary": "ro-check", "tokensBefore": 42000}],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_12",
        status="ended",
        ended_at="2026-12-10T10:10:00Z",
        launches=[_make_launch(TASK, sid, ended_at="2026-12-10T10:09:00Z", returncode=0)],
    )

    before_gov = _snapshot_tree(gov)
    before_sess = _snapshot_tree(sessions_dir)

    for argv in (
        ["session", "inspect", "--task-id", TASK, "--workspace-root", str(gov)],
        ["session", "inspect", "--task-id", TASK, "--workspace-root", str(gov), "--json"],
        ["--lang", "en", "session", "inspect", "--task-id", TASK, "--workspace-root", str(gov)],
        ["session", "inspect", "--task-id", TASK, "--session-id", "bogus", "--workspace-root", str(gov)],
    ):
        _cli(argv)

    assert _snapshot_tree(gov) == before_gov, "governance root must have zero byte/mtime/file changes"
    assert _snapshot_tree(sessions_dir) == before_sess, "session directory must have zero byte/mtime/file changes"


# ===========================================================================
# 4. Bilingual rendering & zero CJK in `--lang en` and schema `texts.en`
# ===========================================================================

def _walk_leaf_strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        out: list[str] = []
        for v in node.values():
            out.extend(_walk_leaf_strings(v))
        return out
    return []


def test_bilingual_en_zero_cjk_schema_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. Every leaf string in schema `lybra_session_inspect.texts.en` must have zero CJK.
    decl = sc.inspect_declaration()
    en_leaves = _walk_leaf_strings(decl["texts"]["en"])
    assert en_leaves, "en texts must be non-empty"
    cjk_hits = [s for s in en_leaves if CJK_RE.search(s)]
    assert not cjk_hits, f"CJK characters found in lybra_session_inspect.texts.en: {cjk_hits}"

    # 2. All 6 states rendered in `--lang en` (both global and subcommand flag) have zero CJK.
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")
    sid = "lybra-demo-42-i18n01"
    _write_session_jsonl(
        sessions_dir,
        sid,
        [{"type": "session", "id": sid}, {"type": "compaction", "summary": "compact", "tokensBefore": 30000}],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_100000_13",
        status="ended",
        ended_at="2026-12-10T10:10:00Z",
        launches=[_make_launch(TASK, sid, ended_at="2026-12-10T10:09:00Z", returncode=0)],
    )

    rc_en1, out_en1, err_en1 = _cli(["--lang", "en", "session", "inspect", "--task-id", TASK, "--workspace-root", str(gov)])
    rc_en2, out_en2, err_en2 = _cli(["session", "inspect", "--task-id", TASK, "--workspace-root", str(gov), "--lang", "en"])
    rc_zh, out_zh, err_zh = _cli(["--lang", "zh", "session", "inspect", "--task-id", TASK, "--workspace-root", str(gov)])

    assert rc_en1 == rc_en2 == rc_zh == 0, (err_en1, err_en2, err_zh)
    assert out_en1 == out_en2
    assert "State: waiting_input" in out_en1
    assert "Can continue: yes" in out_en1
    assert not CJK_RE.search(out_en1), f"CJK leaked into --lang en stdout:\n{out_en1}"
    assert not CJK_RE.search(err_en1), f"CJK leaked into --lang en stderr:\n{err_en1}"
    assert "状态: waiting_input" in out_zh

    # Render all 6 states through render_session_inspect(lang="en") -> zero CJK
    base_report = sc.inspect_session(gov, TASK)
    for st, refusal, ureasons in (
        ("running", "SESSION_ACTIVE_RUNNING", []),
        ("waiting_model", "SESSION_WAITING_MODEL", []),
        ("waiting_input", None, []),
        ("stalled", "SESSION_STALLED_PROCESS_ALIVE", []),
        ("completed", "SESSION_ALREADY_COMPLETED", []),
        ("uncertain", "SESSION_STATE_UNCERTAIN", ["no_run_or_session_record", "remote_host_unprobeable", "session_file_missing"]),
    ):
        probe = json.loads(json.dumps(base_report))
        probe["state"] = st
        probe["can_continue"] = refusal is None
        probe["continue_refusal_reason"] = refusal
        probe["evidence"]["uncertainty_reasons"] = ureasons
        rendered_en = sc.render_session_inspect(probe, lang="en")
        assert f"State: {st}" in rendered_en
        assert not CJK_RE.search(rendered_en), f"CJK leaked in en render for state={st}:\n{rendered_en}"

    # Error paths under `--lang en` -> zero CJK
    for bad_argv in (
        ["--lang", "en", "session", "inspect", "--task-id", "DEMO-404", "--workspace-root", str(gov)],
        ["--lang", "en", "session", "inspect", "--task-id", TASK, "--session-id", "wrong-sid", "--workspace-root", str(gov)],
    ):
        rc_err, out_err, stderr_err = _cli(bad_argv)
        assert rc_err != 0
        assert not CJK_RE.search(out_err + stderr_err), f"CJK leaked in en error output: {out_err!r} / {stderr_err!r}"


def test_overflow_stalled_and_workspace_root_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Covers run_context_overflow without post-compaction -> stalled (can_continue=True),
    plus fail-closed governance root conflict / unresolved."""
    gov, sessions_dir = _init_gov(tmp_path, monkeypatch)
    _write_card(gov, TASK, "claimed")

    sid_ovf = "lybra-demo-42-ovf01"
    _write_session_jsonl(
        sessions_dir,
        sid_ovf,
        [
            {"type": "session", "id": sid_ovf},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "toolUse",
                    "usage": {"input": 9000, "output": 50, "cacheRead": 0},
                    "content": [{"type": "toolCall", "name": "read", "arguments": {"path": "big.txt"}}],
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "demo-model",
                    "stopReason": "length",
                    "usage": {"input": 96000, "output": 1, "cacheRead": 0},
                    "content": [],
                },
            },
        ],
    )
    _write_run_record(
        gov,
        TASK,
        "looprun_DEMO-42_20261210_120000_14",
        status="ended",
        ended_at="2026-12-10T12:05:00Z",
        outcome="wait_timeout",
        end_reason="run_context_overflow",
        launches=[
            _make_launch(
                TASK,
                sid_ovf,
                ended_at="2026-12-10T12:04:55Z",
                outcome="early_exit",
                returncode=0,
            )
        ],
    )
    res = sc.inspect_session(gov, TASK, session_id=sid_ovf)
    _assert_payload_shape(res)
    assert res["state"] == "stalled"
    assert res["evidence"]["stop_reason"] == "length"
    assert res["evidence"]["diagnosis_kind"] == "run_context_overflow"
    assert res["can_continue"] is True
    assert res["continue_refusal_reason"] is None

    # Conflicting global vs subcommand --workspace-root -> fail-closed SESSION_GOVERNANCE_ROOT_UNRESOLVED
    other_dir = tmp_path / "other-empty"
    other_dir.mkdir()
    rc_conf, out_conf, _err_conf = _cli([
        "--workspace-root", str(gov),
        "session", "inspect",
        "--task-id", TASK,
        "--workspace-root", str(other_dir),
        "--json",
    ])
    assert rc_conf == declared_exit_code(sc.INSPECT_VERB, "not_found")
    assert json.loads(out_conf)["error_code"] == "SESSION_GOVERNANCE_ROOT_UNRESOLVED"

    # Unresolved governance root (cwd outside any governance root, no --workspace-root) -> fail-closed + zero CJK under --lang en
    monkeypatch.chdir(other_dir)
    rc_unres, out_unres, _err_unres = _cli(["session", "inspect", "--task-id", TASK, "--json"])
    assert rc_unres == declared_exit_code(sc.INSPECT_VERB, "not_found")
    assert json.loads(out_unres)["error_code"] == "SESSION_GOVERNANCE_ROOT_UNRESOLVED"
    rc_unres_en, out_unres_en, err_unres_en = _cli(["--lang", "en", "session", "inspect", "--task-id", TASK])
    assert rc_unres_en == declared_exit_code(sc.INSPECT_VERB, "not_found")
    assert "SESSION_GOVERNANCE_ROOT_UNRESOLVED" in err_unres_en
    assert not CJK_RE.search(out_unres_en + err_unres_en)

