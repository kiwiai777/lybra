"""AIPOS-F332 — 验证运行的收口: 随卡自动收口(结案 / 撤回 / 撤换)与存量批量收口(`lybra project validation-root run-finish --batch`)。

一句话: 卡已进终态、run 目录没有进程在用、没有未删除的模拟器, 三样都确认了才把登记改成已收口; 任何一样不成立或问不出 = 保持未收口并说明原因。
收口只改 project.json 的登记, 不删任何文件(目录能不能删仍由 scratch_lifecycle 判)。

判定唯一实现 = judge(自动与批量、预演与确认同用)。其余全部复用: 声明读写 / 模拟器证据 = validation_root(finish_runs 是一次写多条的唯一入口);
队列卡状态 / 到达主机 / 跨机执行 = scratch_lifecycle(_cards / host_access / _run_op); 进程占用 = validation_root_helper.scratch_usage。
时限 = config.schema validation_roots.run_finish; 文案 = verbs.schema lybra_project_validation_root.texts。
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import shlex
import time
from collections import Counter
from pathlib import Path
from typing import Any

from tools.aipos_cli import scratch_lifecycle as sl
from tools.aipos_cli import validation_root as vr
from tools.aipos_cli import validation_root_helper as helper

VERB = "lybra_project_validation_root"
EVENT_TYPE = "validation_run_finish"
LANDING_COMMAND = "validation_run_autofinish"
_TOKEN_PREFIX = "vf1"
_KEY_BYTES = 6


class FinishRefused(ValueError):
    """拒绝(零写入); code ∈ verbs.schema lybra_project_validation_root.texts.*.refusals。"""

    def __init__(self, code: str, **values: Any) -> None:
        super().__init__(text(f"refusals.{code}", **values))
        self.code = code


def text(key: str, /, **values: Any) -> str:
    return sl.text(key, verb=VERB, **values)


def declaration() -> dict[str, Any]:
    """config.schema project_json.validation_roots.run_finish 唯一读取口(三个时限, 正整数秒)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    schema = ((load_schema("config", code_repo_schema_root()).get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}
    decl = (schema.get("validation_roots") or {}).get("run_finish")
    keys = ("auto_seconds", "lock_seconds", "batch_host_seconds")
    if not isinstance(decl, dict) or any(not isinstance(decl.get(k), int) or isinstance(decl[k], bool) or decl[k] < 1 for k in keys):
        raise SchemaLoadError(f"config.schema.json configuration_sources.project_json.schema.validation_roots.run_finish 须为 {list(keys)} 各一个正整数")
    return decl


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------

def _rows(entries: list[dict[str, Any]], *, finished: bool = False) -> list[dict[str, Any]]:
    """未收口的 run(finished = 连已收口的一起), 每条一行。"""
    return [{"entry": entry, "run": run, "name": f"{entry['id']}/{run['run_id']}", "task_id": entry["task_id"], "host": entry["host"],
             "key": _key(entry, run), "state": None, "reason": None, "evidence": None}
            for entry in entries for run in entry["runs"] if finished or not run["finished_at"]]


def _key(entry: dict[str, Any], run: dict[str, Any]) -> str:
    """一条 run 的短键(收口前后不变; 主机 / 目录 / 候选 / 模拟器绑定有变 = 另一个键)。"""
    body = json.dumps([entry[k] for k in ("id", "host", "host_fingerprint", "base", "task_id")]
                      + [run["run_id"], run["candidate"], run["started_at"], (run.get("simulator") or {}).get("udid")])
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:_KEY_BYTES * 2]


def judge(governance_root: Path, rows: list[dict[str, Any]], *, entries: list[dict[str, Any]], cards: dict[str, Any], seconds: float,
          total: bool, unknown_allowed: bool = False) -> None:
    """逐条判能不能收口(只读), 写 row 的 state(卡状态)/ reason((原因码, 参数) | None = 可收口)/ evidence。
    先看卡与模拟器证据, 只为仍可能收口的去问主机。seconds = 每台主机最多几秒; total = 改为全部主机合计。
    unknown_allowed = 已逐项点名并附 Owner 依据, 队列中查不到卡不拦(其余条件照判)。"""
    for row in rows:
        row["state"], row["reason"] = _card_reason(cards, row["task_id"])
        if unknown_allowed and row["reason"] and row["reason"][0] == "card_unknown":
            row["reason"] = None
        if row["reason"] is None and row["run"].get("simulator"):
            row["evidence"] = _simulator_evidence(governance_root, row["entry"], row["run"])
            if row["evidence"] is None:
                row["reason"] = ("simulator", {"name": row["run"]["simulator"]["name"]})
    by_host: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["reason"] is None:
            by_host.setdefault(row["host"].lower(), []).append(row)
    hosts = sorted(by_host.values(), key=lambda group: not vr.is_local_host(group[0]["host"]))  # 本机最快最稳, 先问
    deadline = time.monotonic() + seconds
    for index, group in enumerate(hosts):
        share = (deadline - time.monotonic()) / (len(hosts) - index) if total else seconds
        _ask_host(governance_root, group, entries, share)


def _card_reason(cards: dict[str, Any], task_id: str) -> tuple[str | None, tuple[str, dict[str, Any]] | None]:
    found = cards["by_id"].get(task_id.lower()) or []
    state = found[0]["state"] if len(found) == 1 else None
    broken = cards["broken"].get(task_id.lower())
    if broken or (not found and cards["unreadable"]):  # 读不出的那张可能正是它
        return state, ("card_unreadable", {"task_id": task_id, "paths": broken or ", ".join(cards["unreadable"][:5])})
    if len(found) != 1:
        return state, ("card_ambiguous" if found else "card_unknown", {"task_id": task_id})
    if state not in cards["terminal"]:
        return state, ("in_flight", {"task_id": found[0]["task_id"], "state": state})
    return state, None


def _simulator_evidence(governance_root: Path, entry: dict[str, Any], run: dict[str, Any]) -> str | None:
    """已在治理根所在机、且按现行规则(validation_root.sim_evidence_check)核对通过的模拟器删除证据路径; 没有 = None。
    只看两处产品自己知道的位置: 本机 run 目录, 已取回并核对过的远端证据副本。"""
    rel = str(vr.ios_simulator_declaration()["evidence_file"])
    copy = vr.run_evidence_copy_dir(governance_root, entry, run["run_id"])
    places = [Path(vr.run_directory(entry, run["run_id"])) / rel] if vr.is_local_host(entry["host"]) else []
    if copy.is_dir():
        checked = vr.evidence_copy_check(governance_root, entry, run, copy)
        places += [checked["files_root"] / rel] if checked["ok"] else []
    for place in places:
        if place.is_file() and vr.sim_evidence_check(entry, run, str(place), expect_udid=run["simulator"]["udid"])["ok"]:
            return str(place)
    return None


def _ask_host(governance_root: Path, group: list[dict[str, Any]], entries: list[dict[str, Any]], seconds: float) -> None:
    """问一台主机: 这些 run 目录有没有进程在用。指纹不符 / 连不上 / 看不到进程 / 到时限 = 写明原因, 不收口。"""
    host = group[0]["host"]

    def fail(rows: list[dict[str, Any]], code: str, **values: Any) -> None:
        for row in rows:
            row["reason"] = (code, {"host": host, **values})

    if seconds <= 0:
        return fail(group, "no_time")
    try:
        access = sl.host_access(governance_root, host, entries)
        fingerprint = helper.host_fingerprint() if access["local"] else access["fingerprint"]
        fail([r for r in group if r["entry"]["host_fingerprint"] != fingerprint], "fingerprint_differs")
        rows = [r for r in group if r["reason"] is None]
        if not rows:
            return None
        paths = {r["key"]: vr.run_directory(r["entry"], r["run"]["run_id"]) for r in rows}
        used = sl._run_op(access, "usage", {"roots": sorted({r["entry"]["base"] for r in rows}), "paths": sorted(set(paths.values())), "seconds": seconds},
                          grace=0)
    except (sl.ScratchRefused, helper.HostIdentityError) as exc:
        return fail([r for r in group if r["reason"] is None], "host_unreachable", error=str(exc))
    if not used["processes_visible"]:
        return fail(rows, "processes_hidden")
    for row in rows:
        pids = used["pids"][paths[row["key"]]]
        if pids:
            row["reason"] = ("in_use", {"pids": ", ".join(map(str, pids[:5]))})
    return None


def reason_text(row: dict[str, Any]) -> str:
    code, values = row["reason"]
    return text(f"reasons.{code}", **values)


def _write(governance_root: Path, rows: list[dict[str, Any]], *, actor: str, basis: dict[str, Any], dry_run: bool) -> dict[str, Any]:
    """经 validation_root.finish_runs 一次写入; 锁内发现有变而跳过的行补上原因。返回其结果(finished / skipped 换成行)。"""
    outcome = vr.finish_runs(governance_root, rows, actor=actor, basis=basis, dry_run=dry_run, lock_seconds=float(declaration()["lock_seconds"]))
    for row, now, error in outcome["skipped"]:
        row["reason"] = ("evidence_rejected", {"error": error}) if error else _changed(now)
    return {**outcome, "skipped": [row for row, _now, _error in outcome["skipped"]]}


def _changed(run: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    if run and run["finished_at"]:
        return "already_finished", {"by": run["finished_by"], "at": run["finished_at"]}
    return "changed", {}


# ---------------------------------------------------------------------------
# 件① 随卡自动收口
# ---------------------------------------------------------------------------

def auto_finish(governance_root: str | Path, task_id: str, *, trigger: str, actor: str) -> dict[str, Any]:
    """卡进终态后收口它和它审计轮的验证运行(worktree_cleanup.cleanup_after 调用, 先于临时目录自动清理)。绝不抛、有时限; 没有未收口的运行 = 不出声不写。
    不碰别的卡的运行。写出的 project.json 与记录当场提交(不推送, 随该卡随后的落账推送)。
    返回 {line, finished: [声明/run], kept: [{run, code, reason}], record, landing, error}。"""
    out: dict[str, Any] = {"line": "", "finished": [], "kept": [], "record": None, "landing": None, "error": None}
    lines: list[str] = []
    try:
        gov = Path(governance_root).expanduser().resolve()
        entries = vr.project_validation_roots(gov)
        rows = _rows(entries)
        kinds = vr.card_kinds() if rows else {}
        rows = [r for r in rows if r["task_id"].lower() == task_id.lower() or kinds[r["entry"]["role_class"]] == "audit_card"]
        if not rows:
            return out
        cards = sl._cards(gov)
        rows = [r for r in rows if r["task_id"].lower() == task_id.lower() or _reviewed_id(cards, r["task_id"]) == task_id.lower()]
        if not rows:
            return out
        from tools.aipos_cli.worktree_cleanup import cleanup_declaration

        if trigger not in cleanup_declaration()["triggers"]:
            raise ValueError(f"trigger = {trigger!r}")
        judge(gov, rows, entries=entries, cards=cards, seconds=float(declaration()["auto_seconds"]), total=True)
        ready = [r for r in rows if r["reason"] is None]
        if ready:
            done = _write(gov, ready, actor=actor or "-", dry_run=False,
                          basis={"mode": "auto", "trigger": trigger, "task_id": task_id, "owner_ref": None})
            out["finished"] = [r["name"] for r in done["finished"]] if done["written"] else []
        out["kept"] = [{"run": r["name"], "code": r["reason"][0], "reason": reason_text(r)} for r in rows if r["reason"]]
        if out["finished"]:
            lines.append(text("auto.finished", count=len(out["finished"]), runs=", ".join(out["finished"])))
        lines += [text("auto.kept", **{k: item[k] for k in ("run", "reason")}) for item in out["kept"]]
        try:
            out["record"] = _write_record(gov, task_id, out, trigger=trigger, actor=actor or "-")
        finally:  # 记录写不成也要把已改的登记落账
            written = ([_project_json(gov)] if out["finished"] else []) + ([out["record"]] if out["record"] else [])
            if written:
                from tools.aipos_cli.board_adapter import land_after_write, landing_view

                landing = land_after_write(gov, written, actor=actor or "-", command=LANDING_COMMAND, push=False, task_id=task_id, trigger=trigger)
                out["landing"] = landing_view(landing)
                if not landing["landed"]:
                    lines.append(landing["line"])
    except Exception as exc:  # noqa: BLE001 - 结案路径: 任何失败都只出声, 绝不影响结案
        out["error"] = f"{type(exc).__name__}: {exc}"
        lines.append(sl._line_or_error("auto.failed", out["error"], verb=VERB))
    out["line"] = "\n".join(lines)
    return out


def _project_json(governance_root: Path) -> Path:
    from tools.aipos_cli.workspace_config import project_json_path

    return project_json_path(governance_root)


def _reviewed_id(cards: dict[str, Any], task_id: str) -> str:
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id

    found = cards["by_id"].get(task_id.lower()) or []
    return audit_card_reviewed_id(task_id, found[0]["fm"] if len(found) == 1 else None).lower()


def _write_record(governance_root: Path, task_id: str, out: dict[str, Any], *, trigger: str, actor: str) -> str:
    """收口结果落 records/events/<触发卡>/(只写声明与 run 的编号加原因类别; 不写目录路径——原因原文里可能有——
    写了会被当成「治理文档引用了该目录」而永远不能清)。"""
    from tools.aipos_cli.clock import file_slug, iso_z
    from tools.aipos_cli.record_writer import render_markdown, write_records_atomic
    from tools.schema_constants import RecordType

    at = iso_z()
    record_id = f"{EVENT_TYPE}_{task_id}_{file_slug('compact', at)}"
    metadata = {"record_type": RecordType.TASK_PROGRESS_EVENT, "event_type": EVENT_TYPE, "task_id": task_id, "actor": actor, "timestamp": at,
                "trigger": trigger, "finished": out["finished"], "kept": [f"{k['run']} ({k['code']})" for k in out["kept"]]}
    lines = [text("auto.finished", count=len(out["finished"]), runs=", ".join(out["finished"]))] if out["finished"] else []
    lines += [text("auto.kept", run=k["run"], reason=text(f"labels.{k['code']}")) for k in out["kept"]]
    body = "\n".join([f"# {text('record_title', task_id=task_id)}", "", *(f"- {line}" for line in lines), ""])
    return str(write_records_atomic(governance_root, [("event", record_id, render_markdown(metadata, body, list(metadata)), task_id)])["paths"][0])


# ---------------------------------------------------------------------------
# 件② 存量批量收口: 预演 → 摘要 → 确认
# ---------------------------------------------------------------------------

def _scope(entries: list[dict[str, Any]], hosts: list[str], tasks: list[str], *, finished: bool = False) -> tuple[list[dict[str, Any]], Counter]:
    """按主机 / 卡(可写通配, 不分大小写)筛出范围内的行; 另给范围外未收口的次数(按主机)。"""
    inside, outside = [], Counter()
    for row in _rows(entries, finished=finished):
        if ((not hosts or any(vr.same_host(row["host"], h) for h in hosts))
                and (not tasks or any(fnmatch.fnmatchcase(row["task_id"].lower(), t.lower()) for t in tasks))):
            inside.append(row)
        elif not row["run"]["finished_at"]:
            outside[row["host"]] += 1
    return inside, outside


def _token(governance_root: Path, body: str, options: dict[str, Any]) -> str:
    context = json.dumps([str(governance_root), {k: sorted(v) if isinstance(v, list) else v or "" for k, v in options.items()}, body], sort_keys=True)
    return f"{_TOKEN_PREFIX}.{hashlib.sha256(context.encode('utf-8')).hexdigest()[:16]}.{body}"


def plan(governance_root: str | Path, *, hosts: list[str], tasks: list[str], picks: list[str], owner_ref: str | None, actor: str) -> dict[str, Any]:
    """预演(零写入)。返回 {items, outside, digest}。picks = 只收这几条; 查不到卡的只能这样收, 且须 Owner 依据。"""
    gov = Path(governance_root).expanduser().resolve()
    entries = vr.project_validation_roots(gov)
    if owner_ref and not picks:
        raise FinishRefused("owner_ref_needs_pick")
    basis = vr._single_line(owner_ref, "--owner-ref") if owner_ref else None
    rows, outside = _scope(entries, hosts, tasks)
    if picks:
        by_name = {r["name"]: r for r in rows}
        missing = next((p for p in picks if p not in by_name), None)
        if missing is not None:
            raise FinishRefused("pick_not_found", pick=missing)
        rows = [by_name[p] for p in dict.fromkeys(picks)]
    judge(gov, rows, entries=entries, cards=sl._cards(gov), seconds=float(declaration()["batch_host_seconds"]), total=False, unknown_allowed=bool(basis))
    for row in rows if picks else []:
        if row["reason"]:
            code = "owner_ref_required" if row["reason"][0] == "card_unknown" else "pick_protected"
            raise FinishRefused(code, pick=row["name"], task_id=row["task_id"], reason=reason_text(row))
    ready = [r for r in rows if r["reason"] is None]
    if ready:  # 与确认同一写入函数走一遍预检(不写盘)
        _write(gov, ready, actor=actor, basis=_batch_basis(basis), dry_run=True)
        ready = [r for r in ready if r["reason"] is None]
    options = {"hosts": hosts, "tasks": tasks, "picks": picks, "owner_ref": basis}
    body = base64.urlsafe_b64encode(b"".join(bytes.fromhex(r["key"]) for r in ready)).decode("ascii")
    return {"items": rows, "outside": outside, "digest": _token(gov, body, options) if ready else None}


def _batch_basis(owner_ref: str | None) -> dict[str, Any]:
    return {"mode": "batch", "trigger": None, "task_id": None, "owner_ref": owner_ref}


def execute(governance_root: str | Path, *, digest: str, hosts: list[str], tasks: list[str], picks: list[str], owner_ref: str | None,
            actor: str) -> dict[str, Any]:
    """按预演摘要逐条重判后一次写入。摘要不符 = 拒(零写入); 单条有变 = 只跳过该条。返回 {written, changed, finished: [行], skipped: [行], project_json}。"""
    gov = Path(governance_root).expanduser().resolve()
    basis = vr._single_line(owner_ref, "--owner-ref") if owner_ref else None
    body = str(digest or "").strip().rpartition(".")[2]
    if not digest:
        raise FinishRefused("digest_required")
    if str(digest).strip() != _token(gov, body, {"hosts": hosts, "tasks": tasks, "picks": picks, "owner_ref": basis}):
        raise FinishRefused("digest_mismatch")
    raw = base64.urlsafe_b64decode(body)
    wanted = [raw[i:i + _KEY_BYTES].hex() for i in range(0, len(raw), _KEY_BYTES)]
    entries = vr.project_validation_roots(gov)
    known = {r["key"]: r for r in _rows(entries, finished=True)}
    rows, skipped = [], []
    for key in wanted:
        row = known.get(key)
        if row is None:
            skipped.append({"name": f"#{key}", "reason": ("changed", {})})
        elif row["run"]["finished_at"]:
            skipped.append({**row, "reason": _changed(row["run"])})
        else:
            rows.append(row)
    judge(gov, rows, entries=entries, cards=sl._cards(gov), seconds=float(declaration()["batch_host_seconds"]), total=False,
          unknown_allowed=bool(basis and picks))
    skipped += [r for r in rows if r["reason"]]
    ready = [r for r in rows if r["reason"] is None]
    out = {"dry_run": False, "changed": False, "written": False, "project_json": str(_project_json(gov)), "finished": [], "skipped": skipped}
    if ready:
        done = _write(gov, ready, actor=actor, basis=_batch_basis(basis), dry_run=False)
        out.update({k: done[k] for k in ("changed", "written", "project_json", "finished")}, skipped=skipped + done["skipped"])
    return out


# ---------------------------------------------------------------------------
# 命令薄壳
# ---------------------------------------------------------------------------

def view(row: dict[str, Any]) -> dict[str, Any]:
    """JSON 视图。"""
    out = {"run": row["name"], "finishable": row["reason"] is None, "reason_code": row["reason"][0] if row["reason"] else None,
           "reason": reason_text(row) if row["reason"] else None}
    if "entry" in row:
        out.update(task_id=row["task_id"], card_state=row["state"], host=row["host"], instance=row["entry"]["instance"], started_at=row["run"]["started_at"])
    return out


def render_plan(outcome: dict[str, Any], command: str) -> list[str]:
    """先一屏结论(多少次、可收口几次、不可收口按原因几次), 再按卡逐条, 末行确认命令。"""
    ready = [r for r in outcome["items"] if r["reason"] is None]
    kept = [r for r in outcome["items"] if r["reason"]]
    lines = [text("batch.preview_title", total=len(outcome["items"]), ready=len(ready), kept=len(kept))]
    lines += [text("batch.reason_count", label=text(f"labels.{code}"), count=count) for code, count in Counter(r["reason"][0] for r in kept).most_common()]
    if outcome["outside"]:
        lines.append(text("batch.outside", count=sum(outcome["outside"].values()),
                          hosts=", ".join(f"{h} {n}" for h, n in sorted(outcome["outside"].items()))))
    lines.append(text("batch.scope_note"))
    for title, rows in (("group_ready", ready), ("group_kept", kept)):
        if not rows:
            continue
        lines += ["", text(f"batch.{title}")]
        by_card: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_card.setdefault(row["task_id"], []).append(row)
        for task_id, mine in sorted(by_card.items()):
            lines.append(text("batch.card_line", task_id=task_id, state=mine[0]["state"] or "-", count=len(mine)))
            for row in mine:
                values = {"run": row["name"], "host": row["host"], "started": row["run"]["started_at"][:10]}
                lines.append(text("batch.run_kept", reason=reason_text(row), **values) if row["reason"] else text("batch.run_line", **values))
    return lines + ["", text("batch.confirm", command=command) if outcome["digest"] else text("batch.nothing")]


def run_batch_cli(args: Any, target: dict[str, Any]) -> dict[str, Any]:
    """`run-finish --batch`: 给两阶段输出包装的参数 {outcome, extra, details}(落账与出声由 aipos_cli 薄壳做, 一批一次)。拒 = FinishRefused 等。"""
    root = Path(target["project_root"])
    options = {"hosts": list(args.host or []), "tasks": list(args.task_id or []), "picks": list(args.pick or []), "owner_ref": args.owner_ref,
               "actor": args.actor}
    if args.confirm:
        done = execute(root, digest=args.digest, **options)
        details = [text("batch.done_title", count=len(done["finished"]), skipped=len(done["skipped"]))]
        details += [text("batch.skipped_line", run=r["name"], reason=reason_text(r)).strip() for r in done["skipped"]]
        return {"outcome": {**{k: done[k] for k in ("dry_run", "changed", "written", "project_json")}, "diff": ""}, "details": details,
                "extra": {"finished": [view(r) for r in done["finished"]], "skipped": [view(r) for r in done["skipped"]]}}
    outcome = plan(root, **options)
    named = [("--host", options["hosts"]), ("--task-id", options["tasks"]), ("--pick", options["picks"]), ("--owner-ref", [args.owner_ref] if args.owner_ref else [])]
    command = " ".join(["lybra project validation-root run-finish --batch --workspace-root", shlex.quote(str(root)),
                        *(f"{flag} {shlex.quote(v)}" for flag, values in named for v in values),
                        "--actor", shlex.quote(str(args.actor)), "--confirm --digest", str(outcome["digest"])])
    ready = sum(r["reason"] is None for r in outcome["items"])
    return {"outcome": {"dry_run": True, "changed": bool(ready), "written": False, "project_json": str(_project_json(root)), "diff": ""},
            "details": render_plan(outcome, command),
            "extra": {"total": len(outcome["items"]), "finishable": ready, "outside": dict(outcome["outside"]), "digest": outcome["digest"],
                      "reasons": dict(Counter(r["reason"][0] for r in outcome["items"] if r["reason"])), "items": [view(r) for r in outcome["items"]]}}


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
