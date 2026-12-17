"""AIPOS-F172 — 看板「信封」页 + Owner 在看板授权签发 / 续签信封(看板只读的写例外①)。

一句话: 按项目看清所有信封的用量与到期, Owner 用自己的登录会话续签或新签, 预演 → 确认两步, 自动落账。

防碎片化(卡面硬约束):
- 信封状态只读唯一推导 autonomy_policy.envelope_overview(收件箱 F168 / loop status 预警 F166 / brief 同读); 本模块不另判状态。
- 项目 = home 根注册项目唯一枚举 owner_inbox.home_projects(看板项目列表 F171 / 收件箱同调); workspace 不在其中 = 拒(防串项目)。
- 签发 = envelope mint 唯一实现 envelope_mint(build_mint_payload / mint_preview = --dry-run / mint_via_gate = --confirm, 含 F158 自动落账);
  续签 policy_id / 缺省到期 = F166 renew_plan(经 envelope_overview 行); 新签缺省 policy_id = F166 next_policy_id。本模块只是调用方。
- 文案、状态色、错误码与状态码、预演令牌时效、审计日志落点全部读 verbs.schema board_owner_envelopes(board_envelopes_declaration 唯一读取口)。

安全(卡面逐条): 只有 Owner 角色会话可调用(其它 403); 必带 workspace 且须为 home 根推导出的项目; 确认须携本会话预演令牌(绑定会话指纹 +
参数摘要, 过期失效, 单次即焚); Origin 与 Host 不符 = 拒; 每次预演 / 确认(含被拒)写看板审计日志, 确认前先写不进 = 拒签; 凭据只在服务端由
envelope_mint 经 load_role_token 读, 应答与日志不含凭据原文(日志只记指纹)。

AIPOS-F314 返工 1(看板 web/ 已删): 本模块只留 CLI / MCP 仍调用的数据层与共享框架——board_envelopes_declaration(声明唯一读取口)、
collect_envelopes(信封行投影)、board_envelope_url、authorization_draft_from_envelopes(F224 迁移草案); 看板信封页渲染 / 签发与授权写回调
(handle_mint_request 一族)及 F172 两阶段写安全框架 handle_owner_write(调用方只剩看板写例外①②③⑥⑦, 均已随看板删除)一并删除。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

DECL_KEY = "board_owner_envelopes"
_DECL_KEYS = ("page_path", "api_path", "write_path", "script_path", "preview_ttl_seconds", "audit_log_file", "capture_surface", "token_role",
              "owner_role", "captured_by_template", "rationale_template", "decision_summary", "status_labels", "status_tone", "texts", "errors")
_TONES = ("alert", "ok", "muted")
_MODES = ("renew", "new")
# ---------------------------------------------------------------------------
# 声明(唯一读取口)
# ---------------------------------------------------------------------------

def board_envelopes_declaration() -> dict[str, Any]:
    """verbs.schema board_owner_envelopes(fail-closed): 键齐; status_labels / status_tone 键恰为 autonomy_policy.ENVELOPE_DISPLAY_STATUSES、
    色值 ∈ alert/ok/muted; errors 每码有 int status 与 message; 预演令牌时效为正整数。"""
    from tools.aipos_cli.autonomy_policy import ENVELOPE_DISPLAY_STATUSES
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = load_schema("verbs", code_repo_schema_root()).get(DECL_KEY)
    if not isinstance(decl, dict) or any(k not in decl for k in _DECL_KEYS):
        raise SchemaLoadError(f"verbs.schema.json {DECL_KEY} 未声明齐 {list(_DECL_KEYS)}")
    statuses = set(ENVELOPE_DISPLAY_STATUSES)
    if set(decl["status_labels"]) != statuses or set(decl["status_tone"]) != statuses \
            or any(v not in _TONES for v in decl["status_tone"].values()):
        raise SchemaLoadError(f"verbs.schema.json {DECL_KEY}.status_labels / status_tone 键须恰为 {sorted(statuses)}, 色值 ∈ {list(_TONES)}")
    ttl = decl["preview_ttl_seconds"]
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 1:
        raise SchemaLoadError(f"verbs.schema.json {DECL_KEY}.preview_ttl_seconds 须为正整数")
    for code, spec in decl["errors"].items():
        if not isinstance(spec, dict) or not isinstance(spec.get("status"), int) or not str(spec.get("message") or "").strip():
            raise SchemaLoadError(f"verbs.schema.json {DECL_KEY}.errors.{code} 须有 int status 与非空 message")
    if set(decl["decision_summary"]) != set(_MODES):
        raise SchemaLoadError(f"verbs.schema.json {DECL_KEY}.decision_summary 键须恰为 {list(_MODES)}")
    _check_tabs(decl.get("tabs"), statuses)
    return decl


_TAB_KEYS = ("param", "signed_param", "order", "in_use_statuses", "renew_statuses", "after_sign", "texts")
_TABS = ("pending", "current", "history")
_TAB_TEXTS = ("tab_pending", "tab_current", "tab_history", "refresh", "signed_banner", "signed_view", "refreshing", "renew_heading",
              "renew_toggle", "pending_none", "current_none", "history_none", "drivers_none")


def _check_tabs(tabs: Any, statuses: set[str]) -> None:
    """AIPOS-F217: board_owner_envelopes.tabs(fail-closed): 键齐; order 恰为三个标签; 状态集 ⊆ 展示状态且 renew ⊆ in_use; after_sign 键恰为
    request + 签发模式、值 ∈ 标签; 文案语言恰为看板 locale.supported 且每种语言 _TAB_TEXTS 齐(F201 relay 话术声明同一形)。"""
    from tools.aipos_cli.board_pages import pages_declaration
    from tools.schema_loader import SchemaLoadError

    where = f"verbs.schema.json {DECL_KEY}.tabs"
    if not isinstance(tabs, dict) or any(k not in tabs for k in _TAB_KEYS):
        raise SchemaLoadError(f"{where} 未声明齐 {list(_TAB_KEYS)}")
    if not isinstance(tabs["order"], list) or sorted(tabs["order"]) != sorted(_TABS):
        raise SchemaLoadError(f"{where}.order 须恰为 {list(_TABS)}")
    in_use, renew = set(tabs["in_use_statuses"]), set(tabs["renew_statuses"])
    if not in_use or not in_use <= statuses or not renew <= in_use:
        raise SchemaLoadError(f"{where}.in_use_statuses 须为展示状态非空子集, renew_statuses ⊆ in_use_statuses")
    after = tabs["after_sign"]
    if not isinstance(after, dict) or set(after) != {"request", *_MODES} or any(v not in _TABS for v in after.values()):
        raise SchemaLoadError(f"{where}.after_sign 键须恰为 {['request', *_MODES]}, 值 ∈ {list(_TABS)}")
    for key in ("param", "signed_param"):
        if not isinstance(tabs[key], str) or not tabs[key]:
            raise SchemaLoadError(f"{where}.{key} 须为非空字符串")
    texts = tabs["texts"]
    langs = set(pages_declaration()["locale"]["supported"])
    if not isinstance(texts, dict) or set(texts) != langs or any(
            not isinstance(texts[lang], dict) or any(not str(texts[lang].get(k) or "").strip() for k in _TAB_TEXTS) for lang in langs):
        raise SchemaLoadError(f"{where}.texts 语言须恰为 {sorted(langs)}, 每种语言须有 {list(_TAB_TEXTS)}")


def board_envelope_url(project: str, policy_id: str | None = None) -> str:
    """看板信封页链接(收件箱信封项「裁决」指向此处); 路径读声明 page_path。"""
    path = str(board_envelopes_declaration()["page_path"])
    return f"{path}?project={quote(str(project))}" + (f"#{quote(str(policy_id))}" if policy_id else "")


# ---------------------------------------------------------------------------
# 只读视图(信封页 / GET api)
# ---------------------------------------------------------------------------

_PUBLIC_ROW_KEYS = ("policy_id", "agent_or_role", "driver_role", "state", "status", "current", "superseded_by", "why", "used", "max_tasks",
                    "remaining", "active_from", "expires_at", "task_mode", "lane_repos", "launch_harnesses", "project_selector", "task_ids",
                    "next_policy_id", "renew_note")


def collect_envelopes(home_root: str | Path | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """跨 home 根全部已注册项目的信封视图(项目枚举 owner_inbox.home_projects; 每项目状态 autonomy_policy.envelope_overview)。
    某项目读不出 = 该项目 error 点名(不猜), 其余照列。行只出展示字段(不含门侧原始 usage / policy 对象)。"""
    from tools.aipos_cli.autonomy_policy import envelope_overview
    from tools.aipos_cli.owner_inbox import home_projects
    from tools.schema_loader import SchemaLoadError

    enumerated = home_projects(home_root)
    projects: list[dict[str, Any]] = []
    for p in enumerated["projects"]:
        entry: dict[str, Any] = {"project": p["name"], "governance_root": str(p["root"]), "paused": p["status"] == "paused",
                                 "status": p["status"], "status_error": p["status_error"], "envelopes": [], "drivers": [], "error": None}
        try:
            overview = envelope_overview(p["root"], now=now)
        except SchemaLoadError:
            raise
        except (OSError, ValueError, LookupError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            projects.append(entry)
            continue
        entry["envelopes"] = [{k: row.get(k) for k in _PUBLIC_ROW_KEYS} for row in overview["envelopes"]]
        entry["drivers"] = overview["drivers"]
        try:  # AIPOS-F224 件③: 「项目授权」主视图 + 迁移草案(读不出 = 点名, 信封照列)
            entry["authorizations"], entry["migration"] = _authorization_view(p["root"], now=now)
        except (OSError, ValueError, LookupError) as exc:
            entry["authorizations"], entry["migration"] = [], None
            entry["authorization_error"] = f"{type(exc).__name__}: {exc}"
        projects.append(entry)
    return {"home_root": str(enumerated["home_root"]), "home_source": enumerated["home_source"], "projects": projects}


_AUTH_PUBLIC_KEYS = ("authorization_id", "revision", "state", "status", "quota_mode", "continuous", "used", "max_tasks",
                     "remaining", "expires_at", "lanes", "hosts", "launch_harnesses", "zones_open",
                     "supersedes_policies", "notices", "revisions", "owner_approval_ref")


def _authorization_view(root: Path, *, now: datetime | None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """一个项目的「项目授权」行(autonomy_policy.authorization_overview, 展示字段)+ 迁移草案摘要(在用而未迁入的信封; 无 = None)。"""
    from tools.aipos_cli.autonomy_policy import authorization_overview

    rows = [{k: row.get(k) for k in _AUTH_PUBLIC_KEYS} for row in authorization_overview(root, now=now)]
    draft = authorization_draft_from_envelopes(root, now=now)
    migration = None
    if draft["block"] is not None:
        migration = {"envelopes": [e["policy_id"] for e in draft["envelopes"]], "max_tasks": draft["block"].get("max_tasks"),
                     "expires_at": draft["block"].get("expires_at"), "notes": draft["notes"]}
    return rows, migration


# ---------------------------------------------------------------------------
# AIPOS-F217: tabs (to sign / in use / history) — one placement judgment
# ---------------------------------------------------------------------------

#: the display status (autonomy_policy.ENVELOPE_DISPLAY_STATUSES) of a used-up envelope


# ---------------------------------------------------------------------------
# 写例外: Owner 续签 / 新签(预演 → 确认)
# ---------------------------------------------------------------------------


#: AIPOS-F269: workspace 解析方式(handle_owner_write 的 workspace 参数) → 解析函数名; registered = 写例外①②③(既有, 缺省), new = 写例外④


def authorization_draft_from_envelopes(governance_root: Path | str, *, now: datetime | None = None,
                                       max_tasks: int | None = None) -> dict[str, Any]:
    """AIPOS-F224 件③ 迁移草案(唯一实现; 只读预演, 声明 verbs.schema lybra_loop.envelope.project_authorization.migration; 放在看板 / CLI 层模块,
    不进 autonomy_policy, 免 finalize 合并后导入闭包经 validation_root 膨胀): 项目当前在用信封(envelope_overview current, 未被接替且未迁入)
    合并成一份 grant 授权块——车道 = lane 仓并集(不限 lane = project.json repos 全部仓 / 无清单 = 缺省仓)× 任务类型(不限 = enums task_mode 全部)
    × 驱动方(agent_or_role); 拉起并集; 期限最晚; 总卡数 = 剩余额度和(max_tasks 给出 = 用给出的); 主机 = 队列在途卡执行 / 审计实例 host 段 ∪
    validation_roots.hosts ∪ 本机; 禁区全禁; supersedes_policies = 这些信封。返回 {block, envelopes, notes, remaining_sum}; 无在用信封 = block None。"""
    from tools.aipos_cli.autonomy_policy import (
        authorization_block,
        authorization_superseded_policies,
        card_host,
        envelope_overview,
    )
    from tools.aipos_cli.clock import utc_now
    from tools.aipos_cli.frontmatter import read_markdown_frontmatter
    from tools.aipos_cli.validation_root import local_host_label, project_validation_hosts
    from tools.aipos_cli.workspace_config import project_repos
    from tools.schema_loader import get_enum_values

    root = Path(governance_root)
    now = now or utc_now()
    migrated = authorization_superseded_policies(root)
    rows = [r for r in envelope_overview(root, now=now)["envelopes"] if r["current"] and r["policy_id"] not in migrated]
    notes: list[str] = []
    if not rows:
        return {"block": None, "envelopes": [], "notes": ["没有在用信封可迁移"], "remaining_sum": 0}
    repos_decl = project_repos(root)
    all_repos = list((repos_decl.get("items") or {})) or ([str(repos_decl["code_repo"])] if repos_decl.get("code_repo") else [])
    all_modes = list(get_enum_values("task_mode"))
    lanes: list[dict[str, Any]] = []
    for row in rows:
        repos = list(row.get("lane_repos") or []) or all_repos
        modes = [row["task_mode"]] if row.get("task_mode") else all_modes
        if not repos:
            notes.append(f"{row['policy_id']}: 推不出车道仓(project.json 无 repos / code_repo), 未并入车道")
        lanes += [{"repo": r, "task_modes": modes, "drivers": [row["agent_or_role"]]} for r in repos if row.get("agent_or_role")]
        extra = [f"{k}={row[k]!r}" for k in ("project_selector", "task_ids") if row.get(k)]
        if extra:
            notes.append(f"{row['policy_id']} 另有不可表达的选择器 {', '.join(extra)}(授权按车道 × 任务类型覆盖, 范围以草案为准)")
    remaining = sum(int(r.get("remaining") or 0) for r in rows)
    hosts = [local_host_label()]
    try:
        hosts += list(project_validation_hosts(root))
    except ValueError as exc:  # 验证根主机段形不合 = 不并入(原文进 notes, 不猜)
        notes.append(f"validation_roots.hosts 读不出, 未并入主机: {exc}")
    from tools.aipos_cli.task_loader import QUEUE_STATES, QUEUE_TERMINAL_STATES, iter_queue_task_paths

    for path in iter_queue_task_paths(root, states=tuple(s for s in QUEUE_STATES if s not in QUEUE_TERMINAL_STATES)):
        try:
            card, _body, _warn, _fence = read_markdown_frontmatter(path)
        except OSError as exc:  # 读不出的卡不并入主机(原文进 notes)
            notes.append(f"卡 {path.name} 读不出, 未并入主机: {exc}")
            continue
        host = card_host(card)
        if host:
            hosts.append(host)
    expiry = max((str(r["expires_at"]) for r in rows if r.get("expires_at")), default="")
    total = int(max_tasks) if max_tasks is not None else remaining
    if total <= 0:
        notes.append("在用信封剩余额度和为 0: 须 Owner 显式给 --max-tasks(总卡数硬上限必填)")
    block = authorization_block(root, action="grant", now=now, lanes=lanes, hosts=list(dict.fromkeys(hosts)),
                                launch_harnesses=sorted({h for r in rows for h in r.get("launch_harnesses") or []}), zones_open=[],
                                max_tasks=total if total > 0 else None, expires_at=expiry or None,
                                supersedes_policies=[r["policy_id"] for r in rows],
                                notes=f"migrated from envelopes {', '.join(r['policy_id'] for r in rows)}")
    return {"block": block, "envelopes": [{k: r.get(k) for k in ("policy_id", "agent_or_role", "task_mode", "lane_repos", "used", "max_tasks",
                                                               "remaining", "expires_at", "launch_harnesses")} for r in rows],
            "notes": notes, "remaining_sum": remaining}


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
