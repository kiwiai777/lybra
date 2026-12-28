"""AIPOS-F298 (P1-3, P0-D): Controlled original-session continuation (`lybra session continue`).

All tests run strictly inside temporary governance roots, temporary workstation directories,
temporary HOME/Pi session directories, and temporary fake `pi` stub scripts.
Subprocesses are managed via `tools/aipos_cli/tests/fixture_procs.py` (or guaranteed cleanup)
with zero access to real projects, real sessions, real credentials, real `pi`, or live gates.

Coverage:
- (a) Lapis `CUSTOMERINCREMENTALREADY1` post-compaction `waiting_input` shape:
      default `--dry-run` zero-write preview -> `--confirm` original `session_id` continuation
      via fake `pi` stub, verifying `--session-id` & feedback text delivery, post-activity
      verification, immutable receipt under `5_tasks/records/session_continuations/<ID>/cont_*.md`,
      and byte-for-byte invariance of pre-existing failed report / card / loop run record;
      also verifies `delivered_active` & legacy envelope compatibility.
- (b) `stalled` exited recoverable state with `--mode resume`: succeeds and records receipt.
- (c) Non-preemption & terminal protection: `running`, `waiting_model`, alive `stalled`,
      `completed`, and `uncertain` (remote `unprobeable` & missing session file) are all
      fail-closed refused with zero launch and zero writes; concurrent lock conflict refused
      (`SESSION_CONTINUE_LOCKED`), stale dead-PID lock cleanly reclaimed.
- (d) Idempotency: repeated `--confirm` with same `--request-id` returns `idempotent_replay=True`
      without second launch or duplicate receipt (even after state moves to `completed`).
- (e) Authorization, binding & security boundaries: unauthorized actor, cross-project actor,
      expired/revoked grant, grant missing `pi` in `launch_harnesses`, mismatched `--session-id`,
      and messages containing plaintext credentials (`sk-...`, `ghp_...`, private key) are all
      fail-closed refused without secret echo; `role=auditor` wraps prompt with declarative
      read-only audit boundary shell consistently across dry-run preview, dispatch, and receipt.
- (f) Delivery failure honesty: non-zero stub exit records `delivery_status=delivery_failed`,
      non-zero CLI exit code, and error summary in immutable receipt; silent 0-exit without
      activity records `delivery_status=uncertain`.
- (g) Bilingual `--lang en` and schema `texts.en` / `auditor_boundary_shell.en` contain zero CJK,
      plus single-source schema alignment checks.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import signal
import socket
import stat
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
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.record_writer import record_dir, render_markdown  # noqa: E402
from tools.aipos_cli.tests import fixture_procs  # noqa: E402
from tools.aipos_cli.verb_contract import declared_exit_code  # noqa: E402
from tools.schema_constants import RecordType  # noqa: E402

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

PROJECT = "lapis-demo"
TASK = "LAPIS-CUSTOMERINCREMENTALREADY1"
AUDIT = "LAPIS-CUSTOMERINCREMENTALREADY1R"
OTHER_TASK = "LAPIS-OTHER99"
HOST = "ws-host1"
EXEC_INSTANCE = f"exec.{PROJECT}.{HOST}"
AUDIT_INSTANCE = f"audit.{PROJECT}.{HOST}"
ADVISOR_INSTANCE = f"advisor.{PROJECT}.{HOST}"
INTRUDER_ADVISOR = f"advisor.{PROJECT}.intruder"
OTHER_PROJ_ADVISOR = f"advisor.other-proj.{HOST}"
LANE_REPO_NAME = "lapis-app"


def _cli(argv: list[str]) -> tuple[int, str, str]:
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return int(rc or 0), out.getvalue(), err.getvalue()


def _dir_snapshot(root: Path) -> dict[str, tuple[str, int]]:
    snap: dict[str, tuple[str, int]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file():
            raw = p.read_bytes()
            snap[rel] = (hashlib.sha256(raw).hexdigest(), len(raw))
        elif p.is_dir():
            snap[rel + "/"] = ("DIR", 0)
    return snap


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _install_fake_pi(
    bin_dir: Path,
    *,
    log_file: Path,
    session_file: Path | None = None,
    exit_code: int = 0,
    emit_events: bool = True,
    sleep_seconds: float = 0.0,
    stderr_msg: str = "",
) -> Path:
    """Create a fake `pi` executable stub in `bin_dir` (never launches real pi)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "pi"
    script = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path

log_path = Path({str(log_file)!r})
log_path.parent.mkdir(parents=True, exist_ok=True)
entry = {{"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid()}}
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")

if {emit_events!r}:
    print(json.dumps({{"type": "agent_start"}}), flush=True)
    print(json.dumps({{"type": "tool_execution_start", "toolName": "read", "args": {{"path": "README.md"}}}}), flush=True)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "Resumed original session and applied feedback."}}]}}}}), flush=True)
    print(json.dumps({{"type": "agent_end"}}), flush=True)

sess_path_str = {str(session_file) if session_file else ""!r}
if sess_path_str and {exit_code!r} == 0 and {emit_events!r}:
    sp = Path(sess_path_str)
    with sp.open("a", encoding="utf-8") as sfh:
        sfh.write(json.dumps({{"type": "message", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "continuation applied"}}]}}}}) + "\\n")

if {stderr_msg!r}:
    print({stderr_msg!r}, file=sys.stderr, flush=True)

if {sleep_seconds!r} > 0:
    time.sleep({sleep_seconds!r})

sys.exit({exit_code!r})
"""
    stub.write_text(script, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def _init_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Path]:
    """Create isolated governance root, code repo, workstation, HOME/Pi sessions, and fake PATH."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_LANG", "LYBRA_ACTIVE_PROJECT"):
        monkeypatch.delenv(var, raising=False)

    bin_dir = tmp_path / "fake_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    code_repo = tmp_path / "repo"
    code_repo.mkdir(parents=True, exist_ok=True)
    ws_dir = tmp_path / "workstation"
    ws_dir.mkdir(parents=True, exist_ok=True)

    gov = tmp_path / "gov"
    for qstate in ("pending", "claimed", "blocked", "completed"):
        (gov / "5_tasks" / "queue" / qstate).mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records" / "loop_runs").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "authorizations").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "policies").mkdir(parents=True, exist_ok=True)
    (gov / "task_cards").mkdir(parents=True, exist_ok=True)
    (gov / "project.json").write_text(
        json.dumps(
            {
                "project": PROJECT,
                "schema_version": "1.0",
                "repos": {
                    "default": LANE_REPO_NAME,
                    "items": {LANE_REPO_NAME: str(code_repo)},
                },
                "paths": {
                    "queue_root": "5_tasks/queue",
                    "return_root": "task_cards",
                    "verdict_root": "task_cards",
                    "loop_runs_root": "5_tasks/records/loop_runs",
                    "authorizations_root": "5_tasks/authorizations",
                    "policies_root": "5_tasks/policies",
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    sessions_dir = home / ".pi" / "agent" / "sessions" / "--lapis-ws--"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return {
        "home": home,
        "gov": gov,
        "ws": ws_dir,
        "bin": bin_dir,
        "code_repo": code_repo,
        "sessions_dir": sessions_dir,
        "log_file": tmp_path / "pi_invocations.jsonl",
    }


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
        "title": f"Card {card_id}",
        "project": PROJECT,
        "task_mode": task_mode,
        "task_class": "standard",
        "status": queue_state,
        "assigned_to": instance,
        "agent_instance": instance,
        "claimed_by": instance,
        "harness": harness,
        "lane": {"repo": LANE_REPO_NAME, "paths": ["src/"]},
    }
    if extra:
        fm.update(extra)
    path = gov / "5_tasks" / "queue" / queue_state / f"{card_id.lower()}.md"
    path.write_text(render_markdown(fm, f"# {card_id}\n"), encoding="utf-8")
    return path


def _write_project_grant(
    gov: Path,
    *,
    auth_id: str = f"auth-{PROJECT}",
    revision: int = 1,
    status: str = "active",
    approved: bool = True,
    quota_mode: str = "observe",
    max_tasks: int = 0,
    active_from: str = "2026-01-01T00:00:00Z",
    expires_at: str = "",
    drivers: list[str] | None = None,
    hosts: list[str] | None = None,
    launch_harnesses: list[str] | None = None,
    task_modes: list[str] | None = None,
    project: str = PROJECT,
) -> Path:
    adir = gov / "5_tasks" / "authorizations" / auth_id
    adir.mkdir(parents=True, exist_ok=True)
    fm = {
        "record_type": "project_authorization",
        "authorization_id": auth_id,
        "revision": revision,
        "project": project,
        "status": status,
        "approved_by_owner": approved,
        "owner_approval_ref": "Owner-approved-2026-12-10",
        "action": "grant",
        "revised_at": "2026-12-10T00:00:00Z",
        "active_from": active_from,
        "expires_at": expires_at,
        "quota_mode": quota_mode,
        "max_tasks": max_tasks,
        "lanes": [
            {
                "repo": LANE_REPO_NAME,
                "task_modes": task_modes or ["code", "docs"],
                "drivers": drivers if drivers is not None else [ADVISOR_INSTANCE],
            }
        ],
        "hosts": hosts if hosts is not None else [HOST],
        "launch_harnesses": launch_harnesses if launch_harnesses is not None else ["pi"],
        "zones_open": [],
        "supersedes_policies": [],
        "previous_revision": None,
        "notes": "test fixture grant",
    }
    path = adir / f"r{revision}.md"
    path.write_text(render_markdown(fm, "# Project Authorization\n"), encoding="utf-8")
    return path


def _write_legacy_envelope(
    gov: Path,
    *,
    policy_id: str = "policy-lapis-001",
    agent_or_role: str = ADVISOR_INSTANCE,
    status: str = "active",
    active_from: str = "2026-01-01T00:00:00Z",
    expires_at: str = "2099-01-01T00:00:00Z",
    launch_harnesses: list[str] | None = None,
) -> Path:
    fm = {
        "record_type": "owner_autonomy_policy",
        "policy_id": policy_id,
        "mode": "PreAuthorized",
        "status": status,
        "approved_by_owner": True,
        "agent_or_role": agent_or_role,
        "active_from": active_from,
        "expires_at": expires_at,
        "max_tasks": 10,
        "task_selector_project": PROJECT,
        "task_selector_task_mode": "code",
        "task_selector_task_ids": [],
        "launch_harnesses": launch_harnesses if launch_harnesses is not None else ["pi"],
    }
    path = gov / "5_tasks" / "policies" / f"{policy_id}.md"
    path.write_text(render_markdown(fm, "# Legacy Envelope\n"), encoding="utf-8")
    return path


def _write_session_jsonl(sessions_dir: Path, session_id: str, entries: list[dict[str, Any]]) -> Path:
    path = sessions_dir / f"2026-12-10T10-00-00-000Z_{session_id}.jsonl"
    body = "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n"
    path.write_text(body, encoding="utf-8")
    return path


def _write_run_record(
    gov: Path,
    task_id: str,
    *,
    run_id: str,
    launches: list[dict[str, Any]],
    status: str = "ended",
    host: str | None = None,
    now: datetime | None = None,
) -> Path:
    ts = (now or datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_dir = gov / "5_tasks" / "records" / "loop_runs" / task_id
    run_dir.mkdir(parents=True, exist_ok=True)
    fm: dict[str, Any] = {
        "record_type": "loop_run",
        "run_id": run_id,
        "task_id": task_id,
        "project": PROJECT,
        "status": status,
        "pid": os.getpid(),
        "process_fingerprint": lrr.process_fingerprint(os.getpid()),
        "host": host or socket.gethostname(),
        "actor": ADVISOR_INSTANCE,
        "started_at": ts,
        "updated_at": ts,
        "launches": launches,
    }
    if status == "ended":
        fm["ended_at"] = ts
        fm["end_reason"] = "stopped"
    path = run_dir / f"{run_id}.md"
    path.write_text(render_markdown(fm, "# Loop Run\n"), encoding="utf-8")
    return path


def _read_invocations(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.is_file():
        return []
    return [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ---------------------------------------------------------------------------
# (a) Lapis CUSTOMERINCREMENTALREADY1 post-compaction waiting_input shape
# ---------------------------------------------------------------------------

def test_a_lapis_waiting_input_dry_run_then_confirm_and_invariance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-customerincrementalready1-a1b2c3d4e5f6"

    card_path = _write_card(gov, TASK, "claimed")
    _write_project_grant(gov, quota_mode="observe", launch_harnesses=["pi"])

    # Pre-existing failed/draft report artifact (must remain byte-for-byte untouched!)
    prior_report = gov / "task_cards" / TASK / "PRIOR-FAILED-REPORT.md"
    prior_report.parent.mkdir(parents=True, exist_ok=True)
    prior_report.write_text("# Prior Failure Notes\nDo not modify this historical file.\n", encoding="utf-8")
    prior_report_sha = _file_sha(prior_report)
    card_sha = _file_sha(card_path)

    # Lapis compaction-completed tail (waiting_input)
    sess_file = _write_session_jsonl(
        sessions_dir,
        sid,
        [
            {"type": "session", "id": sid},
            {"type": "message", "message": {"role": "user", "content": "Execute card"}},
            {"type": "compaction", "summary": "context compacted"},
        ],
    )
    run_path = _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100000_0001",
        launches=[
            {
                "card": TASK,
                "harness": "pi",
                "session_id": sid,
                "workstation": str(ws),
                "host": socket.gethostname(),
                "transport": "local",
                "started_at": "2026-12-10T09:50:00Z",
                "ended_at": "2026-12-10T09:55:00Z",
                "returncode": 0,
                "activity": {"last_event_at": "2026-12-10T09:55:00Z", "last_activity_kind": "agent_end"},
            }
        ],
    )
    run_sha = _file_sha(run_path)

    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True)
    feedback_msg = "Context compaction succeeded; continue running integration checks and write RETURN.md."

    # 1) Default `--dry-run` via CLI: zero writes, zero launch
    snap_before = _dir_snapshot(gov)
    rc_dry, out_dry, err_dry = _cli([
        "session", "continue",
        "--workspace-root", str(gov),
        "--task-id", TASK,
        "--actor", ADVISOR_INSTANCE,
        "--message", feedback_msg,
        "--request-id", "req-lapis-001",
        "--json",
    ])
    assert rc_dry == 0, (out_dry, err_dry)
    dry_data = json.loads(out_dry)
    assert dry_data["ok"] is True
    assert dry_data["verdict"] == "PASS"
    assert dry_data["phase"] == "dry_run"
    assert dry_data["pre_state"] == "waiting_input"
    assert dry_data["binding"]["session_id"] == sid
    assert dry_data["binding"]["task_id"] == TASK
    assert dry_data["binding"]["card_id"] == TASK
    assert dry_data["binding"]["project"] == PROJECT
    assert dry_data["dispatched_prompt"] == feedback_msg
    assert dry_data["boundary_shell_applied"] is False
    assert "--session-id" in (dry_data["argv_preview"] or [])
    assert sid in (dry_data["argv_preview"] or [])
    assert "5_tasks/records/session_continuations/" in str(dry_data["receipt_path"])
    assert _dir_snapshot(gov) == snap_before, "dry-run must be strictly zero-write"
    assert _read_invocations(log_file) == [], "dry-run must never launch harness"

    # 2) `--confirm` via CLI: resumes original session_id, verifies activity, writes immutable receipt
    rc_cfm, out_cfm, err_cfm = _cli([
        "session", "continue",
        "--workspace-root", str(gov),
        "--task-id", TASK,
        "--actor", ADVISOR_INSTANCE,
        "--message", feedback_msg,
        "--request-id", "req-lapis-001",
        "--wait", "5",
        "--confirm",
        "--json",
    ])
    assert rc_cfm == 0, (out_cfm, err_cfm)
    cfm_data = json.loads(out_cfm)
    assert cfm_data["ok"] is True
    assert cfm_data["verdict"] == "PASS"
    assert cfm_data["phase"] == "confirm"
    assert cfm_data["idempotent_replay"] is False
    assert cfm_data["delivery_status"] == "delivered_completed"
    assert cfm_data["post_activity_verified"] is True
    assert isinstance(cfm_data["pid"], int) and cfm_data["pid"] > 0
    assert cfm_data["returncode"] == 0
    assert cfm_data["post_evidence"]["session_file_changed"] is True

    # Verify fake pi stub received exact original --session-id & feedback message in workstation cwd
    invocations = _read_invocations(log_file)
    assert len(invocations) == 1
    inv = invocations[0]
    assert inv["cwd"] == str(ws)
    assert "--session-id" in inv["argv"]
    sid_idx = inv["argv"].index("--session-id")
    assert inv["argv"][sid_idx + 1] == sid
    assert feedback_msg in inv["argv"]

    # Verify immutable receipt exists with all required fields
    receipt_path = Path(cfm_data["receipt_path"])
    assert receipt_path.is_file()
    expected_dir = record_dir(gov, "session_continuations", TASK)
    assert receipt_path.parent == expected_dir
    assert receipt_path.name.startswith("cont_") and receipt_path.suffix == ".md"

    rmeta, rbody = require_frontmatter(receipt_path)
    assert rmeta["record_type"] == RecordType.SESSION_CONTINUATION
    for key in (
        "request_id", "actor", "project", "task_id", "card_id", "role", "instance",
        "session_id", "run_id", "round", "mode", "message_sha256", "pre_state",
        "delivery_status", "pid", "post_activity_verified", "dispatched_at",
    ):
        assert key in rmeta, f"missing receipt frontmatter key: {key}"
    assert rmeta["request_id"] == "req-lapis-001"
    assert rmeta["actor"] == ADVISOR_INSTANCE
    assert rmeta["project"] == PROJECT
    assert rmeta["task_id"] == TASK
    assert rmeta["card_id"] == TASK
    assert rmeta["session_id"] == sid
    assert rmeta["mode"] == "feedback"
    assert rmeta["pre_state"] == "waiting_input"
    assert rmeta["delivery_status"] == "delivered_completed"
    assert rmeta["post_activity_verified"] is True
    assert rmeta["message_sha256"] == hashlib.sha256(feedback_msg.encode("utf-8")).hexdigest()
    assert feedback_msg in rbody

    # Verify pre-existing failed report, card, and loop run record are byte-for-byte unchanged
    assert _file_sha(prior_report) == prior_report_sha
    assert _file_sha(card_path) == card_sha
    assert _file_sha(run_path) == run_sha

    # Verify governance landing scope automatically includes the immutable receipt directory
    from tools.aipos_cli.governance_commit import card_own_paths

    own_paths = card_own_paths(gov, TASK)
    assert f"5_tasks/records/session_continuations/{TASK}" in own_paths


def test_a_delivered_active_and_legacy_envelope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify `delivered_active` when resumed process remains alive past `wait_seconds`, and legacy envelope support."""
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-active-112233445566"

    _write_card(gov, TASK, "claimed")
    _write_legacy_envelope(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(
        sessions_dir,
        sid,
        [{"type": "session", "id": sid}, {"type": "compaction", "summary": "done"}],
    )
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100100_0001",
        launches=[
            {
                "card": TASK,
                "harness": "pi",
                "session_id": sid,
                "workstation": str(ws),
                "host": socket.gethostname(),
                "transport": "local",
                "started_at": "2026-12-10T09:50:00Z",
                "ended_at": "2026-12-10T09:55:00Z",
                "returncode": 0,
            }
        ],
    )
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True, sleep_seconds=5.0)

    res = sc.continue_session(
        gov,
        TASK,
        message="Continue long-running step.",
        actor=ADVISOR_INSTANCE,
        confirm=True,
        wait_seconds=0.35,
    )
    pid = res.get("pid")
    try:
        assert res["ok"] is True
        assert res["delivery_status"] == "delivered_active"
        assert res["post_activity_verified"] is True
        assert res["authorization"]["grant_kind"] == "owner_autonomy_policy"
        assert isinstance(pid, int) and pid > 0
        rmeta, _ = require_frontmatter(Path(res["receipt_path"]))
        assert rmeta["delivery_status"] == "delivered_active"
    finally:
        if isinstance(pid, int) and pid > 0:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass


# ---------------------------------------------------------------------------
# (b) `stalled` exited recoverable state with `--mode resume`
# ---------------------------------------------------------------------------

def test_b_stalled_exited_resume_mode_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-stalled-abcdef123456"

    _write_card(gov, TASK, "claimed")
    _write_project_grant(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(
        sessions_dir,
        sid,
        [
            {"type": "session", "id": sid},
            {"type": "message", "message": {"role": "user", "content": "Run tests"}},
            {"type": "message", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "transient 503"}},
        ],
    )
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100200_0001",
        launches=[
            {
                "card": TASK,
                "harness": "pi",
                "session_id": sid,
                "workstation": str(ws),
                "host": socket.gethostname(),
                "transport": "local",
                "started_at": "2026-12-10T09:50:00Z",
                "ended_at": "2026-12-10T09:52:00Z",
                "returncode": 1,
                "outcome": "early_exit",
            }
        ],
    )
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True)

    rc, out, err = _cli([
        "session", "continue",
        "--workspace-root", str(gov),
        "--task-id", TASK,
        "--actor", ADVISOR_INSTANCE,
        "--mode", "resume",
        "--message", "Transient 503 cleared; resume original session from last checkpoint.",
        "--confirm",
        "--wait", "5",
        "--json",
    ])
    assert rc == 0, (out, err)
    data = json.loads(out)
    assert data["ok"] is True
    assert data["pre_state"] == "stalled"
    assert data["mode"] == "resume"
    assert data["delivery_status"] == "delivered_completed"
    assert data["post_activity_verified"] is True
    invocations = _read_invocations(log_file)
    assert len(invocations) == 1
    assert sid in invocations[0]["argv"]
    rmeta, _ = require_frontmatter(Path(data["receipt_path"]))
    assert rmeta["pre_state"] == "stalled"
    assert rmeta["mode"] == "resume"
    assert rmeta["delivery_status"] == "delivered_completed"


# ---------------------------------------------------------------------------
# (c) Non-preemption, terminal protection, uncertain refusal & concurrent lock
# ---------------------------------------------------------------------------

def test_c_non_preemption_running_waiting_model_and_alive_stalled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    _write_project_grant(gov, launch_harnesses=["pi"])
    _install_fake_pi(env["bin"], log_file=log_file, exit_code=0, emit_events=True)

    with fixture_procs.running([sys.executable, "-c", "import time; time.sleep(60)"]) as proc:
        fp = lrr.process_fingerprint(proc.pid)
        now = datetime(2026, 12, 10, 11, 0, 0, tzinfo=timezone.utc)
        fresh_ts = (now - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_ts = (now - timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")

        cases = [
            ("LAPIS-RUN1", "lybra-run1-111111111111", "tool:bash", fresh_ts,
             [{"type": "session", "id": "lybra-run1-111111111111"}, {"type": "message", "message": {"role": "assistant", "stopReason": "toolUse"}}],
             "running", "SESSION_ACTIVE_RUNNING"),
            ("LAPIS-WAIT1", "lybra-wait1-222222222222", "tool_end:bash", fresh_ts,
             [{"type": "session", "id": "lybra-wait1-222222222222"}, {"type": "message", "message": {"role": "user", "content": "hi"}}],
             "waiting_model", "SESSION_WAITING_MODEL"),
            ("LAPIS-STALLALIVE1", "lybra-stallalive-333333333333", "output", stale_ts,
             [{"type": "session", "id": "lybra-stallalive-333333333333"}, {"type": "message", "message": {"role": "user", "content": "hi"}}],
             "stalled", "SESSION_STALLED_PROCESS_ALIVE"),
        ]
        for cid, sid, act_kind, ev_ts, entries, exp_state, exp_code in cases:
            _write_card(gov, cid, "claimed")
            _write_session_jsonl(sessions_dir, sid, entries)
            _write_run_record(
                gov,
                cid,
                run_id=f"looprun_20261210_110000_{cid.lower()}",
                status="running",
                now=now,
                launches=[
                    {
                        "card": cid,
                        "harness": "pi",
                        "session_id": sid,
                        "workstation": str(ws),
                        "host": socket.gethostname(),
                        "transport": "local",
                        "pid": proc.pid,
                        "pgid": proc.pid,
                        "process_fingerprint": fp,
                        "started_at": ev_ts,
                        "activity": {"last_event_at": ev_ts, "last_activity_kind": act_kind},
                    }
                ],
            )
            snap = _dir_snapshot(gov)
            res = sc.continue_session(
                gov,
                cid,
                message="Should never preempt active process",
                actor=ADVISOR_INSTANCE,
                confirm=True,
                now=now,
            )
            assert res["ok"] is False
            assert res["verdict"] == "BLOCK"
            assert res["pre_state"] == exp_state
            assert res["error_code"] == exp_code
            assert _dir_snapshot(gov) == snap
            assert _read_invocations(log_file) == []


def test_c_completed_and_uncertain_refused_zero_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    _write_project_grant(gov, launch_harnesses=["pi"])
    _install_fake_pi(env["bin"], log_file=log_file, exit_code=0, emit_events=True)

    # 1) completed (valid Return artifact on disk)
    cid_done = "LAPIS-DONE1"
    sid_done = "lybra-done1-aaaaaaaaaaaa"
    _write_card(gov, cid_done, "completed")
    _write_session_jsonl(sessions_dir, sid_done, [{"type": "compaction", "summary": "done"}])
    _write_run_record(
        gov,
        cid_done,
        run_id="looprun_20261210_100300_done",
        launches=[{
            "card": cid_done, "harness": "pi", "session_id": sid_done,
            "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
            "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )
    snap = _dir_snapshot(gov)
    res_done = sc.continue_session(gov, cid_done, message="Too late", actor=ADVISOR_INSTANCE, confirm=True)
    assert res_done["ok"] is False and res_done["pre_state"] == "completed"
    assert res_done["error_code"] == "SESSION_ALREADY_COMPLETED"
    assert _dir_snapshot(gov) == snap

    # 2) uncertain (remote unprobeable host)
    cid_rem = "LAPIS-REMOTE1"
    sid_rem = "lybra-remote1-bbbbbbbbbbbb"
    _write_card(gov, cid_rem, "claimed")
    _write_run_record(
        gov,
        cid_rem,
        run_id="looprun_20261210_100300_rem",
        status="running",
        host="remote-other-host",
        launches=[{
            "card": cid_rem, "harness": "pi", "session_id": sid_rem,
            "workstation": "/remote/ws", "host": "remote-other-host", "transport": "ssh",
            "started_at": "2026-12-10T09:50:00Z",
        }],
    )
    snap2 = _dir_snapshot(gov)
    res_rem = sc.continue_session(gov, cid_rem, message="Cannot probe remote", actor=ADVISOR_INSTANCE, confirm=True)
    assert res_rem["ok"] is False and res_rem["pre_state"] == "uncertain"
    assert res_rem["error_code"] == "SESSION_STATE_UNCERTAIN"
    assert _dir_snapshot(gov) == snap2
    assert _read_invocations(log_file) == []


def test_c_concurrent_lock_conflict_and_stale_lock_reclaim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-lock-998877665544"

    _write_card(gov, TASK, "claimed")
    _write_project_grant(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(sessions_dir, sid, [{"type": "compaction", "summary": "done"}])
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100400_0001",
        launches=[{
            "card": TASK, "harness": "pi", "session_id": sid,
            "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
            "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True)

    lock_path = sc.session_continue_lock_path(gov, TASK, sid)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # 1) Live process holding lock -> both dry-run and confirm refused with SESSION_CONTINUE_LOCKED
    with fixture_procs.running([sys.executable, "-c", "import time; time.sleep(60)"]) as holder:
        lock_payload = {
            "token": "live-holder-token",
            "pid": holder.pid,
            "process_fingerprint": lrr.process_fingerprint(holder.pid),
            "host": socket.gethostname(),
            "card_id": TASK,
            "session_id": sid,
            "actor": ADVISOR_INSTANCE,
            "acquired_at": "2026-12-10T10:00:00Z",
        }
        lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")

        res_dry = sc.continue_session(gov, TASK, message="Concurrent dry", actor=ADVISOR_INSTANCE, confirm=False)
        assert res_dry["ok"] is False and res_dry["error_code"] == "SESSION_CONTINUE_LOCKED"

        rc_cfm, out_cfm, _ = _cli([
            "session", "continue",
            "--workspace-root", str(gov),
            "--task-id", TASK,
            "--actor", ADVISOR_INSTANCE,
            "--message", "Concurrent confirm",
            "--confirm",
            "--json",
        ])
        assert rc_cfm == declared_exit_code("lybra_session_continue", "locked")
        assert json.loads(out_cfm)["error_code"] == "SESSION_CONTINUE_LOCKED"
        assert _read_invocations(log_file) == []

    # 2) Holder is now dead -> stale lock is automatically reclaimed and continuation succeeds
    res_ok = sc.continue_session(gov, TASK, message="After stale lock cleared", actor=ADVISOR_INSTANCE, confirm=True, wait_seconds=5)
    assert res_ok["ok"] is True
    assert res_ok["delivery_status"] == "delivered_completed"
    assert not lock_path.exists(), "lock must be released after completion"
    assert len(_read_invocations(log_file)) == 1


# ---------------------------------------------------------------------------
# (d) Idempotency (`request_id` replay without second launch or duplicate receipt)
# ---------------------------------------------------------------------------

def test_d_idempotent_replay_does_not_relaunch_or_duplicate_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-idem-123456abcdef"

    _write_card(gov, TASK, "claimed")
    _write_project_grant(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(sessions_dir, sid, [{"type": "compaction", "summary": "done"}])
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100500_0001",
        launches=[{
            "card": TASK, "harness": "pi", "session_id": sid,
            "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
            "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True)

    first = sc.continue_session(
        gov,
        TASK,
        message="Apply fix and report.",
        actor=ADVISOR_INSTANCE,
        request_id="req-idem-42",
        confirm=True,
        wait_seconds=5,
    )
    assert first["ok"] is True and first["idempotent_replay"] is False
    assert len(_read_invocations(log_file)) == 1

    # Even if card later becomes completed on disk, repeating the same request_id replays cleanly!
    ret_path = gov / "task_cards" / TASK / "RETURN.md"
    ret_path.parent.mkdir(parents=True, exist_ok=True)
    ret_path.write_text(
        "---\ncommit_sha: " + "a" * 40 + "\ntree_hash: " + "b" * 40 + "\nbranch: card/LAPIS-1\n---\n# Done\nAll tests passed.\n",
        encoding="utf-8",
    )

    second = sc.continue_session(
        gov,
        TASK,
        message="Apply fix and report.",
        actor=ADVISOR_INSTANCE,
        request_id="req-idem-42",
        confirm=True,
        wait_seconds=5,
    )
    assert second["ok"] is True
    assert second["verdict"] == "PASS"
    assert second["idempotent_replay"] is True
    assert second["receipt_path"] == first["receipt_path"]
    assert second["delivery_status"] == first["delivery_status"]
    assert second["dispatched_at"] == first["dispatched_at"]
    assert len(_read_invocations(log_file)) == 1, "idempotent replay must not relaunch harness"

    receipts = list(record_dir(gov, "session_continuations", TASK).glob("cont_*.md"))
    assert len(receipts) == 1, "idempotent replay must not write duplicate receipt"


# ---------------------------------------------------------------------------
# (e) Authorization, binding, credential guard & auditor read-only boundary shell
# ---------------------------------------------------------------------------

def test_e_authorization_binding_and_credential_guard_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-auth-fedcba654321"

    _write_card(gov, TASK, "claimed")
    _write_card(gov, OTHER_TASK, "claimed")
    _write_project_grant(gov, launch_harnesses=["pi"])
    _write_session_jsonl(sessions_dir, sid, [{"type": "compaction", "summary": "done"}])
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100600_0001",
        launches=[{
            "card": TASK, "harness": "pi", "session_id": sid,
            "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
            "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )
    _install_fake_pi(env["bin"], log_file=log_file, exit_code=0, emit_events=True)

    # 1) Unauthorized actor (same project, not in grant drivers)
    r_unauth = sc.continue_session(gov, TASK, message="hi", actor=INTRUDER_ADVISOR, confirm=True)
    assert r_unauth["ok"] is False and r_unauth["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED"

    # 2) Cross-project actor
    r_cross = sc.continue_session(gov, TASK, message="hi", actor=OTHER_PROJ_ADVISOR, confirm=True)
    assert r_cross["ok"] is False and r_cross["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED"

    # 3) Wrong session_id (binding mismatch)
    r_bind = sc.continue_session(
        gov, TASK, message="hi", actor=ADVISOR_INSTANCE, session_id="lybra-other-000000000000", confirm=True
    )
    assert r_bind["ok"] is False and r_bind["error_code"] == "SESSION_BINDING_MISMATCH"

    # 4) Plaintext credentials in message (must fail-closed & never echo secret!)
    secret_sk = "sk-proj-RealLookingSecretToken9876543210abcdef"
    secret_gh = "ghp_0123456789abcdef0123456789abcdef0123"
    secret_pk = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234567890abcdef1234567890\n-----END RSA PRIVATE KEY-----"
    for secret in (secret_sk, secret_gh, secret_pk):
        rc_cred, out_cred, err_cred = _cli([
            "session", "continue",
            "--workspace-root", str(gov),
            "--task-id", TASK,
            "--actor", ADVISOR_INSTANCE,
            "--message", f"Use this credential: {secret}",
            "--confirm",
            "--json",
        ])
        assert rc_cred == declared_exit_code("lybra_session_continue", "credential_rejected")
        payload = json.loads(out_cred)
        assert payload["error_code"] == "SESSION_MESSAGE_CREDENTIAL_REJECTED"
        assert payload["message_preview"] is None
        assert payload["dispatched_prompt"] is None
        assert secret not in out_cred and secret not in err_cred

    # 5) Grant revoked or expired or missing `pi` in launch_harnesses -> UNAUTHORIZED
    _write_project_grant(gov, revision=2, status="revoked", launch_harnesses=["pi"])
    r_rev = sc.continue_session(gov, TASK, message="hi", actor=ADVISOR_INSTANCE, confirm=True)
    assert r_rev["ok"] is False and r_rev["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED"

    _write_project_grant(gov, revision=3, status="active", expires_at="2020-01-01T00:00:00Z", launch_harnesses=["pi"])
    r_exp = sc.continue_session(gov, TASK, message="hi", actor=ADVISOR_INSTANCE, confirm=True)
    assert r_exp["ok"] is False and r_exp["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED"

    _write_project_grant(gov, revision=4, status="active", expires_at="", launch_harnesses=[])
    r_no_pi = sc.continue_session(gov, TASK, message="hi", actor=ADVISOR_INSTANCE, confirm=True)
    assert r_no_pi["ok"] is False and r_no_pi["error_code"] == "SESSION_CONTINUE_UNAUTHORIZED"

    assert _read_invocations(log_file) == [], "none of the refused cases may launch harness"


def test_e_auditor_readonly_boundary_shell_consistent_preview_dispatch_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    audit_sid = "lybra-lapis-audit-1122aabbccdd"

    _write_card(gov, TASK, "claimed")
    _write_card(
        gov,
        AUDIT,
        "claimed",
        task_mode="audit",
        instance=AUDIT_INSTANCE,
        extra={"reviewed_task_id": TASK, "audit_round": 1},
    )
    _write_project_grant(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(sessions_dir, audit_sid, [{"type": "compaction", "summary": "audit compacted"}])
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100700_audit",
        launches=[{
            "card": AUDIT, "harness": "pi", "session_id": audit_sid,
            "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
            "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True)

    note = "Evidence log is located at artifacts/run-01.txt."
    preview = sc.continue_session(
        gov, TASK, role="auditor", message=note, actor=ADVISOR_INSTANCE, confirm=False, lang="zh"
    )
    assert preview["ok"] is True
    assert preview["binding"]["card_id"] == AUDIT
    assert preview["binding"]["role"] == "auditor"
    assert preview["boundary_shell_applied"] is True
    assert note in preview["dispatched_prompt"]
    assert "不得更改原验收标准" in preview["dispatched_prompt"]
    assert "PASS" in preview["dispatched_prompt"]

    confirmed = sc.continue_session(
        gov, TASK, role="auditor", message=note, actor=ADVISOR_INSTANCE, confirm=True, wait_seconds=5, lang="zh"
    )
    assert confirmed["ok"] is True
    assert confirmed["boundary_shell_applied"] is True
    assert confirmed["dispatched_prompt"] == preview["dispatched_prompt"]

    invocations = _read_invocations(log_file)
    assert len(invocations) == 1
    assert preview["dispatched_prompt"] in invocations[0]["argv"]
    assert audit_sid in invocations[0]["argv"]

    rmeta, rbody = require_frontmatter(Path(confirmed["receipt_path"]))
    assert rmeta["role"] == "auditor"
    assert rmeta["card_id"] == AUDIT
    assert rmeta["task_id"] == TASK
    assert rmeta["boundary_shell_applied"] is True
    assert note in rbody
    assert preview["dispatched_prompt"] in rbody


# ---------------------------------------------------------------------------
# (f) Delivery failure honesty & uncertain zero-activity honesty
# ---------------------------------------------------------------------------

def test_f_delivery_failed_nonzero_exit_and_uncertain_silent_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-fail-deadbeef1234"

    _write_card(gov, TASK, "claimed")
    _write_project_grant(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(sessions_dir, sid, [{"type": "compaction", "summary": "done"}])
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100800_fail",
        launches=[{
            "card": TASK, "harness": "pi", "session_id": sid,
            "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
            "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
        }],
    )

    # 1) Non-zero exit -> delivery_failed, non-zero CLI exit code, receipt records delivery_failed honestly
    _install_fake_pi(
        env["bin"],
        log_file=log_file,
        session_file=sess_file,
        exit_code=17,
        emit_events=False,
        stderr_msg="pi runtime crashed with error 17",
    )
    rc, out, err = _cli([
        "session", "continue",
        "--workspace-root", str(gov),
        "--task-id", TASK,
        "--actor", ADVISOR_INSTANCE,
        "--message", "Try resuming",
        "--request-id", "req-fail-1",
        "--confirm",
        "--wait", "5",
        "--json",
    ])
    assert rc == declared_exit_code("lybra_session_continue", "delivery_failed")
    assert rc != 0
    data = json.loads(out)
    assert data["ok"] is False
    assert data["verdict"] == "BLOCK"
    assert data["error_code"] == "SESSION_CONTINUE_DELIVERY_FAILED"
    assert data["delivery_status"] == "delivery_failed"
    assert data["returncode"] == 17
    assert data["receipt_path"]
    rmeta, _ = require_frontmatter(Path(data["receipt_path"]))
    assert rmeta["delivery_status"] == "delivery_failed"
    assert rmeta["returncode"] == 17
    assert "17" in str(rmeta["error_summary"])

    # 2) Zero exit with zero events and zero session/artifact change -> honest `uncertain`
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=False)
    res_unc = sc.continue_session(
        gov,
        TASK,
        message="Silent stub test",
        actor=ADVISOR_INSTANCE,
        request_id="req-uncertain-1",
        confirm=True,
        wait_seconds=5,
    )
    assert res_unc["ok"] is True
    assert res_unc["delivery_status"] == "uncertain"
    assert res_unc["post_activity_verified"] is False
    rmeta2, _ = require_frontmatter(Path(res_unc["receipt_path"]))
    assert rmeta2["delivery_status"] == "uncertain"
    assert rmeta2["post_activity_verified"] is False


# ---------------------------------------------------------------------------
# (g) `--lang en` zero CJK & single-source schema alignment
# ---------------------------------------------------------------------------

def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_iter_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_iter_strings(item))
    return out


def test_g_en_zero_cjk_in_schema_and_cli_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1) Schema `texts.en` and `auditor_boundary_shell.en` have ZERO CJK
    decl = sc.continue_declaration()
    en_texts = decl["texts"]["en"]
    for s in _iter_strings(en_texts):
        assert not CJK_RE.search(s), f"CJK found in verbs.schema lybra_session_continue.texts.en: {s!r}"
    assert not CJK_RE.search(decl["auditor_boundary_shell"]["en"]), "CJK found in auditor_boundary_shell.en"
    assert decl["modes"] == ["feedback", "resume"]
    assert decl["delivery_statuses"] == ["delivered_active", "delivered_exited", "delivered_completed", "delivery_failed", "uncertain"]
    assert decl["single_implementation"] == "tools/aipos_cli/session_control.continue_session"

    # Verify governance_root_resolution.commands includes "session continue"
    from tools.schema_loader import load_schema

    verbs_schema = load_schema("verbs")
    assert "session continue" in verbs_schema["governance_root_resolution"]["commands"]
    enums_schema = load_schema("enums")
    rec_types = {v["value"] for v in enums_schema["enums"]["record_type"]["values"]}
    assert "session_continuation" in rec_types

    # 2) CLI `--lang en` text outputs across dry-run (executor & auditor), confirm, unauthorized, credential, delivery_failed
    env = _init_env(tmp_path, monkeypatch)
    gov, ws, sessions_dir, log_file = env["gov"], env["ws"], env["sessions_dir"], env["log_file"]
    sid = "lybra-lapis-en-112233445566"
    audit_sid = "lybra-lapis-en-aud-665544332211"

    _write_card(gov, TASK, "claimed")
    _write_card(gov, AUDIT, "claimed", task_mode="audit", instance=AUDIT_INSTANCE, extra={"reviewed_task_id": TASK})
    _write_project_grant(gov, launch_harnesses=["pi"])
    sess_file = _write_session_jsonl(sessions_dir, sid, [{"type": "compaction", "summary": "done"}])
    _write_session_jsonl(sessions_dir, audit_sid, [{"type": "compaction", "summary": "done"}])
    _write_run_record(
        gov,
        TASK,
        run_id="looprun_20261210_100900_en",
        launches=[
            {
                "card": TASK, "harness": "pi", "session_id": sid,
                "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
                "started_at": "2026-12-10T09:50:00Z", "ended_at": "2026-12-10T09:55:00Z", "returncode": 0,
            },
            {
                "card": AUDIT, "harness": "pi", "session_id": audit_sid,
                "workstation": str(ws), "host": socket.gethostname(), "transport": "local",
                "started_at": "2026-12-10T09:56:00Z", "ended_at": "2026-12-10T09:58:00Z", "returncode": 0,
            },
        ],
    )
    _install_fake_pi(env["bin"], log_file=log_file, session_file=sess_file, exit_code=0, emit_events=True)

    # Dry-run executor
    rc1, out1, err1 = _cli([
        "session", "continue", "--workspace-root", str(gov),
        "--task-id", TASK, "--actor", ADVISOR_INSTANCE, "--message", "Proceed with tests.", "--lang", "en",
    ])
    assert rc1 == 0 and not CJK_RE.search(out1 + err1), (out1, err1)

    # Dry-run auditor (boundary shell in en)
    rc2, out2, err2 = _cli([
        "session", "continue", "--workspace-root", str(gov),
        "--task-id", TASK, "--role", "auditor", "--actor", ADVISOR_INSTANCE,
        "--message", "Evidence at artifacts/log.txt.", "--lang", "en",
    ])
    assert rc2 == 0 and not CJK_RE.search(out2 + err2), (out2, err2)
    assert "AUDITOR READ-ONLY BOUNDARY SHELL" in out2

    # Confirm delivered
    rc3, out3, err3 = _cli([
        "session", "continue", "--workspace-root", str(gov),
        "--task-id", TASK, "--actor", ADVISOR_INSTANCE, "--message", "Proceed with tests.",
        "--request-id", "req-en-1", "--confirm", "--wait", "5", "--lang", "en",
    ])
    assert rc3 == 0 and not CJK_RE.search(out3 + err3), (out3, err3)

    # Unauthorized error in en
    rc4, out4, err4 = _cli([
        "session", "continue", "--workspace-root", str(gov),
        "--task-id", TASK, "--actor", INTRUDER_ADVISOR, "--message", "Unauthorized.", "--lang", "en",
    ])
    assert rc4 == declared_exit_code("lybra_session_continue", "unauthorized")
    assert not CJK_RE.search(out4 + err4), (out4, err4)

    # Credential rejected error in en
    rc5, out5, err5 = _cli([
        "session", "continue", "--workspace-root", str(gov),
        "--task-id", TASK, "--actor", ADVISOR_INSTANCE,
        "--message", "token=sk-proj-AnotherFakeSecret1234567890abcdef", "--lang", "en",
    ])
    assert rc5 == declared_exit_code("lybra_session_continue", "credential_rejected")
    assert not CJK_RE.search(out5 + err5), (out5, err5)

    # Missing task error in en
    rc6, out6, err6 = _cli([
        "session", "continue", "--workspace-root", str(gov),
        "--task-id", "LAPIS-DOES-NOT-EXIST", "--actor", ADVISOR_INSTANCE,
        "--message", "Hello.", "--lang", "en",
    ])
    assert rc6 == declared_exit_code("lybra_session_continue", "not_found")
    assert not CJK_RE.search(out6 + err6), (out6, err6)
