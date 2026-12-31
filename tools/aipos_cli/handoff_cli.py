"""AIPOS-F353 — `lybra handoff` 命令行与入口显示(`next` / `brief` / `overview` 开头的未处理交接)。

- 项目入口: 发给本项目的未处理交接 + 本项目递出去还没处理的 + 正被接手的卡。总顾问所在项目另汇总全部已注册项目发给总顾问的。
- 每条直接给齐能照做的内容(问题 / 已试 / 原话与出处 / 证据 / 正文与附件路径 / 希望做什么)和答复、签收、接手命令。
- 记录读写唯一实现 handoff, 接手判定唯一实现 handoff_takeover; 文案唯一读取口 handoff.text。
"""
from __future__ import annotations

import argparse
import contextvars
import json
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from tools.aipos_cli.handoff import (HandoffError, _find_handoff, _handoff_declaration, _handoffs_root, _list_single_task, ack_handoff,
                                     command, registered_projects, land, list_handoffs, material_dir, project_name, read_material_bundle,
                                     read_material_files, text, valid_kinds, write_handoff)
from tools.aipos_cli.handoff_takeover import GIVEBACK, TAKEOVER, give_back, is_master, take_over, takeovers

MASTER_ROLE, PROJECT_ROLE = "lybra-advisor", "project-advisor"

# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------


def add_parsers(subparsers: Any) -> None:
    """`lybra handoff` 全部子命令的参数(声明 verbs.schema lybra_handoff.subcommands)。"""
    root = subparsers.add_parser("handoff", help="Hand work between advisors: write / reply / list / ack / takeover / giveback. "
                                 "Open handoffs show up at the top of `lybra next`, `lybra brief` and `lybra overview`")
    commands = root.add_subparsers(dest="handoff_command")

    def sub(name: str, help_text: str, *, writes: bool = True) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=help_text, description=help_text)
        parser.add_argument("--workspace-root", help="Governance root (default: auto-detect)")
        parser.add_argument("--json", action="store_true", help="Output JSON")
        parser.add_argument("--lang", dest="global_lang", default=argparse.SUPPRESS, choices=["zh", "en"], help="Output language")
        if writes:
            parser.add_argument("--dry-run", action="store_true", default=True, help="Preview without writing (default)")
            parser.add_argument("--confirm", action="store_true", help="Write it")
        return parser

    def content(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--from-actor", help="Your advisor instance (default: this project's only enrolled advisor)")
        parser.add_argument("--summary", required=True, help="The question or the answer, in one line")
        parser.add_argument("--next-action", help="What you want the other side to do")
        parser.add_argument("--quote", action="append", default=[], help="Exact words of the Owner or a requirement (repeatable, not a paraphrase)")
        parser.add_argument("--quote-source", action="append", default=[], help="Where that quote comes from (one per --quote)")
        parser.add_argument("--evidence", help="Where the evidence is: plain text or a JSON object")
        parser.add_argument("--body-file", help="Long text; copied into the standard handoff directory (with --bundle: its name inside the tar)")
        files = parser.add_mutually_exclusive_group()
        files.add_argument("--attach", action="append", default=[], metavar="FILE", help="Attachment; copied into the same directory (repeatable)")
        files.add_argument("--bundle", choices=["-"], help="Read body and attachments as a tar stream from stdin, for writing from another "
                           "machine: tar -cf - body.md log.txt | ssh <host> 'lybra handoff write --bundle - --body-file body.md ...'")

    write = sub("write", "Write a handoff (only --summary is required; default: a project-level question to the master advisor)")
    write.add_argument("--task-id", help="Card it is about (omit for a project-level question)")
    write.add_argument("--kind", help="One of: " + " / ".join(k for k in valid_kinds() if k not in _handoff_declaration()["command_only_kinds"]))
    write.add_argument("--to-role", help=f"{PROJECT_ROLE} / {MASTER_ROLE} / owner (default: {MASTER_ROLE}, or {PROJECT_ROLE} with --to-project)")
    write.add_argument("--to-project", help="Deliver to this registered project")
    write.add_argument("--to-instance", help="Address one advisor instance")
    write.add_argument("--tried", help="What has been tried already")
    content(write)

    reply = sub("reply", "Answer a handoff: the answer goes back to the asking project and the original is acknowledged")
    reply.add_argument("--handoff-id", required=True, help="Handoff to answer (found in any registered project)")
    content(reply)

    listing = sub("list", "List handoff records", writes=False)
    listing.add_argument("--task-id", help="Filter by task ID")
    listing.add_argument("--to-role", help="Filter by target role")
    listing.add_argument("--pending-only", action="store_true", help="Only show unacknowledged handoffs")
    listing.add_argument("--home-root", help="Cross-project aggregation root")

    ack = sub("ack", "Acknowledge a handoff without answering")
    ack.add_argument("--handoff-id", required=True, help="Handoff ID to acknowledge (found in any registered project)")
    ack.add_argument("--actor", required=True, help="Acknowledging actor")
    ack.add_argument("--note", help="Optional note")

    for name, help_text in (("takeover", "Take over a card of this project under a valid Owner delegation (master advisor only)"),
                            ("giveback", "Give a taken-over card back to its advisor")):
        parser = sub(name, help_text)
        parser.add_argument("--task-id", required=True, help="Task ID")
        parser.add_argument("--actor", help="Your advisor instance (default: this project's only enrolled advisor)")
        parser.add_argument("--reason", help="Why (kept in the record)")


def run(args: Any, governance_root: Path, lang: str) -> int:
    """`lybra handoff` 分派。拒 = stderr 一行 `<码>: <说明>`, 退出码 1, 零写入。"""
    commands = {"write": _write, "reply": _reply, "list": _list, "ack": _ack, "takeover": _takeover, "giveback": _giveback}
    handler = commands.get(getattr(args, "handoff_command", None) or "")
    if handler is None:
        print("usage: lybra handoff {" + ",".join(commands) + "} --help", file=sys.stderr)
        return 1
    try:
        result, lines = handler(args, Path(governance_root), _printer(lang))
    except HandoffError as exc:
        print(f"Error: {exc.localized(lang)}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False) if args.json else "\n".join(lines))
    return 0


def _printer(lang: str | None) -> Callable[..., str]:
    from tools.aipos_cli.i18n import pick

    return lambda key, **values: pick(text(key, **values), lang)


def _actor(governance_root: Path, given: str | None) -> str:
    names = _viewers(governance_root, given)
    if len(names) != 1 or "<" in names[0]:  # 没替换的占位不当作实例名
        raise HandoffError("HANDOFF_INVALID", text("error_actor_unknown", candidates=", ".join(_viewers(governance_root, None)) or "-"))
    return names[0]


def _viewers(root: Path, given: str | None) -> list[str]:
    """看这个入口的顾问实例: 显式给出的一个, 或本项目已接入的全部顾问(项目顾问 + 本项目的总顾问)。恰一个 = 认定是他。"""
    from tools.aipos_cli.advisor_updates_cli import resolve_viewer
    from tools.aipos_cli.enrollment import enrolled_instances

    if given:
        return [str(given).strip()]
    return resolve_viewer(root)["candidates"] + _own_masters(root, [str(v["instance"]) for v in enrolled_instances(root)])


def _own_masters(root: Path, names: Iterable[str]) -> list[str]:
    """其中属于本项目的总顾问实例。"""
    from tools.aipos_cli.naming_profile import parse_instance_name

    own = project_name(root)
    return sorted(n for n in names if (parse_instance_name(n) or {}).get("project") == own and is_master(root, n))


def _content(args: Any) -> dict[str, Any]:
    """write / reply 共用的内容参数 → write_handoff 参数。"""
    if len(args.quote) != len(args.quote_source):
        raise HandoffError("HANDOFF_INVALID", text("error_quote_source"))
    evidence = None
    if args.evidence:
        evidence = json.loads(args.evidence) if args.evidence.lstrip()[:1] in "{[" else {"note": args.evidence}
    material = read_material_bundle(sys.stdin.buffer, args.body_file) if args.bundle else read_material_files(args.body_file, args.attach)
    return {"summary": args.summary, "next_action": args.next_action, "evidence": evidence, "material": material,
            "quotes": [{"text": q, "source": s} for q, s in zip(args.quote, args.quote_source)]}


def _written_lines(say: Callable[..., str], result: dict[str, Any], landing: dict[str, Any] | None) -> list[str]:
    if result["dry_run"]:
        return [say("write_dry_run"), result["preview"]]
    lines = [f"{say('write_done')}: {result['handoff_id']}", f"  {say('write_path')}: {result['path']}"]
    if result["material"]:
        lines.append("  " + say("write_material", path=result["material"]))
    return lines + ["  " + (str(landing["line"]) if landing else say("write_landing_skipped"))]


def _write(args: Any, root: Path, say: Callable[..., str]) -> tuple[dict[str, Any], list[str]]:
    decl = _handoff_declaration()
    own, target = project_name(root), root
    if args.to_project and args.to_project != own:
        known = registered_projects(root)
        if args.to_project not in known:
            raise HandoffError("HANDOFF_PROJECT_UNKNOWN", text("error_project_unknown", project=args.to_project, known=", ".join(known)))
        target = known[args.to_project]
    role = args.to_role or (PROJECT_ROLE if args.to_project else str(decl["default_to_role"]))
    if args.kind in decl["command_only_kinds"]:
        raise HandoffError("HANDOFF_INVALID", text("error_kind_command_only", kind=args.kind, kinds=", ".join(
            k for k in valid_kinds() if k not in decl["command_only_kinds"])))
    actor = _actor(root, args.from_actor)
    result = write_handoff(target, task_id=args.task_id, kind=args.kind or decl["default_kind_by_role"].get(role, "escalation"),
                           from_actor=actor, to_role=role, to_instance=args.to_instance, tried=args.tried,
                           from_project=own if target != root else None, confirm=args.confirm, **_content(args))
    landing = land(target, result["written"], actor, result["handoff_id"])
    lines = _written_lines(say, result, landing)
    if args.confirm:
        reader = {PROJECT_ROLE: "write_reader_project", MASTER_ROLE: "write_reader_master"}.get(role, "write_reader_owner")
        lines.append("  " + say(reader, project=project_name(target)))
    return {**result, "landing": landing}, lines


def _locate(root: Path, handoff_id: str) -> tuple[Path, dict[str, Any], dict[str, Path]]:
    """按编号找交接: 本项目优先, 其次全部已注册项目。"""
    projects = registered_projects(root)
    for candidate in [root, *projects.values()]:
        record = _find_handoff(candidate, handoff_id)
        if record is not None:
            return candidate, record, projects
    from tools.aipos_cli.i18n import concat

    raise HandoffError("HANDOFF_NOT_FOUND", concat(text("error_not_found"), f": {handoff_id}"))


def _reply(args: Any, root: Path, say: Callable[..., str]) -> tuple[dict[str, Any], list[str]]:
    from tools.aipos_cli.naming_profile import parse_instance_name

    stored, original, projects = _locate(root, args.handoff_id)
    actor = _actor(root, args.from_actor)
    asking = str(original.get("from_project") or "") or project_name(stored)
    target = stored if asking == project_name(stored) else projects.get(asking)
    if target is None:
        raise HandoffError("HANDOFF_PROJECT_UNKNOWN", text("error_project_unknown", project=asking, known=", ".join(projects)))
    mine = str((parse_instance_name(actor) or {}).get("project") or "")
    mine = mine if mine in projects else project_name(root)
    result = write_handoff(target, task_id=original.get("task_id"), kind="reply", from_actor=actor, to_role=PROJECT_ROLE,
                           to_instance=str(original.get("from_actor") or "") or None, from_project=mine if mine != asking else None,
                           in_reply_to=args.handoff_id, confirm=args.confirm, **_content(args))
    ack = ack_handoff(stored, handoff_id=args.handoff_id, actor=actor, note=f"reply: {result['handoff_id']}", confirm=args.confirm)
    if stored == target:
        landings = [land(target, result["written"] + ack.get("written", []), actor, result["handoff_id"])]
    else:
        landings = [land(target, result["written"], actor, result["handoff_id"]), land(stored, ack.get("written", []), actor, args.handoff_id)]
    lines = _written_lines(say, result, landings[0])
    if args.confirm:
        lines += [f"  {say('ack_done')}: {args.handoff_id}", "  " + say("write_reader_project", project=asking)]
    return {**result, "ack": ack, "landing": landings}, lines


def _list(args: Any, root: Path, say: Callable[..., str]) -> tuple[dict[str, Any], list[str]]:
    items = list_handoffs(root, task_id=args.task_id, to_role=args.to_role, pending_only=args.pending_only,
                          home_root=Path(args.home_root) if args.home_root else None)
    lines = [f"{say('list_title')} ({say('list_count', count=len(items))}):"] if items else [say("list_empty")]
    for item in items:
        lines += [f"  - {item.get('handoff_id', '?')}: {item.get('kind', '?')} ({item.get('from_actor', '?')} -> {item.get('to_role', '?')})"
                  + (" [acked]" if item.get("acked") else ""), f"    {item.get('summary', '')}"]
    return {"handoffs": items, "count": len(items)}, lines


def _ack(args: Any, root: Path, say: Callable[..., str]) -> tuple[dict[str, Any], list[str]]:
    stored, _record, _projects = _locate(root, args.handoff_id)
    actor = _actor(root, args.actor)
    result = ack_handoff(stored, handoff_id=args.handoff_id, actor=actor, note=args.note, confirm=args.confirm)
    landing = land(stored, result.get("written", []), actor, args.handoff_id)
    if result.get("already_acked"):
        lines = [say("ack_already")]
    elif result["dry_run"]:
        lines = [say("ack_dry_run"), result["preview"]]
    else:
        lines = [f"{say('ack_done')}: {result['handoff_id']}", f"  {say('write_path')}: {result['path']}",
                 "  " + (str(landing["line"]) if landing else say("write_landing_skipped"))]
    return {**result, "landing": landing}, lines


def _takeover(args: Any, root: Path, say: Callable[..., str]) -> tuple[dict[str, Any], list[str]]:
    actor = _actor(root, args.actor)
    result = take_over(root, task_id=args.task_id, actor=actor, reason=args.reason, confirm=args.confirm)
    landing = land(root, result["written"], actor, result["handoff_id"])
    if result["already"]:
        return {**result, "landing": landing}, [say("takeover_already", task_id=args.task_id, handoff_id=result["handoff_id"])]
    drive = command(root, "loop", "--task-id", args.task_id, "--actor", actor)
    lines = [say("takeover_done" if args.confirm else "takeover_preview", task_id=args.task_id, delegation_id=result["delegation_id"],
                 original=result["original_advisor"] or say("unknown_advisor"), command=drive)]
    return {**result, "landing": landing}, lines + ([f"  {landing['line']}"] if landing else [])


def _giveback(args: Any, root: Path, say: Callable[..., str]) -> tuple[dict[str, Any], list[str]]:
    actor = _actor(root, args.actor)
    result = give_back(root, task_id=args.task_id, actor=actor, reason=args.reason, confirm=args.confirm)
    if result["none"]:
        return result, [say("giveback_none", task_id=args.task_id)]
    landing = land(root, result["written"], actor, result["handoff_id"])
    lines = [say("giveback_done" if args.confirm else "giveback_preview", task_id=args.task_id,
                 original=result["original_advisor"] or say("unknown_advisor"))]
    return {**result, "landing": landing}, lines + ([f"  {landing['line']}"] if landing else [])


# ---------------------------------------------------------------------------
# 入口显示
# ---------------------------------------------------------------------------


def _open_items(root: Path, project: str, unreadable: list[dict[str, str]]) -> list[dict[str, Any]]:
    """一个项目未处理的交接(接手记录不算: 由【接手】一节显示)。读不出的记录点名, 不静默跳过。"""
    base = _handoffs_root(root)
    items: list[dict[str, Any]] = []
    try:
        folders = sorted({p.parent.name for p in base.glob("*/handoff_*.md")}) if base.is_dir() else []
        for folder in folders:
            bad: list[str] = []
            items += [{**r, "project": project, "governance_root": str(root)}
                      for r in _list_single_task(root, task_id=folder, pending_only=True, unreadable=bad) if r.get("kind") != TAKEOVER]
            unreadable += [{"project": project, "error": name} for name in bad]
    except (OSError, ValueError) as exc:
        unreadable.append({"project": project, "error": str(exc)})
    return items


def _serves_master(root: Path, instance: str | None) -> bool:
    """这个入口是否属于总顾问: 查看实例是总顾问, 或本项目接入了 / 有受托的本项目总顾问实例。"""
    from tools.aipos_cli.enrollment import enrolled_instances
    from tools.aipos_cli.owner_delegation import list_delegations
    from tools.aipos_cli.workspace_config import resolve_home_root

    if instance and is_master(root, instance):
        return True
    names = {str(v["instance"]) for v in enrolled_instances(root)}
    names |= {str(r.get("delegate_instance") or "") for r in list_delegations(resolve_home_root(), status="active")}
    return bool(_own_masters(root, names))


def entry_view(governance_root: Path | None, actor: str | None = None, *, home_root: Path | None = None) -> dict[str, Any]:
    """入口显示的数据(只读): {instance, inbound, outbound, takeovers, unreadable}。governance_root=None = 全局入口(overview): 列各项目发给
    总顾问的。发给查看者本人的排前面, 其余按时间。"""
    unreadable: list[dict[str, str]] = []
    instance, own, master = None, None, True
    if governance_root is None:
        projects = registered_projects(Path(home_root) / "-", home_root)
    else:
        root = Path(governance_root)
        own, projects = project_name(root), registered_projects(root)
        projects[own] = root
        viewers = _viewers(root, actor)
        instance = viewers[0] if len(viewers) == 1 else None
        master = _serves_master(root, instance)
    items = [item for name, path in projects.items() for item in _open_items(path, name, unreadable)]

    def is_inbound(item: dict[str, Any]) -> bool:
        return (item.get("to_role") == PROJECT_ROLE and item["project"] == own) or (master and item.get("to_role") == MASTER_ROLE)

    inbound = sorted((i for i in items if is_inbound(i)), key=lambda i: str(i.get("created_at") or ""))
    inbound.sort(key=lambda i: bool(instance and i.get("to_instance") and i["to_instance"] != instance))
    outbound = [i for i in items if not is_inbound(i) and (str(i.get("from_project") or "") or i["project"]) == own
                and i.get("kind") != GIVEBACK and (i["project"] != own or i.get("to_role") != PROJECT_ROLE)]
    watched = projects.items() if master else [(own, projects[own])]
    return {"instance": instance, "project": own, "governance_root": str(governance_root) if governance_root else None, "inbound": inbound,
            "outbound": outbound, "unreadable": unreadable,
            "takeovers": [{"project": name, **{k: t.get(k) for k in ("task_id", "from_actor", "created_at", "delegation_id", "handoff_id")}}
                          for name, path in watched for t in takeovers(path)]}


def entry_lines(view: dict[str, Any], lang: str | None) -> list[str]:
    """入口显示的文字。没有任何交接 = 一行说明 + 写法。"""
    say = _printer(lang)
    limit = int(_handoff_declaration()["limits"]["entry_items"])
    root = Path(view["governance_root"]) if view["governance_root"] else None
    who = view["instance"] or "<your-instance>"
    inbound, outbound = view["inbound"], view["outbound"]
    lines = [say("entry_inbound", count=len(inbound)) if inbound else say("entry_inbound_none")]
    for item in inbound[:limit]:
        lines += _item_lines(item, who, root, say)
    if len(inbound) > limit:
        lines.append(say("entry_more", count=len(inbound) - limit, command=command(
            root or Path(inbound[0]["governance_root"]), "handoff", "list", "--home-root", str(Path(inbound[0]["governance_root"]).parent),
            "--pending-only")))
    if outbound:
        lines.append(say("entry_outbound", count=len(outbound)))
        lines += [say("entry_outbound_line", handoff_id=i["handoff_id"], to=i.get("to_instance") or (
            i["project"] if i["project"] != view["project"] else i.get("to_role")), summary=i.get("summary")) for i in outbound[:limit]]
    if view["takeovers"]:
        lines.append(say("entry_takeovers"))
        lines += [say("entry_takeover_line", task_id=t["task_id"], actor=t["from_actor"], created_at=t["created_at"],
                      delegation_id=t["delegation_id"]) for t in view["takeovers"][:limit]]
    lines += [say("entry_unreadable", project=u["project"], error=u["error"]) for u in view["unreadable"][:limit]]
    if root is not None:
        lines += _hint_lines(root, view["instance"], say)
    return lines


def _item_lines(item: dict[str, Any], who: str, root: Path | None, say: Callable[..., str]) -> list[str]:
    """一条交接: 问题、已试、原话、证据、正文与附件的打开路径、希望做什么、可照抄的命令。"""
    home = Path(item["governance_root"])
    scope = say("entry_scope_task", task_id=item["task_id"]) if item.get("task_id") else say("entry_scope_project")
    lines = [say("entry_item", summary=item.get("summary")),
             say("entry_from", from_actor=item.get("from_actor"), project=item.get("from_project") or item["project"], scope=scope,
                 created_at=item.get("created_at"), handoff_id=item["handoff_id"])]
    if item.get("to_instance"):
        lines.append(say("entry_to_instance", instance=item["to_instance"]))
    if item.get("tried"):
        lines.append(say("entry_tried", text=item["tried"]))
    lines += [say("entry_quote", text=q.get("text"), source=q.get("source")) for q in item.get("quotes") or [] if isinstance(q, dict)]
    if item.get("evidence"):
        evidence = item["evidence"]
        note = evidence.get("note") if isinstance(evidence, dict) and set(evidence) == {"note"} else None
        lines.append(say("entry_evidence", text=note or json.dumps(evidence, ensure_ascii=False)))
    if isinstance(item.get("body_file"), dict):
        lines.append(say("entry_body", path=home / str(item["body_file"].get("path"))))
    lines += [say("entry_attachment", path=home / str(a.get("path"))) for a in item.get("attachments") or [] if isinstance(a, dict)]
    if item.get("next_action"):
        lines.append(say("entry_ask", text=item["next_action"]))
    at = root or home
    lines += [say("entry_reply_cmd", command=command(at, "handoff", "reply", "--handoff-id", item["handoff_id"], "--from-actor", who,
                                                     "--summary", "<...>", "--confirm")),
              say("entry_ack_cmd", command=command(at, "handoff", "ack", "--handoff-id", item["handoff_id"], "--actor", who, "--confirm"))]
    if item.get("to_role") == MASTER_ROLE and item.get("task_id"):
        lines.append(say("entry_takeover_cmd", command=command(home, "handoff", "takeover", "--task-id", item["task_id"], "--actor", who,
                                                               "--confirm")))
    return lines


def _hint_lines(root: Path, instance: str | None, say: Callable[..., str]) -> list[str]:
    """写交接的命令; 顾问工位在别的机器上(project.json 已声明 ssh 别名)时另给那台机器上能照抄的一条。"""
    who = instance or "<your-instance>"
    argv = ("handoff", "write", "--from-actor", who, "--summary", "<...>", "--next-action", "<...>", "--confirm")
    lines = [say("entry_write_hint", command=command(root, *argv), handoff_dir=material_dir(root, "x").parent)]
    remote = remote_command(root, instance, command(root, *argv, "--body-file", "<body.md>", "--bundle", "-"))
    return lines + ([say("entry_remote_hint", command=remote)] if remote else [])


def remote_command(root: Path, instance: str | None, cli: str) -> str | None:
    """他机写交接的完整命令(tar 经 ssh 进本机 lybra 稳定入口, 不经中间目录)。本项目没有顾问声明治理根主机 = None。"""
    from tools.aipos_cli.charter_render import _pull_host, remote_cli

    hosts = (_pull_host(root, name)["host"] for name in _viewers(root, instance))
    host = next((h for h in hosts if h), None)
    if host is None:
        return None
    inner = remote_cli(cli)["cli"].replace("<...>", '"<...>"')
    return f"tar -cf - <body.md> <files> | ssh {shlex.quote(host)} {shlex.quote(inner)}"


# ---------------------------------------------------------------------------
# 入口命令限时
# ---------------------------------------------------------------------------


def entry_deadline(full: bool) -> float | None:
    """入口命令的截止时刻(time.monotonic); --full = 不限时。"""
    return None if full else time.monotonic() + float(_handoff_declaration()["entry"]["budget_seconds"])


def within(deadline: float | None, compute: Callable[[], Any]) -> tuple[bool, Any]:
    """在截止时刻前算完 = (True, 结果), 没算完 = (False, None)(后台线程随进程结束); compute 的异常照抛。deadline=None = 直接算。"""
    if deadline is None:
        return True, compute()
    box: dict[str, Any] = {}
    context = contextvars.copy_context()

    def work() -> None:
        try:
            box["value"] = context.run(compute)
        except BaseException as exc:  # noqa: BLE001 - 原样交回调用线程抛出
            box["error"] = exc

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(max(0.0, deadline - time.monotonic()))
    if "error" in box:
        raise box["error"]
    return ("value" in box), box.get("value")


def budget_line(missing: str, full_command: str, lang: str | None, **values: Any) -> str:
    say = _printer(lang)
    return say("budget_exceeded", seconds=_handoff_declaration()["entry"]["budget_seconds"], missing=say(missing, **values), command=full_command)


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
