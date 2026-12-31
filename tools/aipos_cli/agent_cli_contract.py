"""AIPOS-F304 (P3-2 统一 Agent-first 无头 CLI 契约与跨项目总览): `lybra overview` 的唯一实现。

声明单源 = verbs.schema `verbs.lybra_overview`(视图清单 / 错误码 / 退出码 / 看板能力对等矩阵 / 双语文案)。本模块只做三件事,
不另写任何一份聚合推导(数据一律既有单源收集器原样: board_home.collect_home / board_pages.collect_overview|collect_onboarding|
collect_project|collect_setup / envelope_board.collect_envelopes → autonomy_policy.envelope_overview + authorization_overview +
owner_inbox.home_projects):

1. 统一 Agent 信封 build_agent_envelope: contract_version / verb / request / ok / state_version / generated_at / idempotency_key /
   data / error; state_version = 规范化 data(canonical JSON)的 SHA-256 前 16 位十六进制指纹; verify_expected_state_version =
   fail-closed 精确相等检查(--expected-state-version)。
2. collect_headless_overview(home_root, *, view, project, show_all): 纯本地只读(不依赖看板服务进程、不连门、不取凭据值、不写治理根 /
   home 根; view=setup 经 pi 自检子进程可能在全新 $HOME 下初始化 ~/.pi/agent 的 pi 自身配置文件 = 既有 setup_check 行为, 非本命令所写),
   按 view 分派到单源收集器; 声明的错误码以 AgentContractError 抛出(退出码取自声明)。
3. run_overview_cli(args): aipos_cli 薄壳分派到此(--json = 信封; 文本 = 精炼摘要, --lang en 零 CJK); parity_board() = 对等矩阵
   + 当场在 aipos_cli 解析器逐条核验 parse_ok / delegation_flag。

AIPOS-F307 件②(P4-2 Personal Agent 自描述入口): view=agent-entry = verbs.lybra_overview.agent_entry 声明原样(技能 / 角色 / 边界 / 规范化
命令模板)+ 当场核验 capabilities 每条 parse_ok / delegation_flag + 动态附带 home_root / active_delegation_count(只计数)/
board_retirement 模式 / skill_exists; agent_entry_declaration() fail-closed, agent_entry_board() 唯一实现, 文本模式 = 精炼清单。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import shlex
from pathlib import Path
from typing import Any

from tools.aipos_cli import clock
from tools.schema_loader import SchemaLoadError, load_schema

OVERVIEW_VERB = "lybra_overview"
WHERE = "verbs.schema verbs.lybra_overview"
DEFAULT_VIEW = "home"  # = --view 的 argparse 缺省(aipos_cli)与声明 parameters.properties.view「缺省 home」
AGENT_ENTRY_VIEW = "agent-entry"  # AIPOS-F307: Personal Agent 自描述入口视图(声明 verbs.lybra_overview.agent_entry)
ENVELOPE_FIELDS = ("contract_version", "verb", "request", "ok", "state_version", "generated_at", "idempotency_key", "data", "error")
_STATE_VERSION_RE = re.compile(r"^[0-9a-f]{16}$")
_ARG_PLACEHOLDER_RE = re.compile(r"<[^<>\s'\"]+>")  # 能力模板里的尖括号占位(与 F84 技能示例同一形态)
_DECL: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 声明(fail-closed)
# ---------------------------------------------------------------------------

def overview_declaration() -> dict[str, Any]:
    """verbs.lybra_overview 声明(唯一读取口): 缺键 / 结构不符 = SchemaLoadError(不猜缺省)。"""
    global _DECL
    if _DECL is not None:
        return _DECL
    decl = (load_schema("verbs").get("verbs") or {}).get(OVERVIEW_VERB)
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{WHERE} 未声明")
    problems = [k for k in ("contract_version", "views", "view_sources", "error_codes", "exit_codes", "board_parity", "texts")
                if decl.get(k) in (None, {}, [])]
    views = decl.get("views")
    if isinstance(views, list) and views and all(isinstance(v, str) for v in views):
        if isinstance(decl.get("view_sources"), dict) and set(decl["view_sources"]) != set(views):
            problems.append("view_sources(与 views 不一一对应)")
        modes = decl.get("view_project_modes")  # 值域来自声明(不手写枚举副本, F104)
        if not (isinstance(modes, list) and modes and all(isinstance(m, str) for m in modes)):
            problems.append("view_project_modes")
        for name, spec in (decl.get("view_sources") or {}).items():
            if isinstance(spec, dict) and (not isinstance(modes, list) or spec.get("project") not in modes):
                problems.append(f"view_sources.{name}.project")
    texts = decl.get("texts")
    if isinstance(texts, dict) and isinstance(texts.get("zh"), dict) and isinstance(texts.get("en"), dict) \
            and set(texts["zh"]) != set(texts["en"]):
        problems.append("texts(zh/en 键集不同)")
    parity = decl.get("board_parity")
    if isinstance(parity, dict) and not (isinstance(parity.get("write_exceptions"), list) and isinstance(parity.get("readonly_pages"), list)):
        problems.append("board_parity")
    for name in ("ok", "refused", "usage", "collect_failed"):
        if not isinstance((decl.get("exit_codes") or {}).get(name), dict) or not isinstance(decl["exit_codes"][name].get("code"), int):
            problems.append(f"exit_codes.{name}")
    if problems:
        raise SchemaLoadError(f"{WHERE} 未声明齐: {sorted(set(problems))}")
    _DECL = decl
    return decl


def contract_version() -> str:
    return str(overview_declaration()["contract_version"])


def overview_views() -> list[str]:
    return [str(v) for v in overview_declaration()["views"]]


def _exit_code(bucket: str) -> int:
    return int(overview_declaration()["exit_codes"][bucket]["code"])


def _texts(lang: str | None) -> dict[str, Any]:
    from tools.aipos_cli.i18n import texts

    return texts(overview_declaration()["texts"], lang, where=f"{WHERE}.texts")


_EXIT_BUCKETS = {"STATE_VERSION_MISMATCH": "refused", "OVERVIEW_PROJECT_NOT_FOUND": "refused", "OVERVIEW_COLLECT_FAILED": "collect_failed"}


class AgentContractError(Exception):
    """声明的错误码(verbs.lybra_overview.error_codes)及其填充值; exit_code 按码取自声明的 exit_codes(OVERVIEW_* 用法错 = usage,
    NOT_FOUND / STATE_VERSION_MISMATCH = refused, COLLECT_FAILED = collect_failed; 治理根解析透传码 GOVERNANCE_ROOT_* = refused)。
    text: 同一码的另一种情形点名另一条声明文案键(缺省 = "error_" + 码); 指定了而声明没有 = SchemaLoadError(不回落)。"""

    def __init__(self, code: str, *, text: str | None = None, **values: Any):
        super().__init__(code)
        self.code = str(code)
        self.text = text
        self.values = values

    @property
    def exit_code(self) -> int:
        return _exit_code(_EXIT_BUCKETS.get(self.code, "usage" if self.code.startswith("OVERVIEW_") else "refused"))

    def error_section(self, lang: str | None) -> dict[str, Any]:
        """信封 error 段 {code, message, exit_code, hint}: message = 声明文案 texts.error_<code 小写>(或 self.text 点名的键)填充—— 治理根
        解析透传码 GOVERNANCE_ROOT_* 同样取本声明 texts(F144 拒因文案只有缺省语言, 透传其原文会在 --lang en 泄露 CJK; 码与解析仍是 F144
        唯一实现); 既无声明文案也未点名 = values['detail'] 原文(缺省语言), 再缺 = 码本身。"""
        from tools.aipos_cli.i18n import fill

        t = _texts(lang)
        key = self.text or ("error_" + self.code.lower().removeprefix("overview_"))
        if key in t:
            message = fill(t[key], self.values, where=f"{WHERE}.texts.{key}", lang=lang)
        elif self.text:
            raise SchemaLoadError(f"{WHERE}.texts 缺点名文案 {self.text}(码 {self.code})")
        else:
            message = str(self.values.get("detail") or self.code)
        return {"code": self.code, "message": message, "exit_code": self.exit_code, "hint": str(t["error_hint"])}


# ---------------------------------------------------------------------------
# 件①: 统一 Agent 信封
# ---------------------------------------------------------------------------

def _json_safe(value: Any) -> Any:
    """非 JSON 类型(Path / datetime / set …)先 str(), 其余原样(round-trip 一次即得可序列化结构)。"""
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def canonical_json(data: Any) -> str:
    """规范化 JSON(声明 state_version.canonical_json): 键排序 + 紧凑分隔 + ensure_ascii=False, 非 JSON 类型 str()。"""
    return json.dumps(_json_safe(data), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def state_version_of(data: Any) -> str:
    """state_version = sha256(canonical_json(data)) 前 16 位十六进制(声明 state_version.algorithm)。"""
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()[:16]


def build_agent_envelope(verb: str, data: Any, *, ok: bool = True, error: dict[str, Any] | None = None,
                         idempotency_key: str | None = None, request: dict[str, Any] | None = None,
                         view: str | None = None) -> dict[str, Any]:
    """统一 Agent 信封(声明 envelope_fields): contract_version / verb / request / ok / state_version / generated_at / idempotency_key /
    data / error。ok=False: state_version = None, data = None, error = {code, message, exit_code, hint}。
    idempotency_key 缺省 = 声明格式 `<verb>:<view>:<state_version>`(ok=False = `<verb>:<view>:<error.code>`): 同一视图同一真相 = 同一键,
    不同视图同一拒因 = 不同键。view 段 = 显式参数, 未给(None)= request["view"], 再未给 = DEFAULT_VIEW(与 --view 未传同); 显式空串是「给了」,
    原词进键、不压成缺省 home(返工 r2 F-N2 同一口径)。"""
    declared = overview_declaration().get("envelope_fields") or {}
    if set(declared) != set(ENVELOPE_FIELDS):
        raise SchemaLoadError(f"{WHERE}.envelope_fields 与信封实现不一({sorted(declared)} ≠ {sorted(ENVELOPE_FIELDS)})")
    err: dict[str, Any] | None = None
    if not ok:
        err = dict(error or {"code": "OVERVIEW_COLLECT_FAILED", "message": "", "exit_code": _exit_code("collect_failed"), "hint": ""})
    sv = state_version_of(data) if ok else None
    picked = view if view is not None else (request or {}).get("view")
    view = str(DEFAULT_VIEW if picked is None else picked)
    key = idempotency_key or f"{verb}:{view}:{sv if ok else err['code']}"  # type: ignore[index]
    generated_at = clock.iso_z()  # 时间原语唯一取当前时间(tools/aipos_cli/clock, F109 ②)
    return {"contract_version": contract_version(), "verb": verb, "request": request, "ok": bool(ok), "state_version": sv,
            "generated_at": generated_at, "idempotency_key": key, "data": _json_safe(data) if ok else None, "error": err}


def verify_expected_state_version(current: str | None, expected: str | None) -> bool:
    """fail-closed: expected 缺省(None / 空)= 不检查; 给了必须与 current 精确相等(不做时间字段剔除 = 不另写推导),
    不等 / 形状不是 16 位十六进制 = AgentContractError("STATE_VERSION_MISMATCH")。"""
    if expected is None or expected == "":
        return True
    expected = str(expected).strip()
    if not _STATE_VERSION_RE.match(expected) or current is None or str(current) != expected:
        raise AgentContractError("STATE_VERSION_MISMATCH", expected=expected, current=current)
    return True


# ---------------------------------------------------------------------------
# 件②: 无头总览(纯本地只读; 数据 = 单源收集器原样)
# ---------------------------------------------------------------------------

def _home(home_root: str | Path | None) -> tuple[Path, str]:
    """home 根 = workspace_config.resolve_home_root_with_source 同一梯(--home-root > LYBRA_HOME_ROOT > 全局配置 > 缺省)。"""
    from tools.aipos_cli.workspace_config import resolve_home_root_with_source

    root, source = resolve_home_root_with_source(explicit_root=home_root)
    return Path(root), source  # source = 双语来源说明(Localized / str), 出声点 i18n.pick 按语言取


def _pick_project(root: Path, project: str | None) -> dict[str, Any] | None:
    """按名选项目(任何注册项目, 含隐藏)= 否则首个可见未暂停 = 否则首个可见 = 否则 None(board_pages._pick_entry 同一规则, 不另写)。"""
    from tools.aipos_cli.board_pages import _pick_entry, home_entries, visible_entries

    home = home_entries(root)
    shown, _hidden = visible_entries(home, False)
    return _pick_entry(home, shown, project)


def _command_subparser(root: argparse.ArgumentParser, argv: list[str]) -> argparse.ArgumentParser:
    """沿 argv 的命令词向下取最末子解析器(子命令组 choices 含该词即下探, 遇参数词即停)。"""
    current: argparse.ArgumentParser = root
    for token in argv:
        if token.startswith("-"):
            break
        subs = [a for a in current._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs or token not in subs[0].choices:
            break
        current = subs[0].choices[token]
    return current


def board_retirement() -> dict[str, Any]:
    """AIPOS-F305 件①: 看板退役声明唯一读取口(verbs.lybra_overview.board_retirement): mode / default_no_board / legacy_opt_in_flag /
    compat_flag / replacement_entry / replacement_agent / deprecation_notice{zh,en}(i18n 标准双语块, 经 texts 读)。缺键 / 形不合 / 英文含 CJK
    = SchemaLoadError(不猜缺省; Agent 面 --lang en 零 CJK 由单源保证)。serve start|install --with-board 与 lybra board 的退役提示、parity
    视图 data.board_retirement 都只从这里取。AIPOS-F314: mode=retired(看板已彻底移除, --with-board / lybra board = fail-closed 退出码 1)。"""
    from tools.aipos_cli.i18n import check_block, has_cjk

    block = overview_declaration().get("board_retirement")
    where = f"{WHERE}.board_retirement"
    if not isinstance(block, dict):
        raise SchemaLoadError(f"{where} 未声明")
    problems: list[str] = []
    for key in ("mode", "legacy_opt_in_flag", "compat_flag", "replacement_entry", "replacement_agent"):
        if not (isinstance(block.get(key), str) and block[key].strip()):
            problems.append(key)
    for key in ("legacy_opt_in_flag", "compat_flag"):
        if isinstance(block.get(key), str) and not block[key].startswith("--"):
            problems.append(f"{key}(须为 -- 旗标)")
    if not isinstance(block.get("default_no_board"), bool):
        problems.append("default_no_board(须为布尔)")
    if block.get("legacy_opt_in_flag") == block.get("compat_flag"):
        problems.append("legacy_opt_in_flag / compat_flag 须为不同旗标")
    check_block(block.get("deprecation_notice"), where=f"{where}.deprecation_notice")
    notice_en = str(block["deprecation_notice"].get("en", {}).get("notice", ""))
    if not notice_en.strip():
        problems.append("deprecation_notice.en.notice(空)")
    if has_cjk(notice_en):
        problems.append("deprecation_notice.en.notice(含 CJK)")
    if str(block.get("legacy_opt_in_flag")) not in notice_en or str(block.get("replacement_entry")) not in notice_en \
            or str(block.get("replacement_agent")) not in notice_en:
        problems.append("deprecation_notice.en.notice(须点名 legacy_opt_in_flag / replacement_entry / replacement_agent)")
    if problems:
        raise SchemaLoadError(f"{where} 声明不合: {sorted(set(problems))}")
    return dict(block)


RETIREMENT_NOTICE_KEY = "notice"  # deprecation_notice 双语块内的唯一叶子键(serve --with-board / lybra board 出声同一句)


def board_deprecation_notice(lang: str | None = None) -> str:
    """看板废弃提示(单源双语, 一句): serve start|install --with-board 与 lybra board 顶层子命令向 stderr 输出的就是这一句; lang 缺省 = 缺省语言。"""
    from tools.aipos_cli.i18n import texts

    block = board_retirement()
    return str(texts(block["deprecation_notice"], lang, where=f"{WHERE}.board_retirement.deprecation_notice")[RETIREMENT_NOTICE_KEY])


def _probe(parser: argparse.ArgumentParser, argv: list[str]) -> bool:
    """argv 在解析器真实可解析(parse_args 只解析不执行; argparse 层错误 = SystemExit → False)。parity_board 与 agent_entry_board 共用。"""
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(list(argv))
    except SystemExit:
        return False
    return True


def _has_delegation_flag(parser: argparse.ArgumentParser, argv: list[str]) -> bool:
    """该子命令带 --delegation-id = AIPOS-F303 受托路径可用(parity_board 与 agent_entry_board 共用)。"""
    sub = _command_subparser(parser, list(argv))
    return any("--delegation-id" in getattr(a, "option_strings", []) for a in sub._actions)


def parity_board() -> dict[str, Any]:
    """看板能力对等矩阵(声明 board_parity)+ 当场核验: 每条 argv 在 aipos_cli.build_parser 真实可解析(parse_ok), 写例外另给
    delegation_flag(该子命令带 --delegation-id = AIPOS-F303 受托路径可用)。只解析不执行。AIPOS-F305: 附看板退役声明 board_retirement
    (原样 + opt_in_flag_parse_ok / compat_flag_parse_ok = 声明旗标在 serve start / serve install 解析器当场可解析)。"""
    from tools.aipos_cli.aipos_cli import build_parser

    parity = overview_declaration()["board_parity"]
    parser = build_parser()

    def probe(argv: list[str]) -> bool:
        return _probe(parser, argv)

    def delegation_flag(argv: list[str]) -> bool:
        return _has_delegation_flag(parser, argv)

    writes = [{**entry, "parse_ok": all(probe(a) for a in entry["argv"]),
               "delegation_flag": any(delegation_flag(a) for a in entry["argv"])} for entry in parity["write_exceptions"]]
    pages = [{**entry, "parse_ok": all(probe(a) for a in entry["argv"])} for entry in parity["readonly_pages"]]
    retirement = board_retirement()
    opt_in = str(retirement["legacy_opt_in_flag"])
    compat = str(retirement["compat_flag"])
    retirement = {**retirement,
                  "opt_in_flag_parse_ok": all(probe(a) for a in (["serve", "start", opt_in], ["serve", "install", "--dry-run", opt_in])),
                  "compat_flag_parse_ok": all(probe(a) for a in (["serve", "start", compat], ["serve", "install", "--dry-run", compat]))}
    return {"description": str(parity["description"]), "write_exceptions": writes, "readonly_pages": pages,
            "board_retirement": retirement,
            "all_parse_ok": all(e["parse_ok"] for e in writes + pages) and retirement["opt_in_flag_parse_ok"]
            and retirement["compat_flag_parse_ok"]}


# ---------------------------------------------------------------------------
# AIPOS-F307 件②: Personal Agent 自描述入口(view=agent-entry)
# ---------------------------------------------------------------------------

AGENT_ENTRY_CAPABILITY_FIELDS = ("key", "argv", "access")  # 每条能力的必备字段(preview_argv / values 可选)


def agent_entry_declaration() -> dict[str, Any]:
    """verbs.lybra_overview.agent_entry 声明唯一读取口(fail-closed, 不猜缺省): 技能(skill_name / skill_relpath / distribution_id)+
    角色 role + 驱动模式 driver_mode + 边界 boundaries(非空布尔表)+ access_modes(非空)+ capabilities(按组的非空列表; 每条 key / argv 为非空
    字符串串, access ∈ access_modes; 写能力(access ≠ read)另给 preview_argv = 预演形(不得含 --confirm, 须与 argv 不同), 子命令本无两跳旗标的写能力
    改以 no_preview_reason 点名; 读能力两者都不带)+ parse_values(模板里出现的
    每个尖括号占位都登记, 条目 values 可覆盖)+ texts(i18n 标准双语块: zh/en 键集同, en 零 CJK; texts.<lang>.groups 覆盖每个能力组、
    texts.<lang>.access 覆盖每种 access_modes、texts.<lang>.boundaries 覆盖每条边界键)。任何不合 = SchemaLoadError。"""
    from tools.aipos_cli.i18n import check_block, has_cjk

    block = overview_declaration().get("agent_entry")
    where = f"{WHERE}.agent_entry"
    if not isinstance(block, dict):
        raise SchemaLoadError(f"{where} 未声明")
    problems: set[str] = set()
    for key in ("skill_name", "skill_relpath", "distribution_id", "role", "driver_mode"):
        if not (isinstance(block.get(key), str) and block[key].strip()):
            problems.add(key)
    boundaries = block.get("boundaries")
    if not (isinstance(boundaries, dict) and boundaries and all(isinstance(v, bool) for v in boundaries.values())):
        problems.add("boundaries(须为非空布尔表)")
        boundaries = {}
    modes = block.get("access_modes")
    if not (isinstance(modes, list) and modes and all(isinstance(m, str) and m for m in modes)):
        problems.add("access_modes")
        modes = []
    if "read" not in modes:
        problems.add("access_modes(须含 read)")
    values = block.get("parse_values")
    if not (isinstance(values, dict) and values and all(isinstance(k, str) and k and isinstance(v, str) for k, v in values.items())):
        problems.add("parse_values")
        values = {}
    caps = block.get("capabilities")
    if not (isinstance(caps, dict) and caps and all(isinstance(v, list) for v in caps.values())):
        problems.add("capabilities(须为非空分组表)")
        caps = {}
    for group, entries in caps.items():
        if not entries:
            problems.add(f"capabilities.{group}(空组)")
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not (isinstance(entry.get("key"), str) and entry["key"].strip()):
                problems.add(f"capabilities.{group}[](条目缺 key)")
                continue
            tag = f"capabilities.{group}.{entry['key']}"
            if entry.get("access") not in modes:
                problems.add(f"{tag}.access")
            if entry.get("access") != "read" and "preview_argv" not in entry \
                    and not (isinstance(entry.get("no_preview_reason"), str) and entry["no_preview_reason"].strip()):
                problems.add(f"{tag}.preview_argv(写能力须给预演形, 或 no_preview_reason 点名子命令无两跳旗标)")
            if entry.get("access") == "read" and ("preview_argv" in entry or "no_preview_reason" in entry):
                problems.add(f"{tag}(读能力不带 preview_argv / no_preview_reason)")
            for field in ("argv", "preview_argv"):
                if field == "preview_argv" and field not in entry:
                    continue  # 写能力的预演形 / no_preview_reason 要求已在上方核过
                argv = entry.get(field)
                if not (isinstance(argv, list) and argv and all(isinstance(t, str) and t for t in argv)):
                    problems.add(f"{tag}.{field}")
                    continue
                if field == "preview_argv" and ("--confirm" in argv or argv == entry.get("argv")):
                    problems.add(f"{tag}.preview_argv(不得含 --confirm / 须与 argv 不同)")
                extra = entry.get("values")
                if extra is not None and not isinstance(extra, dict):
                    problems.add(f"{tag}.values")
                    extra = None
                extra = extra or {}
                for token in argv:
                    for holder in _ARG_PLACEHOLDER_RE.findall(token):
                        if holder not in values and holder not in extra:
                            problems.add(f"{tag}.{field}(占位 {holder} 未登记 parse_values)")
    texts_block = block.get("texts")
    try:
        check_block(texts_block, where=f"{where}.texts")
    except SchemaLoadError as exc:
        problems.add(f"texts({exc})")
        texts_block = None
    for lang in ("zh", "en"):
        table = texts_block.get(lang) if isinstance(texts_block, dict) else None
        table = table if isinstance(table, dict) else {}
        for name, keys in (("groups", caps), ("access", modes), ("boundaries", boundaries)):
            if not (isinstance(table.get(name), dict) and table[name]) or set(table[name]) != set(keys):
                problems.add(f"texts.{lang}.{name}(须恰好覆盖声明的 {sorted(keys)})")
        if lang == "en":
            if has_cjk(json.dumps(table, ensure_ascii=False)):
                problems.add("texts.en(含 CJK)")
        for key in ("skill_line", "missing_skill_line", "role_line", "boundaries_line", "capability_line", "yes", "no"):
            if not (isinstance(table.get(key), str) and table[key].strip()):
                problems.add(f"texts.{lang}.{key}")
    if problems:
        raise SchemaLoadError(f"{where} 声明不合: {sorted(problems)}")
    return block


def _skill_file_root() -> Path:
    """技能文件所在的产品树(schema 同根); 单独成函数只为夹具可替换(缺件分支), 实现唯一。"""
    from tools.schema_loader import code_repo_schema_root

    return code_repo_schema_root()


def agent_entry_board(home_root: str | Path) -> dict[str, Any]:
    """view=agent-entry 的 data(AIPOS-F307 件②): 声明原样(skill_name / skill_relpath / distribution_id / role / driver_mode / boundaries /
    access_modes)+ capabilities 每条当场在 aipos_cli.build_parser 核验(占位按 parse_values 覆以条目 values 替换; parse_ok = argv 与
    preview_argv 都可解析; delegation_flag = 该子命令带 --delegation-id; command = 规范化命令串)+ 动态附带 home_root /
    active_delegation_count(owner_delegation.list_delegations(home_root, status=active) 的条数, 不带任何受托内容)/ board_retirement
    (mode / default_no_board / replacement_entry / replacement_agent, 取 board_retirement 声明)/ skill_exists(代码仓内 skill_relpath
    是否存在, 与分发落点无关)/ all_parse_ok。只读: 不连门、不取凭据值、不写任何根。"""
    from tools.aipos_cli.aipos_cli import build_parser
    from tools.aipos_cli.owner_delegation import list_delegations

    decl = agent_entry_declaration()
    parser = build_parser()
    base_values = dict(decl["parse_values"])

    def substitute(tokens: list[str], values: dict[str, str]) -> list[str]:
        out: list[str] = []
        for token in tokens:
            for holder, value in values.items():
                token = token.replace(holder, value)
            out.append(token)
        return out

    capabilities: dict[str, list[dict[str, Any]]] = {}
    for group, entries in decl["capabilities"].items():
        rows: list[dict[str, Any]] = []
        for entry in entries:
            values = {**base_values, **(entry.get("values") or {})}
            argv = substitute(entry["argv"], values)
            preview = substitute(entry["preview_argv"], values) if "preview_argv" in entry else None
            row: dict[str, Any] = {"key": entry["key"], "access": entry["access"], "argv": list(entry["argv"]),
                                   "command": "lybra " + " ".join(substitute(entry["argv"], entry.get("values") or {})),
                                   "parse_ok": _probe(parser, argv) and (preview is None or _probe(parser, preview)),
                                   "delegation_flag": _has_delegation_flag(parser, argv)}
            if preview is not None:
                row["preview_argv"] = list(entry["preview_argv"])
                row["preview_command"] = "lybra " + " ".join(substitute(entry["preview_argv"], entry.get("values") or {}))
            if "no_preview_reason" in entry:
                row["no_preview_reason"] = entry["no_preview_reason"]
            rows.append(row)
        capabilities[group] = rows
    retirement = board_retirement()
    root = Path(home_root)
    return {"skill_name": decl["skill_name"], "skill_relpath": decl["skill_relpath"], "distribution_id": decl["distribution_id"],
            "role": decl["role"], "driver_mode": decl["driver_mode"], "boundaries": dict(decl["boundaries"]),
            "access_modes": list(decl["access_modes"]), "capabilities": capabilities,
            "home_root": str(root), "active_delegation_count": len(list_delegations(root, status="active")),
            "board_retirement": {k: retirement[k] for k in ("mode", "default_no_board", "replacement_entry", "replacement_agent")},
            "skill_exists": (_skill_file_root() / str(decl["skill_relpath"])).is_file(),
            "all_parse_ok": all(row["parse_ok"] for rows in capabilities.values() for row in rows)}


def collect_headless_overview(home_root: str | Path | None, *, view: str = "home", project: str | None = None,
                              show_all: bool = False) -> dict[str, Any]:
    """无头总览(纯本地只读): 返回 {home_root, home_source, project, data}; data = 该视图的单源收集器输出原样(view_sources)。
    view 不在清单 / project 视图缺项目 / 不取项目的视图给了项目 = AgentContractError(声明码); 项目未注册 = OVERVIEW_PROJECT_NOT_FOUND
    (project 视图 = collect_project 自己的 unknown_project 判定原样); 收集器读不出 = OVERVIEW_COLLECT_FAILED。
    setup 视图项目选取 = board_pages._pick_entry 同一规则(_pick_project: 显式 --project = 任何已注册项目 > 首个可见未暂停 > 首个可见; 不读活动项目;
    --workspace-root 治理根声明项目的采用在 _resolve_request), home 根下无可见项目可选 = OVERVIEW_PROJECT_REQUIRED(专用文案
    error_project_required_setup, 返工 r2 F-N1 / F-N3)。
    view: 缺省只在签名层(未传 = home); 显式空串 / None 不回落缺省, 照常进 views 清单核验 = OVERVIEW_VIEW_INVALID(返工 r2 F-N2)。"""
    decl = overview_declaration()
    view = str(view)
    if view not in decl["views"]:
        raise AgentContractError("OVERVIEW_VIEW_INVALID", view=view, views=" | ".join(decl["views"]))
    takes = str(decl["view_sources"][view]["project"])
    if takes == "required" and not project:
        raise AgentContractError("OVERVIEW_PROJECT_REQUIRED")
    if takes == "none" and project:
        raise AgentContractError("OVERVIEW_PROJECT_UNEXPECTED", view=view)
    root, source = _home(home_root)
    project = str(project) if project else None
    try:
        if view == "home":
            from tools.aipos_cli.board_home import collect_home

            data = collect_home(root, show_all=show_all)
        elif view == "projects":
            from tools.aipos_cli.board_pages import collect_overview

            data = collect_overview(root, show_all=show_all)
        elif view == "onboarding":
            from tools.aipos_cli.board_pages import collect_onboarding

            data = collect_onboarding(root, show_all=show_all)
        elif view == "project":
            from tools.aipos_cli.board_pages import collect_project

            data = collect_project(root, project=project, show_all=show_all)
            if data.get("unknown_project"):
                raise AgentContractError("OVERVIEW_PROJECT_NOT_FOUND", project=project, home_root=str(root))
        elif view == "envelopes":
            from tools.aipos_cli.envelope_board import collect_envelopes

            data = collect_envelopes(root)
            if project:
                if _pick_project(root, project) is None:
                    raise AgentContractError("OVERVIEW_PROJECT_NOT_FOUND", project=project, home_root=str(root))
                data = {**data, "requested_project": project,
                        "projects": [e for e in data["projects"] if str(e["project"]) == project]}
        elif view == "setup":
            from tools.aipos_cli.board_pages import collect_setup

            entry = _pick_project(root, project)
            if entry is None:
                if project:
                    raise AgentContractError("OVERVIEW_PROJECT_NOT_FOUND", project=project, home_root=str(root))
                raise AgentContractError("OVERVIEW_PROJECT_REQUIRED", text="error_project_required_setup", home_root=str(root))
            project = str(entry["name"])
            data = collect_setup(Path(entry["root"]), None)
        elif view == "parity":
            data = parity_board()
        elif view == AGENT_ENTRY_VIEW:
            data = agent_entry_board(root)
        else:  # 声明有、实现无 = 声明与实现不符, 不猜
            raise SchemaLoadError(f"{WHERE}: view {view!r} 声明了但 collect_headless_overview 未分派")
    except (AgentContractError, SchemaLoadError):
        raise
    except (OSError, ValueError, LookupError) as exc:
        raise AgentContractError("OVERVIEW_COLLECT_FAILED", error=f"{type(exc).__name__}: {exc}") from exc
    return {"home_root": root, "home_source": source, "project": project, "data": data}


# ---------------------------------------------------------------------------
# 件③: CLI 薄壳(aipos_cli.main 把 `lybra overview` 分派到此)
# ---------------------------------------------------------------------------

def _workspace_root_home_source() -> str:
    """--workspace-root 推导的 home 根(注册了该治理根的上一级目录)的来源文案 = texts.home_source_workspace_root(双语 Localized,
    出声点 render_overview_text 经 pick 按 --lang 取面)。不用 home_projects 的 home_source: 它是 explicit 那条(枚举时把上一级当显式根
    喂入 = 「显式 --home-root」, 既非事实又只有缺省语言一面, F304 返工 F-3-1)。"""
    from tools.aipos_cli.i18n import block_localize

    return block_localize(overview_declaration()["texts"], "home_source_workspace_root", where=f"{WHERE}.texts")


def _resolve_request(args: Any) -> tuple[Path, str, str | None]:
    """(home 根, 来源说明, 项目名)。--workspace-root(全局与子命令级同义, aipos_cli 已合并到 args.workspace_root)给了 = 其治理根经
    resolve_governance_root 同一实现解析(F144 拒因原码透传, 文案 = 本声明 texts 双语); 其 project.json#project = --project 缺省值(仅 project /
    envelopes / setup 视图采用; 两处不同 = OVERVIEW_PROJECT_CONFLICT; view=project 而治理根未声明项目 = OVERVIEW_PROJECT_NOT_FOUND);
    --home-root 缺省时 home 根 = 注册了该治理根的上一级目录(未注册 = 照常梯解析)。跨项目视图只据此定位 home 根。
    来源说明 = 双语来源(Localized / str), 出声点按语言取。"""
    from tools.aipos_cli.owner_inbox import home_projects
    from tools.aipos_cli.workspace_config import ProjectTargetError, resolve_governance_root

    explicit_ws = getattr(args, "workspace_root", None)
    home_flag = getattr(args, "home_root", None)
    project = getattr(args, "project", None) or None
    raw_view = getattr(args, "view", None)
    view = str(DEFAULT_VIEW if raw_view is None else raw_view)  # 只有未传 --view 才取缺省; 显式空串原样往下传(返工 r2 F-N2)
    views = overview_views()
    takes = str(overview_declaration()["view_sources"][view]["project"]) if view in views else None
    explicit_ws = merge_explicit(explicit_ws, getattr(args, "global_workspace_root", None))
    if explicit_ws is None:
        root, source = _home(home_flag)
        return root, source, project
    try:
        resolved = resolve_governance_root(explicit_ws, established=True, declared_sources=False)
    except ProjectTargetError as exc:
        raise AgentContractError(str(exc.code), workspace_root=str(explicit_ws)) from exc
    gov_root = Path(resolved["project_root"])
    # 解析器 _hit 已容错读 project(缺文件 / 缺键 / 读不出 = None); 不在此重读——重读对未声明项目的治理根抛 ValueError 裸崩(无信封,
    # 连不取项目的视图也崩), 声明 = view=project 时 OVERVIEW_PROJECT_NOT_FOUND, 其余视图只用它定位 home 根
    declared = resolved.get("project")
    if takes in ("required", "optional"):
        if declared:
            if project and project != declared:
                raise AgentContractError("OVERVIEW_PROJECT_CONFLICT", project=project, declared=declared)
            project = declared
        elif takes == "required" and not project:
            raise AgentContractError("OVERVIEW_PROJECT_NOT_FOUND", text="error_project_undeclared", home_root=str(gov_root))
    if home_flag:
        root, source = _home(home_flag)
    else:
        parent = gov_root.parent
        enumerated = home_projects(parent)
        if any(Path(p["root"]).resolve() == gov_root.resolve() for p in enumerated["projects"]):
            root, source = parent, _workspace_root_home_source()
        else:
            root, source = _home(None)
    return root, source, project


def merge_explicit(sub_value: Any, global_value: Any) -> str | None:
    """全局 `lybra --workspace-root X overview` 与子命令级同义(workspace_config.merge_workspace_root_flags 唯一实现; 两处不同 = 拒)。"""
    from tools.aipos_cli.workspace_config import ProjectTargetError, merge_workspace_root_flags

    try:
        return merge_workspace_root_flags(global_value, sub_value)
    except ProjectTargetError as exc:
        raise AgentContractError(str(exc.code), global_root=str(global_value), sub_root=str(sub_value)) from exc


def run_overview_cli(args: Any) -> int:
    """`lybra overview` 主流程: 返回进程退出码(声明 exit_codes)。--json = 始终输出信封(含拒因); 文本 = 精炼摘要(--lang en 零 CJK),
    拒因走 stderr `CODE: message`。"""
    import sys

    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.renderer import render_json

    lang = resolve_language(args)
    as_json = bool(getattr(args, "json", False))
    raw_view = getattr(args, "view", None)
    view = str(DEFAULT_VIEW if raw_view is None else raw_view)  # 未传 --view = 缺省 home; 显式空串 = 非法视图, 不静默当缺省(返工 r2 F-N2)
    show_all = bool(getattr(args, "show_all", False))
    expected = getattr(args, "expected_state_version", None)

    def fail(err: AgentContractError) -> int:
        section = err.error_section(lang)
        if as_json:
            print(render_json(build_agent_envelope(OVERVIEW_VERB, None, ok=False, error=section, view=view,
                                                   request={"view": view, "project": getattr(args, "project", None), "show_all": show_all,
                                                            "home_root": getattr(args, "home_root", None)})))
        else:
            # 治理根透传码(F144)的 message 本身已以码开头(原文照转), 不重复前缀
            print(section["message"] if section["message"].startswith(f"{err.code}:") else f"{err.code}: {section['message']}", file=sys.stderr)
            print(section["hint"], file=sys.stderr)
        return int(section["exit_code"])

    try:
        root, source, project = _resolve_request(args)

        def collect() -> dict[str, Any]:
            return collect_headless_overview(root, view=view, project=project, show_all=show_all)

        if view == DEFAULT_VIEW and not as_json:  # AIPOS-F353: 首页先列各项目发给总顾问的交接; 汇总限时, 先给已有部分
            from tools.aipos_cli.handoff_cli import budget_line, entry_deadline, entry_lines, entry_view, within

            deadline = entry_deadline(bool(getattr(args, "full", False)) or bool(expected))
            home = _home(root)[0]
            print("\n".join([*entry_lines(entry_view(None, home_root=home), lang), ""]), flush=True)
            finished, result = within(deadline, collect)
            if not finished:
                print(budget_line("budget_part_overview", f"lybra overview --home-root {shlex.quote(str(home))} --full", lang))
                return 0
        else:
            result = collect()
        envelope = build_agent_envelope(OVERVIEW_VERB, result["data"], view=view, request={
            "view": view, "project": result["project"], "show_all": show_all, "home_root": str(result["home_root"])})
        verify_expected_state_version(envelope["state_version"], expected)
    except AgentContractError as err:
        return fail(err)
    if as_json:
        print(render_json(envelope))
        return 0
    print(render_overview_text(envelope, lang, home_source=source))
    return 0


def render_overview_text(envelope: dict[str, Any], lang: str | None, *, home_source: str = "") -> str:
    """文本模式精炼摘要(声明 texts; 只读单源输出的现成字段, 不另算)。home_source = home 根来源说明: 双语 Localized(按 lang 取面)
    或普通 str; 本函数自己拼的每个字都来自 _texts(lang)。"""
    from tools.aipos_cli.i18n import fill, pick

    t = _texts(lang)
    req = envelope.get("request") or {}
    data = envelope.get("data") or {}
    view = str(req.get("view"))

    def line(key: str, values: dict[str, Any]) -> str:
        return fill(t[key], values, where=f"{WHERE}.texts.{key}", lang=lang)

    yes, no = str(t["parity_ok"]), str(t["parity_bad"])
    out = [line("title", {"view": view}),
           line("home_root_line", {"home_root": req.get("home_root"), "source": pick(home_source, lang)}),
           line("state_line", {"state_version": envelope["state_version"], "contract_version": envelope["contract_version"]})]
    projects = data.get("projects")
    if view == "home":
        out.append(line("cards_line", {"count": len(data.get("cards") or []), "asks": data.get("asks_total", 0),
                                       "hidden": len(data.get("hidden") or [])}))
    elif view == "projects":
        out.append(line("projects_line", {"count": len(projects or []), "hidden": len(data.get("hidden") or [])}))
    if isinstance(projects, list) and view in ("home", "projects", "onboarding"):
        for entry in projects:
            if isinstance(entry, dict) and (entry.get("project") or entry.get("name")):
                name = entry.get("project") or entry.get("name")
                root = entry.get("root") or (Path(str(req.get("home_root"))) / str(name))
                out.append(line("project_line", {"project": name, "root": root})
                            + (f" ({t['paused']})" if entry.get("paused") else ""))
    if view == "project":
        selected = data.get("selected")
        if selected:
            out.append(line("selected_line", {"project": selected["project"], "root": selected.get("root") or (Path(str(req.get("home_root"))) / str(selected["project"]))}))
            totals = ((selected.get("stats") or {}).get("totals") or {})
            out.append(line("stats_line", {"inflight": totals.get("inflight", 0), "todo": totals.get("todo", 0), "closed": totals.get("closed", 0)}))
        if data.get("unknown_subproject"):
            out.append(line("unknown_subproject", {"subproject": data["unknown_subproject"]}))
    elif view == "envelopes":
        for entry in projects or []:
            if entry.get("error"):
                out.append(f"- {entry.get('project')}: {line('envelope_error', {'error': entry['error']})}")
            else:
                out.append(line("envelopes_line", {"project": entry.get("project"), "envelopes": len(entry.get("envelopes") or []),
                                                   "authorizations": len(entry.get("authorizations") or [])}))
    elif view == "setup":
        out.append(line("setup_project_line", {"project": req.get("project")}))  # 所检查的项目(多项目 home 根下辨别对象, 返工 r2 F-N4)
        summary = data.get("summary") or {}
        blocking = [str(it.get("id")) for it in (data.get("rows") or []) if it.get("status") == "fail"]
        out.append(line("setup_line", {"verdict": summary.get("state"), "ok": (summary.get("counts") or {}).get("ok", 0),
                                       "fail": (summary.get("counts") or {}).get("fail", 0), "warn": (summary.get("counts") or {}).get("warn", 0),
                                       "blocking": ", ".join(blocking) or "-"}))
    elif view == "parity":
        for entry in data.get("write_exceptions") or []:
            out.append(line("parity_line", {"kind": t["kind_write"], "key": entry["key"], "command": entry["cli_command"],
                                            "parse_ok": yes if entry["parse_ok"] else no,
                                            "delegated": entry["delegated_support"] if entry["delegation_flag"] else "owner_only"}))
        for entry in data.get("readonly_pages") or []:
            out.append(line("parity_line_page", {"kind": t["kind_page"], "page": entry["page"], "path": entry["path"],
                                                 "command": entry["cli_command"], "parse_ok": yes if entry["parse_ok"] else no}))
        retirement = data.get("board_retirement")
        if isinstance(retirement, dict):  # AIPOS-F305: 看板退役声明一行(旗标解析核验结果同列)
            out.append(line("parity_line_retirement", {"kind": t["kind_retirement"], "flag": retirement.get("legacy_opt_in_flag"),
                                                        "entry": retirement.get("replacement_entry"), "agent": retirement.get("replacement_agent"),
                                                        "parse_ok": yes if retirement.get("opt_in_flag_parse_ok") else no}))
    elif view == AGENT_ENTRY_VIEW:
        out.extend(_render_agent_entry_lines(data, lang))
    out.append(str(t["json_hint"]))
    return "\n".join(out)


def _render_agent_entry_lines(data: dict[str, Any], lang: str | None) -> list[str]:
    """view=agent-entry 文本模式(AIPOS-F307): 精炼清单 = Skill 行(不在位点名期望路径)· 角色 / 驱动模式 / 在册受托数 / 看板模式 · 边界一行 ·
    每条能力一行(组标签 + 规范化命令 + 解析结果 + 访问级别)。每个字都来自 agent_entry.texts(声明单源, --lang en 零 CJK); 边界按声明顺序列。"""
    from tools.aipos_cli.i18n import fill, texts

    where = f"{WHERE}.agent_entry.texts"
    t = texts(agent_entry_declaration()["texts"], lang, where=where)

    def line(key: str, values: dict[str, Any]) -> str:
        return fill(t[key], values, where=f"{where}.{key}", lang=lang)

    yes, no = str(t["yes"]), str(t["no"])
    exists = bool(data.get("skill_exists"))
    retirement = data.get("board_retirement") or {}
    out = [line("skill_line", {"skill_name": data.get("skill_name"), "skill_relpath": data.get("skill_relpath"),
                               "exists": yes if exists else no})]
    if not exists:
        out.append(line("missing_skill_line", {"skill_relpath": data.get("skill_relpath")}))
    out.append(line("role_line", {"role": data.get("role"), "driver_mode": data.get("driver_mode"),
                                   "count": int(data.get("active_delegation_count") or 0), "mode": retirement.get("mode")}))
    out.append(line("boundaries_line", {"boundaries": "; ".join(str(t["boundaries"][k]) for k in (data.get("boundaries") or {})) or "-"}))
    groups = data.get("capabilities") or {}
    for group in groups:
        for row in groups[group]:
            out.append(line("capability_line", {"group": t["groups"].get(group, group), "command": row.get("command"),
                                                "parse_ok": yes if row.get("parse_ok") else no,
                                                "access": t["access"].get(str(row.get("access")), str(row.get("access")))}))
    return out
