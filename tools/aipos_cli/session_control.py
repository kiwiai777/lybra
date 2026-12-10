"""AIPOS-F297 (P1-2, P0-D foundation): Read-only session truth diagnosis (`lybra session inspect`).

Single source of truth for inspecting an executor or auditor harness session bound to a task card,
designed to be shared by `P1-2 session inspect` and `P1-3 session continue`.

Design invariants:
- Strictly read-only: zero writes, zero queue/record/session mutation, zero signal sending.
- Zero fragmentation: reuses existing single implementations (`loop_run_record`,
  `artifact_ingest._session_locators`, `next_resolver`, `task_loader`, `audit_derivation`,
  `task_complexity.closure_state`, `i18n.texts`, `verb_contract.declared_exit_code`).
- Deterministic 6-state truth: `running | waiting_model | waiting_input | stalled | completed | uncertain`.
  Never guesses when verifiable evidence is missing or remote probing is impossible -> `uncertain`.
- Zero credential or sensitive session body leakage in output or evidence.
"""
from __future__ import annotations

import json
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tools.aipos_cli.clock import judged_now, utc_now

INSPECT_VERB = "lybra_session_inspect"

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
