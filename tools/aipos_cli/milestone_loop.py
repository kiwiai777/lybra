"""AIPOS-F352: `lybra loop --milestone <id>` —— 一条命令推进一个里程碑。

声明 verbs.schema lybra_loop.milestone。这里只做选卡、并行与汇总: 每张卡仍由 `lybra loop --task-id` 独立进程推进, 门动作、派审、合入、
结案都在那里。不另存推进状态: 每轮从路线图、队列与门记录现算下一步, 所以推进进程随时被杀, 重跑同一条命令即可续做。
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import queue
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_WHERE = "verbs.schema.json lybra_loop.milestone"
_KEYS = ("dir_prefix", "lock_file", "log_file", "parallel", "restart", "stop_children_seconds")


def declaration(contract: dict[str, Any] | None = None) -> dict[str, Any]:
    from tools.aipos_cli.i18n import check_block
    from tools.aipos_cli.loop_driver import load_loop_contract
    from tools.schema_loader import SchemaLoadError

    decl = (contract or load_loop_contract()).get("milestone")
    if not isinstance(decl, dict) or any(not decl.get(k) for k in _KEYS):
        raise SchemaLoadError(f"{_WHERE}({' / '.join(_KEYS)} / texts)未声明齐")
    check_block(decl.get("texts"), where=f"{_WHERE}.texts")
    return decl


def text(key: str, /, **values: Any) -> str:
    """一条已声明文案, 按用户语言取。"""
    from tools.aipos_cli.i18n import block_localize, voice

    return voice(block_localize(declaration()["texts"], key, values, where=f"{_WHERE}.texts"), where=f"{_WHERE}.texts")


@dataclass
class Stop:
    """一处停因: 停在哪、为什么、谁来做、怎么做。"""

    kind: str  # card / waiting / criterion
    subject: str
    title: str
    why: str
    who: str
    todo: str


@dataclass
class Outcome:
    milestone: str
    outcome: str
    exit_code: int
    lines: list[str] = field(default_factory=list)
    stops: list[Stop] = field(default_factory=list)
    progress: dict[str, int] = field(default_factory=dict)
    closed: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    resume: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"milestone": self.milestone, "outcome": self.outcome, "exit_code": self.exit_code, "progress": self.progress,
                "closed": self.closed, "stops": [vars(s) for s in self.stops], "commands": self.commands, "resume": self.resume,
                "message": "\n".join(self.lines)}


# ---------------------------------------------------------------------------
# 现状(每次现算, 不缓存)
# ---------------------------------------------------------------------------

@dataclass
class View:
    row: dict[str, Any]  # roadmap_status 的里程碑行
    cards: dict[str, dict[str, Any]]  # 本里程碑未撤回的业务卡: task_id → card_links 行
    everything: dict[str, dict[str, Any]]  # 队列里全部卡(依赖说明用)
    invalid: list[dict[str, Any]]
    closed: set[str]

    def title(self, task_id: str) -> str:
        return str((self.cards.get(task_id) or {}).get("metadata", {}).get("title") or task_id)


def read_view(gov: Path, milestone: str) -> View | None:
    """路线图里程碑行 + 它的卡 + 已结案的卡(结案口径唯一 task_complexity.closure_state); 没有该里程碑 = None。"""
    from tools.aipos_cli.audit_derivation import is_audit_card
    from tools.aipos_cli.roadmap import LINK_INVALID, LINK_LINKED, card_links
    from tools.aipos_cli.roadmap_drift import roadmap_status, status_declaration
    from tools.aipos_cli.task_complexity import closure_state

    row = next((m for m in roadmap_status(gov)["milestones"] if str(m["id"]) == milestone), None)
    if row is None:
        return None
    gone = set(status_declaration()["excluded_queue_states"])
    every = {str(c["task_id"]): c for c in card_links(gov)["cards"] if c.get("queue_state") not in gone}
    ours = {t: c for t, c in every.items() if str(c.get("milestone") or c["metadata"].get("milestone") or "") == milestone
            and not is_audit_card(t, c["metadata"])}
    cards = {t: c for t, c in ours.items() if c["state"] == LINK_LINKED}
    return View(row=row, cards=cards, everything=every, invalid=[c for c in ours.values() if c["state"] == LINK_INVALID],
                closed={t for t in cards if closure_state(gov, t)["concluded"]})


def _depends_on(card: dict[str, Any]) -> list[str]:
    raw = card["metadata"].get("depends_on") or []
    return [str(x).strip() for x in (raw if isinstance(raw, list) else [raw]) if str(x).strip()]


def _cycle(task_id: str, every: dict[str, dict[str, Any]], concluded: Callable[[str], bool]) -> list[str]:
    """经过 task_id 的依赖环(未结案的卡之间); 没有 = []。"""
    stack = [(task_id, [task_id])]
    seen: set[str] = set()
    while stack:
        node, path = stack.pop()
        for dep in _depends_on(every[node]) if node in every else []:
            if dep == task_id:
                return [*path, task_id]
            if dep in every and dep not in seen and not concluded(dep):
                seen.add(dep)
                stack.append((dep, [*path, dep]))
    return []


def dependency_reason(gov: Path, view: View, task_id: str, unmet: list[str]) -> tuple[str, bool]:
    """一张没开始的卡为什么开不了(unmet = task_complexity.unmet_dependencies 的拒因), 以及是否要人单独处理(只是在等前面的卡 = 否)。"""
    from tools.aipos_cli.task_complexity import closure_state

    deps = _depends_on(view.cards[task_id])
    loop = _cycle(task_id, view.everything, lambda dep: bool(closure_state(gov, dep)["concluded"]))
    if loop:
        return text("dep_cycle", cycle=" → ".join(loop)), True
    missing = [d for d in deps if d not in view.everything]
    if missing:
        return text("dep_missing", deps=", ".join(missing)), True
    open_here = [d for d in deps if d in view.cards and d not in view.closed]
    if open_here:
        return text("dep_wait", deps=", ".join(open_here)), False
    outside = [d for d in deps if d not in view.cards and not closure_state(gov, d)["concluded"]]
    if outside:
        return text("dep_outside", deps=", ".join(outside)), True
    return text("dep_unmet", detail="; ".join(u.splitlines()[0][:200] for u in unmet)), True


# ---------------------------------------------------------------------------
# 授权: 启动时一次核对全部未结案的卡
# ---------------------------------------------------------------------------

@dataclass
class Coverage:
    ok: bool = True
    reasons: list[tuple[list[str], str]] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)  # 放行这些卡的信封 / 授权

    def gap(self, cards: list[str], reason: str) -> None:
        self.ok = False
        self.reasons.append((cards, reason))


def launch_note(gov: Path, coverage: Coverage) -> str:
    """声明了自动拉起子 agent 而授权不含该工具 = 一句提示(附补授命令); 其余 = ""。"""
    from tools.aipos_cli.autonomy_policy import envelope_authorizes_launch, launch_grant_fix_hint
    from tools.aipos_cli.workspace_config import project_subagent_launch

    chosen = project_subagent_launch(gov)
    for policy in coverage.policies.values() if chosen else []:
        if not envelope_authorizes_launch(policy, chosen["harness"])[0]:
            command = launch_grant_fix_hint(policy, chosen["harness"]) or "lybra envelope mint --launch-harness " + chosen["harness"]
            return text("auto_launch_ungranted", harness=chosen["harness"], command=command)
    return ""


def _merge_lane(lanes: list[dict[str, Any]], repo: str, mode: str, driver: str) -> None:
    lane = next((x for x in lanes if x["repo"] == repo), None)
    if lane is None:
        lanes.append({"repo": repo, "task_modes": [mode], "drivers": [driver]})
        return
    for key, value in (("task_modes", mode), ("drivers", driver)):
        if value not in lane[key]:
            lane[key] = [*lane[key], value]


def check_coverage(gov: Path, cards: dict[str, dict[str, Any]], *, actor: str, role: str | None, policy_id: str | None,
                   now: Any = None) -> Coverage:
    """全部未结案的卡是否都在现有授权内(判定同单卡 loop: loop_driver.find_envelope + 额度); 不够 = 逐项原因 + 一次给齐的扩大命令。
    只读: 产品只渲染命令, 授权由 Owner 自己运行。"""
    from tools.aipos_cli.autonomy_policy import (
        authorization_refusal, driver_envelope_identities, envelope_quota_state, envelope_usage, is_authorization, load_authorization,
        load_policy, render_authorization_command,
    )
    from tools.aipos_cli.card_deploy import target_host
    from tools.aipos_cli.handoff_takeover import seat_identities
    from tools.aipos_cli.loop_driver import DRIVER_ROLE, _envelope_task, find_envelope, mint_hint, utc_now

    now = now or utc_now()
    out = Coverage()
    identities = driver_envelope_identities(actor, role, DRIVER_ROLE)
    fresh: dict[str, list[str]] = {}  # 信封 / 授权 → 还没被它放行的卡
    legacy: list[str] = []
    plans: dict[str, dict[str, Any]] = {}  # 授权 → 要补的增量

    def plan(auth: dict[str, Any]) -> dict[str, Any]:
        aid = str(auth["authorization_id"])
        if aid not in plans:
            work = copy.deepcopy(auth)
            work["lanes"] = [dict(x) for x in auth.get("lanes") or []]
            plans[aid] = {"auth": work, "lanes": {}, "hosts": [], "zones": [], "max_tasks": None, "expires_at": None}
        return plans[aid]

    def deploy_gap(tid: str, deploy: tuple[str, str], auth: dict[str, Any]) -> None:
        target, host = deploy
        if host not in (auth.get("hosts") or []):
            out.gap([tid], text("auth_test_deploy", target=target, host=host))
            need = plan(auth)
            if host not in need["hosts"]:
                need["hosts"].append(host)
                need["auth"]["hosts"] = [*(need["auth"].get("hosts") or []), host]

    for tid, card in cards.items():
        fm = {**card["metadata"], "task_id": tid}
        policy, reasons = find_envelope(gov, task_id=tid, task_fm=fm, driver_actor=actor, policy_id=policy_id, now=now, driver_role=role)
        try:
            deploy = target_host(gov, fm)  # 合入后要部署的测试环境, 主机也须在授权内
        except ValueError as exc:
            out.gap([tid], str(exc))
            deploy = None
        if policy is not None:
            pid = str(policy["policy_id"])
            out.policies[pid] = policy
            if deploy and is_authorization(policy):
                deploy_gap(tid, deploy, load_authorization(gov, pid))
            if not envelope_quota_state(gov, pid, tid)["card_released"]:
                fresh.setdefault(pid, []).append(tid)
            continue
        refusal = authorization_refusal(gov, identities=identities + seat_identities(gov, actor=actor, task_id=tid),
                                        task=_envelope_task(tid, fm), now=now)
        if refusal is None or not refusal.get("auth"):
            out.gap([tid], "; ".join(reasons)[:300] or str((refusal or {}).get("reason") or "?"))
            legacy.append(tid)
            continue
        if deploy:
            deploy_gap(tid, deploy, refusal["auth"])
        labels, final = _patch_authorization(gov, tid, fm, refusal, plan(refusal["auth"]), now=now)
        out.gap([tid], " / ".join(labels))
        if final:  # 撤销 / 未生效 / 项目不符 / 卡面读不出主机: 扩大也不行, 须重新签发
            if final not in out.commands:
                out.commands.append(final)
        elif not envelope_quota_state(gov, str(refusal["auth"]["authorization_id"]), tid)["card_released"]:
            fresh.setdefault(str(refusal["auth"]["authorization_id"]), []).append(tid)
    room: dict[str, int] = {}
    for pid, tids in fresh.items():
        usage = envelope_usage(gov, pid, now=now)
        remaining = usage.get("remaining")
        if remaining is None:
            continue
        for tid in tids[remaining:]:  # 这一份放不下的卡, 看别的有效信封能不能放
            if _fits_elsewhere(gov, tid, {**cards[tid]["metadata"], "task_id": tid}, room, skip=fresh, actor=actor, role=role, now=now):
                tids = [t for t in tids if t != tid]
        if len(tids) <= remaining:
            continue
        out.gap(tids, text("auth_quota", policy=pid, remaining=remaining, needed=len(tids)))
        policy = load_policy(gov, pid)
        if is_authorization(policy):
            plan(load_authorization(gov, pid))["max_tasks"] = int(usage["used"]) + len(tids)
        else:
            legacy.extend(tids)
    for aid, need in plans.items():
        flags = [f for f in _common_flags(need) if f]
        groups = [[*(f"--grant-lane {repo}" for repo in sorted(repos)), f"--task-mode {mode}", f"--driver {driver}"]
                  for (mode, driver), repos in sorted(need["lanes"].items())]
        for index, group in enumerate(groups or ([[]] if flags else [])):
            out.commands.append(render_authorization_command(gov, "extend", [*group, *(flags if index == 0 else [])]))
    if legacy:
        modes = {str(cards[t]["metadata"].get("task_mode") or "") for t in legacy}
        sample = {**cards[legacy[0]]["metadata"], "task_mode": modes.pop() if len(modes) == 1 else ""}
        out.commands.append(mint_hint(task_id=legacy[0], task_fm=sample, driver_actor=actor, now=now, governance_root=gov))
    return out


def _fits_elsewhere(gov: Path, tid: str, fm: dict[str, Any], room: dict[str, int], *, skip: Any, actor: str, role: str | None,
                    now: Any) -> bool:
    """挑中的信封额度不够时, 还有没有别的信封能放行这张卡(单卡 loop 额度用尽后也会这样换)。room = 各信封剩余额度(就地扣减)。"""
    from tools.aipos_cli.autonomy_policy import envelope_usage, policy_ids
    from tools.aipos_cli.loop_driver import find_envelope

    for pid in policy_ids(gov):
        if pid in skip:
            continue
        policy, _why = find_envelope(gov, task_id=tid, task_fm=fm, driver_actor=actor, policy_id=pid, now=now, driver_role=role)
        if policy is None:
            continue
        if room.setdefault(pid, int(envelope_usage(gov, pid, now=now).get("remaining") or 0)) > 0:
            room[pid] -= 1
            return True
    return False


def _common_flags(need: dict[str, Any]) -> list[str]:
    return [*(f"--host {h}" for h in need["hosts"]), *(f"--open-zone {z}" for z in need["zones"]),
            f"--max-tasks {need['max_tasks']}" if need["max_tasks"] else "",
            f"--expires-at {need['expires_at']}" if need["expires_at"] else ""]


def _patch_authorization(gov: Path, tid: str, fm: dict[str, Any], refusal: dict[str, Any], need: dict[str, Any], *,
                         now: Any) -> tuple[list[str], str]:
    """一张越界的卡还缺哪些维度: 在授权的内存副本上逐维补齐再判(唯一判据 judge_project_authorization), 直到放行。
    返回 (缺的维度说明, 不能靠扩大解决时的重新签发命令 | "")。授权文件不动。"""
    from datetime import timedelta

    from tools.aipos_cli.autonomy_policy import (
        authorization_refusal_message, envelope_quota_state, judge_project_authorization, project_authorization_declaration,
    )
    from tools.aipos_cli.clock import iso_z

    decl = project_authorization_declaration()
    auth = need["auth"]
    quota = envelope_quota_state(gov, str(auth["authorization_id"]), tid)
    labels: list[str] = []
    facts = refusal.get("facts") or {}
    for _ in decl["dimension_order"]:
        judged = judge_project_authorization(
            auth, task_id=tid, task_mode=str(fm.get("task_mode") or ""), project=str(fm.get("project") or ""), lane=None,
            identities=set(facts.get("identities") or []), now=now, released_count=quota["used"],
            card_released=bool(quota["card_released"]), driver=str(facts.get("driver") or ""), card_fm=fm)
        dim = judged["dimension"]
        if judged["matched"]:
            return labels or [str(refusal.get("label") or refusal.get("reason"))], ""
        labels.append(f"{judged['label']}: {judged['reason']}")
        seen = judged["facts"]
        repos = [r for r in ([seen.get("lane_name")] if dim == "lane" else seen.get("mode_hit" if dim == "driver" else "lanes_hit") or []) if r]
        if dim in ("lane", "task_mode", "driver") and repos and seen["task_mode"] and seen["driver"]:
            for repo in repos:
                _merge_lane(auth["lanes"], repo, seen["task_mode"], seen["driver"])
                need["lanes"].setdefault((seen["task_mode"], seen["driver"]), set()).add(repo)
        elif dim == "host" and seen.get("host"):
            auth["hosts"] = [*(auth.get("hosts") or []), seen["host"]]
            need["hosts"].append(seen["host"])
        elif dim == "zone" and all(z in decl["zones"] for z in seen.get("zones_closed") or [""]):
            auth["zones_open"] = [*(auth.get("zones_open") or []), *seen["zones_closed"]]
            need["zones"] += [z for z in seen["zones_closed"] if z not in need["zones"]]
        elif dim == "quota":
            auth["max_tasks"] = need["max_tasks"] = int(quota["used"]) + 1
        elif dim == "expiry":
            auth["expires_at"] = need["expires_at"] = iso_z((now + timedelta(days=int(decl["extend"]["expiry_days"]))).replace(microsecond=0))
        else:
            what = text("auth_short")
            return labels, str(authorization_refusal_message(gov, {**judged, "auth": refusal["auth"], "used": quota["used"]}, what=what,
                                                             now=now)["command"])
    return labels, str(authorization_refusal_message(gov, {**refusal, "dimension": "revoked"}, what="", now=now)["command"])


# ---------------------------------------------------------------------------
# 单一推进者
# ---------------------------------------------------------------------------

def run_dir(gov: Path, milestone: str) -> Path:
    from tools.aipos_cli.loop_run_record import loop_runs_root

    return loop_runs_root(gov) / f"{declaration()['dir_prefix']}{milestone}"


@contextlib.contextmanager
def single_driver(directory: Path, actor: str) -> Any:
    """同一里程碑只有一个推进者: 锁文件排他锁(进程退出由内核释放, 不会留死锁); 已被持有 = FileLockBusy(持有者自述)。"""
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.loop_run_record import exclude_run_logs
    from tools.aipos_cli.workspace_config import FileLockBusy, exclusive_flock

    directory.mkdir(parents=True, exist_ok=True)
    exclude_run_logs(directory)
    with open(directory / str(declaration()["lock_file"]), "a+", encoding="utf-8") as handle, contextlib.ExitStack() as held:
        try:
            held.enter_context(exclusive_flock(handle, wait=False))
        except FileLockBusy:
            handle.seek(0)
            raise FileLockBusy(handle.read().strip()[:300]) from None
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid {os.getpid()}, {actor}, {iso_z()}")
        handle.flush()
        yield


# ---------------------------------------------------------------------------
# 单卡进程
# ---------------------------------------------------------------------------

def spawn_card(args: list[str], log: Path, code_root: Path | None) -> subprocess.Popen:
    """起一个 `lybra loop --task-id …` 进程(自成会话, 输出进日志文件: 推进进程被杀时它照常把手上这张卡做完)。"""
    from tools.aipos_cli.workstation_wiring import lybra_cli_invocation

    argv, env = lybra_cli_invocation(args, code_root=code_root)
    root = code_root or Path(__file__).resolve().parents[2]
    with open(log, "ab") as sink:
        return subprocess.Popen(argv, env=env, cwd=str(root), stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
                                start_new_session=True)


def _latest_run(gov: Path, task_id: str, decl: dict[str, Any]) -> dict[str, Any] | None:
    from tools.aipos_cli.loop_run_record import _run_files, loop_runs_dir, read_run

    for path in reversed(_run_files(loop_runs_dir(gov, task_id))):
        meta = read_run(path, decl)
        if meta.get("end_reason") != "already_running":
            return meta
    return None


def _log_tail(log: Path) -> str:
    try:
        lines = [x for x in log.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
    except OSError:
        return ""
    return lines[-1].strip()[:300] if lines else ""


class Driver:
    def __init__(self, gov: Path, milestone: str, *, actor: str, role: str | None, options: dict[str, Any], contract: dict[str, Any],
                 say: Callable[[str], None], guard: Any, reexec: Callable[[Path], None] | None, resume: str) -> None:
        from tools.aipos_cli.loop_run_record import run_record_declaration

        self.gov, self.milestone, self.actor, self.role = gov, milestone, actor, role
        self.options, self.contract, self.say, self.guard, self.reexec, self.resume = options, contract, say, guard, reexec, resume
        self.decl = declaration(contract)
        self.run_decl = run_record_declaration(contract)
        self.dir = run_dir(gov, milestone)
        self.events: queue.Queue[tuple[str, str, int]] = queue.Queue()
        self.active: dict[str, subprocess.Popen] = {}
        self.foreign: dict[str, float] = {}  # 别的进程正在推进的卡 → 开始等它的时刻
        self.merging: set[str] = set()  # 等仓级合入锁
        self.attempts: dict[str, int] = {}
        self.streak: dict[str, int] = {}
        self.stopped: dict[str, Stop] = {}
        self.settled: set[str] = set()
        self.told: dict[str, Any] = {}
        self.auth_lost: Coverage | None = None

    # -- 现状 --------------------------------------------------------------

    def view(self) -> View:
        view = read_view(self.gov, self.milestone)
        if view is None:
            raise ValueError(text("not_found", milestone=self.milestone, known="-"))
        for tid in sorted(view.closed - self.settled):  # 结案后还没落账就被杀: 续完这一步才算完
            run = _latest_run(self.gov, tid, self.run_decl)
            if run is not None and run.get("exit_code") != 0 and not self._landed(tid):
                view.closed.discard(tid)
            else:
                self.settled.add(tid)
        return view

    def _landed(self, tid: str) -> bool:
        from tools.aipos_cli.loop_driver import _landing

        state = _landing(self.gov, tid)
        return state is None or bool(state.get("landed"))

    def _live(self, tid: str) -> dict[str, Any] | None:
        """这张卡此刻由谁在推进: 存活的单卡 loop, 或上次 loop 被杀后留下的执行 / 审计进程; 没有 = None。"""
        from tools.aipos_cli.loop_run_record import card_in_transit

        run = _latest_run(self.gov, tid, self.run_decl)
        if run is None or run.get("status") == "ended":
            return None
        cards = [tid, *(str(x.get("card") or "") for x in run.get("launches") or [] if isinstance(x, dict))]
        for card in dict.fromkeys(c for c in cards if c):
            for item in card_in_transit(self.gov, card, related=[tid], contract=self.contract)["live"]:
                if item["kind"] != "remote_unverified":  # 无从核验的远端拉起: 交给单卡 loop 按现有规则处理
                    return item
        return None

    # -- 选卡 --------------------------------------------------------------

    def candidates(self, view: View) -> list[str]:
        """此刻可推进的卡: 已开工的先续, 再按优先级、卡号。"""
        from tools.aipos_cli.next_resolver import _priority_rank
        from tools.aipos_cli.task_complexity import unmet_dependencies

        busy = {*self.active, *self.foreign, *self.merging, *self.stopped, *view.closed}
        ready = [t for t, c in view.cards.items() if t not in busy
                 and (c["queue_state"] != "pending" or not unmet_dependencies(c["metadata"], self.gov))]
        return sorted(ready, key=lambda t: (view.cards[t]["queue_state"] == "pending",
                                            -_priority_rank(view.cards[t]["metadata"].get("priority")), t))

    def fill(self, view: View) -> None:
        from tools.aipos_cli.lane_overlap import cards_disjoint
        from tools.aipos_cli.loop_driver import card_paused_stop

        for tid in self.candidates(view):
            running = [*self.active, *self.foreign, *self.merging]
            fm = {**view.cards[tid]["metadata"], "task_id": tid}
            paused = card_paused_stop(self.gov, tid)
            if paused is not None:
                self.stop(view, tid, why=str(paused["pause"]["line"]), who="who_owner", todo=str(paused["suggested_action"]))
                continue
            live = self._live(tid)
            if live is not None:
                self.foreign[tid] = time.monotonic()
                self.say(text("card_resume", task_id=tid, who=_who(live)))
                continue
            if len(running) >= self.options["parallel"] or self.auth_lost is not None:
                continue
            if any(not cards_disjoint(self.gov, fm, {**view.cards[r]["metadata"], "task_id": r}) for r in running if r in view.cards):
                continue
            coverage = check_coverage(self.gov, {tid: view.cards[tid]}, actor=self.actor, role=self.role, policy_id=self.options["envelope"])
            if not coverage.ok:
                self.auth_lost = check_coverage(self.gov, {t: c for t, c in view.cards.items() if t not in view.closed}, actor=self.actor,
                                                role=self.role, policy_id=self.options["envelope"])
                self.say(text("auth_lost", reason=coverage.reasons[0][1]))
                continue
            self.start(view, tid)

    def start(self, view: View, tid: str) -> None:
        from tools.aipos_cli.harness_launch import LoopInterrupted, signals_deferred

        self.attempts[tid] = self.attempts.get(tid, 0) + 1
        log = self.dir / f"{tid}.log"
        args = ["loop", "--task-id", tid, *self.options["passthrough"]]
        with signals_deferred() as pending:  # 起进程期间不被打断, 免得留下没人管的进程
            proc = spawn_card(args, log, self._code_root())
            self.active[tid] = proc
        if pending:
            raise LoopInterrupted(pending[0])
        threading.Thread(target=lambda: self.events.put(("exit", tid, proc.wait())), daemon=True).start()
        self.say(text("card_start", task_id=tid, title=view.title(tid), attempt=self.attempts[tid], log=log))

    def _code_root(self) -> Path | None:
        """单卡进程用哪份代码: 部署快照运行 = 现部署快照(部署链接一时读不出 = 本进程这份), 否则 = 本代码树。"""
        from tools.aipos_cli.deploy_runtime import EntryError

        if not self.guard.applicable:
            return None
        try:
            return self.guard.current_snapshot()
        except EntryError:
            return Path(self.guard.running.code_root)

    def stop(self, view: View, tid: str, *, why: str, who: str, todo: str) -> None:
        self.stopped[tid] = Stop("card", tid, view.title(tid), why, text(who), todo)
        self.say(text("card_stop", task_id=tid, why=why))

    # -- 收结果 ------------------------------------------------------------

    def collect(self, tid: str, code: int) -> None:
        """单卡进程结束: 结案 / 自动接着跑 / 停下。"""
        self.active.pop(tid, None)
        view = self.view()
        if tid in view.closed:
            self.streak.pop(tid, None)
            self.say(text("card_done", task_id=tid, done=len(view.closed), cards=len(view.cards)))
            return
        if code == self.contract["exit_codes"]["already_running"]["code"]:
            return  # 有人同时单独推进了这张卡: 下一轮改为等它
        run = _latest_run(self.gov, tid, self.run_decl)
        again = self._again(tid, run) if run is not None and run.get("status") == "ended" else None
        if again:
            self.say(text("card_again", task_id=tid, why=text(again)))
            if again in self.decl["restart"]["end_codes"].values():
                self._wait_merge(view, tid)
            return
        self._explain(view, tid, code)

    def _again(self, tid: str, run: dict[str, Any]) -> str | None:
        rules = self.decl["restart"]
        codes = [str(c) for c in run.get("end_codes") or []]
        if codes and all(c in rules["end_codes"] for c in codes):
            return str(rules["end_codes"][codes[0]])
        why = rules["end_reasons"].get(str(run.get("end_reason") or ""))
        if why is None:
            return None
        self.streak[tid] = 1 if run.get("steps") else self.streak.get(tid, 0) + 1
        return str(why) if self.streak[tid] <= int(rules["max"]) else None

    def _wait_merge(self, view: View, tid: str) -> None:
        """同仓另一张卡正在合入: 等它放开仓级合入锁再续(阻塞等锁, 不轮询)。"""
        from tools.aipos_cli.finalize import wait_repo_merge_lock
        from tools.aipos_cli.workspace_config import resolve_card_repo

        repo = resolve_card_repo(self.gov, view.cards[tid]["metadata"])
        self.merging.add(tid)

        def wait() -> None:
            try:
                wait_repo_merge_lock(repo)
            finally:
                self.events.put(("merge", tid, 0))

        threading.Thread(target=wait, daemon=True).start()

    def _explain(self, view: View, tid: str, code: int) -> None:
        """停因取单卡 loop 的「顾问下一动作」(loop_run_record.loop_status, 与 lybra loop status 同一判定)。"""
        from tools.aipos_cli import card_deploy
        from tools.aipos_cli.loop_run_record import loop_status

        report = loop_status(self.gov, tid)
        action = report.get("next_action") or {}
        run = (report.get("runs") or [{}])[0]
        if run.get("state") != "ended" or not action:
            self.stop(view, tid, why=_log_tail(self.dir / f"{tid}.log") or text("no_reason"), who="who_advisor",
                      todo=f"lybra loop status --task-id {tid} --workspace-root {shlex.quote(str(self.gov))}")
            return
        failed = self._failed_audit(tid) if run.get("end_reason") == "not_derivable" else None
        if failed is not None:
            self.stop(view, tid, why=failed[0], who="who_advisor", todo=failed[1])
            return
        detail = str(run.get("end_message") or action.get("detail") or text("no_reason")).strip()
        codes = [str(c) for c in run.get("end_codes") or []]
        if codes and f"{codes[0]}: " in detail:  # 从错误码说起, 去掉前面的步骤前缀
            detail = detail[detail.index(f"{codes[0]}: "):]
        todo = [x for x in str(action.get("hint") or "").splitlines() if x.strip() and not x.strip().startswith(f"lybra loop --task-id {tid}")]
        if card_deploy.STOPPED in codes:
            todo = card_deploy.fix(self.gov, tid).splitlines()
        self.stop(view, tid, why=detail.splitlines()[0][:400], who="who_owner" if action.get("action") == "owner_needed" else "who_advisor",
                  todo="\n".join(todo[:8]) or detail)

    def _failed_audit(self, tid: str) -> tuple[str, str] | None:
        """最近一份审计裁决不通过 = (原因, 登记返工的命令); 其余 = None。"""
        from tools.aipos_cli.next_resolver import _regular_verdicts, _verdict_reason_excerpt, rework_command_line

        found = _regular_verdicts(self.gov, tid)
        verdict = str(found[0][1].get("verdict") or "").strip().upper() if found else "PASS"
        if verdict.startswith("PASS"):
            return None
        path, fm = found[0]
        command = rework_command_line(self.gov, tid, actor=self.actor, verdict_id=str(fm.get("verdict_id") or ""))
        reason = _verdict_reason_excerpt(path, fm, workspace_root=self.gov) or text("no_reason")
        return text("audit_failed", verdict=verdict, reason=reason), text("audit_failed_todo", command=command, task_id=tid)

    def tick(self) -> None:
        """没有事件的一轮: 别处推进的卡是否结束; 单卡走到哪一步(变了才说)。"""
        from tools.aipos_cli.harness_launch import REDACT_HIDDEN_LINE

        for tid, since in list(self.foreign.items()):
            live = self._live(tid)
            if live is None:
                self.foreign.pop(tid)
                self.events.put(("free", tid, 0))
            elif live["kind"] == "launch" and time.monotonic() - since > self.options["orphan_wait"]:
                self.foreign.pop(tid)
                self.stop(self.view(), tid, why=text("orphan_long", who=_who(live), seconds=int(time.monotonic() - since)),
                          who="who_advisor", todo=f"lybra loop status --task-id {tid} --workspace-root {shlex.quote(str(self.gov))}")
                self.events.put(("free", tid, 0))
        for tid in [*self.active, *self.foreign]:
            run = _latest_run(self.gov, tid, self.run_decl) or {}
            cur = run.get("current_step") or {}
            key = (run.get("run_id"), cur.get("index"), cur.get("kind"))
            files = cur.get("waiting_for") or []
            what = cur.get("hint") or (text("wait_files", path=files[0] if isinstance(files, list) else files) if files else "")
            if cur.get("kind") == "wait" and what and self.told.get(tid) != key:
                self.told[tid] = key
                self.say(text("card_wait_hidden", task_id=tid, log=self.dir / f"{tid}.log") if REDACT_HIDDEN_LINE in what
                         else text("card_wait", task_id=tid, what=what))

    # -- 主循环 ------------------------------------------------------------

    def drive(self) -> View:
        view = self.view()
        while True:
            self._renew()
            self.fill(view)
            if not (self.active or self.foreign or self.merging):
                return view
            changed = False
            while not changed:
                try:
                    kind, tid, code = self.events.get(timeout=self.options["interval"])
                except queue.Empty:
                    self.tick()
                    continue
                if kind == "exit":
                    self.collect(tid, code)
                elif kind == "merge":
                    self.merging.discard(tid)
                changed = True
            view = self.view()

    def _renew(self) -> None:
        """两张卡之间产品更新了: 换用新版本接着推进(状态全部现算, 换进程不丢东西); 换不了 = 说明后照旧往下做。"""
        from tools.aipos_cli.deploy_runtime import EntryError

        if self.active or self.reexec is None or self.guard.check() is None:
            return
        try:
            target = self.guard.current_snapshot()
            self.say(text("deploy_restart"))
            self.reexec(target)
        except (EntryError, OSError, RuntimeError) as exc:
            self.say(text("deploy_restart_failed", detail=f"{type(exc).__name__}: {exc}"))
            self.reexec = None

    def terminate(self, signum: int) -> None:
        """收到停止信号: 转给自己起的单卡进程(它们保存现场、清掉拉起的进程), 有界等它们退出。只动自己起的。"""
        for proc in self.active.values():
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(signum)
        deadline = time.monotonic() + float(self.decl["stop_children_seconds"])
        for proc in self.active.values():
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))


def _who(live: dict[str, Any]) -> str:
    return f"{live['kind']} pid {live.get('pid')}"


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

def summarize(driver: Driver, view: View) -> Outcome:
    """达标 / 停下。停下时一次说清每处停因: 卡、没开始的卡、没达标的标准。"""
    from tools.aipos_cli.roadmap_drift import status_declaration
    from tools.aipos_cli.task_complexity import unmet_dependencies

    row, gov = view.row, driver.gov
    numbers = {"milestone": driver.milestone, "met": row["progress"]["met"], "total": row["progress"]["total"], "done": len(view.closed),
               "cards": len(view.cards)}
    out = Outcome(driver.milestone, "completed", 0, progress={k: numbers[k] for k in ("met", "total", "done", "cards")},
                  closed=sorted(view.closed), resume=driver.resume)
    steps = status_declaration()["next_steps"]
    open_cards = [t for t in view.cards if t not in view.closed]
    unmet = [r for r in row["criteria"] if not r["satisfied"]]
    if not open_cards and not unmet and row["criteria"]:
        command = _command(str(steps["mark_done"]).format(milestone=driver.milestone, governance_root=str(gov)))
        out.lines = [text("done_head", **numbers), text("done_next", command=command)]
        out.commands = [command]
        return out
    out.stops += [driver.stopped[t] for t in open_cards if t in driver.stopped]
    if driver.auth_lost is None:
        for tid in sorted(t for t in open_cards if t not in driver.stopped):
            why, act = dependency_reason(gov, view, tid, unmet_dependencies(view.cards[tid]["metadata"], gov))
            out.stops.append(Stop("waiting", tid, view.title(tid), why, text("who_advisor") if act else "", text("dep_todo") if act else ""))
    for crit in unmet:
        if any(c not in view.closed for c in crit["cards"]):
            continue  # 卡还没做完, 停因已在上面
        state = str(crit.get("state") or "")
        if not crit["cards"]:
            item = (text("gap_why"), "who_advisor", text("gap_todo"))
        elif state == "owner_pending":
            command = _command(str(steps["owner_check"]).format(milestone=driver.milestone, governance_root=str(gov), criteria=crit["id"]))
            item = (text("owner_check_why"), "who_owner", text("owner_check_todo", command=command.replace("<标准id>", str(crit["id"]))))
        else:
            item = (str(crit.get("reason") or crit.get("basis") or text("no_reason")), "who_advisor", text("criterion_todo"))
        out.stops.append(Stop("criterion", str(crit["id"]), str(crit["statement"]), item[0], text(item[1]), item[2]))
    if not row["criteria"]:
        out.stops.append(Stop("criterion", driver.milestone, str(row["title"]), text("no_criteria"), text("who_advisor"), text("no_criteria_todo")))
    out.outcome = "no_envelope" if driver.auth_lost is not None else "milestone_stopped"
    out.exit_code = driver.contract["exit_codes"][out.outcome]["code"]
    out.lines = [text("stop_head", **numbers)]
    for item in out.stops:
        key = {"card": "stop_card", "waiting": "stop_waiting"}.get(item.kind, "stop_criterion")
        out.lines.append(text(key, task_id=item.subject, title=item.title, why=item.why) if item.kind != "criterion"
                         else text(key, criterion=item.subject, statement=item.title, why=item.why))
        if not item.who:
            continue  # 等的是本里程碑里前面的卡, 它们的停因已单独列出
        out.lines += [text("stop_who", who=item.who), text("stop_do", todo=item.todo.replace("\n", "\n    "))]
    if driver.auth_lost is not None:
        out.lines += _coverage_lines(driver.auth_lost)
        out.commands = driver.auth_lost.commands
    out.lines.append(text("resume", command=driver.resume))
    return out


def _command(line: str) -> str:
    """从路线图「下一步」文案里取那条命令(反引号内), 加上 --confirm。"""
    parts = line.split("`")
    return f"{parts[1]} --confirm" if len(parts) >= 3 else line


def _coverage_lines(coverage: Coverage) -> list[str]:
    return [text("auth_short"), *(text("auth_line", cards=", ".join(c), reason=r) for c, r in coverage.reasons), text("auth_fix"),
            *(f"  {c}" for c in coverage.commands)]


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run_milestone(gov: Path, milestone: str, *, actor: str | None = None, envelope: str | None = None, connection_json: str | None = None,
                  max_steps: int | None = None, max_wait: float | None = None, interval: float | None = None, no_launch: bool = False,
                  out: Callable[[str], None] = print, guard: Any = None, reexec: Callable[[list[str], Path], None] | None = None) -> Outcome:
    """推进一个里程碑到达标或没有能继续的卡。退出码 = verbs.schema lybra_loop.exit_codes。"""
    from tools.aipos_cli.autonomy_policy import envelope_successor
    from tools.aipos_cli.deploy_runtime import DeployGuard
    from tools.aipos_cli.handoff_takeover import delegate_connection_json, explain_token_refusal
    from tools.aipos_cli.harness_launch import LoopInterrupted, signals_raise_interrupt
    from tools.aipos_cli.loop_driver import load_loop_contract, parameter_default
    from tools.aipos_cli.next_resolver import (
        DRIVER_ACTOR_MISSING, _driver_actor, _driver_role_name, driver_scope, driver_token_refusal,
    )
    from tools.aipos_cli.roadmap import load_roadmap
    from tools.aipos_cli.roadmap_drift import status_declaration
    from tools.aipos_cli.workspace_config import FileLockBusy, project_milestone_parallel

    gov = Path(gov).resolve()
    contract = load_loop_contract()

    def end(outcome: str, *lines: str, commands: list[str] | None = None) -> Outcome:
        for line in lines:
            out(line)
        return Outcome(milestone, outcome, contract["exit_codes"][outcome]["code"], list(lines), commands=commands or [], resume=resume)

    connection_json = str(Path(connection_json).expanduser().resolve()) if connection_json else None
    resume = f"lybra loop --milestone {milestone} --workspace-root {shlex.quote(str(gov))}"
    roadmap = load_roadmap(gov)
    if not roadmap["exists"]:
        return end("not_derivable", text("no_roadmap"))
    view = read_view(gov, milestone)
    if view is None:
        return end("not_derivable", text("not_found", milestone=milestone, known=", ".join(str(m["id"]) for m in roadmap["milestones"]) or "-"))
    status = str(view.row["status"])
    if status == "done":
        return end("completed", text("already_done", milestone=milestone))
    if status == "dropped":
        return end("not_derivable", text("dropped", milestone=milestone))
    if status != "active":
        command = _command(str(status_declaration()["next_steps"]["activate"]).format(milestone=milestone, governance_root=str(gov)))
        return end("not_derivable", text("not_active", milestone=milestone, status=status, command=command), commands=[command])
    actor = actor or _driver_actor(gov, connection_json=connection_json)
    connection_json = connection_json or (delegate_connection_json(gov, actor) if actor else None)
    refusal = DRIVER_ACTOR_MISSING if not actor else explain_token_refusal(gov, actor, driver_token_refusal(gov, actor, connection_json))
    if refusal:
        return end("not_derivable", text("no_actor", detail=refusal))
    with driver_scope(actor=actor, policy_id=envelope):
        role = _driver_role_name(gov, connection_json)
    seen: set[str] = set()
    while envelope and envelope not in seen:  # 同单卡 loop: 已被更新信封接替的, 用接替者
        seen.add(envelope)
        envelope = envelope_successor(gov, envelope) or envelope
    interval = float(interval if interval is not None else parameter_default(contract, "interval"))
    passthrough = ["--workspace-root", str(gov), "--actor", actor]
    for flag, value in (("--envelope", envelope), ("--connection-json", connection_json), ("--max-steps", max_steps),
                        ("--max-wait", max_wait), ("--interval", interval)):
        if value is not None:
            passthrough += [flag, f"{value:g}" if isinstance(value, float) else str(value)]
    if no_launch:
        passthrough.append("--no-launch")
    resume = " ".join(["lybra loop --milestone", shlex.quote(milestone), *(shlex.quote(x) for x in passthrough)])
    options = {"parallel": project_milestone_parallel(gov) or int(contract["milestone"]["parallel"]["default"]), "envelope": envelope,
               "passthrough": passthrough, "interval": interval,
               "orphan_wait": float(max_wait if max_wait is not None else parameter_default(contract, "max_wait"))}
    directory = run_dir(gov, milestone)
    guard = guard or DeployGuard.for_running_process()
    try:
        with single_driver(directory, actor):
            say = _logged(out, directory / str(contract["milestone"]["log_file"]))
            driver = Driver(gov, milestone, actor=actor, role=role, options=options, contract=contract, say=say, guard=guard,
                            reexec=(lambda target: reexec(["loop", "--milestone", milestone, *passthrough], target)) if reexec else None,
                            resume=resume)
            view = driver.view()
            row = view.row
            say(text("start", milestone=milestone, title=row["title"], met=row["progress"]["met"], total=row["progress"]["total"],
                     done=len(view.closed), cards=len(view.cards), parallel=options["parallel"], log=directory))
            open_cards = {t: c for t, c in view.cards.items() if t not in view.closed}
            coverage = check_coverage(gov, open_cards, actor=actor, role=role, policy_id=envelope)
            if not coverage.ok:
                lines = [*_coverage_lines(coverage), text("resume", command=resume)]
                for line in lines:
                    say(line)
                return Outcome(milestone, "no_envelope", contract["exit_codes"]["no_envelope"]["code"], lines, commands=coverage.commands,
                               resume=resume)
            if open_cards:
                say(text("auth_ok", count=len(open_cards)))
                note = launch_note(gov, coverage)
                if note and not no_launch:
                    say(note)
            uncovered = [str(r["id"]) for r in row["criteria"] if not r["cards"]]
            if uncovered:
                say(text("gap_note", criteria=", ".join(uncovered)))
            for bad in view.invalid:
                say(text("invalid_note", task_id=bad["task_id"], problems="; ".join(bad["problems"])))
            try:
                with signals_raise_interrupt():
                    view = driver.drive()
            except LoopInterrupted as exc:
                driver.terminate(exc.signum)
                say(text("interrupted", signum=exc.signum, command=resume))
                raise
            result = summarize(driver, view)
            for line in result.lines:
                say(line)
            return result
    except FileLockBusy as exc:
        return end("already_running", text("running", milestone=milestone, holder=exc,
                                           command=f"lybra loop status --workspace-root {shlex.quote(str(gov))}"))


def _logged(out: Callable[[str], None], log: Path) -> Callable[[str], None]:
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.harness_launch import redact_progress

    def say(line: str) -> None:
        out(line)
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(f"{iso_z()} {redact_progress(line)}\n")

    return say


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
