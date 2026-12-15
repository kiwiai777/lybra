"""AIPOS-F297 (P1-2) & AIPOS-F298 (P1-3, P0-D): Session truth diagnosis & controlled continuation.

Single source of truth shared by `lybra session inspect` (strictly read-only 6-state diagnosis)
and `lybra session continue` (advisor-driven original-session continuation with authorization
scope check, non-preemptive lock, credential guard, auditor read-only boundary shell,
idempotent replay, and immutable delivery receipt).
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tools.aipos_cli.clock import file_slug, iso_z, judged_now, utc_now

INSPECT_VERB = "lybra_session_inspect"
CONTINUE_VERB = "lybra_session_continue"

_ABNORMAL_STOP_REASONS = frozenset({"aborted", "cancelled", "canceled"})
_TOOL_USE_STOP_REASONS = frozenset({"toolUse", "tool_use", "tool_calls"})
_ACTIVE_OUTPUT_KINDS = frozenset({"assistant", "output", "stderr", "stream"})
_EARLY_EXIT_FAILURE_KINDS = frozenset({
    "credential",
    "quota",
    "provider_error",
    "context_overflow",
    "run_context_overflow",
})


class SessionInspectError(ValueError):
    """Fail-closed error for `lybra session inspect` with structured error code & bilingual detail."""

    def __init__(self, code: str, *, detail_zh: str, detail_en: str, exit_key: str,
                 task_id: str = "", role: str = "") -> None:
        super().__init__(f"{code}: {detail_zh}")
        self.code = code
        self.detail_zh = detail_zh
        self.detail_en = detail_en
        self.exit_key = exit_key
        self.task_id = task_id
        self.role = role

    def render(self, lang: str) -> str:
        t = inspect_texts(lang)
        template = str((t.get("errors") or {}).get(self.code) or "{detail}")
        detail = self.detail_en if lang == "en" else self.detail_zh
        none_val = str(t.get("none_value") or "(none)")
        return template.format(
            task_id=self.task_id or none_val,
            role=self.role or none_val,
            detail=detail,
        )

    def to_payload(self, lang: str) -> dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.code,
            "message": self.render(lang),
            "task_id": self.task_id or None,
            "role": self.role or None,
        }


def inspect_declaration() -> dict[str, Any]:
    """Read `verbs.schema.json` `verbs.lybra_session_inspect` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    verb = (load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get(INSPECT_VERB)
    if not isinstance(verb, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{INSPECT_VERB} 未声明")
    states = verb.get("states")
    if not isinstance(states, dict) or len(states) != 6:
        raise SchemaLoadError(f"verbs.schema.json verbs.{INSPECT_VERB}.states 未声明完整 6 态")
    if not isinstance(verb.get("texts"), dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{INSPECT_VERB}.texts 未声明")
    return verb


def inspect_roles() -> tuple[str, ...]:
    """Role filter choices projected from `enums.schema.json` `kickoff_role` (single source)."""
    from tools.schema_loader import get_enum_values

    return tuple(str(v) for v in get_enum_values("kickoff_role"))


def inspect_texts(lang: str | None = None) -> dict[str, Any]:
    """Read bilingual texts via the single F276 reader `i18n.texts`."""
    from tools.aipos_cli.i18n import texts as bilingual_texts

    decl = inspect_declaration()
    return bilingual_texts(decl["texts"], lang, where=f"verbs.schema.json verbs.{INSPECT_VERB}.texts")


def _iso_from_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_project_name(governance_root: Path, card_meta: dict[str, Any]) -> str | None:
    from tools.aipos_cli.workspace_config import read_project_json

    project_file = governance_root / "project.json"
    if project_file.is_file():
        try:
            data = read_project_json(governance_root)
        except (OSError, ValueError):
            data = {}
        name = str(data.get("project") or "").strip()
        if name:
            return name
    card_proj = str(card_meta.get("project") or "").strip()
    return card_proj or None


def _resolve_target_card(
    governance_root: Path,
    task_id: str,
    role: str | None,
) -> tuple[str, str, str, Path, str | None, dict[str, Any]]:
    """Resolve `(parent_task_id, card_id, resolved_role, card_path, queue_state, card_meta)`.

    Fail-closed on missing task, unreadable card, or role/card mismatch.
    """
    from tools.aipos_cli.audit_derivation import (
        audit_card_reviewed_id,
        audit_round_ids,
        find_open_audit_task,
        is_audit_card,
    )
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.task_loader import AmbiguousTaskCard, find_task_card

    tid = str(task_id or "").strip()
    if not tid:
        raise SessionInspectError(
            "SESSION_TASK_NOT_FOUND",
            detail_zh="缺少 --task-id",
            detail_en="missing --task-id",
            exit_key="not_found",
            task_id=tid,
            role=role or "",
        )
    allowed_roles = inspect_roles()
    if role is not None and role not in allowed_roles:
        raise SessionInspectError(
            "SESSION_BINDING_MISMATCH",
            detail_zh=f"不支持的角色 {role!r}(允许: {', '.join(allowed_roles)})",
            detail_en=f"unsupported role {role!r} (allowed: {', '.join(allowed_roles)})",
            exit_key="binding_mismatch",
            task_id=tid,
            role=str(role),
        )

    try:
        card_path, queue_state = find_task_card(governance_root, tid)
    except AmbiguousTaskCard as exc:
        raise SessionInspectError(
            "SESSION_RECORD_UNREADABLE",
            detail_zh=f"卡 {tid} 在队列中存在多份冲突副本: {exc}",
            detail_en=f"ambiguous duplicate queue cards for {tid}",
            exit_key="unreadable",
            task_id=tid,
            role=role or "",
        ) from exc

    if card_path is None:
        raise SessionInspectError(
            "SESSION_TASK_NOT_FOUND",
            detail_zh=f"在治理根队列中未找到卡 {tid}",
            detail_en=f"task card {tid} not found in governance queue",
            exit_key="not_found",
            task_id=tid,
            role=role or "",
        )

    try:
        card_meta, _body = require_frontmatter(card_path)
    except FrontmatterReadError as exc:
        raise SessionInspectError(
            "SESSION_RECORD_UNREADABLE",
            detail_zh=f"卡面不可读({card_path}): {exc}",
            detail_en=f"card frontmatter unreadable ({card_path})",
            exit_key="unreadable",
            task_id=tid,
            role=role or "",
        ) from exc

    card_is_audit = is_audit_card(tid, card_meta)

    if role is None:
        if card_is_audit:
            reviewed = audit_card_reviewed_id(tid, card_meta) or tid
            return reviewed, tid, "auditor", card_path, queue_state, card_meta
        return tid, tid, "executor", card_path, queue_state, card_meta

    if role == "executor":
        if card_is_audit:
            raise SessionInspectError(
                "SESSION_BINDING_MISMATCH",
                detail_zh=f"卡 {tid} 是审计卡, 与 --role executor 冲突",
                detail_en=f"card {tid} is an audit card, which conflicts with --role executor",
                exit_key="binding_mismatch",
                task_id=tid,
                role=role,
            )
        return tid, tid, "executor", card_path, queue_state, card_meta

    # role == "auditor"
    if card_is_audit:
        reviewed = audit_card_reviewed_id(tid, card_meta) or tid
        return reviewed, tid, "auditor", card_path, queue_state, card_meta

    audit_id = find_open_audit_task(tid, governance_root)
    if audit_id is None:
        rounds = audit_round_ids(tid, governance_root)
        audit_id = rounds[-1] if rounds else None
    if audit_id is None:
        raise SessionInspectError(
            "SESSION_TASK_NOT_FOUND",
            detail_zh=f"卡 {tid} 当前未派生关联审计卡",
            detail_en=f"no derived audit card found for task {tid}",
            exit_key="not_found",
            task_id=tid,
            role=role,
        )
    try:
        audit_path, audit_state = find_task_card(governance_root, audit_id)
    except AmbiguousTaskCard as exc:
        raise SessionInspectError(
            "SESSION_RECORD_UNREADABLE",
            detail_zh=f"审计卡 {audit_id} 在队列中存在多份冲突副本: {exc}",
            detail_en=f"ambiguous duplicate queue cards for audit card {audit_id}",
            exit_key="unreadable",
            task_id=tid,
            role=role,
        ) from exc
    if audit_path is None:
        raise SessionInspectError(
            "SESSION_TASK_NOT_FOUND",
            detail_zh=f"找不到关联审计卡 {audit_id}",
            detail_en=f"associated audit card {audit_id} not found",
            exit_key="not_found",
            task_id=tid,
            role=role,
        )
    try:
        audit_meta, _abody = require_frontmatter(audit_path)
    except FrontmatterReadError as exc:
        raise SessionInspectError(
            "SESSION_RECORD_UNREADABLE",
            detail_zh=f"审计卡面不可读({audit_path}): {exc}",
            detail_en=f"audit card frontmatter unreadable ({audit_path})",
            exit_key="unreadable",
            task_id=tid,
            role=role,
        ) from exc
    return tid, audit_id, "auditor", audit_path, audit_state, audit_meta


def _resolve_round(governance_root: Path, parent_task_id: str, card_id: str, role: str,
                   card_meta: dict[str, Any]) -> int:
    from tools.aipos_cli.audit_derivation import audit_round_ids

    if role == "auditor":
        rounds = audit_round_ids(parent_task_id, governance_root)
        if card_id in rounds:
            return rounds.index(card_id) + 1
        raw = card_meta.get("audit_round") or card_meta.get("round")
        return int(raw) if isinstance(raw, int) and raw > 0 else 1
    rework_rounds = card_meta.get("rework_rounds")
    if isinstance(rework_rounds, list) and rework_rounds:
        last = rework_rounds[-1]
        if isinstance(last, dict) and isinstance(last.get("round"), int) and last["round"] > 0:
            return int(last["round"]) + 1
        return len(rework_rounds) + 1
    return 1


def _resolve_card_harness(governance_root: Path, card_id: str, role: str, card_meta: dict[str, Any],
                          matched_launch: dict[str, Any] | None) -> str | None:
    from tools.aipos_cli.loop_driver import CardHarnessUnresolved, card_harness
    from tools.aipos_cli.workspace_config import ExecutionDeclarationError
    from tools.schema_loader import SchemaLoadError

    if matched_launch and str(matched_launch.get("harness") or "").strip():
        return str(matched_launch["harness"]).strip()
    try:
        return card_harness(card_meta, governance_root, task_id=card_id, audit_card=(role == "auditor"))
    except (CardHarnessUnresolved, ExecutionDeclarationError, SchemaLoadError):
        face = str(card_meta.get("harness") or "").strip()
        return face or None


def _collect_runs(governance_root: Path, parent_task_id: str, card_id: str,
                  decl: dict[str, Any]) -> list[dict[str, Any]]:
    """Read all loop run records for `(parent_task_id, card_id)` newest-first (read-only)."""
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, _run_files, loop_runs_dir, read_run

    paths: list[Path] = []
    seen: set[Path] = set()
    candidates = [parent_task_id] + ([card_id] if card_id != parent_task_id else [])
    for tid in candidates:
        try:
            run_dir = loop_runs_dir(governance_root, tid)
        except ValueError:
            continue
        for p in _run_files(run_dir):
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                paths.append(p)
    paths.sort(key=lambda p: p.name, reverse=True)
    runs: list[dict[str, Any]] = []
    for p in paths:
        try:
            runs.append(read_run(p, decl))
        except LoopRunRecordError as exc:
            raise SessionInspectError(
                "SESSION_RECORD_UNREADABLE",
                detail_zh=f"loop 运行记录不可读({p}): {exc}",
                detail_en=f"loop run record unreadable ({p})",
                exit_key="unreadable",
                task_id=parent_task_id,
            ) from exc
    return runs


def _select_run_and_launch(
    governance_root: Path,
    parent_task_id: str,
    card_id: str,
    runs: list[dict[str, Any]],
    explicit_session_id: str | None,
    contract: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Select the bound `(run_meta, launch_dict)` for `card_id`, enforcing strict `--session-id` binding."""
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, latest_launch_session

    sid_filter = str(explicit_session_id or "").strip() or None

    if sid_filter is not None:
        # Strict binding check: explicit --session-id must match a recorded launch for THIS card.
        for meta in runs:
            for launch in reversed(list(meta.get("launches") or [])):
                if (isinstance(launch, dict)
                        and str(launch.get("card") or "") == card_id
                        and str(launch.get("session_id") or "").strip() == sid_filter):
                    return meta, launch
        raise SessionInspectError(
            "SESSION_BINDING_MISMATCH",
            detail_zh=f"会话 {sid_filter} 不属于卡 {card_id} 的已记录会话",
            detail_en=f"session {sid_filter} does not belong to any recorded launch for card {card_id}",
            exit_key="binding_mismatch",
            task_id=parent_task_id,
        )

    # Prefer an active (unended) launch for this card in the newest unended run.
    for meta in runs:
        if meta.get("status") != "ended":
            for launch in reversed(list(meta.get("launches") or [])):
                if isinstance(launch, dict) and str(launch.get("card") or "") == card_id and not launch.get("ended_at"):
                    return meta, launch

    # Reuse single implementation `latest_launch_session` to find the newest fixed session for this card.
    latest_sess: dict[str, Any] | None = None
    for tid in ([parent_task_id] + ([card_id] if card_id != parent_task_id else [])):
        try:
            latest_sess = latest_launch_session(governance_root, tid, card_id, own={}, contract=contract)
        except (LoopRunRecordError, ValueError):
            latest_sess = None
        if latest_sess is not None:
            break

    if latest_sess is not None:
        target_sid = str(latest_sess.get("session_id") or "")
        target_run_id = str(latest_sess.get("run_id") or "")
        for meta in runs:
            if target_run_id and str(meta.get("run_id") or "") != target_run_id:
                continue
            for launch in reversed(list(meta.get("launches") or [])):
                if (isinstance(launch, dict)
                        and str(launch.get("card") or "") == card_id
                        and str(launch.get("session_id") or "") == target_sid):
                    return meta, launch

    # Fallback: latest launch entry for this card (even without session_id), or newest run record.
    for meta in runs:
        for launch in reversed(list(meta.get("launches") or [])):
            if isinstance(launch, dict) and str(launch.get("card") or "") == card_id:
                return meta, launch

    return (runs[0], None) if runs else (None, None)


def _inspect_session_jsonl(
    harness: str | None,
    session_id: str | None,
    early_decl: dict[str, Any],
) -> dict[str, Any]:
    """Read-only JSONL inspection reusing `loop_run_record._session_entries`, `session_diagnosis`,
    and `artifact_ingest._session_locators` / `_dig`. Extracts metadata ONLY (zero body/secret text)."""
    from tools.aipos_cli.artifact_ingest import _dig, _session_locators
    from tools.aipos_cli.loop_run_record import _session_entries, session_diagnosis

    info: dict[str, Any] = {
        "session_file": None,
        "session_mtime": None,
        "last_entry_type": None,
        "last_entry_role": None,
        "stop_reason": None,
        "diagnosis_kind": None,
        "compaction_count": 0,
        "has_pending_tool_call": False,
        "entries_count": 0,
        "locator_available": False,
        "file_missing": False,
        "file_corrupted": False,
        "file_empty": False,
        "assistant_role": None,
        "tool_result_role": None,
        "compaction_entry_type": None,
    }
    if not harness or not session_id:
        return info

    locators = _session_locators()
    raw_loc = locators.get(harness)
    if not isinstance(raw_loc, dict) or not raw_loc.get("stop_reason_path") or not raw_loc.get("session_id_file_suffix"):
        return info
    info["locator_available"] = True

    probe_out: dict[str, Any] = {}
    locator, entries = _session_entries(harness, session_id, probe_out)
    session_file = probe_out.get("session_file")
    if not session_file:
        info["file_missing"] = True
        return info

    info["session_file"] = str(session_file)
    try:
        st = os.stat(session_file)
        info["session_mtime"] = _iso_from_mtime(st.st_mtime)
        file_size = st.st_size
    except OSError:
        info["file_missing"] = True
        return info

    if locator is None:
        info["file_corrupted"] = True
        return info

    info["entries_count"] = len(entries)
    if not entries:
        if file_size > 0:
            info["file_corrupted"] = True
        else:
            info["file_empty"] = True
        return info

    type_path = list(locator.get("entry_type_path") or [])
    compaction_type = locator.get("compaction_entry_type")
    role_path = list(locator.get("role_path") or [])
    assistant_role = locator.get("assistant_role")
    tool_result_role = locator.get("tool_result_role")
    stop_reason_path = list(locator.get("stop_reason_path") or [])
    content_path = list(locator.get("content_path") or [])
    tool_call_type = locator.get("tool_call_type")

    info["assistant_role"] = assistant_role
    info["tool_result_role"] = tool_result_role
    info["compaction_entry_type"] = compaction_type

    if type_path and compaction_type:
        info["compaction_count"] = sum(1 for e in entries if _dig(e, type_path) == compaction_type)

    last_entry = entries[-1]
    last_type = _dig(last_entry, type_path) if type_path else None
    last_role = _dig(last_entry, role_path) if role_path else None
    info["last_entry_type"] = str(last_type) if last_type is not None else None
    info["last_entry_role"] = str(last_role) if last_role is not None else None

    diag = session_diagnosis(harness, session_id, early_decl)
    info["diagnosis_kind"] = str(diag.get("kind")) if diag.get("kind") else None

    if last_role == assistant_role:
        tail_stop = _dig(last_entry, stop_reason_path) if stop_reason_path else None
        info["stop_reason"] = str(tail_stop) if tail_stop is not None else None
        content = _dig(last_entry, content_path) if content_path else None
        has_tc = False
        if isinstance(content, list) and tool_call_type:
            has_tc = any(isinstance(item, dict) and item.get("type") == tool_call_type for item in content)
        if info["stop_reason"] in _TOOL_USE_STOP_REASONS:
            has_tc = True
        info["has_pending_tool_call"] = has_tc
    else:
        info["stop_reason"] = str(diag.get("stop_reason")) if diag.get("stop_reason") is not None else None

    return info


def _check_artifact_readiness(governance_root: Path, card_id: str, role: str,
                              card_meta: dict[str, Any]) -> tuple[bool, str | None]:
    """Reuse `next_resolver` single-source artifact readiness checks (rejects claim skeletons)."""
    from tools.aipos_cli import next_resolver as nr

    if role == "auditor":
        verdict_path = nr._check_verdict_artifact(governance_root, card_id, card_meta)
        default_path = nr.audit_report_artifact_path(governance_root, card_id)
        return verdict_path is not None, str(verdict_path or default_path)

    status = nr.return_summary_status(governance_root, card_id)
    ready = bool(nr._check_return_artifact(governance_root, card_id))
    return ready, str(status["path"])


def _probe_launch_state(
    matched_run: dict[str, Any] | None,
    matched_launch: dict[str, Any] | None,
    run_view: dict[str, Any] | None,
    decl: dict[str, Any],
    *,
    now: datetime,
    effective_local_host: str,
) -> dict[str, Any]:
    """Reuse `loop_run_record.judge_run` and `process_alive` for deterministic process/stall probing."""
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, _parse_iso, _seconds, process_alive

    out: dict[str, Any] = {
        "process_alive": None,
        "pid": None,
        "pgid": None,
        "last_event_at": None,
        "last_activity_kind": None,
        "idle_seconds": None,
        "stall_threshold_seconds": None,
        "returncode": None,
        "probe_unprobeable": False,
        "probe_uncertain": False,
        "is_stalled_alive": False,
        "is_active_launch": False,
    }
    if matched_launch is None:
        if run_view is not None and run_view.get("state") == "unprobeable":
            out["probe_unprobeable"] = True
        elif run_view is not None and run_view.get("state") == "ended":
            out["process_alive"] = False
        return out

    act = matched_launch.get("activity") if isinstance(matched_launch.get("activity"), dict) else {}
    out["pid"] = matched_launch.get("pid") if isinstance(matched_launch.get("pid"), int) else None
    out["pgid"] = matched_launch.get("pgid") if isinstance(matched_launch.get("pgid"), int) else None
    out["last_event_at"] = act.get("last_event_at")
    out["last_activity_kind"] = act.get("last_activity_kind")
    out["returncode"] = matched_launch.get("returncode")

    in_tool = str(out["last_activity_kind"] or "").startswith("tool:")
    stall_threshold = int(decl["stall_after_tool_seconds"]) if in_tool else int(decl["stall_after_seconds"])
    out["stall_threshold_seconds"] = stall_threshold

    last_seen = _parse_iso(act.get("last_event_at")) or _parse_iso(matched_launch.get("started_at"))
    ended_at = _parse_iso(matched_launch.get("ended_at"))
    out["idle_seconds"] = _seconds(last_seen, ended_at or now)

    launch_ended = bool(matched_launch.get("ended_at"))
    out["is_active_launch"] = not launch_ended

    if launch_ended:
        out["process_alive"] = False
        return out

    # Launch is not marked ended -> check host/transport probeability first.
    launch_host = str(matched_launch.get("host") or "").strip()
    transport = str(matched_launch.get("transport") or "").strip()
    run_unprobeable = run_view is not None and run_view.get("state") == "unprobeable"
    remote_launch = (transport == "ssh") or (bool(launch_host) and launch_host != effective_local_host)
    if run_unprobeable or remote_launch:
        out["probe_unprobeable"] = True
        out["process_alive"] = None
        return out

    pid = matched_launch.get("pid")
    fp = matched_launch.get("process_fingerprint")
    if not isinstance(pid, int) or not fp:
        out["probe_uncertain"] = True
        out["process_alive"] = None
        return out

    try:
        alive = bool(process_alive(pid, fp))
    except LoopRunRecordError:
        out["probe_uncertain"] = True
        out["process_alive"] = None
        return out

    out["process_alive"] = alive
    if alive:
        run_launch = (run_view or {}).get("launch") if isinstance((run_view or {}).get("launch"), dict) else None
        same_as_view_launch = (
            run_launch is not None
            and run_launch.get("pid") == pid
            and run_launch.get("card") == matched_launch.get("card")
        )
        if same_as_view_launch and run_view is not None and run_view.get("state") == "stalled":
            out["is_stalled_alive"] = True
            if run_launch.get("idle_seconds") is not None:
                out["idle_seconds"] = run_launch["idle_seconds"]
            if run_view.get("stall_after_seconds") is not None:
                out["stall_threshold_seconds"] = run_view["stall_after_seconds"]
        elif out["idle_seconds"] is not None and out["idle_seconds"] > stall_threshold:
            out["is_stalled_alive"] = True
    return out


def _classify_state(
    *,
    card_concluded: bool,
    artifact_ready: bool,
    matched_run: dict[str, Any] | None,
    matched_launch: dict[str, Any] | None,
    probe: dict[str, Any],
    session_info: dict[str, Any],
    early_decl: dict[str, Any],
) -> tuple[str, list[str]]:
    """Deterministic 6-state classifier. Never guesses -> returns `uncertain` with explicit reasons."""
    reasons: list[str] = []
    launch_alive = probe["process_alive"]
    has_active_process = launch_alive is True

    # (a) completed: card concluded or valid artifact on disk, with no active launch process.
    if card_concluded and not has_active_process:
        return "completed", reasons
    if artifact_ready and not has_active_process and not probe["probe_unprobeable"]:
        return "completed", reasons

    # (b) uncertain pre-checks: missing records or unprobeable / uncertain process state.
    if matched_run is None and matched_launch is None:
        return "uncertain", ["no_run_or_session_record"]
    if probe["probe_unprobeable"]:
        return "uncertain", ["remote_host_unprobeable"]
    if probe["probe_uncertain"]:
        return "uncertain", ["process_probe_uncertain"]
    if matched_launch is None:
        return "uncertain", ["no_launch_session_for_card"]

    # Active process branches (running / waiting_model / waiting_input / stalled / uncertain).
    if has_active_process:
        if probe["is_stalled_alive"]:
            return "stalled", reasons

        act_kind = str(probe.get("last_activity_kind") or "")
        in_tool = act_kind.startswith("tool:")
        last_type = session_info.get("last_entry_type")
        last_role = session_info.get("last_entry_role")
        compaction_type = session_info.get("compaction_entry_type")
        assistant_role = session_info.get("assistant_role")
        tool_result_role = session_info.get("tool_result_role")
        stop_reason = session_info.get("stop_reason")
        has_pending_tc = bool(session_info.get("has_pending_tool_call"))

        if act_kind == "agent_end":
            if compaction_type and last_type == compaction_type:
                return "waiting_input", reasons
            if (last_role == assistant_role
                    and stop_reason
                    and stop_reason not in {early_decl["error_stop_reason"], early_decl["length_stop_reason"]}
                    and stop_reason not in _ABNORMAL_STOP_REASONS
                    and not has_pending_tc):
                return "waiting_input", reasons

        if in_tool:
            return "running", reasons

        if last_role in ("user", tool_result_role):
            return "waiting_model", reasons

        if act_kind.startswith(("tool_end:", "tool_error:")):
            return "waiting_model", reasons

        if last_role == assistant_role and has_pending_tc:
            return "running", reasons

        if act_kind in _ACTIVE_OUTPUT_KINDS:
            return "running", reasons

        if session_info["file_corrupted"]:
            return "uncertain", ["session_file_corrupted"]
        if session_info["file_missing"] and not act_kind:
            return "uncertain", ["session_file_missing"]
        if not session_info["locator_available"] and not act_kind:
            return "uncertain", ["session_locator_unavailable"]

        if compaction_type and last_type == compaction_type:
            return "waiting_input", reasons
        return "waiting_model", reasons

    # Process is NOT alive (exited / dead), card not concluded, artifact not ready.
    if session_info["file_corrupted"]:
        return "uncertain", ["session_file_corrupted"]
    if not session_info["locator_available"]:
        return "uncertain", ["session_locator_unavailable"]
    if session_info["file_missing"]:
        return "uncertain", ["session_file_missing"]
    if session_info["file_empty"] or session_info["entries_count"] == 0:
        return "uncertain", ["session_file_empty"]

    last_type = session_info.get("last_entry_type")
    last_role = session_info.get("last_entry_role")
    compaction_type = session_info.get("compaction_entry_type")
    assistant_role = session_info.get("assistant_role")
    tool_result_role = session_info.get("tool_result_role")
    stop_reason = session_info.get("stop_reason")
    diagnosis_kind = session_info.get("diagnosis_kind")
    has_pending_tc = bool(session_info.get("has_pending_tool_call"))
    returncode = probe.get("returncode")
    nonzero_exit = isinstance(returncode, int) and returncode != 0
    terminated = bool(matched_launch.get("termination"))

    # (e) waiting_input: Lantu compaction-finished tail (ready for next input).
    if compaction_type and last_type == compaction_type:
        if nonzero_exit or terminated:
            return "stalled", reasons
        return "waiting_input", reasons

    # Assistant tail: distinguish normal stop vs error/overflow/pending tool call/abnormal exit.
    if last_role == assistant_role:
        abnormal_stops = {
            str(early_decl["error_stop_reason"]),
            str(early_decl["length_stop_reason"]),
            *_ABNORMAL_STOP_REASONS,
        }
        if (stop_reason in abnormal_stops
                or diagnosis_kind in _EARLY_EXIT_FAILURE_KINDS
                or has_pending_tc
                or nonzero_exit
                or terminated):
            return "stalled", reasons
        if stop_reason:
            return "waiting_input", reasons
        return "uncertain", ["missing_stop_reason"]

    # Process exited after user/toolResult (before assistant replied) or abnormally -> stalled.
    if last_role in ("user", tool_result_role) or nonzero_exit or terminated:
        return "stalled", reasons
    if str(matched_launch.get("outcome") or "") == "early_exit":
        return "stalled", reasons

    return "uncertain", ["unrecognized_tail_entry"]


def _evaluate_can_continue(
    state: str,
    *,
    process_alive: bool | None,
    session_id: str | None,
) -> tuple[bool, str | None]:
    """Compute `(can_continue, continue_refusal_reason)` for P1-3 `session continue` reuse."""
    if state == "running":
        return False, "SESSION_ACTIVE_RUNNING"
    if state == "waiting_model":
        return False, "SESSION_WAITING_MODEL"
    if state == "completed":
        return False, "SESSION_ALREADY_COMPLETED"
    if state == "uncertain":
        return False, "SESSION_STATE_UNCERTAIN"
    if state == "stalled":
        if process_alive is True:
            return False, "SESSION_STALLED_PROCESS_ALIVE"
        if not session_id:
            return False, "SESSION_ID_MISSING"
        return True, None
    if state == "waiting_input":
        if not session_id:
            return False, "SESSION_ID_MISSING"
        return True, None
    return False, "SESSION_STATE_UNCERTAIN"


def inspect_session(
    governance_root: str | Path,
    task_id: str,
    *,
    session_id: str | None = None,
    role: str | None = None,
    now: datetime | None = None,
    local_host: str | None = None,
) -> dict[str, Any]:
    """Single-source read-only session diagnosis (AIPOS-F297).

    Returns a stable JSON-serializable dict:
    `{ok, state, can_continue, continue_refusal_reason, binding, evidence}`.
    """
    from tools.aipos_cli.loop_driver import early_exit_declaration, load_loop_contract
    from tools.aipos_cli.loop_run_record import judge_run, run_record_declaration
    from tools.aipos_cli.task_complexity import closure_state

    root = Path(governance_root)
    eval_now = now or judged_now(utc_now)
    host_here = local_host or socket.gethostname()

    parent_task_id, card_id, resolved_role, card_path, queue_state, card_meta = _resolve_target_card(
        root, task_id, role
    )
    project_name = _resolve_project_name(root, card_meta)
    card_round = _resolve_round(root, parent_task_id, card_id, resolved_role, card_meta)

    contract = load_loop_contract()
    run_decl = run_record_declaration(contract)
    early_decl = early_exit_declaration(contract)

    runs = _collect_runs(root, parent_task_id, card_id, run_decl)
    matched_run, matched_launch = _select_run_and_launch(
        root, parent_task_id, card_id, runs, session_id, contract
    )

    run_view = (
        judge_run(matched_run, run_decl, now=eval_now, local_host=host_here)
        if matched_run is not None
        else None
    )

    harness = _resolve_card_harness(root, card_id, resolved_role, card_meta, matched_launch)
    bound_session_id = (
        str(matched_launch.get("session_id") or "").strip() or None
        if matched_launch is not None
        else None
    )
    # AIPOS-F311 件②: 会话归属实例 = 该卡有效认领身份(claim_identity.effective_claim_identity 唯一实现: 本轮补正 > 本轮 claim 记录 > 卡面
    # claimed_by / agent_instance / assigned_to; 只读派生允许卡面回落), 卡面 claimed_by 历史错名经补正后不再误判会话归属
    from tools.aipos_cli.claim_identity import effective_claim_identity
    from tools.schema_loader import SchemaLoadError

    try:
        instance = str(effective_claim_identity(root, card_id, card_meta, allow_card_fallback=True).get("instance") or "").strip() or None
    except (ValueError, OSError, SchemaLoadError) as exc:
        # 记录读不出: 只读派生回落原卡面口径(不放宽写路径)并出声
        print(f"AIPOS-F311: session identity derivation fell back to card face for {card_id}: {exc}", file=sys.stderr)
        instance = (
            str(card_meta.get("claimed_by") or card_meta.get("assigned_to") or card_meta.get("agent_instance") or "").strip()
            or None
        )
    workstation = (
        str(matched_launch.get("workstation") or "").strip() or None
        if matched_launch is not None
        else None
    )
    bound_host = (
        str((matched_launch or {}).get("host") or (matched_run or {}).get("host") or "").strip()
        or None
    )

    closure = closure_state(root, card_id, located=(card_path, queue_state))
    card_concluded = bool(closure["concluded"])
    artifact_ready, artifact_path = _check_artifact_readiness(root, card_id, resolved_role, card_meta)

    probe = _probe_launch_state(
        matched_run,
        matched_launch,
        run_view,
        run_decl,
        now=eval_now,
        effective_local_host=host_here,
    )
    session_info = _inspect_session_jsonl(harness, bound_session_id, early_decl)

    state, uncertainty_reasons = _classify_state(
        card_concluded=card_concluded,
        artifact_ready=artifact_ready,
        matched_run=matched_run,
        matched_launch=matched_launch,
        probe=probe,
        session_info=session_info,
        early_decl=early_decl,
    )
    can_continue, refusal_reason = _evaluate_can_continue(
        state,
        process_alive=probe["process_alive"],
        session_id=bound_session_id,
    )

    binding: dict[str, Any] = {
        "project": project_name,
        "task_id": parent_task_id,
        "card_id": card_id,
        "role": resolved_role,
        "instance": instance,
        "harness": harness,
        "workstation": workstation,
        "host": bound_host,
        "session_id": bound_session_id,
        "run_id": str(matched_run.get("run_id")) if matched_run and matched_run.get("run_id") else None,
        "round": card_round,
        "loop_run_record": str(matched_run.get("_path")) if matched_run and matched_run.get("_path") else None,
    }
    evidence: dict[str, Any] = {
        "process_alive": probe["process_alive"],
        "pid": probe["pid"],
        "pgid": probe["pgid"],
        "last_event_at": probe["last_event_at"],
        "last_activity_kind": probe["last_activity_kind"],
        "idle_seconds": probe["idle_seconds"],
        "stall_threshold_seconds": probe["stall_threshold_seconds"],
        "session_file": session_info["session_file"],
        "session_mtime": session_info["session_mtime"],
        "last_entry_type": session_info["last_entry_type"],
        "last_entry_role": session_info["last_entry_role"],
        "stop_reason": session_info["stop_reason"],
        "diagnosis_kind": session_info["diagnosis_kind"],
        "compaction_count": int(session_info["compaction_count"]),
        "has_pending_tool_call": bool(session_info["has_pending_tool_call"]),
        "returncode": probe["returncode"],
        "artifact_ready": bool(artifact_ready),
        "artifact_path": artifact_path,
        "card_concluded": card_concluded,
        "card_queue_state": queue_state,
        "loop_run_state": str(run_view.get("state")) if run_view and run_view.get("state") else None,
        "uncertainty_reasons": list(uncertainty_reasons),
    }
    return {
        "ok": True,
        "state": state,
        "can_continue": can_continue,
        "continue_refusal_reason": refusal_reason,
        "binding": binding,
        "evidence": evidence,
    }


def _fmt_bool(value: Any, texts: dict[str, Any]) -> str:
    if value is True:
        return str(texts["bool_true"])
    if value is False:
        return str(texts["bool_false"])
    return str(texts["bool_unknown"])


def render_session_inspect(report: dict[str, Any], lang: str | None = None) -> str:
    """Render `inspect_session` output in zh or en (zero CJK when `lang == 'en'`)."""
    t = inspect_texts(lang)
    none_val = str(t["none_value"])
    binding = report.get("binding") or {}
    evidence = report.get("evidence") or {}
    state = str(report.get("state") or "uncertain")
    state_label = str((t.get("state_labels") or {}).get(state) or state)

    refusal_code = report.get("continue_refusal_reason")
    refusal_part = ""
    if refusal_code:
        reason_label = str((t.get("continue_refusal") or {}).get(refusal_code) or refusal_code)
        refusal_part = str(t["refusal_part"]).format(reason=refusal_code, reason_label=reason_label)

    lines: list[str] = [
        str(t["title"]).format(card_id=binding.get("card_id") or none_val, role=binding.get("role") or none_val),
        str(t["state_line"]).format(state=state, state_label=state_label),
        str(t["can_continue_line"]).format(
            can_continue=_fmt_bool(bool(report.get("can_continue")), t),
            refusal_part=refusal_part,
        ),
        str(t["binding_heading"]),
    ]

    binding_labels = t["binding_fields"]
    for key in (
        "project", "task_id", "card_id", "role", "instance", "harness",
        "workstation", "host", "session_id", "run_id", "round", "loop_run_record",
    ):
        val = binding.get(key)
        rendered = none_val if val in (None, "") else str(val)
        lines.append(f"  {binding_labels[key]}: {rendered}")

    lines.append(str(t["evidence_heading"]))
    ev_labels = t["evidence_fields"]
    uncertainty_map = t["uncertainty"]
    for key in (
        "process_alive", "pid", "pgid", "last_event_at", "last_activity_kind",
        "idle_seconds", "stall_threshold_seconds", "session_file", "session_mtime",
        "last_entry_type", "last_entry_role", "stop_reason", "diagnosis_kind",
        "compaction_count", "has_pending_tool_call", "returncode",
        "artifact_ready", "artifact_path", "card_concluded", "card_queue_state",
        "loop_run_state", "uncertainty_reasons",
    ):
        val = evidence.get(key)
        if key in ("process_alive", "has_pending_tool_call", "artifact_ready", "card_concluded"):
            rendered = _fmt_bool(val, t)
        elif key in ("idle_seconds", "stall_threshold_seconds"):
            rendered = str(t["seconds_unit"]).format(n=val) if isinstance(val, int) else none_val
        elif key == "uncertainty_reasons":
            items = list(val or [])
            if not items:
                rendered = none_val
            else:
                rendered = "; ".join(f"{code} ({uncertainty_map.get(code, code)})" for code in items)
        else:
            rendered = none_val if val in (None, "") else str(val)
        lines.append(f"  {ev_labels[key]}: {rendered}")

    return "\n".join(lines)


def session_inspect_cli(args: Any) -> int:
    """Thin CLI handler for `lybra session inspect`."""
    from tools.aipos_cli.aipos_cli import _cli_language, _find_repo_root_for_args
    from tools.aipos_cli.verb_contract import declared_exit_code
    from tools.schema_loader import SchemaLoadError

    lang = _cli_language(args, "lybra session inspect")
    if lang is None:
        return declared_exit_code(INSPECT_VERB, "usage")

    json_mode = bool(getattr(args, "json", False))
    try:
        governance_root = Path(_find_repo_root_for_args(args))
    except FileNotFoundError as exc:
        err = SessionInspectError(
            "SESSION_GOVERNANCE_ROOT_UNRESOLVED",
            detail_zh=str(exc),
            detail_en="governance root could not be resolved or --workspace-root flags conflict",
            exit_key="not_found",
            task_id=str(getattr(args, "task_id", "") or ""),
            role=str(getattr(args, "role", "") or ""),
        )
        if json_mode:
            print(json.dumps(err.to_payload(lang), indent=2, ensure_ascii=False))
        else:
            print(err.render(lang), file=sys.stderr)
        return declared_exit_code(INSPECT_VERB, err.exit_key)

    try:
        report = inspect_session(
            governance_root,
            getattr(args, "task_id", ""),
            session_id=getattr(args, "session_id", None),
            role=getattr(args, "role", None),
        )
    except SessionInspectError as exc:
        if json_mode:
            print(json.dumps(exc.to_payload(lang), indent=2, ensure_ascii=False))
        else:
            print(exc.render(lang), file=sys.stderr)
        return declared_exit_code(INSPECT_VERB, exc.exit_key)
    except SchemaLoadError as exc:
        err = SessionInspectError(
            "SESSION_RECORD_UNREADABLE",
            detail_zh=str(exc),
            detail_en="schema declaration load error",
            exit_key="unreadable",
            task_id=str(getattr(args, "task_id", "") or ""),
            role=str(getattr(args, "role", "") or ""),
        )
        if json_mode:
            print(json.dumps(err.to_payload(lang), indent=2, ensure_ascii=False))
        else:
            print(err.render(lang), file=sys.stderr)
        return declared_exit_code(INSPECT_VERB, err.exit_key)

    if json_mode:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render_session_inspect(report, lang=lang))
    return declared_exit_code(INSPECT_VERB, "ok")


# ---------------------------------------------------------------------------
# AIPOS-F298 (P1-3, P0-D): Controlled original-session continuation
# (`lybra session continue`) — reuses `inspect_session`, `autonomy_policy`,
# `credential_guard`, `harness_launch.session_launch_args` & `LaunchedHarness`,
# and `record_writer.record_dir` (zero second implementations).
# ---------------------------------------------------------------------------

def continue_declaration() -> dict[str, Any]:
    """Read `verbs.schema.json` `verbs.lybra_session_continue` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    verb = (load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get(CONTINUE_VERB)
    if not isinstance(verb, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB} 未声明")
    modes = verb.get("modes")
    statuses = verb.get("delivery_statuses")
    shell = verb.get("auditor_boundary_shell")
    if not isinstance(modes, list) or not modes or not all(isinstance(m, str) and m.strip() for m in modes):
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB}.modes 未声明")
    if str(verb.get("default_mode") or "") not in modes:
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB}.default_mode 不在 modes 内")
    if not isinstance(statuses, list) or not statuses or not all(isinstance(s, str) and s.strip() for s in statuses):
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB}.delivery_statuses 未声明")
    if not isinstance(shell, dict) or not all(isinstance(shell.get(k), str) and shell[k].strip() for k in ("zh", "en")):
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB}.auditor_boundary_shell 未声明齐 zh/en")
    if not isinstance(verb.get("texts"), dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB}.texts 未声明")
    if not str(verb.get("record_kind") or "").strip() or not str(verb.get("record_type") or "").strip():
        raise SchemaLoadError(f"verbs.schema.json verbs.{CONTINUE_VERB}.record_kind / record_type 未声明")
    return verb


def continue_modes() -> tuple[str, ...]:
    """Allowed continuation modes from `verbs.schema.json` `lybra_session_continue.modes`."""
    return tuple(str(m) for m in continue_declaration()["modes"])


def continue_default_mode() -> str:
    """Default continuation mode from `verbs.schema.json` `lybra_session_continue.default_mode`."""
    return str(continue_declaration()["default_mode"])


def continue_texts(lang: str | None = None) -> dict[str, Any]:
    """Read bilingual texts for `lybra_session_continue` via `i18n.texts`."""
    from tools.aipos_cli.i18n import texts as bilingual_texts

    decl = continue_declaration()
    return bilingual_texts(decl["texts"], lang, where=f"verbs.schema.json verbs.{CONTINUE_VERB}.texts")


def _sanitize_en_text(text: str) -> str:
    """Ensure English error/stderr snippets never leak Chinese redaction markers or CJK."""
    from tools.aipos_cli.harness_launch import REDACT_HIDDEN_LINE, REDACT_MASK

    out = text.replace(REDACT_HIDDEN_LINE, "[line hidden: credential text]").replace(REDACT_MASK, "[REDACTED]")
    cleaned = "".join(ch if ord(ch) < 0x3000 else "?" for ch in out)
    return cleaned


def session_continue_lock_path(governance_root: str | Path, card_id: str, session_id: str) -> Path:
    """Deterministic cross-process lock file path for `(governance_root, card_id, session_id)`.

    Placed in the system temp lock dir (never inside the governance repo working tree) so
    dry-run is zero-write and crashes never pollute governance git status.
    """
    key = f"{Path(governance_root).resolve()}|{card_id}|{session_id}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return Path(tempfile.gettempdir()) / "lybra-session-continue-locks" / f"cont_{digest}.lock"


def _inspect_lock_holder(lock_path: Path, effective_local_host: str) -> tuple[bool, dict[str, Any] | None]:
    """Check whether `lock_path` exists and its holder is alive (fail-closed on unreadable/remote)."""
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, process_alive

    if not lock_path.exists():
        return False, None
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, None  # Unreadable lock -> fail-closed treat as held
    if not isinstance(data, dict):
        return True, None
    holder_host = str(data.get("host") or "").strip()
    if holder_host and holder_host != effective_local_host:
        return True, data  # Different host -> cannot probe locally, fail-closed
    pid = data.get("pid")
    fp = data.get("process_fingerprint")
    if not isinstance(pid, int) or pid <= 0 or not fp:
        return True, data  # Missing verifiable identity -> fail-closed
    try:
        alive = bool(process_alive(pid, fp))
    except LoopRunRecordError:
        return True, data
    return alive, data


def _acquire_continue_lock(
    lock_path: Path,
    *,
    card_id: str,
    session_id: str,
    actor: str,
    effective_local_host: str,
) -> tuple[str | None, dict[str, Any] | None]:
    """Atomically acquire `(card_id, session_id)` lock.

    Returns `(owner_token, None)` on success, or `(None, existing_holder_info)` if held.
    Reclaims stale locks ONLY when holder is confirmed dead on the same host.
    """
    from tools.aipos_cli.loop_run_record import process_fingerprint

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(12)
    payload = {
        "token": token,
        "pid": os.getpid(),
        "process_fingerprint": process_fingerprint(os.getpid()),
        "host": effective_local_host,
        "card_id": card_id,
        "session_id": session_id,
        "actor": actor,
        "acquired_at": iso_z(utc_now()),
    }
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    for attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            held, info = _inspect_lock_holder(lock_path, effective_local_host)
            if held or attempt == 1:
                return None, info
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return None, info
            continue
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        return token, None
    return None, None


def _release_continue_lock(lock_path: Path, owner_token: str) -> None:
    """Release lock ONLY if it still belongs to `owner_token`."""
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("token") == owner_token:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def _scan_continue_message(message: str) -> list[dict[str, Any]]:
    """Scan continuation message via single-source `credential_guard` (fail-closed if undeclared)."""
    from tools.aipos_cli.credential_guard import credential_guard_declaration, credential_hits
    from tools.schema_loader import SchemaLoadError

    guard_decl = credential_guard_declaration()
    if guard_decl is None:
        raise SchemaLoadError("transitions.schema.json artifact_ingest.credential_guard 未声明(fail-closed)")
    return credential_hits(message, guard_decl)


def _driver_delegation_verdict(
    governance_root: Path,
    actor: str,
    *,
    target_harness: str | None,
    now: datetime,
) -> dict[str, Any] | None:
    """AIPOS-F306 件①: 发起方 ∈ roles.schema driver.fallback_driver_roles(lybra-advisor)时按委托档核(唯一判定
    owner_delegation.resolve_driver_delegation); 其它角色 = None(既有授权路径原样)。

    返回 {allowed, driver_mode, delegation_id, auth_summary | detail_zh, detail_en}: 有效 = 委托即授权(auth_summary 由委托档构成,
    authorization_ref = 委托 ID; 不扩权: 范围 = 委托档 projects / allowed_ops / expires_at); 无效 = 拒因 zh/en(拒码同 check_delegated_op)。
    委托档 / 声明读不出 = 不成立(fail-closed)。"""
    from tools.aipos_cli import owner_delegation as od
    from tools.aipos_cli.custom_roles import resolve_instance_role_class
    from tools.aipos_cli.workspace_config import resolve_home_root
    from tools.schema_loader import SchemaLoadError

    actor_str = str(actor or "").strip()
    resolved = resolve_instance_role_class(actor_str, project_root=governance_root, required=False) if actor_str else None
    if not resolved or str(resolved[1]) not in od.fallback_driver_role_classes():
        return None

    def _verdict(lang_code: str) -> dict[str, Any]:
        try:
            return dict(od.resolve_driver_delegation(resolve_home_root(), governance_root, actor_str, now=now, lang=lang_code))
        except (SchemaLoadError, OSError, ValueError, KeyError, TypeError) as exc:  # 声明 / 委托档读不出 = fail-closed
            return {"allowed": False, "code": type(exc).__name__, "message": str(exc)}

    verdict = _verdict("zh")
    if not verdict.get("allowed"):
        verdict_en = _verdict("en")
        code = str(verdict.get("code") or "DELEGATION_NOT_FOUND")
        return {
            "allowed": False,
            "detail_zh": f"代位委托不成立 [{code}]: {verdict.get('message')}",
            "detail_en": f"delegated driver grant invalid [{code}]: {verdict_en.get('message')}",
        }
    rec = dict(verdict.get("delegation") or {})
    driver_mode = str(verdict.get("driver_mode") or "")
    delegation_id = str(verdict.get("delegation_id") or "")
    return {
        "allowed": True,
        "driver_mode": driver_mode,
        "delegation_id": delegation_id,
        "auth_summary": {
            "policy_id": delegation_id,
            "grant_kind": "owner_delegation",
            "revision": rec.get("revision"),
            "launch_harnesses": [target_harness] if target_harness else [],
            "driver_mode": driver_mode,
            "delegation_id": delegation_id,
            "delegate_instance": rec.get("delegate_instance"),
            "owner_intent_ref": rec.get("owner_intent_ref"),
            "projects": list(rec.get("projects") or []),
            "expires_at": rec.get("expires_at"),
        },
    }


def _check_continue_authorization(
    governance_root: Path,
    *,
    actor: str,
    project_name: str | None,
    parent_task_id: str,
    card_id: str,
    resolved_role: str,
    card_meta: dict[str, Any],
    target_harness: str | None,
    envelope: str | None,
    now: datetime,
) -> tuple[dict[str, Any] | None, str, str]:
    """Verify `actor` is authorized within existing project grant or legacy envelope (no privilege expansion).

    Reuses `autonomy_policy.select_envelope`, `envelope_authorizes_launch`, and
    `naming_profile.parse_instance_name`. Returns `(policy | None, reason_zh, reason_en)`.
    """
    from tools.aipos_cli.autonomy_policy import (
        envelope_authorizes_launch,
        is_authorization,
        select_envelope,
    )
    from tools.aipos_cli.naming_profile import parse_instance_name

    actor_str = str(actor or "").strip()
    if not actor_str:
        return (
            None,
            "缺少发起续接的 --actor 项目顾问实例",
            "missing --actor project advisor instance",
        )

    parsed_actor = parse_instance_name(actor_str)
    actor_project = str((parsed_actor or {}).get("project") or "").strip()
    if actor_project and project_name and actor_project != project_name:
        return (
            None,
            f"发起方 {actor_str} 归属项目 {actor_project!r}, 与目标卡所属项目 {project_name!r} 不一致(禁跨项目续接)",
            f"actor {actor_str} belongs to project {actor_project!r}, which does not match target project {project_name!r}",
        )

    harness_name = str(target_harness or "").strip()
    if not harness_name:
        return (
            None,
            f"目标卡 {card_id} 未解析出可授权的 harness",
            f"target card {card_id} has no resolved harness to authorize",
        )

    reviewed_id = (
        parent_task_id
        if resolved_role == "auditor" and parent_task_id != card_id
        else str(card_meta.get("reviewed_task_id") or "")
    )
    task_dict: dict[str, Any] = {
        "task_id": card_id,
        "task_mode": str(card_meta.get("task_mode") or ""),
        "project": str(project_name or card_meta.get("project") or ""),
        "reviewed_task_id": reviewed_id,
        "lane": card_meta.get("lane") if isinstance(card_meta.get("lane"), dict) else {},
    }

    policy, reasons = select_envelope(
        governance_root,
        identities=[(actor_str, actor_str, None)],
        task=task_dict,
        policy_id=str(envelope).strip() if envelope else None,
        now=now,
    )
    if policy is None:
        zh_detail = "; ".join(reasons) if reasons else "未找到覆盖该发起方与目标卡的生效项目授权或旧信封"
        return (
            None,
            f"发起方 {actor_str} 未获目标卡 {card_id} 的有效授权覆盖: {zh_detail}",
            f"actor {actor_str} is not covered by any active project authorization or envelope for card {card_id} in project {project_name or '(unknown)'}",
        )

    policy_proj = str(policy.get("project") or policy.get("task_selector_project") or "").strip()
    if policy_proj and project_name and policy_proj != project_name:
        return (
            None,
            f"授权 {policy.get('policy_id')} 所属项目 {policy_proj!r} 与目标项目 {project_name!r} 不一致",
            f"authorization {policy.get('policy_id')} project {policy_proj!r} does not match target project {project_name!r}",
        )

    launch_ok, launch_why = envelope_authorizes_launch(policy, harness_name)
    if not launch_ok:
        return (
            None,
            f"授权 {policy.get('policy_id')} 未放行拉起目标 harness {harness_name!r}: {launch_why}",
            f"authorization {policy.get('policy_id')} does not include harness {harness_name!r} in launch_harnesses",
        )

    summary = {
        "policy_id": str(policy.get("policy_id") or ""),
        "grant_kind": "project_authorization" if is_authorization(policy) else "owner_autonomy_policy",
        "revision": policy.get("revision") if is_authorization(policy) else None,
        "launch_harnesses": list(policy.get("launch_harnesses") or []),
    }
    return summary, "", ""


def _find_idempotent_receipt(
    governance_root: Path,
    *,
    record_kind: str,
    parent_task_id: str,
    card_id: str,
    session_id: str,
    request_id: str,
) -> tuple[Path, dict[str, Any]] | None:
    """Scan existing immutable receipts for matching `(task_id, card_id, session_id, request_id)`."""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix
    from tools.schema_constants import RecordType

    directory = record_dir(governance_root, record_kind, parent_task_id)
    if not directory.is_dir():
        return None
    prefix = record_file_prefix(record_kind)
    for path in sorted(directory.glob(f"{prefix}_*.md")):
        try:
            meta, _body = require_frontmatter(path)
        except FrontmatterReadError as exc:
            raise SessionInspectError(
                "SESSION_RECORD_UNREADABLE",
                detail_zh=f"既有续接回执不可读({path}): {exc}",
                detail_en=f"existing continuation receipt unreadable ({path})",
                exit_key="unreadable",
                task_id=parent_task_id,
            ) from exc
        if (
            str(meta.get("record_type") or "") == RecordType.SESSION_CONTINUATION
            and str(meta.get("task_id") or "") == parent_task_id
            and str(meta.get("card_id") or "") == card_id
            and str(meta.get("session_id") or "") == session_id
            and str(meta.get("request_id") or "") == request_id
        ):
            return path, meta
    return None


def _plan_receipt_path(
    governance_root: Path,
    *,
    record_kind: str,
    parent_task_id: str,
    card_id: str,
    session_id: str,
    request_id: str,
    moment: datetime,
) -> tuple[Path, str]:
    """Compute planned immutable receipt path `cont_<ts>_<short>.md` via `record_writer.record_dir`."""
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix

    directory = record_dir(governance_root, record_kind, parent_task_id)
    prefix = record_file_prefix(record_kind)
    ts_slug = file_slug("compact", moment)
    short = hashlib.sha256(f"{card_id}|{session_id}|{request_id}".encode("utf-8")).hexdigest()[:8]
    cid = f"{prefix}_{ts_slug}_{short}"
    return directory / f"{cid}.md", cid


def _write_immutable_receipt(
    target_dir: Path,
    *,
    prefix: str,
    ts_slug: str,
    initial_short: str,
    frontmatter: dict[str, Any],
    body: str,
) -> tuple[Path, str]:
    """Atomically write an immutable receipt without ever overwriting an existing file."""
    from tools.aipos_cli.record_writer import render_markdown

    target_dir.mkdir(parents=True, exist_ok=True)
    short = initial_short
    for attempt in range(8):
        cid = f"{prefix}_{ts_slug}_{short}"
        fm = {**frontmatter, "continuation_id": cid}
        content = render_markdown(fm, body).encode("utf-8")
        target = target_dir / f"{cid}.md"
        tmp = target_dir / f".{cid}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(str(tmp), str(target))
            return target, cid
        except FileExistsError:
            short = secrets.token_hex(4)
            if attempt == 7:
                raise
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
    raise OSError(f"Failed to allocate unique immutable receipt in {target_dir}")


def _build_continue_launch_plan(
    governance_root: Path,
    *,
    card_id: str,
    binding: dict[str, Any],
    dispatched_prompt: str,
    contract: dict[str, Any],
) -> tuple[Any | None, dict[str, Any] | None, str, str]:
    """Build a `LaunchPlan` reusing `harness_launch.session_launch_args`,
    `privilege_guard_state`, and `autonomy_policy.launchable_harnesses` (zero second implementation).
    """
    from tools.aipos_cli.autonomy_policy import launchable_harnesses
    from tools.aipos_cli.harness_launch import (
        privilege_guard_state,
        session_launch_args,
    )
    from tools.aipos_cli.loop_driver import LaunchPlan, launch_declaration
    from tools.schema_loader import SchemaLoadError

    harness = str(binding.get("harness") or "").strip()
    session_id = str(binding.get("session_id") or "").strip()
    workstation = str(binding.get("workstation") or "").strip()

    try:
        template = launchable_harnesses().get(harness)
    except SchemaLoadError as exc:
        return None, None, f"harness 声明读取失败: {exc}", "harness launch template declaration unreadable"
    if not template or not isinstance(template.get("argv"), list) or not template["argv"]:
        return (
            None,
            None,
            f"harness {harness!r} 未声明可自动拉起模板(enums.schema launch=null)",
            f"harness {harness!r} has no declared launch template",
        )

    argv_template = [str(a) for a in template["argv"]]
    unknown = [a for a in argv_template if "{" in a and a != "{kickoff}"]
    if unknown or "{kickoff}" not in argv_template:
        return (
            None,
            None,
            f"harness {harness!r} launch.argv 占位非法: {argv_template}",
            f"harness {harness!r} launch.argv placeholder is invalid",
        )

    if not workstation or not Path(workstation).is_dir():
        return (
            None,
            None,
            f"目标工位目录不存在或未记录: {workstation or '(无)'}",
            f"target workstation directory missing or unrecorded: {workstation or '(none)'}",
        )

    try:
        launch_decl = launch_declaration(contract)
        priv_guard = privilege_guard_state(launch_decl, governance_root, "local")
    except (ValueError, OSError, SchemaLoadError) as exc:
        return (
            None,
            None,
            f"拉起禁提权或 launch 声明不可用: {exc}",
            "launch or privilege-guard declaration unavailable",
        )

    try:
        session_res = session_launch_args(template, harness, card_id, session_id=session_id)
    except (ValueError, SchemaLoadError) as exc:
        return (
            None,
            None,
            f"原会话 ID {session_id!r} 不合模板 session 声明: {exc}",
            f"session_id {session_id!r} rejected by harness launch.session declaration",
        )
    if session_res is None:
        return (
            None,
            None,
            f"harness {harness!r} 模板无 session 声明, 不可原会话续接",
            f"harness {harness!r} template declares no session continuation support",
        )

    validated_sid, session_args = session_res
    argv_template = argv_template + session_args

    exe = argv_template[0]
    exe_found = (os.path.isabs(exe) and os.access(exe, os.X_OK)) or bool(shutil.which(exe))
    if not exe_found:
        return (
            None,
            None,
            f"harness 可执行 {exe!r} 不在 PATH 中",
            f"harness executable {exe!r} not found in PATH",
        )

    plan = LaunchPlan(
        card=card_id,
        harness=harness,
        instance=str(binding.get("instance") or ""),
        cwd=workstation,
        argv=[dispatched_prompt if a == "{kickoff}" else a for a in argv_template],
        kickoff=dispatched_prompt,
        events=str(template.get("events") or ""),
        session_id=validated_sid,
        resumed_session=True,
        privilege_guard=priv_guard,
    )
    return plan, launch_decl, "", ""


class _ContinueCollector:
    """Minimal collector compatible with `LaunchedHarness(plan, decl, say)`."""

    def __init__(self) -> None:
        self.progress_lines: list[str] = []
        self.activities: list[str] = []

    def progress(self, line: str) -> None:
        if len(self.progress_lines) < 50:
            self.progress_lines.append(line)

    def activity(self, category: str) -> None:
        self.activities.append(category)


def _format_continue_error(code: str, *, detail_zh: str, detail_en: str, lang: str) -> str:
    t = continue_texts(lang)
    template = str((t.get("errors") or {}).get(code) or "{detail}")
    detail = _sanitize_en_text(detail_en) if lang == "en" else detail_zh
    return template.format(detail=detail)


def continue_session(
    governance_root: str | Path,
    task_id: str,
    *,
    message: str,
    mode: str = "feedback",
    actor: str,
    session_id: str | None = None,
    role: str | None = None,
    request_id: str | None = None,
    confirm: bool = False,
    wait_seconds: int | float = 15,
    envelope: str | None = None,
    lang: str | None = None,
    now: datetime | None = None,
    local_host: str | None = None,
) -> dict[str, Any]:
    """Single-source controlled original-session continuation (`lybra session continue`, AIPOS-F298).

    Default `confirm=False` is strictly zero-write and zero-launch, returning complete binding,
    dispatched instruction preview, target receipt path, and `verdict=PASS|BLOCK`.
    `confirm=True` acquires atomic lock, resumes the exact recorded `session_id` via
    `harness_launch.session_launch_args` + `LaunchedHarness`, verifies post-activity within
    `wait_seconds`, and writes an immutable receipt under `5_tasks/records/session_continuations/<task_id>/`.
    """
    from tools.aipos_cli.harness_launch import (
        LaunchedHarness,
        PrivilegeGuardError,
        RemoteLaunchError,
        redact_progress,
    )
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.loop_driver import early_exit_declaration, load_loop_contract
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix
    from tools.schema_constants import RecordType

    decl = continue_declaration()
    effective_lang = resolve_language(lang)
    root = Path(governance_root)
    eval_now = now or judged_now(utc_now)
    host_here = local_host or socket.gethostname()
    phase = "confirm" if confirm else "dry_run"
    record_kind = str(decl["record_kind"])
    actor_str = str(actor or "").strip()
    explicit_req_id = str(request_id or "").strip() or None
    driver_delegation: dict[str, Any] | None = None  # AIPOS-F306 件①: 受托代位溯源(仅 delegated 模式非 None; 项目顾问直驱 = 不写键)

    def _driver_trace() -> dict[str, Any]:
        """AIPOS-F306 件①: 受托代位 → 报告 / 回执多出 driver_mode + delegation_id; 直驱 = 空字典(逐字不变)。"""
        if not driver_delegation:
            return {}
        return {"driver_mode": driver_delegation.get("driver_mode"), "delegation_id": driver_delegation.get("delegation_id")}

    def blocked(
        code: str,
        *,
        detail_zh: str,
        detail_en: str,
        exit_key: str,
        binding: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
        pre_state: str | None = None,
        auth_summary: dict[str, Any] | None = None,
        boundary_applied: bool = False,
        msg_sha: str | None = None,
        msg_preview: str | None = None,
        prompt_preview: str | None = None,
        receipt_path: str | None = None,
        delivery_status: str | None = None,
        pid: int | None = None,
        returncode: int | None = None,
        post_activity_verified: bool | None = None,
        post_evidence: dict[str, Any] | None = None,
        dispatched_at: str | None = None,
        req_id_val: str | None = None,
        argv_preview: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "verdict": "BLOCK",
            "phase": phase,
            "error_code": code,
            "reason": _format_continue_error(code, detail_zh=detail_zh, detail_en=detail_en, lang=effective_lang),
            "exit_key": exit_key,
            "mode": str(mode or ""),
            "actor": actor_str or None,
            "request_id": req_id_val or explicit_req_id,
            "idempotent_replay": False,
            "pre_state": pre_state,
            "binding": binding,
            "evidence": evidence,
            "authorization": auth_summary,
            "boundary_shell_applied": boundary_applied,
            "message_sha256": msg_sha,
            "message_preview": msg_preview,
            "dispatched_prompt": prompt_preview,
            "receipt_path": receipt_path,
            "delivery_status": delivery_status,
            "pid": pid,
            "returncode": returncode,
            "post_activity_verified": post_activity_verified,
            "post_evidence": post_evidence,
            "dispatched_at": dispatched_at,
            "argv_preview": argv_preview,
            **_driver_trace(),
        }

    # 0. Basic parameter validation (mode, wait_seconds, message non-empty, credential_guard)
    allowed_modes = [str(m) for m in decl["modes"]]
    if str(mode) not in allowed_modes:
        return blocked(
            "SESSION_CONTINUE_INVALID_MODE",
            detail_zh=f"不支持的续接模式 {mode!r}(允许: {', '.join(allowed_modes)})",
            detail_en=f"unsupported continuation mode {mode!r} (allowed: {', '.join(allowed_modes)})",
            exit_key="usage",
        )

    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)) or wait_seconds < 0:
        return blocked(
            "SESSION_CONTINUE_INVALID_MODE",
            detail_zh=f"--wait 须为非负数, 当前: {wait_seconds!r}",
            detail_en=f"--wait must be a non-negative number, got {wait_seconds!r}",
            exit_key="usage",
        )

    message_text = str(message or "").strip()
    if not message_text:
        return blocked(
            "SESSION_MESSAGE_EMPTY",
            detail_zh="续接消息 --message 不能为空",
            detail_en="continuation --message must be non-empty",
            exit_key="usage",
        )

    cred_hits = _scan_continue_message(message_text)
    if cred_hits:
        hit_summary_zh = ", ".join(f"第 {h['line']} 行 {h['kind']}({h['label']})" for h in cred_hits[:5])
        hit_summary_en = ", ".join(f"line {h['line']} ({h['kind']})" for h in cred_hits[:5])
        return blocked(
            "SESSION_MESSAGE_CREDENTIAL_REJECTED",
            detail_zh=f"消息命中明文凭据守卫(绝不回显凭据值): {hit_summary_zh}",
            detail_en=f"message rejected by credential guard (secret value omitted): {hit_summary_en}",
            exit_key="credential_rejected",
        )

    message_sha256 = hashlib.sha256(message_text.encode("utf-8")).hexdigest()

    # 1. Reuse `inspect_session` for deterministic 6-state truth + full 12-key binding
    try:
        inspection = inspect_session(
            root,
            task_id,
            session_id=session_id,
            role=role,
            now=eval_now,
            local_host=host_here,
        )
    except SessionInspectError as exc:
        return blocked(
            exc.code,
            detail_zh=exc.detail_zh,
            detail_en=exc.detail_en,
            exit_key=exc.exit_key,
            msg_sha=message_sha256,
        )

    binding = dict(inspection["binding"])
    evidence = dict(inspection["evidence"])
    pre_state = str(inspection["state"])
    parent_task_id = str(binding["task_id"])
    card_id = str(binding["card_id"])
    resolved_role = str(binding["role"])
    project_name = binding.get("project")
    bound_session_id = binding.get("session_id")
    target_harness = binding.get("harness")

    # Resolve target card metadata (read-only, already proven present by inspect_session)
    _p, _c, _r, _cpath, _qstate, card_meta = _resolve_target_card(root, task_id, role)

    # Build wrapped prompt (auditor gets declarative read-only boundary shell)
    boundary_applied = resolved_role == "auditor"
    if boundary_applied:
        shell_tpl = str(decl["auditor_boundary_shell"][effective_lang])
        dispatched_prompt = shell_tpl.format(
            card_id=card_id,
            task_id=parent_task_id,
            mode=mode,
            actor=actor_str or "(unset)",
            message=message_text,
        )
    else:
        dispatched_prompt = message_text

    # 2. Reuse `autonomy_policy` to verify existing authorization scope (zero privilege expansion)
    # AIPOS-F306 件①: 发起方 ∈ roles.schema driver.fallback_driver_roles(lybra-advisor)= 按委托档核(唯一判定
    # owner_delegation.resolve_driver_delegation): 委托有效 = 委托即授权(auth_summary 由委托档构成, authorization_ref = 委托 ID);
    # 无效 = SESSION_CONTINUE_UNAUTHORIZED 拒(零写入、零拉起)。其它角色 = 既有授权路径原样。
    delegated_verdict = _driver_delegation_verdict(
        root, actor_str, target_harness=target_harness, now=eval_now
    )
    if delegated_verdict is not None and not delegated_verdict.get("allowed"):
        return blocked(
            "SESSION_CONTINUE_UNAUTHORIZED",
            detail_zh=str(delegated_verdict.get("detail_zh") or ""),
            detail_en=str(delegated_verdict.get("detail_en") or ""),
            exit_key="unauthorized",
            binding=binding,
            evidence=evidence,
            pre_state=pre_state,
            boundary_applied=boundary_applied,
            msg_sha=message_sha256,
            msg_preview=message_text,
            prompt_preview=dispatched_prompt,
        )
    if delegated_verdict is not None:
        driver_delegation = {"driver_mode": delegated_verdict.get("driver_mode"), "delegation_id": delegated_verdict.get("delegation_id")}
        auth_summary, auth_err_zh, auth_err_en = dict(delegated_verdict.get("auth_summary") or {}), "", ""
    else:
        auth_summary, auth_err_zh, auth_err_en = _check_continue_authorization(
            root,
            actor=actor_str,
            project_name=project_name,
            parent_task_id=parent_task_id,
            card_id=card_id,
            resolved_role=resolved_role,
            card_meta=card_meta,
            target_harness=target_harness,
            envelope=envelope,
            now=eval_now,
        )
    if auth_summary is None:
        return blocked(
            "SESSION_CONTINUE_UNAUTHORIZED",
            detail_zh=auth_err_zh,
            detail_en=auth_err_en,
            exit_key="unauthorized",
            binding=binding,
            evidence=evidence,
            pre_state=pre_state,
            boundary_applied=boundary_applied,
            msg_sha=message_sha256,
            msg_preview=message_text,
            prompt_preview=dispatched_prompt,
        )

    # 3. Idempotent replay check for explicit `(task_id, card_id, session_id, request_id)`
    def _replay_payload(rpath: Path, rmeta: dict[str, Any]) -> dict[str, Any]:
        recorded_status = str(rmeta.get("delivery_status") or "uncertain")
        failed = recorded_status == "delivery_failed"
        return {
            "ok": not failed,
            "verdict": "BLOCK" if failed else "PASS",
            "phase": phase,
            "error_code": "SESSION_CONTINUE_DELIVERY_FAILED" if failed else None,
            "reason": (
                _format_continue_error(
                    "SESSION_CONTINUE_DELIVERY_FAILED",
                    detail_zh=str(rmeta.get("error_summary") or "既往投递失败"),
                    detail_en=str(rmeta.get("error_summary") or "prior delivery failed"),
                    lang=effective_lang,
                )
                if failed
                else None
            ),
            "exit_key": "delivery_failed" if failed else "ok",
            "mode": str(rmeta.get("mode") or mode),
            "actor": str(rmeta.get("actor") or actor_str),
            "request_id": str(rmeta.get("request_id") or explicit_req_id),
            "idempotent_replay": True,
            "pre_state": str(rmeta.get("pre_state") or pre_state),
            "binding": binding,
            "evidence": evidence,
            "authorization": auth_summary,
            "boundary_shell_applied": bool(rmeta.get("boundary_shell_applied", boundary_applied)),
            "message_sha256": str(rmeta.get("message_sha256") or message_sha256),
            "message_preview": message_text,
            "dispatched_prompt": dispatched_prompt,
            "receipt_path": str(rpath),
            "delivery_status": recorded_status,
            "pid": rmeta.get("pid"),
            "returncode": rmeta.get("returncode"),
            "post_activity_verified": bool(rmeta.get("post_activity_verified")),
            "post_evidence": None,
            "dispatched_at": rmeta.get("dispatched_at"),
            "argv_preview": None,
            **({"driver_mode": rmeta.get("driver_mode"), "delegation_id": rmeta.get("delegation_id")} if rmeta.get("driver_mode") else {}),
        }

    if explicit_req_id and bound_session_id:
        try:
            existing = _find_idempotent_receipt(
                root,
                record_kind=record_kind,
                parent_task_id=parent_task_id,
                card_id=card_id,
                session_id=str(bound_session_id),
                request_id=explicit_req_id,
            )
        except SessionInspectError as exc:
            return blocked(
                exc.code,
                detail_zh=exc.detail_zh,
                detail_en=exc.detail_en,
                exit_key=exc.exit_key,
                binding=binding,
                evidence=evidence,
                pre_state=pre_state,
                auth_summary=auth_summary,
                boundary_applied=boundary_applied,
                msg_sha=message_sha256,
            )
        if existing is not None:
            return _replay_payload(existing[0], existing[1])

    # 4. Enforce `inspect_session` truth (`can_continue` must be True; never preempt active/completed/uncertain)
    if not inspection["can_continue"]:
        refusal_code = str(inspection["continue_refusal_reason"] or "SESSION_STATE_UNCERTAIN")
        zh_refusal = str((inspect_texts("zh").get("continue_refusal") or {}).get(refusal_code) or refusal_code)
        en_refusal = str((inspect_texts("en").get("continue_refusal") or {}).get(refusal_code) or refusal_code)
        return blocked(
            refusal_code,
            detail_zh=f"当前状态 {pre_state}: {zh_refusal}",
            detail_en=f"current state {pre_state}: {en_refusal}",
            exit_key="blocked",
            binding=binding,
            evidence=evidence,
            pre_state=pre_state,
            auth_summary=auth_summary,
            boundary_applied=boundary_applied,
            msg_sha=message_sha256,
            msg_preview=message_text,
            prompt_preview=dispatched_prompt,
        )

    # 5. Build launch plan reusing `harness_launch.session_launch_args` & `loop_driver.LaunchPlan`
    contract = load_loop_contract()
    early_decl = early_exit_declaration(contract)
    plan, launch_decl, plan_err_zh, plan_err_en = _build_continue_launch_plan(
        root,
        card_id=card_id,
        binding=binding,
        dispatched_prompt=dispatched_prompt,
        contract=contract,
    )
    if plan is None or launch_decl is None:
        return blocked(
            "SESSION_CONTINUE_LAUNCH_UNAVAILABLE",
            detail_zh=plan_err_zh,
            detail_en=plan_err_en,
            exit_key="blocked",
            binding=binding,
            evidence=evidence,
            pre_state=pre_state,
            auth_summary=auth_summary,
            boundary_applied=boundary_applied,
            msg_sha=message_sha256,
            msg_preview=message_text,
            prompt_preview=dispatched_prompt,
        )

    resolved_req_id = explicit_req_id or f"req_{file_slug('compact', eval_now)}_{secrets.token_hex(4)}"
    planned_receipt_path, _planned_cid = _plan_receipt_path(
        root,
        record_kind=record_kind,
        parent_task_id=parent_task_id,
        card_id=card_id,
        session_id=str(bound_session_id),
        request_id=resolved_req_id,
        moment=eval_now,
    )
    argv_preview = [("<prompt>" if a == dispatched_prompt else a) for a in plan.argv]
    lock_path = session_continue_lock_path(root, card_id, str(bound_session_id))

    # 6. Dry-run (default): zero writes, zero launch, check lock read-only
    if not confirm:
        held, holder = _inspect_lock_holder(lock_path, host_here)
        if held:
            holder_pid = (holder or {}).get("pid")
            holder_actor = (holder or {}).get("actor")
            return blocked(
                "SESSION_CONTINUE_LOCKED",
                detail_zh=f"会话 ({card_id}, {bound_session_id}) 并发续接锁正被占用(pid={holder_pid}, actor={holder_actor})",
                detail_en=f"continuation lock for ({card_id}, {bound_session_id}) is currently held (pid={holder_pid}, actor={holder_actor})",
                exit_key="locked",
                binding=binding,
                evidence=evidence,
                pre_state=pre_state,
                auth_summary=auth_summary,
                boundary_applied=boundary_applied,
                msg_sha=message_sha256,
                msg_preview=message_text,
                prompt_preview=dispatched_prompt,
                receipt_path=str(planned_receipt_path),
                req_id_val=resolved_req_id,
                argv_preview=argv_preview,
            )
        return {
            "ok": True,
            "verdict": "PASS",
            "phase": "dry_run",
            "error_code": None,
            "reason": None,
            "exit_key": "ok",
            "mode": str(mode),
            "actor": actor_str,
            "request_id": resolved_req_id,
            "idempotent_replay": False,
            "pre_state": pre_state,
            "binding": binding,
            "evidence": evidence,
            "authorization": auth_summary,
            **_driver_trace(),
            "boundary_shell_applied": boundary_applied,
            "message_sha256": message_sha256,
            "message_preview": message_text,
            "dispatched_prompt": dispatched_prompt,
            "receipt_path": str(planned_receipt_path),
            "delivery_status": None,
            "pid": None,
            "returncode": None,
            "post_activity_verified": None,
            "post_evidence": None,
            "dispatched_at": None,
            "argv_preview": argv_preview,
        }

    # 7. Confirm: acquire atomic exclusive lock on `(card_id, session_id)`
    lock_token, holder_info = _acquire_continue_lock(
        lock_path,
        card_id=card_id,
        session_id=str(bound_session_id),
        actor=actor_str,
        effective_local_host=host_here,
    )
    if lock_token is None:
        holder_pid = (holder_info or {}).get("pid")
        holder_actor = (holder_info or {}).get("actor")
        return blocked(
            "SESSION_CONTINUE_LOCKED",
            detail_zh=f"会话 ({card_id}, {bound_session_id}) 并发续接锁已被存活进程占用(pid={holder_pid}, actor={holder_actor})",
            detail_en=f"continuation lock for ({card_id}, {bound_session_id}) is held by an active process (pid={holder_pid}, actor={holder_actor})",
            exit_key="locked",
            binding=binding,
            evidence=evidence,
            pre_state=pre_state,
            auth_summary=auth_summary,
            boundary_applied=boundary_applied,
            msg_sha=message_sha256,
            msg_preview=message_text,
            prompt_preview=dispatched_prompt,
            receipt_path=str(planned_receipt_path),
            req_id_val=resolved_req_id,
            argv_preview=argv_preview,
        )

    try:
        # Re-check idempotent receipt inside the lock (closes TOCTOU race)
        if explicit_req_id:
            existing_locked = _find_idempotent_receipt(
                root,
                record_kind=record_kind,
                parent_task_id=parent_task_id,
                card_id=card_id,
                session_id=str(bound_session_id),
                request_id=explicit_req_id,
            )
            if existing_locked is not None:
                return _replay_payload(existing_locked[0], existing_locked[1])

        # Capture pre-launch session file & artifact baseline for activity verification
        pre_session_info = _inspect_session_jsonl(target_harness, str(bound_session_id), early_decl)
        pre_session_file = pre_session_info.get("session_file")
        pre_mtime_ns: int | None = None
        pre_size: int | None = None
        if pre_session_file:
            try:
                st_before = os.stat(pre_session_file)
                pre_mtime_ns = st_before.st_mtime_ns
                pre_size = st_before.st_size
            except OSError:
                pass
        pre_entries_count = int(pre_session_info.get("entries_count") or 0)
        pre_artifact_ready = bool(evidence.get("artifact_ready"))

        dispatched_dt = now or utc_now()
        dispatched_at = iso_z(dispatched_dt)

        collector = _ContinueCollector()
        launched: LaunchedHarness | None = None
        launch_error = ""
        launched_pid: int | None = None
        launched_rc: int | None = None
        exited = False
        stderr_tail: list[str] = []
        event_counts: dict[str, int] = {}

        try:
            launched = LaunchedHarness(plan, launch_decl, collector)
            launched_pid = launched.pid
            launched.pump(float(wait_seconds))
            exited = launched.exited()
            launched_rc = launched.proc.returncode
            stderr_tail = list(launched.stderr_tail)
            event_counts = dict(launched.counts)
        except (OSError, PrivilegeGuardError, RemoteLaunchError) as exc:
            launch_error = redact_progress(f"{type(exc).__name__}: {exc}")[:400]
        finally:
            if launched is not None:
                launched.close()

        # Re-probe session JSONL & artifact readiness after bounded wait
        post_session_info = _inspect_session_jsonl(target_harness, str(bound_session_id), early_decl)
        post_session_file = post_session_info.get("session_file")
        session_file_changed = False
        if post_session_file:
            try:
                st_after = os.stat(post_session_file)
                if (
                    pre_session_file is None
                    or st_after.st_mtime_ns != pre_mtime_ns
                    or st_after.st_size != pre_size
                    or int(post_session_info.get("entries_count") or 0) != pre_entries_count
                ):
                    session_file_changed = True
            except OSError:
                pass
        post_artifact_ready, _ = _check_artifact_readiness(root, card_id, resolved_role, card_meta)
        artifact_became_ready = bool(post_artifact_ready and not pre_artifact_ready)
        non_stderr_activities = [a for a in collector.activities if a != "stderr"]
        stdout_events_total = sum(event_counts.values())
        post_activity_verified = bool(
            (not launch_error)
            and (non_stderr_activities or stdout_events_total > 0 or session_file_changed or artifact_became_ready)
        )

        error_summary: str | None = None
        if launch_error:
            delivery_status = "delivery_failed"
            post_activity_verified = False
            error_summary = launch_error
        elif exited and launched_rc != 0:
            delivery_status = "delivery_failed"
            tail_joined = " | ".join(stderr_tail[-3:])
            error_summary = f"harness exited with code {launched_rc}" + (f": {tail_joined}" if tail_joined else "")
        elif exited and launched_rc == 0:
            delivery_status = "delivered_completed" if post_activity_verified else "uncertain"
        else:
            delivery_status = "delivered_active" if post_activity_verified else "uncertain"

        post_evidence = {
            "process_exited": exited,
            "returncode": launched_rc,
            "stdout_events_count": stdout_events_total,
            "activity_categories": non_stderr_activities[:20],
            "session_file_changed": session_file_changed,
            "post_session_mtime": post_session_info.get("session_mtime"),
            "post_entries_count": int(post_session_info.get("entries_count") or 0),
            "artifact_became_ready": artifact_became_ready,
            "stderr_tail": stderr_tail[-5:],
        }

        # Write immutable receipt under `5_tasks/records/session_continuations/<parent_task_id>/cont_<ts>_<short>.md`
        receipt_dir = record_dir(root, record_kind, parent_task_id)
        prefix = record_file_prefix(record_kind)
        ts_slug = file_slug("compact", dispatched_dt)
        short = hashlib.sha256(f"{card_id}|{bound_session_id}|{resolved_req_id}".encode("utf-8")).hexdigest()[:8]

        receipt_fm: dict[str, Any] = {
            "record_type": RecordType.SESSION_CONTINUATION,
            "request_id": resolved_req_id,
            "actor": actor_str,
            "project": project_name,
            "task_id": parent_task_id,
            "card_id": card_id,
            "role": resolved_role,
            "instance": binding.get("instance"),
            "harness": target_harness,
            "workstation": binding.get("workstation"),
            "host": binding.get("host"),
            "session_id": bound_session_id,
            "run_id": binding.get("run_id"),
            "round": binding.get("round"),
            "mode": str(mode),
            "authorization_ref": auth_summary["policy_id"],
            "boundary_shell_applied": boundary_applied,
            "message_sha256": message_sha256,
            "pre_state": pre_state,
            "delivery_status": delivery_status,
            "pid": launched_pid,
            "returncode": launched_rc,
            "post_activity_verified": post_activity_verified,
            "dispatched_at": dispatched_at,
            "error_summary": error_summary,
            **_driver_trace(),
        }
        body_sections: list[str] = [
            f"# Session Continuation Receipt: {card_id} ({resolved_role})",
            "",
            f"- `request_id`: `{resolved_req_id}`",
            f"- `actor`: `{actor_str}`",
            f"- `session_id`: `{bound_session_id}`",
            f"- `mode`: `{mode}`",
            f"- `pre_state`: `{pre_state}`",
            f"- `delivery_status`: `{delivery_status}`",
            f"- `pid`: `{launched_pid}`",
            f"- `returncode`: `{launched_rc}`",
            f"- `post_activity_verified`: `{post_activity_verified}`",
            f"- `boundary_shell_applied`: `{boundary_applied}`",
            f"- `dispatched_at`: `{dispatched_at}`",
        ]
        if driver_delegation:
            body_sections.append(
                f"- `driver_mode`: `{driver_delegation.get('driver_mode')}` (delegation `{driver_delegation.get('delegation_id')}`)"
            )
        if error_summary:
            body_sections.append(f"- `error_summary`: `{error_summary}`")
        body_sections.extend([
            "",
            "## Original Message",
            "",
            message_text,
        ])
        if boundary_applied:
            body_sections.extend([
                "",
                "## Dispatched Prompt (Auditor Read-Only Boundary Shell)",
                "",
                dispatched_prompt,
            ])
        receipt_body = "\n".join(body_sections) + "\n"

        written_path, _cid = _write_immutable_receipt(
            receipt_dir,
            prefix=prefix,
            ts_slug=ts_slug,
            initial_short=short,
            frontmatter=receipt_fm,
            body=receipt_body,
        )

        if delivery_status == "delivery_failed":
            return blocked(
                "SESSION_CONTINUE_DELIVERY_FAILED",
                detail_zh=error_summary or "原会话续接投递失败",
                detail_en=error_summary or "session continuation delivery failed",
                exit_key="delivery_failed",
                binding=binding,
                evidence=evidence,
                pre_state=pre_state,
                auth_summary=auth_summary,
                boundary_applied=boundary_applied,
                msg_sha=message_sha256,
                msg_preview=message_text,
                prompt_preview=dispatched_prompt,
                receipt_path=str(written_path),
                delivery_status=delivery_status,
                pid=launched_pid,
                returncode=launched_rc,
                post_activity_verified=post_activity_verified,
                post_evidence=post_evidence,
                dispatched_at=dispatched_at,
                req_id_val=resolved_req_id,
                argv_preview=argv_preview,
            )

        return {
            "ok": True,
            "verdict": "PASS",
            "phase": "confirm",
            "error_code": None,
            "reason": None,
            "exit_key": "ok",
            "mode": str(mode),
            "actor": actor_str,
            "request_id": resolved_req_id,
            "idempotent_replay": False,
            "pre_state": pre_state,
            "binding": binding,
            "evidence": evidence,
            "authorization": auth_summary,
            "boundary_shell_applied": boundary_applied,
            "message_sha256": message_sha256,
            "message_preview": message_text,
            "dispatched_prompt": dispatched_prompt,
            "receipt_path": str(written_path),
            "delivery_status": delivery_status,
            "pid": launched_pid,
            "returncode": launched_rc,
            "post_activity_verified": post_activity_verified,
            "post_evidence": post_evidence,
            "dispatched_at": dispatched_at,
            "argv_preview": argv_preview,
            **_driver_trace(),
        }
    finally:
        _release_continue_lock(lock_path, lock_token)


def render_session_continue(report: dict[str, Any], lang: str | None = None) -> str:
    """Render `continue_session` output in zh or en (zero CJK when `lang == 'en'`)."""
    t = continue_texts(lang)
    none_val = str(t["none_value"])
    binding = report.get("binding") or {}
    phase = str(report.get("phase") or "dry_run")
    title_key = "title_confirm" if phase == "confirm" else "title_dry_run"
    phase_label = str((t.get("phase_labels") or {}).get(phase) or phase)

    lines: list[str] = [
        str(t[title_key]).format(card_id=binding.get("card_id") or none_val, role=binding.get("role") or none_val),
        str(t["verdict_line"]).format(verdict=report.get("verdict") or "BLOCK"),
        str(t["phase_line"]).format(phase=phase_label),
        str(t["mode_line"]).format(mode=report.get("mode") or none_val),
        str(t["actor_line"]).format(actor=report.get("actor") or none_val),
        str(t["request_id_line"]).format(request_id=report.get("request_id") or none_val),
        str(t["idempotent_line"]).format(replayed=_fmt_bool(bool(report.get("idempotent_replay")), t)),
        str(t["pre_state_line"]).format(pre_state=report.get("pre_state") or none_val),
    ]

    auth = report.get("authorization")
    if isinstance(auth, dict):
        rev_suffix = f" r{auth['revision']}" if auth.get("revision") is not None else ""
        auth_text = f"{auth.get('policy_id')}{rev_suffix} ({auth.get('grant_kind')})"
    else:
        auth_text = none_val
    lines.append(str(t["authorization_line"]).format(auth=auth_text))
    if report.get("driver_mode"):  # AIPOS-F306 件①: 仅受托代位多一行(直驱输出逐字不变)
        lines.append(
            str(t["driver_line"]).format(driver_mode=report.get("driver_mode"), delegation_id=report.get("delegation_id") or none_val)
        )
    lines.append(str(t["boundary_shell_line"]).format(applied=_fmt_bool(bool(report.get("boundary_shell_applied")), t)))
    lines.append(str(t["message_sha_line"]).format(sha=report.get("message_sha256") or none_val))
    lines.append(str(t["receipt_line"]).format(path=report.get("receipt_path") or none_val))

    if report.get("delivery_status"):
        dstatus = str(report["delivery_status"])
        dlabel = str((t.get("delivery_status_labels") or {}).get(dstatus) or dstatus)
        lines.append(str(t["delivery_status_line"]).format(delivery_status=dstatus, status_label=dlabel))
        lines.append(str(t["post_activity_line"]).format(verified=_fmt_bool(report.get("post_activity_verified"), t)))
        lines.append(str(t["pid_line"]).format(pid=report.get("pid") if report.get("pid") is not None else none_val))
        lines.append(
            str(t["returncode_line"]).format(
                returncode=report.get("returncode") if report.get("returncode") is not None else none_val
            )
        )
        lines.append(str(t["dispatched_at_line"]).format(dispatched_at=report.get("dispatched_at") or none_val))

    if report.get("error_code"):
        reason_str = str(report.get("reason") or none_val)
        if lang == "en":
            reason_str = _sanitize_en_text(reason_str)
        lines.append(str(t["error_line"]).format(code=report["error_code"], reason=reason_str))

    if binding:
        lines.append(str(t["binding_heading"]))
        binding_labels = inspect_texts(lang)["binding_fields"]
        for key in (
            "project", "task_id", "card_id", "role", "instance", "harness",
            "workstation", "host", "session_id", "run_id", "round", "loop_run_record",
        ):
            val = binding.get(key)
            rendered = none_val if val in (None, "") else str(val)
            lines.append(f"  {binding_labels[key]}: {rendered}")

    if report.get("dispatched_prompt") is not None:
        lines.append(str(t["prompt_heading"]))
        for prompt_line in str(report["dispatched_prompt"]).splitlines():
            lines.append(f"  {prompt_line}")

    return "\n".join(lines)


def session_continue_cli(args: Any) -> int:
    """Thin CLI handler for `lybra session continue`."""
    from tools.aipos_cli.aipos_cli import _cli_language, _find_repo_root_for_args
    from tools.aipos_cli.verb_contract import declared_exit_code
    from tools.schema_loader import SchemaLoadError

    lang = _cli_language(args, "lybra session continue")
    if lang is None:
        return declared_exit_code(CONTINUE_VERB, "usage")

    json_mode = bool(getattr(args, "json", False))
    try:
        governance_root = Path(_find_repo_root_for_args(args))
    except FileNotFoundError as exc:
        msg = _format_continue_error(
            "SESSION_GOVERNANCE_ROOT_UNRESOLVED",
            detail_zh=str(exc),
            detail_en="governance root could not be resolved or --workspace-root flags conflict",
            lang=lang,
        )
        payload = {
            "ok": False,
            "verdict": "BLOCK",
            "phase": "confirm" if bool(getattr(args, "confirm", False)) else "dry_run",
            "error_code": "SESSION_GOVERNANCE_ROOT_UNRESOLVED",
            "reason": msg,
            "task_id": str(getattr(args, "task_id", "") or "") or None,
        }
        if json_mode:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(msg, file=sys.stderr)
        return declared_exit_code(CONTINUE_VERB, "not_found")

    try:
        decl = continue_declaration()
        wait_val = getattr(args, "wait", None)
        wait_seconds = float(decl["default_wait_seconds"]) if wait_val is None else float(wait_val)
        report = continue_session(
            governance_root,
            getattr(args, "task_id", ""),
            message=getattr(args, "message", ""),
            mode=getattr(args, "mode", None) or str(decl["default_mode"]),
            actor=getattr(args, "actor", "") or "",
            session_id=getattr(args, "session_id", None),
            role=getattr(args, "role", None),
            request_id=getattr(args, "request_id", None),
            confirm=bool(getattr(args, "confirm", False)),
            wait_seconds=wait_seconds,
            envelope=getattr(args, "envelope", None),
            lang=lang,
        )
    except SchemaLoadError as exc:
        msg = _format_continue_error(
            "SESSION_RECORD_UNREADABLE",
            detail_zh=str(exc),
            detail_en="schema declaration load error",
            lang=lang,
        )
        payload = {
            "ok": False,
            "verdict": "BLOCK",
            "phase": "confirm" if bool(getattr(args, "confirm", False)) else "dry_run",
            "error_code": "SESSION_RECORD_UNREADABLE",
            "reason": msg,
        }
        if json_mode:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(msg, file=sys.stderr)
        return declared_exit_code(CONTINUE_VERB, "unreadable")

    if json_mode:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        rendered = render_session_continue(report, lang=lang)
        if report.get("ok"):
            print(rendered)
        else:
            print(rendered, file=sys.stderr)
    return declared_exit_code(CONTINUE_VERB, str(report.get("exit_key") or ("ok" if report.get("ok") else "blocked")))
