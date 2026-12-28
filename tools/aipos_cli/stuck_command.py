"""AIPOS-F348: one command inside an agent session that has gone silent (declaration verbs.schema lybra_loop.stuck_command).

find() names the command a session is waiting on, end_command() ends only that command (never the session process), StuckWatch is
the periodic check run by whoever owns the session process (lybra loop, or the supervisor of a continued session).
Run records keep the program names and pid only; the command line (redacted) is for the screen (F131: no tool arguments in records).
"""
from __future__ import annotations

import os
import re
import signal
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.aipos_cli.clock import iso_z, utc_now

_KEYS = ("notice_after_seconds", "recheck_seconds", "exempt_patterns", "end_max_per_launch", "kill_grace_seconds", "texts")


def stuck_declaration(contract: dict[str, Any] | None = None) -> dict[str, Any]:
    from tools.schema_loader import SchemaLoadError

    if contract is None:
        from tools.aipos_cli.loop_driver import load_loop_contract

        contract = load_loop_contract()
    decl = contract.get("stuck_command")
    if not isinstance(decl, dict) or any(k not in decl for k in _KEYS) or not isinstance(decl["exempt_patterns"], list) \
            or any(isinstance(decl[k], bool) or not isinstance(decl[k], (int, float)) or decl[k] <= 0 for k in _KEYS[:2] + _KEYS[3:5]):
        raise SchemaLoadError(f"verbs.schema.json verbs.lybra_loop.stuck_command 未声明齐 {list(_KEYS)}")
    return decl


def stuck_texts(decl: dict[str, Any], lang: str | None = None) -> dict[str, Any]:
    from tools.aipos_cli.i18n import texts

    return texts(decl["texts"], lang, where="verbs.schema.json verbs.lybra_loop.stuck_command.texts")


def _remote_of(launch: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """(remote declaration, ssh target) of a launch on another machine; (None, "") = local."""
    if str(launch.get("transport") or "") != "remote" or not launch.get("remote_pgid"):
        return None, ""
    from tools.aipos_cli.harness_launch import remote_declaration
    from tools.aipos_cli.loop_driver import launch_declaration, load_loop_contract

    return remote_declaration(launch_declaration(load_loop_contract())), str(launch.get("host") or "")


def _program(command: str) -> str:
    return os.path.basename((command.split() or ["?"])[0]).lstrip("-") or "?"


def find(launch: dict[str, Any], decl: dict[str, Any], *, now: datetime | None = None,
         table: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The oldest command started for the tool call in flight. Returns {found, exempt, why} plus, when found,
    {pid, pids(whole command tree), programs, command(redacted), age, tool, since, silent_seconds}. Read only."""
    from tools.aipos_cli.harness_launch import process_table, redact_progress
    from tools.aipos_cli.loop_run_record import _parse_iso, _seconds

    now = now or utc_now()
    act = launch.get("activity") if isinstance(launch.get("activity"), dict) else {}
    tool = act.get("open_tool") if isinstance(act.get("open_tool"), dict) else None
    if launch.get("ended_at") or not tool:
        return {"found": False, "exempt": False, "why": "no_tool"}
    since = _seconds(_parse_iso(tool.get("since")), now) or 0
    if table is None:
        remote, host = _remote_of(launch)
        table, why = process_table(remote, host)
        if table is None:
            return {"found": False, "exempt": False, "why": why}
    root = int(launch.get("remote_pgid") or launch.get("pid") or 0)
    children: dict[int, list[dict[str, Any]]] = {}
    for row in table:
        children.setdefault(row["ppid"], []).append(row)

    def tree(row: dict[str, Any]) -> list[dict[str, Any]]:
        out, queue, seen = [], [row], set()
        while queue:
            cur = queue.pop(0)
            if cur["pid"] in seen:
                continue
            seen.add(cur["pid"])
            out.append(cur)
            queue += children.get(cur["pid"], [])
        return out

    tops: list[dict[str, Any]] = []
    queue = list(children.get(root, []))
    if launch.get("remote_output"):  # a continued session elsewhere runs under a small shell: that shell's children are the session
        session = {row["pid"] for row in queue}
        queue = [child for pid in session for child in children.get(pid, [])]
    while queue:  # topmost processes younger than the tool call; older ones are the session's own helpers, look below them
        row = queue.pop(0)
        if row["age"] <= since + 2:
            tops.append(row)
        else:
            queue += children.get(row["pid"], [])
    patterns = [re.compile(str(p)) for p in decl["exempt_patterns"]]
    exempt = False
    for top in sorted(tops, key=lambda r: (-r["age"], r["pid"])):
        rows = tree(top)
        if any(p.search(r["command"]) for r in rows for p in patterns):
            exempt = True
            continue
        programs = list(dict.fromkeys(_program(r["command"]) for r in rows))
        return {"found": True, "exempt": exempt, "why": "", "pid": top["pid"], "pids": [r["pid"] for r in rows],
                "programs": " > ".join(programs[:4]), "command": redact_progress(top["command"])[:300], "age": top["age"],
                "tool": str(tool.get("name") or "?"), "since": tool.get("since"),
                "silent_seconds": _seconds(_parse_iso(act.get("last_event_at")), now)}
    return {"found": False, "exempt": exempt, "why": "exempt" if exempt else "no_process"}


def end_command(launch: dict[str, Any], found: dict[str, Any], decl: dict[str, Any]) -> dict[str, Any]:
    """TERM then KILL the command tree found by find(); the session process and its other children are not touched.
    Returns {ended: bool, residual: [pid], detail}."""
    from tools.aipos_cli.harness_launch import process_table, remote_kill_pids
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, process_alive, process_fingerprint

    remote, host = _remote_of(launch)
    protected = {int(launch.get(k) or 0) for k in ("pid", "remote_pgid")} | {os.getpid(), 0, 1}
    pids = [int(p) for p in found["pids"] if int(p) not in protected]
    details: list[str] = []

    if remote is not None:
        def left() -> list[int]:
            table, why = process_table(remote, host)
            if table is None:
                details.append(why)
                return pids
            alive = {r["pid"]: r["command"] for r in table}
            return [p for p in pids if p in alive and "<defunct>" not in alive[p]]

        def send(targets: list[int], name: str) -> None:
            how = remote_kill_pids(remote, host, targets, name)
            if how != "sent":
                details.append(how)
    else:
        prints = {p: process_fingerprint(p) for p in pids}

        def left() -> list[int]:
            out = []
            for p in pids:
                try:
                    if prints[p] and process_alive(p, prints[p]):
                        out.append(p)
                except LoopRunRecordError as exc:
                    details.append(str(exc))
                    out.append(p)
            return out

        def send(targets: list[int], name: str) -> None:
            for p in targets:
                try:
                    os.kill(p, getattr(signal, f"SIG{name}"))
                except ProcessLookupError:
                    continue
                except PermissionError as exc:
                    details.append(f"pid {p}: {exc}")

    remaining = left()
    for name in ("TERM", "KILL"):
        if not remaining:
            break
        send(remaining, name)
        remaining = _wait_gone(left, float(decl["kill_grace_seconds"]))
    return {"ended": not remaining, "residual": remaining, "detail": "; ".join(dict.fromkeys(details))}


def _wait_gone(left: Callable[[], list[int]], seconds: float) -> list[int]:
    deadline = time.monotonic() + seconds
    remaining = left()
    while remaining and time.monotonic() < deadline:
        time.sleep(min(0.2, seconds))
        remaining = left()
    return remaining


def describe(found: dict[str, Any], decl: dict[str, Any], key: str, *, task_id: str, governance_root: Path | str, lang: str | None = None,
             **values: Any) -> str:
    """One screen line about a stuck command (texts.<key>); shows the redacted command line."""
    fields = {"pid": found.get("pid"), "tool": found.get("tool"), "since": found.get("since"), "silent": found.get("silent_seconds"),
              "command": found.get("command") or found.get("programs"), "task_id": task_id, "governance_root": governance_root}
    return str(stuck_texts(decl, lang)[key]).format(**{**fields, **values})


class StuckWatch:
    """Periodic check for one launch: notices once per command, writes launches[].stuck_command, can end the command.

    record = the LoopRunRecorder owning the launch; say = where the notice line goes."""

    def __init__(self, recorder: Any, *, governance_root: Path, task_id: str, say: Callable[[str], None],
                 contract: dict[str, Any] | None = None) -> None:
        self.decl = stuck_declaration(contract)
        self.recorder, self.root, self.task_id, self.say = recorder, governance_root, task_id, say
        self._next = 0.0
        self._noticed: set[int] = set()

    def _launch(self) -> dict[str, Any] | None:
        return self.recorder.active_launch()

    def check(self) -> dict[str, Any] | None:
        """Cheap until the tool call has been silent for notice_after_seconds; then one process listing per recheck_seconds."""
        from tools.aipos_cli.i18n import resolve_language
        from tools.aipos_cli.loop_run_record import _parse_iso, _seconds

        launch = self._launch()
        if launch is None:
            return None
        act = launch.get("activity") or {}
        silent = _seconds(_parse_iso(act.get("last_event_at")), utc_now())
        if not act.get("open_tool") or silent is None or silent < float(self.decl["notice_after_seconds"]):
            if launch.get("stuck_command"):
                self.recorder.stuck_command(None)
            return None
        if time.monotonic() < self._next:
            return None
        self._next = time.monotonic() + float(self.decl["recheck_seconds"])
        found = find(launch, self.decl)
        if not found["found"]:
            if launch.get("stuck_command"):
                self.recorder.stuck_command(None)
            return None
        if found["pid"] not in self._noticed:
            self._noticed.add(found["pid"])
            self.recorder.stuck_command({"pid": found["pid"], "programs": found["programs"], "tool": found["tool"],
                                         "since": found["since"], "noticed_at": iso_z()})
            self.say(describe(found, self.decl, "notice", task_id=self.task_id, governance_root=self.root, lang=resolve_language()))
        return found


def end_stuck(launch: dict[str, Any], decl: dict[str, Any], *, already_ended: int) -> dict[str, Any] | None:
    """Used when a wait has run out and the only alternative is ending the whole session: end the silent command instead.
    None = nothing to end (no silent command, or end_max_per_launch reached)."""
    from tools.aipos_cli.loop_run_record import _parse_iso, _seconds

    act = launch.get("activity") if isinstance(launch.get("activity"), dict) else {}
    silent = _seconds(_parse_iso(act.get("last_event_at")), utc_now())
    if already_ended >= int(decl["end_max_per_launch"]) or silent is None or silent < float(decl["notice_after_seconds"]):
        return None
    found = find(launch, decl)
    if not found["found"]:
        return None
    return {**found, **end_command(launch, found, decl)}


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
