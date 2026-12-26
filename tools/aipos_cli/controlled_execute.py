from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid
from copy import deepcopy
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from tools.aipos_cli.clock import iso_z, utc_now
from pathlib import Path
from typing import Any, Callable

from tools.schema_constants import RecordType

DEFAULT_TTL_SECONDS = 600
MAX_TTL_SECONDS = 1800
OWNER_CONFIRMATION_TOKEN = "OWNER_CONFIRMED"
SUPPORTED_OPERATIONS = {
    "draft_create",
    "draft_publish",
    "queue_claim",
    "queue_return",
    "queue_withdraw",  # AIPOS-315: G2 两阶段动词
    "queue_amend",     # AIPOS-315: G2 两阶段动词
    "queue_rework",    # AIPOS-F154: 返工节两阶段(门 lybra_queue_rework_confirm)
    "orchestration_event_append",
    "planner_iteration_append",
    "intake_submit",
    "owner_decision_record",
    "owner_verification_record",
    "bench_audit_submit",
    "audit_dispatch",
    "audit_verdict",
}


@dataclass
class DryRunToken:
    dry_run_id: str
    operation: str
    actor: str
    created_at: str
    expires_at: str
    snapshot_hash: str
    plan: dict[str, Any]


_TOKEN_STORE: dict[str, DryRunToken] = {}

# AIPOS-351: File-based token persistence to survive MCP server process restarts.
# Root cause of STALE_DRY_RUN: _TOKEN_STORE was process-local (in-memory dict).
# When the MCP server restarted between dry_run and confirm, tokens were lost,
# causing get_dry_run() to return None → confirm reported STALE_DRY_RUN.
# Fix: persist tokens to disk; reload on demand when not found in memory.
_TOKEN_PERSIST_DIR: Path | None = None


def _resolve_persist_dir() -> Path | None:
    """Resolve the token persistence directory.
    
    Uses LYBRA_TOKEN_STORE_DIR env var if set, otherwise uses a temp directory
    under the system temp dir. Returns None if persistence is disabled.
    """
    global _TOKEN_PERSIST_DIR
    if _TOKEN_PERSIST_DIR is not None:
        return _TOKEN_PERSIST_DIR
    
    env_dir = os.environ.get("LYBRA_TOKEN_STORE_DIR", "").strip()
    if env_dir:
        persist_dir = Path(env_dir).expanduser().resolve()
    else:
        # Default: use a temp directory that survives process restarts
        import tempfile
        persist_dir = Path(tempfile.gettempdir()) / "lybra_dry_run_tokens"
    
    try:
        persist_dir.mkdir(parents=True, exist_ok=True)
        _TOKEN_PERSIST_DIR = persist_dir
        return persist_dir
    except (OSError, PermissionError):
        # If we can't create the directory, disable persistence
        _TOKEN_PERSIST_DIR = Path("/dev/null")  # Sentinel: tried but failed
        return None


def _persist_token_to_disk(token: DryRunToken) -> None:
    """Write token to disk for crash/restart recovery (AIPOS-351)."""
    persist_dir = _resolve_persist_dir()
    if persist_dir is None or not persist_dir.is_dir():
        return
    
    token_file = persist_dir / f"{token.dry_run_id}.json"
    try:
        # Serialize the token (plan may contain complex objects)
        token_data = {
            "dry_run_id": token.dry_run_id,
            "operation": token.operation,
            "actor": token.actor,
            "created_at": token.created_at,
            "expires_at": token.expires_at,
            "snapshot_hash": token.snapshot_hash,
            "plan": token.plan,
        }
        token_file.write_text(json.dumps(token_data, ensure_ascii=False, default=str), encoding="utf-8")
    except (OSError, TypeError, ValueError):
        # Persistence failure is non-fatal; in-memory store is the primary path
        pass


def _load_token_from_disk(dry_run_id: str) -> DryRunToken | None:
    """Load token from disk when not found in memory (AIPOS-351)."""
    persist_dir = _resolve_persist_dir()
    if persist_dir is None or not persist_dir.is_dir():
        return None
    
    token_file = persist_dir / f"{dry_run_id}.json"
    if not token_file.is_file():
        return None
    
    try:
        token_data = json.loads(token_file.read_text(encoding="utf-8"))
        token = DryRunToken(
            dry_run_id=token_data["dry_run_id"],
            operation=token_data["operation"],
            actor=token_data["actor"],
            created_at=token_data["created_at"],
            expires_at=token_data["expires_at"],
            snapshot_hash=token_data["snapshot_hash"],
            plan=token_data["plan"],
        )
        # Restore to in-memory store for subsequent lookups
        _TOKEN_STORE[dry_run_id] = token
        return token
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None


def _cleanup_expired_tokens() -> None:
    """Remove expired tokens from both memory and disk (AIPOS-351)."""
    now = utc_now()
    expired_ids = [
        dr_id for dr_id, token in _TOKEN_STORE.items()
        if datetime.fromisoformat(token.expires_at.replace("Z", "+00:00")) <= now
    ]
    for dr_id in expired_ids:
        del _TOKEN_STORE[dr_id]
    
    # Also clean up expired files on disk
    persist_dir = _resolve_persist_dir()
    if persist_dir is None or not persist_dir.is_dir():
        return
    
    for token_file in persist_dir.glob("dryrun_*.json"):
        try:
            token_data = json.loads(token_file.read_text(encoding="utf-8"))
            expires_at = datetime.fromisoformat(token_data["expires_at"].replace("Z", "+00:00"))
            if expires_at <= now:
                token_file.unlink(missing_ok=True)
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            # Clean up corrupt files
            try:
                token_file.unlink(missing_ok=True)
            except OSError:
                pass


def _normalize_actor(actor: str | None) -> str:
    value = str(actor or "").strip()
    if not value:
        raise ValueError("actor is required")
    return value


def _normalize_relpath(path: Any) -> str | None:
    if path is None:
        return None
    text = str(path).strip()
    if not text:
        return None
    pure = Path(text)
    return pure.as_posix()


def _normalize_for_hash(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _normalize_for_hash(value[key]) for key in sorted(value.keys())}
    if isinstance(value, list):
        return [_normalize_for_hash(item) for item in value]
    if isinstance(value, Path):
        return value.as_posix()
    return value


def _stable_planned_writes(items: Any, *, operation: str | None = None) -> list[dict[str, Any]]:
    stable: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return stable
    for item in items:
        if not isinstance(item, dict):
            continue
        path = _normalize_relpath(item.get("path"))
        if operation == "queue_return" and item.get("record_type") in {RecordType.RETURN_RECORD, RecordType.INGESTED_ARTIFACT}:
            # These paths embed the timestamp-derived return_id. Exclude the path
            # from the hash; ingestion content integrity is covered separately by
            # scratch_ingestion_digest (AIPOS-196a R-B).
            path = None
        if operation == "audit_verdict" and item.get("record_type") in {RecordType.AUDIT_VERDICT_RECORD, RecordType.SESSION_RECORD}:
            # AIPOS-F70-fix1: verdict record paths embed timestamp-derived verdict_id.
            # Session records are also updated during verdict dry_run.
            # Exclude both from snapshot hash to align with queue_return behavior.
            path = None
        if operation in ("queue_rework", "queue_amend") and item.get("type") == "amendment_record":
            # AIPOS-F154: 修订记录路径含时间戳派生的 amendment_id, 不入快照哈希(与 return/verdict 同法); AIPOS-F157 件②: queue_amend 同
            path = None
        stable.append(
            {
                "path": path,
                "kind": item.get("kind"),
                "type": item.get("type"),
                "record_type": item.get("record_type"),
            }
        )
    return stable


def _stable_planned_moves(items: Any) -> list[dict[str, Any]]:
    stable: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return stable
    for item in items:
        if not isinstance(item, dict):
            continue
        stable.append(
            {
                "from": _normalize_relpath(item.get("from")),
                "to": _normalize_relpath(item.get("to")),
                "kind": item.get("kind"),
                "type": item.get("type"),
            }
        )
    return stable


def build_snapshot_payload(operation: str, actor: str, plan: dict[str, Any]) -> dict[str, Any]:
    data = plan.get("data") or {}
    original_payload = _normalize_for_hash(data.get("original_payload"))
    if operation == "queue_return" and isinstance(original_payload, dict):
        original_payload = dict(original_payload)
        original_payload.pop("planned_returned_at", None)
    if operation == "audit_verdict" and isinstance(original_payload, dict):
        original_payload = dict(original_payload)
        original_payload.pop("planned_verdict_at", None)
        original_payload.pop("planned_verdict_id", None)
    payload = {
        "operation": operation,
        "actor": actor,
        "verdict": plan.get("verdict"),
        "task_id": data.get("task_id"),
        "task_path": _normalize_relpath(data.get("source_path")) or _normalize_relpath(data.get("target_path")),
        "source_path": _normalize_relpath(data.get("source_path")),
        "destination_path": _normalize_relpath(data.get("target_path")),
        "queue_state": {
            "from": data.get("from_state"),
            "to": data.get("to_state"),
        },
        "frontmatter_status": ((data.get("updated_frontmatter") or {}).get("status") if isinstance(data.get("updated_frontmatter"), dict) else None),
        "planned_writes": _stable_planned_writes(plan.get("planned_writes", []), operation=operation),
        "planned_moves": _stable_planned_moves(plan.get("planned_moves", [])),
        "target_path": _normalize_relpath(data.get("target_path")),
        "event_entry": _normalize_for_hash(data.get("event_entry")),
        "iteration_entry": _normalize_for_hash(data.get("iteration_entry")),
        "original_payload": original_payload,
        "write_snapshot_hash": data.get("write_snapshot_hash"),
        "target_file_state": _normalize_for_hash(data.get("target_file_state")),
        "with_records": bool(data.get("with_records", False)),
        "scratch_ingestion_digest": data.get("scratch_ingestion_digest"),
        "owner_confirmation_required": bool(plan.get("owner_confirmation_required", False)),
        "owner_confirmation_reasons": list(plan.get("owner_confirmation_reasons", [])),
        "blocking_reasons": list(plan.get("blocking_reasons", [])),
    }
    return _normalize_for_hash(payload)


def snapshot_hash(operation: str, actor: str, plan: dict[str, Any]) -> str:
    payload = build_snapshot_payload(operation, actor, plan)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def register_dry_run(
    *,
    operation: str,
    actor: str,
    plan: dict[str, Any],
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> dict[str, Any]:
    if operation not in SUPPORTED_OPERATIONS:
        raise ValueError(f"Unsupported controlled execute operation: {operation}")
    actor_normalized = _normalize_actor(actor)
    ttl = max(1, min(int(ttl_seconds), MAX_TTL_SECONDS))
    created_at_dt = utc_now()
    expires_at_dt = created_at_dt + timedelta(seconds=ttl)

    plan_copy = deepcopy(plan)
    dr_id = f"dryrun_{uuid.uuid4().hex}"
    dr_hash = snapshot_hash(operation, actor_normalized, plan_copy)
    token = DryRunToken(
        dry_run_id=dr_id,
        operation=operation,
        actor=actor_normalized,
        created_at=iso_z(created_at_dt),
        expires_at=iso_z(expires_at_dt),
        snapshot_hash=dr_hash,
        plan=plan_copy,
    )
    _TOKEN_STORE[dr_id] = token
    # AIPOS-351: persist to disk so tokens survive process restarts
    _persist_token_to_disk(token)

    return {
        "dry_run_id": token.dry_run_id,
        "dry_run_snapshot_hash": token.snapshot_hash,
        "dry_run_created_at": token.created_at,
        "dry_run_expires_at": token.expires_at,
    }


def get_dry_run(dry_run_id: str) -> DryRunToken | None:
    """Look up a dry-run token by ID.
    
    AIPOS-351: first checks in-memory store, then falls back to disk persistence.
    This ensures tokens survive MCP server process restarts (the root cause of STALE_DRY_RUN).
    """
    dr_id = str(dry_run_id)
    # Fast path: in-memory store
    token = _TOKEN_STORE.get(dr_id)
    if token is not None:
        return token
    # AIPOS-351: slow path: try to load from disk (survives process restarts)
    return _load_token_from_disk(dr_id)


def is_expired(token: DryRunToken) -> bool:
    expires_at = datetime.fromisoformat(token.expires_at.replace("Z", "+00:00"))
    return utc_now() > expires_at


def validate_owner_confirmation(*, required: bool, owner_confirmation_token: str | None) -> tuple[bool, str | None]:
    if not required:
        return True, None
    if owner_confirmation_token != OWNER_CONFIRMATION_TOKEN:
        return False, "owner confirmation token is required and must equal OWNER_CONFIRMED"
    return True, None


def clear_tokens() -> None:
    """Clear all tokens from memory and disk (AIPOS-351: also cleans persisted files)."""
    _TOKEN_STORE.clear()
    # Also clean up persisted files
    persist_dir = _resolve_persist_dir()
    if persist_dir is not None and persist_dir.is_dir():
        for token_file in persist_dir.glob("dryrun_*.json"):
            try:
                token_file.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# AIPOS-F338: one formal record per action (declaration: verbs.schema two_phase_protocol.gate_landing). A client that got no answer cannot
# know whether the first request is still running, so the gate decides: writes to one card are serialised by an exclusive lock on the
# card's journal file (released by the kernel when the gate process dies), and a request id that already ran gets its first result back.
# ---------------------------------------------------------------------------

_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,80}")


def gate_landing_declaration() -> dict[str, Any]:
    """verbs.schema two_phase_protocol.gate_landing (single reader; fail-closed): positive limits and texts in both languages."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = (load_schema("verbs", code_repo_schema_root()).get("two_phase_protocol") or {}).get("gate_landing")
    numbers = ("total_seconds", "poll_seconds", "reconnect_seconds", "lock_wait_seconds", "max_retries", "unsettled_exit_code")
    if (not isinstance(decl, dict) or any(not isinstance(decl.get(k), (int, float)) or isinstance(decl.get(k), bool) or decl[k] <= 0 for k in numbers)
            or any(not str(decl.get(k) or "").strip() for k in ("busy_code", "reused_code", "unsettled_code", "journal_dir"))
            or any(not isinstance((decl.get("texts") or {}).get(lang), dict) for lang in ("zh", "en"))):
        raise SchemaLoadError("verbs.schema.json two_phase_protocol.gate_landing not declared completely "
                              f"({' / '.join(numbers)} > 0, busy_code, reused_code, unsettled_code, journal_dir, texts.zh, texts.en)")
    return decl


def gate_landing_texts() -> dict[str, Any]:
    from tools.aipos_cli.i18n import resolve_language

    return gate_landing_declaration()["texts"][resolve_language()]


def _journal_path(repo_root: Path, task_id: str) -> Path:
    from tools.aipos_cli.record_writer import validate_safe_task_id

    validate_safe_task_id(task_id)
    return Path(repo_root) / str(gate_landing_declaration()["journal_dir"]) / f"{task_id}.jsonl"


def _journal_entries(path: Path) -> list[dict[str, Any]]:
    """The card's journal lines in order. A torn last line (the gate died while appending) is no entry."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    entries: list[dict[str, Any]] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _append_journal(handle: Any, entry: dict[str, Any]) -> None:
    handle.write("\n" + json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    handle.flush()
    os.fsync(handle.fileno())


def _record_names(repo_root: Path, record_kind: str, task_id: str) -> list[str]:
    from tools.aipos_cli.record_writer import gate_record_files, record_dir

    return [path.name for path in gate_record_files(record_dir(Path(repo_root), record_kind, task_id), record_kind)]


def _journal_state(repo_root: Path, entries: list[dict[str, Any]], request_id: str, *, running: bool) -> dict[str, Any]:
    """What became of one request: {state, records, response}. running = somebody holds the card's lock right now."""
    mine = [entry for entry in entries if entry.get("request_id") == request_id]
    ended = next((entry for entry in reversed(mine) if entry.get("event") == "end"), None)
    if ended is not None:
        return {"state": str(ended.get("state")), "records": list(ended.get("records") or []), "response": ended.get("response")}
    started = next((entry for entry in reversed(mine) if entry.get("event") == "start"), None)
    if started is None:
        return {"state": "absent", "records": [], "response": None}
    if running:
        return {"state": "processing", "records": [], "response": None, "since": started.get("at")}
    # the process that ran it is gone: the formal records are the only truth left
    before = set(started.get("before") or [])
    added = [name for name in _record_names(repo_root, str(started["record_kind"]), str(started["task_id"])) if name not in before]
    return {"state": "landed" if added else "interrupted", "records": added, "response": None}


def landing_state(repo_root: Path, task_id: str, request_id: str) -> dict[str, Any]:
    """Read-only answer to "what became of this request" (lybra_queue_list with request_id): the _journal_state fields plus
    busy (an action on this card is running) and last_landed (the request id and verb of the card's last landed action)."""
    from tools.aipos_cli.workspace_config import FileLockBusy, exclusive_flock

    path = _journal_path(repo_root, task_id)
    busy = False
    try:
        with open(path, "r+", encoding="utf-8") as handle, exclusive_flock(handle, wait=False):
            entries = _journal_entries(path)
            found = _journal_state(repo_root, entries, request_id, running=False)
    except FileNotFoundError:
        return {"state": "absent", "records": [], "busy": False, "last_landed": None}
    except FileLockBusy:
        busy, entries = True, _journal_entries(path)
        found = _journal_state(repo_root, entries, request_id, running=True)
    found.pop("response", None)
    last = next((entry for entry in reversed(entries) if entry.get("event") == "end" and entry.get("state") == "landed"), None)
    return {**found, "busy": busy, "last_landed": {k: last.get(k) for k in ("request_id", "verb")} if last else None}


def card_busy(repo_root: Path, task_id: str) -> bool:
    """Is the gate running a write on this card right now (its record may already be there while the rest is still being written)."""
    return bool(landing_state(repo_root, task_id, "")["busy"])


def _rejection(code_key: str, text_key: str, **extra: Any) -> dict[str, Any]:
    texts = gate_landing_texts()
    code = str(gate_landing_declaration()[code_key])
    return {"ok": False, "verdict": "BLOCK", "error_code": code, **extra, "blocking_reasons": [f"{code}: {texts[text_key]}"],
            "errors": [{"category": code, "message": texts[text_key], "details": {"suggested_next_action": texts[f"{text_key}_next"]}}]}


_ANSWER_KEYS = ("blocking_reasons", "needs_owner_reasons", "errors", "envelope_error")


def _answer(response: dict[str, Any] | None) -> dict[str, Any] | None:
    """The part of a gate response a repeated request needs: plain values and the reasons (no previews of file contents)."""
    if response is None:
        return None
    return {k: v for k, v in response.items() if k in _ANSWER_KEYS or not isinstance(v, (dict, list))}


def land_once(repo_root: Path, *, verb: str, task_id: str, record_kind: str, request_id: str | None, fingerprint: str,
              run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one gate write at most once per request id, one at a time per card. run() returns the structured response.

    Same id again: ended = the stored response; the gate died after the record landed = landed without running; died before = run it.
    Same id with other content, or the card's lock is held = refused without running. No id (older client) = serialised only."""
    from tools.aipos_cli.git_exclude import register_git_exclude
    from tools.aipos_cli.workspace_config import FileLockBusy, exclusive_flock

    decl = gate_landing_declaration()
    rid = str(request_id or "").strip() or f"gate_{uuid.uuid4().hex}"
    if not _REQUEST_ID.fullmatch(rid):
        return _rejection("reused_code", "reused")
    path = _journal_path(repo_root, task_id)
    if not path.parent.is_dir():
        path.parent.mkdir(parents=True, exist_ok=True)
        register_git_exclude(Path(repo_root), [f"{str(decl['journal_dir']).rstrip('/')}/"])
    with contextlib.ExitStack() as stack:
        handle = stack.enter_context(open(os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8"))
        try:
            stack.enter_context(exclusive_flock(handle, seconds=float(decl["lock_wait_seconds"])))
        except FileLockBusy:
            running = next((e for e in reversed(_journal_entries(path)) if e.get("event") == "start"), {})
            return _rejection("busy_code", "busy", running_request_id=running.get("request_id"))
        entries = _journal_entries(path)
        first = next((e for e in entries if e.get("request_id") == rid and e.get("event") == "start"), None)
        if first is not None and (first.get("verb"), first.get("fingerprint")) != (verb, fingerprint):
            return _rejection("reused_code", "reused")
        known = _journal_state(repo_root, entries, rid, running=False)
        if known["state"] in ("landed", "refused"):
            stored = known["response"]
            if isinstance(stored, dict):
                return {**stored, "already_processed": True}
            return {"ok": True, "verdict": "PASS", "already_processed": True, "preauthorized_release": True, "records": known["records"]}
        before = _record_names(repo_root, record_kind, task_id)
        base = {"request_id": rid, "verb": verb, "task_id": task_id, "record_kind": record_kind}
        _append_journal(handle, {**base, "event": "start", "at": iso_z(), "pid": os.getpid(), "fingerprint": fingerprint, "before": before})
        response: dict[str, Any] | None = None
        try:
            response = run()
        finally:
            added = [name for name in _record_names(repo_root, record_kind, task_id) if name not in set(before)]
            done = bool(added) or bool(response and response.get("ok") and response.get("verdict") != "BLOCK"
                                       and response.get("preauthorized_release") is not False and not response.get("dry_run_token"))
            state = "landed" if done else "refused" if response is not None else "interrupted"
            _append_journal(handle, {**base, "event": "end", "at": iso_z(), "state": state, "records": added, "response": _answer(response)})
        return response


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
