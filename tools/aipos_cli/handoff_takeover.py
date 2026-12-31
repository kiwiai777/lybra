"""AIPOS-F353 — 总顾问凭 Owner 委托接手 / 归还别的项目的一张卡(`lybra handoff takeover / giveback`)。

- 能不能接手只看 owner_delegation.resolve_driver_delegation(与受托 loop 同一判定); 这里不签发也不扩大委托。
- 接手与归还各是一条交接记录(handoff.write_handoff), 写明谁、凭哪份委托、原顾问是谁; 接手记录存在且没有归还 = 接手中。
- 同一张卡同一时刻只有一方能推进或改: change_refusal 是唯一判定(loop 起跑、改卡 / 返工 / 撤回 / 撤换、会话续接同调)。
- 委托撤销或到期后接手随即失效, 不挡原顾问。声明: verbs.schema lybra_handoff.takeover。
"""
from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from tools.aipos_cli.handoff import (HandoffError, _list_single_task, _task_handoffs_dir, command, registered_projects, land, project_name, text,
                                     write_handoff)

TAKEOVER, GIVEBACK, CODE = "takeover", "takeover_return", "TAKEOVER_REFUSED"


def is_master(governance_root: Path, actor: str | None) -> bool:
    """实例的角色类是否为可受托的总顾问角色(roles.schema driver.fallback_driver_roles)。"""
    from tools.aipos_cli.custom_roles import resolve_instance_role_class
    from tools.aipos_cli.owner_delegation import fallback_driver_role_classes

    pair = resolve_instance_role_class(str(actor or ""), project_root=governance_root) if actor else None
    return bool(pair) and pair[1] in fallback_driver_role_classes()


def is_advisor(governance_root: Path, actor: str | None) -> bool:
    """实例的角色类是否为项目顾问(账务动词驱动方角色类)。"""
    from tools.aipos_cli.custom_roles import resolve_instance_role_class
    from tools.aipos_cli.two_phase_shell_factory import driver_role_class

    pair = resolve_instance_role_class(str(actor or ""), project_root=governance_root) if actor else None
    return bool(pair) and pair[1] == driver_role_class()


def delegation_for(governance_root: Path, actor: str, delegation_id: str | None = None) -> dict[str, Any]:
    """本项目上该实例的代位委托判定(唯一实现 resolve_driver_delegation); 委托档读不出 = 不成立。"""
    from tools.aipos_cli.i18n import Localized
    from tools.aipos_cli.owner_delegation import resolve_driver_delegation
    from tools.aipos_cli.workspace_config import resolve_home_root
    from tools.schema_loader import SchemaLoadError

    def ask(lang: str) -> dict[str, Any]:
        try:
            return resolve_driver_delegation(resolve_home_root(), governance_root, actor, delegation_id=delegation_id, lang=lang)
        except (SchemaLoadError, OSError, ValueError, KeyError, TypeError) as exc:
            return {"allowed": False, "code": type(exc).__name__, "message": str(exc)}

    verdict = ask("zh")
    if not verdict.get("allowed"):
        verdict["message"] = Localized({"zh": str(verdict.get("message")), "en": str(ask("en").get("message"))})
    return verdict


def current_takeover(governance_root: Path, task_id: str) -> dict[str, Any] | None:
    """这张卡正在进行的接手记录; 没有 / 已归还 / 委托已失效 = None。"""
    if not _task_handoffs_dir(governance_root, task_id).is_dir():
        return None
    records = _list_single_task(governance_root, task_id=task_id)
    returned = {str(r.get("in_reply_to")) for r in records if r.get("kind") == GIVEBACK}
    for record in sorted((r for r in records if r.get("kind") == TAKEOVER), key=lambda r: str(r.get("created_at")), reverse=True):
        if record["handoff_id"] in returned:
            continue
        verdict = delegation_for(governance_root, str(record["from_actor"]), str(record.get("delegation_id") or "") or None)
        if verdict.get("allowed"):
            return record
    return None


def takeovers(governance_root: Path) -> list[dict[str, Any]]:
    """本项目全部进行中的接手(入口显示用)。"""
    from tools.aipos_cli.handoff import _handoffs_root

    root = _handoffs_root(governance_root)
    cards = sorted({p.parent.name for p in root.glob("*/handoff_*.md")}) if root.is_dir() else []
    return [t for t in (current_takeover(governance_root, card) for card in cards) if t]


def _runs(governance_root: Path, task_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """本卡全部 loop 运行记录(时间升序)与其声明。"""
    from tools.aipos_cli.loop_driver import load_loop_contract
    from tools.aipos_cli.loop_run_record import _run_files, loop_runs_dir, read_run, run_record_declaration

    decl = run_record_declaration(load_loop_contract())
    return [read_run(p, decl) for p in _run_files(loop_runs_dir(Path(governance_root), task_id))], decl


def _subject(governance_root: Path, task_id: str) -> tuple[str, dict[str, Any]]:
    """(接手与归属按哪张卡判, 该卡 frontmatter): 审计卡 = 被审卡, 其余 = 本卡。"""
    from tools.aipos_cli.next_resolver import _find_task_in_queue, _read_frontmatter

    path, _queue = _find_task_in_queue(governance_root, task_id)
    card = (_read_frontmatter(path) if path else None) or {}
    reviewed = str(card.get("reviewed_task_id") or "")
    return _subject(governance_root, reviewed) if reviewed and reviewed != task_id else (task_id, card)


def original_advisor(governance_root: Path, task_id: str) -> str | None:
    """这张卡原来由哪位项目顾问推进: 最近一次 loop 的驱动顾问 → 卡面派发顾问 → 本项目唯一已接入顾问; 都不是, 或派发实例的角色类认不出 =
    None(不猜, 免得借错别人的授权范围)。审计卡按被审卡判。"""
    from tools.aipos_cli.advisor_updates_cli import advisor_instances
    from tools.aipos_cli.custom_roles import resolve_instance_role_class
    from tools.aipos_cli.enrollment import card_dispatch_advisor
    from tools.aipos_cli.naming_profile import parse_instance_name

    task_id, card = _subject(governance_root, task_id)
    runs, _decl = _runs(governance_root, task_id)
    dispatched = str(card_dispatch_advisor(card) or "")
    found = next((c for c in [*(str(r.get("driver") or "") for r in reversed(runs)), dispatched] if is_advisor(governance_root, c)), None)
    if found:
        return found
    if parse_instance_name(dispatched) and resolve_instance_role_class(dispatched, project_root=governance_root) is None:
        return None
    enrolled = [i for i in advisor_instances(governance_root) if is_advisor(governance_root, i)]
    return enrolled[0] if len(enrolled) == 1 else None


def seat_identities(governance_root: Path, *, actor: str, task_id: str, need_takeover: bool = False) -> list[tuple[str, str, str | None]]:
    """受托方推进这张卡时可借用的原项目顾问身份(信封 / 项目授权按它核对 = 只用已签的范围)。非总顾问 / 无有效委托 / 认不出原顾问 = []。
    loop 与门同调本函数; 门传 need_takeover=True = 还须有本人进行中的接手记录(loop 起跑前核授权时记录尚未写出)。"""
    from tools.aipos_cli.autonomy_policy import driver_envelope_identities
    from tools.aipos_cli.custom_roles import resolve_instance_role_class

    if not is_master(governance_root, actor) or not delegation_for(governance_root, actor).get("allowed"):
        return []
    if need_takeover and (current_takeover(governance_root, _subject(governance_root, task_id)[0]) or {}).get("from_actor") != actor:
        return []
    seat = original_advisor(governance_root, task_id)
    pair = resolve_instance_role_class(seat, project_root=governance_root) if seat else None
    return driver_envelope_identities(seat, *pair) if pair else []


def delegate_connection_json(governance_root: Path, actor: str) -> str | None:
    """总顾问推进别的项目时用哪份连接文件: 目标项目的连接文件没有它的条目 = 它自己项目的那份; 其余 = None(照旧按目标项目找)。只返回路径。"""
    from tools.aipos_cli.naming_profile import parse_instance_name
    from tools.aipos_cli.next_resolver import driver_token_refusal
    from tools.aipos_cli.service_mode import connection_path

    if not is_master(governance_root, actor):
        return None
    home = registered_projects(governance_root).get(str((parse_instance_name(actor) or {}).get("project") or ""))
    own = connection_path(home) if home else None
    if own is None or not own.is_file() or not delegation_for(governance_root, actor).get("allowed"):
        return None
    if _has_own_entry(governance_root) and not driver_token_refusal(governance_root, actor):
        return None
    return str(own)


def explain_token_refusal(governance_root: Path, actor: str, refusal: str) -> str:
    """驱动方凭据不可用的拒因; 总顾问其实是没有有效委托时改说委托怎么补(不引他去重新接入)。"""
    if refusal and is_master(governance_root, actor):
        verdict = delegation_for(governance_root, actor)
        if not verdict.get("allowed"):
            return str(no_delegation_message(governance_root, actor, verdict))
    return refusal


def _has_own_entry(governance_root: Path) -> bool:
    from tools.aipos_cli.next_resolver import _find_connection_json

    return bool(_find_connection_json(governance_root))


def live_driver(governance_root: Path, task_id: str, actor: str) -> dict[str, Any] | None:
    """此刻正由别人推进这张卡的 loop 运行记录; 没有 = None。存活判据 = 同卡单实例判定(loop_run_record.live_run_conflict)。"""
    from tools.aipos_cli.loop_driver import load_loop_contract
    from tools.aipos_cli.loop_run_record import live_run_conflict

    conflict = live_run_conflict(Path(governance_root), task_id, own={"run_id": "", "started_at": "9999"}, contract=load_loop_contract())
    if conflict is None:
        return None
    run = next((r for r in _runs(governance_root, task_id)[0] if str(r.get("run_id")) == str(conflict["run_id"])), conflict)
    return None if str(run.get("driver") or "") == actor else run


def _ask_command(governance_root: Path, task_id: str, actor: str, to_role: str) -> str:
    return command(governance_root, "handoff", "write", "--task-id", task_id, "--from-actor", actor, "--to-role", to_role,
                    "--summary", "<...>", "--confirm")


def begin_drive(governance_root: Path, task_id: str, actor: str, say: Any) -> tuple[Any | None, bool]:
    """loop 起跑、运行记录已建之后: 受托方写接手记录(已接手 = 不重复); 项目顾问再核一次没有被接手。
    返回 (拒因 / None, 接手记录是否由本次写出)。"""
    if not is_master(governance_root, actor):
        return change_refusal(governance_root, task_id, actor), False
    try:
        held = take_over(governance_root, task_id=task_id, actor=actor, confirm=True)
    except HandoffError as exc:
        return exc.message, False
    if not held["already"]:
        landing = land(governance_root, held["written"], actor, held["handoff_id"])
        say(f"takeover: {held['handoff_id']} delegation={held['delegation_id']} original={held['original_advisor']}"
            + (f"; {landing['line']}" if landing else ""))
    return None, not held["already"]


def end_drive(governance_root: Path, task_id: str, actor: str, *, completed: bool, idle: bool, say: Any) -> None:
    """受托 loop 结束: 推进到结案, 或本次刚接手却一步没推进(idle)= 写归还记录; 停在半路 = 接手保留, 说明怎么继续或归还。"""
    if not is_master(governance_root, actor):
        return
    if not completed and not idle:
        if current_takeover(governance_root, task_id):
            say(_say(text("takeover_kept", task_id=task_id,
                          command=command(governance_root, "handoff", "giveback", "--task-id", task_id, "--actor", actor, "--confirm"))))
        return
    back = give_back(governance_root, task_id=task_id, actor=actor,
                     reason=str(text("giveback_reason_completed" if completed else "giveback_reason_idle")), confirm=True)
    if back["written"]:
        landing = land(governance_root, back["written"], actor, back["handoff_id"])
        say(f"giveback: {back['handoff_id']}" + (f"; {landing['line']}" if landing else ""))


def _say(value: Any) -> str:
    from tools.aipos_cli.i18n import voice

    return voice(value, where="verbs.schema.json lybra_handoff.texts")


def no_delegation_message(governance_root: Path, actor: str, verdict: dict[str, Any]) -> Any:
    """没有有效委托时的拒绝说明 + Owner 签发命令。"""
    project = project_name(governance_root)
    command = (f"lybra owner delegate issue --delegate {shlex.quote(actor)} --projects {shlex.quote(project)} --ops project_advance "
               "--owner-intent-ref <...> --confirm")
    return text("refuse_no_delegation", project=project, code=verdict.get("code"), message=verdict.get("message"), command=command)


def change_refusal(governance_root: str | Path, task_id: str, actor: str | None, *, need_takeover: bool = True) -> Any | None:
    """actor 现在能不能推进 / 改这张卡(唯一判定)。能 = None, 不能 = 拒因(双语, 带怎么办)。只管项目顾问与总顾问, 其余角色(Owner / 执行体 /
    审计体)照旧由各自的规则管。need_takeover=False = 受托 loop 起跑前核(它随后自己写接手记录)。"""
    from tools.aipos_cli.naming_profile import parse_instance_name

    root = Path(governance_root)
    name = str(actor or "").strip()
    master = is_master(root, name)
    if not master and not is_advisor(root, name):
        return None
    outside = master and (parse_instance_name(name) or {}).get("project") != project_name(root)  # 总顾问改自己项目的卡不需要委托
    if outside:
        verdict = delegation_for(root, name)
        if not verdict.get("allowed"):
            return no_delegation_message(root, name, verdict)
    held = current_takeover(root, task_id)
    if held is not None and held["from_actor"] != name:
        return text("refuse_held", task_id=task_id, holder=held["from_actor"], delegation_id=held.get("delegation_id"),
                    created_at=held.get("created_at"), actor=name, command=_ask_command(root, task_id, name, "lybra-advisor"))
    if outside and held is None and need_takeover:
        return text("refuse_need_takeover", actor=name, task_id=task_id,
                    command=command(root, "handoff", "takeover", "--task-id", task_id, "--actor", name, "--confirm"))
    return None


def card_role_gate(governance_root: str | Path, task_id: str, instance: str, required_class: str) -> dict[str, Any]:
    """改卡 / 返工 / 撤换的角色核对 = custom_roles.authorize_instance_class, 另加接手规则: 别人接手中 = 拒; 正接手这张卡的总顾问按项目顾问放行。"""
    from tools.aipos_cli.custom_roles import authorize_instance_class
    from tools.aipos_cli.two_phase_shell_factory import driver_role_class

    gate = authorize_instance_class(instance, required_class, governance_root)
    if gate["reject_code"] or required_class != driver_role_class():
        return gate
    refusal = change_refusal(governance_root, task_id, instance)
    if refusal is not None:
        return {**gate, "ok": False, "reason": str(refusal)}
    held = current_takeover(Path(governance_root), task_id)
    return {**gate, "ok": True, "reason": None} if held is not None and held["from_actor"] == instance else gate


def take_over(governance_root: Path, *, task_id: str, actor: str, reason: str | None = None, confirm: bool = False) -> dict[str, Any]:
    """接手一张卡(缺省预演)。拒 = HandoffError(TAKEOVER_REFUSED), 说明怎么办。已由本人接手 = already。"""
    from tools.aipos_cli.next_resolver import _find_task_in_queue
    from tools.aipos_cli.task_complexity import closure_state

    root = Path(governance_root)
    project = project_name(root)
    if not is_master(root, actor):
        raise HandoffError(CODE, text("refuse_not_delegate", actor=actor, command=_ask_command(root, task_id, actor, "lybra-advisor")))
    verdict = delegation_for(root, actor)
    if not verdict.get("allowed"):
        raise HandoffError(CODE, no_delegation_message(root, actor, verdict))
    path, _queue = _find_task_in_queue(root, task_id)
    if not path:
        raise HandoffError(CODE, text("refuse_card_missing", project=project, task_id=task_id))
    if closure_state(root, task_id)["concluded"]:
        raise HandoffError(CODE, text("refuse_card_closed", task_id=task_id))
    refusal = change_refusal(root, task_id, actor, need_takeover=False)
    if refusal is not None:
        raise HandoffError(CODE, refusal)
    held = current_takeover(root, task_id)
    if held is not None:
        return {"ok": True, "already": True, "dry_run": not confirm, "handoff_id": held["handoff_id"], "task_id": task_id,
                "delegation_id": held.get("delegation_id"), "original_advisor": held.get("original_advisor"), "written": []}
    _refuse_busy(root, task_id, actor)
    original = original_advisor(root, task_id)
    trace = verdict.get("trace") or {}
    extra = {"delegation_id": verdict["delegation_id"], "original_advisor": original, "reason": reason,
             "owner_intent_ref": trace.get("owner_intent_ref") or (verdict.get("delegation") or {}).get("owner_intent_ref")}
    out = write_handoff(root, task_id=task_id, kind=TAKEOVER, from_actor=actor, to_role="project-advisor", to_instance=original,
                        summary=str(text("takeover_summary", actor=actor, task_id=task_id, delegation_id=verdict["delegation_id"])),
                        next_action=str(text("takeover_next")), confirm=confirm, extra=extra)
    if confirm:
        try:
            _refuse_busy(root, task_id, actor)  # 写完再核一次: 原顾问的 loop 可能恰好在核对与写入之间起跑
        except HandoffError:
            undone = give_back(root, task_id=task_id, actor=actor, reason=str(text("giveback_reason_conflict")), confirm=True)
            land(root, out["written"] + undone["written"], actor, out["handoff_id"])
            raise
    return {**out, "already": False, "task_id": task_id, "delegation_id": verdict["delegation_id"], "original_advisor": original}


def _refuse_busy(root: Path, task_id: str, actor: str) -> None:
    run = live_driver(root, task_id, actor)
    if run is not None:
        raise HandoffError(CODE, text("refuse_busy", driver=run.get("driver") or text("unknown_advisor"), task_id=task_id, run_id=run.get("run_id"),
                                      command=_ask_command(root, task_id, actor, "project-advisor")))


def give_back(governance_root: Path, *, task_id: str, actor: str, reason: str | None = None, confirm: bool = False) -> dict[str, Any]:
    """归还接手的卡(缺省预演)。没有进行中的接手 = none; 不是接手方 = 拒。"""
    root = Path(governance_root)
    held = current_takeover(root, task_id)
    if held is None:
        return {"ok": True, "none": True, "dry_run": not confirm, "task_id": task_id, "handoff_id": None, "written": []}
    if held["from_actor"] != actor:
        raise HandoffError(CODE, text("refuse_not_holder", task_id=task_id, holder=held["from_actor"]))
    why = reason or str(text("giveback_reason_manual"))
    out = write_handoff(root, task_id=task_id, kind=GIVEBACK, from_actor=actor, to_role="project-advisor",
                        to_instance=held.get("original_advisor"), in_reply_to=held["handoff_id"],
                        summary=str(text("giveback_summary", actor=actor, task_id=task_id, reason=why)), confirm=confirm,
                        extra={"delegation_id": held.get("delegation_id"), "original_advisor": held.get("original_advisor"),
                               "taken_over_at": held.get("created_at")})
    return {**out, "none": False, "task_id": task_id, "original_advisor": held.get("original_advisor")}


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
