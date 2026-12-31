"""AIPOS-F336: low-risk changes merge on automatic checks, a share is spot-checked afterwards.

Declaration: schema/verbs.schema.json verbs.lybra_risk_tier (change_tier / auto_check / spot_check / full_audit).
The tier itself is judged only by risk_tier.classify_change. Records: records/auto_checks and records/spot_checks;
neither is an audit verdict. Any failure here sends the card to the ordinary independent audit.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from tools.aipos_cli.record_writer import (
    build_runtime_id, record_dir, record_file_prefix, record_files_with_prefix, render_markdown, write_records_atomic,
)
from tools.aipos_cli.risk_tier import classify_change, describe_reasons, risk_tier_declaration, risk_tier_order, tier_text
from tools.schema_constants import RecordType, Verdict

CHECKS, DRAWS = "auto_checks", "spot_checks"
MERGE, AUDIT = "merge", "audit"  # outcome of an auto_check record
_CMD_DONE_RE = re.compile(r"^CMD_DONE name=\S+ exit=(-?\d+) ", re.M)


class CheckRefused(RuntimeError):
    """The change cannot be merged on automatic checks; `code` + `values` render the reason (texts why_<code>)."""

    def __init__(self, code: str, /, **values: Any):
        self.code, self.values = code, values
        super().__init__(tier_text(f"why_{code}", **values))


def _declaration(section: str) -> dict[str, Any]:
    return risk_tier_declaration()[section]


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

def _records(governance_root: Path, kind: str, task_id: str) -> list[dict[str, Any]]:
    """This round's records of the card, oldest first (file name carries the time)."""
    from tools.aipos_cli.next_resolver import _read_frontmatter, in_round, round_floor

    floor = round_floor(governance_root, task_id)
    files = record_files_with_prefix(record_dir(governance_root, kind, task_id), record_file_prefix(kind))
    return [_read_frontmatter(p) for p in sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name)) if in_round(p, floor)]


def _write_record(governance_root: Path, kind: str, task_id: str, actor: str, fields: dict[str, Any], title: str) -> dict[str, Any]:
    from tools.aipos_cli.clock import iso_z

    at = iso_z()
    record_id = build_runtime_id(record_file_prefix(kind), task_id, at, actor)
    if (record_dir(governance_root, kind, task_id) / f"{record_id}.md").exists():
        raise FileExistsError(f"record {record_id} already exists")
    metadata = {"record_type": RecordType.AUTO_CHECK_RECORD if kind == CHECKS else RecordType.SPOT_CHECK_RECORD,
                "record_id": record_id, "task_id": task_id, "actor": actor, "recorded_at": at, **fields}
    lines = [f"- **{k}**: {v}" for k, v in fields.items() if isinstance(v, (str, int)) and v != ""]
    body = f"# {title}: {task_id}\n\n" + "\n".join(lines) + "\n"
    written = write_records_atomic(governance_root, [(record_file_prefix(kind), record_id, render_markdown(metadata, body, list(metadata)), task_id)])
    return {**metadata, "path": written["paths"][0]}


def is_auto_check_ref(ref: Any) -> bool:
    """Is this authorization reference an automatic check (not an audit verdict)?"""
    return str(ref or "").startswith(record_file_prefix(CHECKS) + "_")


def merged_on_auto_check(governance_root: Path, task_id: str) -> str:
    """Record id when the card was merged on automatic checks instead of an audit verdict; "" otherwise."""
    from tools.aipos_cli.finalization_record import existing_finalization_records
    from tools.aipos_cli.next_resolver import _read_frontmatter

    files = existing_finalization_records(Path(governance_root), task_id)
    ref = str(_read_frontmatter(files[0]).get("authorization_ref") or "") if files else ""
    return ref if is_auto_check_ref(ref) else ""


# ---------------------------------------------------------------------------
# May this returned change merge on automatic checks?
# ---------------------------------------------------------------------------

def assess(governance_root: Path, task_id: str, fm: dict[str, Any], return_id: str) -> dict[str, Any]:
    """Judge the returned change. {tier, reasons, commit, base, tree, repo, commands, host, code, values}; code "" = run the checks."""
    from tools.aipos_cli.artifact_ingest import runtime_evidence_requirement
    from tools.aipos_cli.deploy_gate import deploy_mechanism_present
    from tools.aipos_cli.deployment_authorization import audited_range_declaration
    from tools.aipos_cli.next_resolver import _card_repo_root, _finalize_mode, card_needs_worktree, return_record_subject

    gov = Path(governance_root)
    low, standard, _high = risk_tier_order()
    subject = return_record_subject(gov, task_id, return_id) or {}
    commit, base = str(subject.get("commit_sha") or ""), str(subject.get(audited_range_declaration()["base_key"]) or "")
    out: dict[str, Any] = {"tier": standard, "reasons": [], "commit": commit, "base": base, "tree": str(subject.get("tree_hash") or ""),
                           "repo": None, "commands": [], "host": None, "code": "no_subject", "values": {}}
    if not commit or not base or not card_needs_worktree(gov, {**fm, "task_id": task_id}):
        return out
    out["repo"] = repo = _card_repo_root(gov, task_id, fm, allow_governance_root=False)
    change = classify_change(repo, base, commit, declared=fm.get("risk_tier"), governance_root=gov)
    out.update(tier=change["tier"], reasons=change["reasons"])
    if change["tier"] != low:
        return {**out, "code": "not_low", "values": {"reasons": describe_reasons(change["reasons"])}}
    requirement = runtime_evidence_requirement(None, fm) or {}
    out.update(commands=list(requirement.get("commands") or []), host=requirement.get("host"), code="")
    state = full_audit_state(gov)
    if _finalize_mode(gov) == "external":
        out["code"] = "external_finalize"
    elif deploy_mechanism_present(repo, gov)["applicable"]:
        out["code"] = "deploy_repo"
    elif fm.get("test_deploy"):  # AIPOS-F352: 只部署经独立审计的代码
        out["code"] = "test_deploy"
    elif requirement.get("deliverable_checks"):
        out["code"] = "deliverable_checks"
    elif not out["commands"]:
        out["code"] = "no_commands"
    elif state["active"]:
        out.update(code="full_audit", values={"clean": state["clean"], "need": state["need"]})
    return out


def _undecided_return(records: dict[str, Any]) -> str:
    """Return id still waiting for its first audit decision ("" = audit already dispatched / decided / nothing returned)."""
    if records.get("latest_audit_dispatch") or records.get("latest_verdict") or records.get("audit_round_ids"):
        return ""
    return str((records.get("latest_return") or {}).get("return_id") or "")


def _latest_for_return(governance_root: Path, task_id: str, return_id: str) -> dict[str, Any] | None:
    return next((r for r in reversed(_records(governance_root, CHECKS, task_id)) if r.get("return_id") == return_id), None)


def hold_audit_at_return(governance_root: Path, task_id: str, fm: dict[str, Any], actor: str) -> str:
    """Gate side, at the return: "" = derive the audit card now; otherwise the reason it waits for the automatic checks.
    A low-risk change that must be audited anyway leaves a record saying why. Any failure here = derive the audit."""
    from tools.aipos_cli.next_resolver import _read_task_records

    gov = Path(governance_root)
    try:
        return_id = _undecided_return(_read_task_records(gov, task_id))
        if not return_id or _latest_for_return(gov, task_id, return_id):
            return ""
        found = assess(gov, task_id, fm, return_id)
        if not found["code"]:
            return tier_text("step_auto_check")
        if found["tier"] == risk_tier_order()[0]:
            _record_check(gov, task_id, actor, return_id, found, AUDIT, found["code"], found["values"], [])
    except Exception as exc:  # judging must never stop the return: fall back to the independent audit, say why
        print(f"AIPOS-F336: automatic check not used for {task_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return ""


def returned_change(governance_root: Path, task_id: str, fm: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """(tier judgement, check record) of the change a card returned; None = nothing returned to judge, or judging failed (said on stderr)."""
    from tools.aipos_cli.next_resolver import _read_task_records

    try:
        return_id = str((_read_task_records(governance_root, task_id).get("latest_return") or {}).get("return_id") or "")
        found = assess(governance_root, task_id, fm, return_id)
        record = _latest_for_return(governance_root, task_id, return_id)
    except Exception as exc:  # the audit card is still derived, with the card-face line only
        print(f"AIPOS-F336: audit scope not judged for {task_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    return None if found["code"] == "no_subject" else (found, record)


def audit_scope_line(governance_root: Path, task_id: str, fm: dict[str, Any]) -> str:
    """The audit card's scope line, from the returned change ("" = nothing returned to judge)."""
    judged = returned_change(governance_root, task_id, fm)
    if judged is None:
        return ""
    low, standard, _high = risk_tier_order()
    found, record = judged
    if found["tier"] == low:
        why = record["reason"] if record else tier_text(f"why_{found['code']}", **found["values"]) if found["code"] else "-"
        return tier_text("tier_low", why=why) + "\n"
    return tier_text("tier_standard" if found["tier"] == standard else "tier_high", reasons=describe_reasons(found["reasons"])) + "\n"


def next_step(governance_root: Path, task_id: str, fm: dict[str, Any], records: dict[str, Any]) -> dict[str, Any] | None:
    """What a low-risk return still needs: {"do": "check"} run the checks, {"do": "merge", "record"} merge on them, {"do": "return",
    "stale"} the branch moved after the return, so it is returned (and checked) again.
    None = ordinary independent audit (also when judging fails: said on stderr)."""
    from tools.aipos_cli.next_resolver import _live_card_branch

    gov = Path(governance_root)
    try:
        return_id = _undecided_return(records)
        if not return_id:
            return None
        record = _latest_for_return(gov, task_id, return_id)
        if record is None:
            found = assess(gov, task_id, fm, return_id)
            if found["code"]:
                return None
        elif record.get("outcome") != MERGE:
            return None
        returned = str(record["commit_sha"] if record else found["commit"])
        live = _live_card_branch(gov, task_id, fm)
        if live is not None and live[1]["commit_sha"] != returned:
            return {"do": "return", "stale": {"return_id": return_id, "bound_commit_sha": returned, "branch": live[2],
                                              "tip": live[1]["commit_sha"], "tree_hash": live[1]["tree_hash"]}}
        return {"do": "merge", "record": record} if record else {"do": "check"}
    except Exception as exc:  # same rule as the gate: unable to judge = independent audit
        print(f"AIPOS-F336: automatic check not used for {task_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def merge_basis(governance_root: Path, task_id: str, commit: str | None = None) -> dict[str, Any] | None:
    """The auto_check record that allows this card to merge without an audit verdict (finalize reads it); None = there is none.
    It must cover the latest return, no audit may have been dispatched, and `commit` (if given) must be the checked commit."""
    from tools.aipos_cli.next_resolver import _read_task_records

    gov = Path(governance_root)
    return_id = _undecided_return(_read_task_records(gov, task_id))
    record = _latest_for_return(gov, task_id, return_id) if return_id else None
    if not record or record.get("outcome") != MERGE or (commit and commit != record.get("commit_sha")):
        return None
    return record


# ---------------------------------------------------------------------------
# Running the card's commands on the returned commit
# ---------------------------------------------------------------------------

def _record_check(gov: Path, task_id: str, actor: str, return_id: str, found: dict[str, Any], outcome: str, code: str,
                  values: dict[str, Any], checks: list[dict[str, Any]], host: str = "") -> dict[str, Any]:
    return _write_record(gov, CHECKS, task_id, actor, {
        "return_id": return_id, "commit_sha": found.get("commit") or "", "tree_hash": found.get("tree") or "",
        "base_commit": found.get("base") or "", "tier": found["tier"], "outcome": outcome, "reason_code": code,
        "reason": tier_text(f"why_{code}", **values), "independent_audit": False,
        "basis": tier_text("not_audited") if outcome == MERGE else "", "host": host, "checks": checks,
    }, tier_text("record_title"))


def _run(gov: Path, task_id: str, name: str, cwd: Path, command: str, seconds: float) -> dict[str, Any]:
    """One command through run-long (bounded, output kept in the card's log directory)."""
    from tools.aipos_cli import run_long

    if seconds <= 0:
        raise CheckRefused("check_timeout", seconds=int(_declaration("auto_check")["max_seconds"]))
    run_long.start_run(gov, task_id, name, str(cwd), [f"(\n{command}\n)"], max_seconds=seconds,  # subshell: the card may use `exit`
                       rerun_reason="auto-check")  # AIPOS-F355: the only independent run such a card gets is never cited from earlier evidence
    while True:
        view = run_long.wait_run(gov, task_id, name)
        if view["outcome"] != "still_running":
            break
    if view["outcome"] != "ok":
        raise CheckRefused("error", detail=f"run {name}: {view['outcome']}")
    return view


def _entry(command: str, exit_code: int, view: dict[str, Any]) -> dict[str, Any]:
    return {"command": command, "exit_code": exit_code, "log": str(view.get("log_path") or ""), "log_sha256": str(view.get("log_sha256") or ""),
            "duration_seconds": view.get("duration_seconds")}


def _judge(index: int, entry: dict[str, Any], timed_out: bool) -> None:
    if timed_out:
        raise CheckRefused("check_timeout", seconds=int(_declaration("auto_check")["max_seconds"]))
    if entry["exit_code"] != 0:
        raise CheckRefused("check_failed", index=index, code=entry["exit_code"])


def _render(found: dict[str, Any], fm: dict[str, Any], work_dir: str) -> list[str]:
    from tools.aipos_cli.artifact_ingest import evidence_subject, render_evidence_command

    values = {"worktree": work_dir, "commit_sha": found["commit"], "tree_hash": found["tree"]}
    return [render_evidence_command(c, evidence_subject(fm), values) for c in found["commands"]]


def _check_here(gov: Path, task_id: str, fm: dict[str, Any], found: dict[str, Any], stamp: str, checks: list[dict[str, Any]]) -> None:
    """Run the commands in a clean detached worktree of the returned commit; the worktree is removed afterwards."""
    from tools.aipos_cli.next_resolver import _exclude_worktree_root, card_worktree_location
    from tools.aipos_cli.worktree_cleanup import remove_worktree

    decl = _declaration("auto_check")
    repo, card_tree = card_worktree_location(gov, task_id, fm)
    tree = card_tree.with_name(card_tree.name + str(decl["worktree_suffix"]))
    problem = _exclude_worktree_root(repo, tree)
    if problem:
        raise CheckRefused("error", detail=problem)

    def git(*argv: str) -> None:
        done = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise CheckRefused("error", detail=f"git {' '.join(argv[:2])}: {done.stderr.strip()[:300]}")

    if tree.exists():  # left by an interrupted check
        problem = remove_worktree(repo, tree, force=True)
        if problem:
            raise CheckRefused("error", detail=problem[:300])
    tree.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--detach", str(tree), found["commit"])
    deadline = time.monotonic() + float(decl["max_seconds"])
    try:
        for index, command in enumerate(_render(found, fm, str(tree)), 1):
            view = _run(gov, task_id, f"{stamp}-{index}", tree, command, deadline - time.monotonic())
            checks.append(_entry(command, int(view["exit_code"]), view))
            _judge(index, checks[-1], bool(view.get("timed_out")))
    finally:
        problem = remove_worktree(repo, tree, force=True)
        if problem:
            print(f"AIPOS-F336: could not remove {tree}: {problem}", file=sys.stderr)


def _check_there(gov: Path, task_id: str, fm: dict[str, Any], found: dict[str, Any], stamp: str, checks: list[dict[str, Any]],
                 access: dict[str, Any], base: str) -> None:
    """Same commands on a declared validation host: the validation-root helper creates the run directory, verifies the delivered
    source tree and runs each command; everything is started from here through run-long."""
    from tools.aipos_cli import validation_root as vr
    from tools.aipos_cli.clock import iso_z, utc_now

    helper = vr.helper
    decl, alias, fingerprint = _declaration("auto_check"), str(access["alias"]), str(access["fingerprint"])
    run_dir = vr.run_directory({"base": base, "task_id": task_id}, stamp)
    expires = iso_z(utc_now() + timedelta(hours=float(decl["remote_run_hours"])))
    on_host = ["--run-dir", run_dir, "--expect-fingerprint", fingerprint]

    def remote(verb: str, *args: Any) -> str:
        return vr.helper_pipe_command(gov, alias, shlex.join([verb, *on_host, *(str(a) for a in args)]))

    archive = shlex.join(["git", "-C", str(found["repo"]), "archive", "--format=tar", f"--prefix={helper.SRC_DIR_NAME}/", found["commit"]])
    setup = "set -o pipefail; " + " && ".join([
        remote("init-run", "--base", base, "--expires-at", expires, "--seal", helper.init_seal(base, run_dir, fingerprint, expires)),
        f"{archive} | {vr.ssh_command(alias, shlex.join(['tar', '-x', '-C', run_dir]))}",
        remote("src-verify", "--candidate", found["commit"], "--expect-tree", found["tree"], "--seal",
               helper.src_seal(run_dir, found["commit"], found["tree"], fingerprint))])
    deadline = time.monotonic() + float(decl["max_seconds"])
    view = _run(gov, task_id, f"{stamp}-0", Path(found["repo"]), setup, deadline - time.monotonic())
    if view["exit_code"] != 0:
        raise CheckRefused("host_unreachable", host=access["host"], detail=str(view.get("log_last_line") or f"exit {view['exit_code']}"))
    src = f"{run_dir}/{helper.SRC_DIR_NAME}"
    for index, command in enumerate(_render(found, fm, src), 1):
        left = deadline - time.monotonic()
        in_src = f"cd {shlex.quote(src)} || exit 125\n{command}"
        view = _run(gov, task_id, f"{stamp}-{index}", Path(found["repo"]),
                    "set -o pipefail; " + remote("run-cmd", "--name", f"cmd-{index}", "--max-seconds", max(1, int(left)), "--command", in_src), left + 60)
        done = _CMD_DONE_RE.findall(Path(view["log_path"]).read_text(encoding="utf-8", errors="replace"))
        if view.get("timed_out"):
            _judge(index, _entry(command, int(view["exit_code"]), view), True)
        if view["exit_code"] != 0 or not done:
            raise CheckRefused("host_unreachable", host=access["host"], detail=str(view.get("log_last_line") or f"exit {view['exit_code']}"))
        checks.append(_entry(command, int(done[-1]), view))
        _judge(index, checks[-1], checks[-1]["exit_code"] == helper.RUN_CMD_TIMEOUT_EXIT)


def _run_checks(gov: Path, task_id: str, fm: dict[str, Any], found: dict[str, Any], checks: list[dict[str, Any]]) -> str:
    """Run every command; returns the host name. Not all passed = CheckRefused."""
    from tools.aipos_cli import validation_root as vr
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.scratch_lifecycle import ScratchRefused, host_access

    stamp = "auto-check-" + re.sub(r"\D", "", iso_z())
    host = found["host"]
    if not host or vr.is_local_host(host):
        _check_here(gov, task_id, fm, found, stamp, checks)
        return vr.local_host_label()
    entries = vr.project_validation_roots(gov)
    try:
        access = host_access(gov, host, entries)
    except ScratchRefused as exc:
        raise CheckRefused("host_unreachable", host=host, detail=str(exc)) from exc
    newest = max((e for e in entries if vr.same_host(e["host"], host)), key=lambda e: e["declared_at"])
    _check_there(gov, task_id, fm, found, stamp, checks, access, str(newest["base"]))
    return str(access["host"])


def _derive_audit(gov: Path, task_id: str, card: Path, fm: dict[str, Any], return_id: str) -> None:
    """The audit card the gate would have derived at the return. If this fails, the next step dispatches the audit itself."""
    from tools.aipos_cli.board_adapter import derive_audit_after_return

    try:
        derive_audit_after_return(gov, task_id, card, fm, str(card.relative_to(gov)), str(fm.get("return_record_ref") or return_id))
    except Exception as exc:
        print(f"AIPOS-F336: audit card of {task_id} not derived here: {type(exc).__name__}: {exc}", file=sys.stderr)


def run_auto_check(governance_root: Path, task_id: str, actor: str) -> dict[str, Any]:
    """Judge again, run the card's commands on the returned commit and record the outcome. Never raises for a check that did not
    pass: the record then says `audit` and the next step dispatches the independent audit."""
    from tools.aipos_cli.next_resolver import _find_task_in_queue, _read_frontmatter, _read_task_records

    gov = Path(governance_root)
    path, _queue = _find_task_in_queue(gov, task_id)
    fm = _read_frontmatter(path) if path else {}
    return_id = _undecided_return(_read_task_records(gov, task_id)) if path else ""
    if not return_id:
        return {"ok": False, "task_id": task_id, "message": tier_text("result_not_due", task_id=task_id)}
    earlier = _latest_for_return(gov, task_id, return_id)
    if earlier:
        return {"ok": True, "task_id": task_id, "outcome": earlier["outcome"], "record": earlier,
                "message": tier_text("result_already", task_id=task_id, result=earlier["reason"])}
    checks: list[dict[str, Any]] = []
    found: dict[str, Any] = {"tier": risk_tier_order()[1]}
    outcome, code, values, host = AUDIT, "error", {}, ""
    try:
        found = assess(gov, task_id, fm, return_id)
        if found["code"]:
            raise CheckRefused(found["code"], **found["values"])
        host = _run_checks(gov, task_id, fm, found, checks)
        outcome, code, values = MERGE, "checks_passed", {"count": len(checks)}
    except CheckRefused as exc:
        code, values = exc.code, exc.values
    except Exception as exc:  # the check itself broke: recorded, then audited like any other card
        values = {"detail": f"{type(exc).__name__}: {exc}"[:300]}
    record = _record_check(gov, task_id, actor, return_id, found, outcome, code, values, checks, host)
    if outcome == AUDIT:
        _derive_audit(gov, task_id, path, fm, return_id)
    message = (tier_text("result_merge", task_id=task_id, statement=record["basis"], why=record["reason"]) if outcome == MERGE
               else tier_text("result_audit", task_id=task_id, why=record["reason"]))
    return {"ok": True, "task_id": task_id, "outcome": outcome, "record": record, "message": message}


# ---------------------------------------------------------------------------
# Spot check after the merge
# ---------------------------------------------------------------------------

def draw_value(nonce: str, task_id: str, merge_commit: str) -> int:
    """0-99, recomputable by anyone from the record."""
    return int(hashlib.sha256(f"{nonce}|{task_id}|{merge_commit}".encode()).hexdigest()[:8], 16) % 100


def spot_check_due(governance_root: Path, task_id: str) -> bool:
    """Closed on automatic checks and not drawn yet."""
    gov = Path(governance_root)
    return bool(merged_on_auto_check(gov, task_id)) and not _records(gov, DRAWS, task_id)


def draw_spot_check(governance_root: Path, task_id: str, actor: str) -> dict[str, Any]:
    """Draw once per merged card (the nonce exists only from now on); selected = dispatch a supplementary audit."""
    from tools.aipos_cli.finalization_record import existing_finalization_records
    from tools.aipos_cli.next_resolver import _read_frontmatter

    gov = Path(governance_root)
    if not spot_check_due(gov, task_id):
        return {"ok": False, "task_id": task_id, "message": tier_text("result_not_due", task_id=task_id)}
    merge_commit = str(_read_frontmatter(existing_finalization_records(gov, task_id)[0]).get("merge_commit") or "")
    percent, nonce = int(_declaration("spot_check")["percent"]), secrets.token_hex(16)
    value = draw_value(nonce, task_id, merge_commit)
    record = _write_record(gov, DRAWS, task_id, actor, {
        "auto_check_ref": merged_on_auto_check(gov, task_id), "merge_commit": merge_commit, "nonce": nonce, "percent": percent,
        "value": value, "selected": value < percent}, tier_text("spot_title"))
    out = {"ok": True, "task_id": task_id, "selected": record["selected"], "record": record}
    if not record["selected"]:
        return {**out, "message": tier_text("spot_skipped", task_id=task_id, value=value, percent=percent)}
    from tools.aipos_cli.board_adapter import audit_dispatch_task

    try:
        sent = audit_dispatch_task(source_task_id=task_id, actor=actor, dispatch_reason=tier_text("spot_reason"), dry_run=False,
                                   repo_root=gov, supplementary=True)
        problem = "" if sent.get("verdict") != Verdict.BLOCK else str(sent.get("message") or sent.get("blockers") or sent.get("verdict"))
    except Exception as exc:  # the card is already merged: report and leave the retry command, never stop the project
        sent, problem = {}, f"{type(exc).__name__}: {exc}"
    if problem:
        return {**out, "message": undispatched_line(gov, task_id, problem)}
    return {**out, "message": tier_text("spot_selected", task_id=task_id, value=value, percent=percent,
                                        audit_task_id=_supplementary_cards(gov, task_id)[-1])}


def _supplementary_cards(gov: Path, task_id: str) -> list[str]:
    from tools.aipos_cli.audit_derivation import supplementary_audit_cards

    return [str(c["audit_task_id"]) for c in supplementary_audit_cards(gov, task_id)]


def undispatched_line(governance_root: Path, task_id: str, detail: str = "") -> str:
    """Selected but no supplementary audit card: one line with the retry command ("" = nothing to say)."""
    gov = Path(governance_root)
    draws = _records(gov, DRAWS, task_id)
    if not draws or not draws[0].get("selected") or _supplementary_cards(gov, task_id):
        return ""
    return tier_text("spot_undispatched", task_id=task_id, detail=detail or "-", command=_audit_afterwards_command(gov, task_id))


def _audit_afterwards_command(gov: Path, task_id: str) -> str:
    from tools.aipos_cli.next_resolver import _driver_actor
    from tools.aipos_cli.workspace_config import lybra_command_prefix

    return (f"{lybra_command_prefix(gov)} audit dispatch --supplementary --task-id {shlex.quote(task_id)} "
            f"--actor {shlex.quote(_driver_actor(gov) or '<advisor>')} --reason {shlex.quote(tier_text('spot_reason'))} --confirm")


def needs_audit_line(governance_root: Path, task_id: str) -> str:
    """For an acceptance criterion that itself asks for an independent audit: what this card lacks and how to get it."""
    return tier_text("criterion_needs_audit", statement=tier_text("not_audited"), command=_audit_afterwards_command(Path(governance_root), task_id))


# ---------------------------------------------------------------------------
# A spot check found a defect: audit every low-risk card until enough of them are clean
# ---------------------------------------------------------------------------

def _when(record: dict[str, Any], key: str) -> str:
    from tools.aipos_cli.clock import as_utc, iso_z

    at = as_utc(record.get(key)) if record.get(key) else None
    return iso_z(at) if at else ""


def full_audit_state(governance_root: Path) -> dict[str, Any]:
    """{active, task_id, since, clean, need}, derived from records: the latest supplementary FAIL on a card merged on automatic
    checks starts it; `need` low-risk cards in a row whose audit passes the first time end it."""
    from tools.aipos_cli.next_resolver import _read_frontmatter

    gov = Path(governance_root)
    need = int(_declaration("full_audit")["clean_cards"])
    root = record_dir(gov, CHECKS)
    cards = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    failed: tuple[str, str] = ("", "")
    audited: list[tuple[str, bool]] = []
    for card in cards:
        verdict_dir = record_dir(gov, "audit_verdicts", card)
        verdicts = [_read_frontmatter(p) for p in record_files_with_prefix(verdict_dir, record_file_prefix("audit_verdicts"))]
        verdicts.sort(key=lambda v: _when(v, "verdict_at"))
        own = [str(v.get("verdict")) for v in verdicts if not v.get("supplementary_of")]
        checks = [_read_frontmatter(p) for p in record_files_with_prefix(root / card, record_file_prefix(CHECKS))]
        for v in verdicts:
            if v.get("supplementary_of") and v.get("verdict") == Verdict.FAIL and any(c.get("outcome") == MERGE for c in checks):
                failed = max(failed, (_when(v, "verdict_at"), card))
        if Verdict.FAIL in own or (own and own[-1] in (Verdict.PASS, Verdict.PASS_WITH_NOTES)):
            low = [_when(c, "recorded_at") for c in checks if c.get("outcome") == AUDIT and c.get("tier") == risk_tier_order()[0]]
            if low:
                audited.append((max(low), Verdict.FAIL not in own))
    clean = 0
    for at, ok in sorted(audited):
        if at >= failed[0] and clean < need:  # record times are whole seconds
            clean = clean + 1 if ok else 0
    return {"active": bool(failed[0]) and clean < need, "task_id": failed[1], "since": failed[0], "clean": clean, "need": need}


def full_audit_line(governance_root: Path) -> str:
    state = full_audit_state(Path(governance_root))
    return tier_text("full_audit_on", task_id=state["task_id"], left=state["need"] - state["clean"]) if state["active"] else ""


def after_merge_line(governance_root: Path, task_id: str) -> str:
    """What the advisor should know about a closed card that merged on automatic checks ("" = nothing)."""
    return "; ".join(x for x in (undispatched_line(governance_root, task_id), full_audit_line(governance_root)) if x)


# ---------------------------------------------------------------------------
# CLI: lybra audit auto-check | spot-check
# ---------------------------------------------------------------------------

def step_command(verb: str, task_id: str, actor: str, governance_root: Path) -> str:
    return (f"lybra audit {verb} --task-id {shlex.quote(task_id)} --actor {shlex.quote(actor)} "
            f"--workspace-root {shlex.quote(str(governance_root))}")


def run_cli(args: Any) -> int:
    from tools.aipos_cli.aipos_cli import _cli_language, _find_repo_root_for_args
    from tools.aipos_cli.risk_tier import risk_tier_exit_code

    if _cli_language(args, f"lybra audit {args.audit_command}") is None:
        return risk_tier_exit_code("usage")
    run = run_auto_check if args.audit_command == "auto-check" else draw_spot_check
    result = run(Path(_find_repo_root_for_args(args)), args.task_id, args.actor)
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result["message"])
    return risk_tier_exit_code("ok" if result["ok"] else "rejected")
