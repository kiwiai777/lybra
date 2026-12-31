"""AIPOS-F331 件④–⑧ — 临时目录的归属、清单、确认后删除、自动清理(`lybra project scratch …`)。

一句话: 任何临时目录都答得出「哪张卡的、干什么用、何时可删」; 删除只按先看过的清单做, 判不准一律不删。

单一真相(不另立第二份):
- 归属 = file_layout 推导的卡工作目录(标准工作根下一张卡一个条目; 旧草稿根按小写卡号)与 project.json validation_roots(主机 / base / 卡 / run);
  目录里的标记 validation_root_helper.SCRATCH_MARKER 只供辨认与互相印证, 从不单凭它放行删除。手建目录 = project.json scratch.entries(登记)。
- 卡状态 / 终态 = 队列与 enums queue_state(worktree_cleanup.cleanup_declaration 投影); 承继 = worktree_cleanup.carry_referrers。
- 禁区 = roles.schema write_boundary.validation_root.forbidden_bases(validation_root.base_problems); 主机 / ssh 别名 / 指纹 = validation_roots 声明。
- 列举 / 复核 / 删除 = validation_root_helper.scratch_scan / scratch_inspect / scratch_delete(本机直接调用, 他机按摘要经 ssh 送入同一份)。
- 内容分类(AIPOS-F340)= config.schema scratch.content + project.json scratch.cache_rules, 解释器 validation_root_helper.ContentRules: 只有明确可再生的缓存可清,
  安装包 / 签名材料 / 日志报告 / 源码 / 认不出的一律留下(没有缓存可清 = 待确认: 归档, 或 Owner 点名)。目录被引用、在保留期内时, 其中没被点到的缓存仍可单独清。
- 归档 / 恢复 / 归档后回收(AIPOS-F339)= scratch_archive; 回收仍走本文件的 execute(同一套记录、续做与落账)。
- 缺省值与上限 = config.schema project_json.scratch; 文案与出口码 = verbs.schema verbs.lybra_project_scratch; 记录 = record_writer 唯一写入口。
"""
from __future__ import annotations

import base64
import bisect
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tools.aipos_cli import reference_index
from tools.aipos_cli import validation_root as vr
from tools.aipos_cli import validation_root_helper as helper

VERB = "lybra_project_scratch"
WRITE_ACTIONS = ("register", "keep", "release", "set-retention", "set-archive-root", "set-auto-reclaim", "set-cache-rule", "set-duplicate-rule")
_RULE_KEYS = {"set-cache-rule": "cache_rules", "set-duplicate-rule": "duplicate_rules"}
CLEARABLE, KEEP, PENDING, UNREADABLE = "clearable", "keep", "pending", "unreadable"
VERDICTS = (CLEARABLE, PENDING, KEEP, UNREADABLE)
#: 这些理由护住整个目录, 护不住里面单独的几部分(可再生缓存、重复的构建包): 占用、挂载、别人的文件、登记保留与引用另按每一部分自己判(_part_problem)。
#: 没列的(没结案、有人接着做、还没收口、有在途卡要用、整个读不出等)= 里面也一律不动
_CONTENT_ONLY = frozenset({"retention", "closure_time_unknown", "referenced", "only_evidence_left", "content_kept", "git_worktree", "git_has_worktrees", "git_dirty", "git_unpushed",
                           "git_unreadable", "in_use", "foreign_owner", "mount", "marked_keep", "registered_until"})
#: 只在点名目录并加 --inside 时才算护不住里面(AIPOS-F346: 不知道是谁的目录, 平常的清理不进去)
_INSIDE_ONLY = frozenset({"owner_unknown", "owner_ambiguous", "reviewed_unknown", "looks_like_card", "marker_mismatch"})
_ENTRY_KEYS = ("host", "path", "mode", "purpose", "expires_at", "registered_by", "registered_at")
_TOKEN_PREFIX = "sc1"
_KEY_BYTES, _HASH_BYTES = 6, 9
_SUB_LIMIT = 100_000  # 一个目录最多分清这么多处引用, 再多 = 当作说不清
_ROWS_KEPT = 200
_CACHES_SHOWN = 20
_HASH_STEP = 60.0  # 每核对这么久存一次进度

#: ssh 送入的引导段(一行): 只核对收到的 helper 原文摘要, 对得上才执行(对不上 = 拒, 什么也不做)
_BOOT = ("import sys,hashlib;n,h=int(sys.argv[1]),sys.argv[2];b=sys.stdin.buffer.read(n);"
         "hashlib.sha256(b).hexdigest()==h or "
         "sys.exit('DENY [SCRATCH_HELPER_DIGEST] helper received by this host does not match the pinned digest');"
         "sys.argv=['lybra-helper']+sys.argv[3:];g={'__name__':'__main__','__file__':'lybra-helper'};exec(compile(b,'lybra-helper','exec'),g)")


class ScratchRefused(ValueError):
    """拒绝(零写入 / 零删除); code ∈ verbs.schema lybra_project_scratch.texts.*.refusals。"""

    def __init__(self, code: str, **values: Any) -> None:
        super().__init__(text(f"refusals.{code}", **values))
        self.code = code


class _RecordFailed(OSError):
    """清理记录写不成: 立即停, 不再删任何一项。"""


# ---------------------------------------------------------------------------
# 声明读取(fail-closed)
# ---------------------------------------------------------------------------

def declaration() -> dict[str, Any]:
    """config.schema project_json.scratch 唯一读取口: defaults(保留期 / 时限 / 上限)、closure_time_fields、reference_excludes。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = (((load_schema("config", code_repo_schema_root()).get("configuration_sources") or {}).get("project_json") or {})
            .get("schema") or {}).get("scratch")
    where = "config.schema.json configuration_sources.project_json.schema.scratch"
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{where} 未声明")
    defaults = decl.get("defaults")
    keys = ("retention_days", "list_seconds", "inside_seconds", "reference_seconds", "hash_seconds", "clean_seconds", "auto_seconds", "auto_grace_seconds", "max_confirm_items", "archive_seconds", "archive_segment_mb", "archive_spare_mb")
    if not isinstance(defaults, dict) or any(not isinstance(defaults.get(k), int) or isinstance(defaults[k], bool) or defaults[k] < 1 for k in keys):
        raise SchemaLoadError(f"{where}.defaults 须为 {list(keys)} 各一个正整数")
    if not isinstance(decl.get("cache_dir"), str) or not decl["cache_dir"].startswith(("/", "~/")):
        raise SchemaLoadError(f"{where}.cache_dir 须为绝对路径或 ~/ 开头")
    for key in ("closure_time_fields", "reference_excludes", "retention_words"):
        if not isinstance(decl.get(key), list) or not decl[key] or not all(isinstance(v, str) and v for v in decl[key]):
            raise SchemaLoadError(f"{where}.{key} 须为非空字符串列表")
    return decl


def content_declaration() -> dict[str, Any]:
    """config.schema project_json.scratch.content 唯一读取口: caches(缓存认法)、protected(保留物名字)、evidence_dir(草稿目录里放原始取证的子目录名)、
    copy_never(永不当作重复包的名字)。形不合 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError

    content = declaration().get("content") or {}
    broken = next((f"caches[{i}] {p}" for i, rule in enumerate(content.get("caches") or []) if (p := helper.content_rule_problem(rule))), None)
    named = content.get("protected") or {}
    if not content.get("caches") or broken or set(named) != set(helper.PROTECTED) or any(
            not named[k] or any(not re.fullmatch(r"\*?[^*?\[/]+\*?", g) for g in named[k]) for k in named):
        raise SchemaLoadError(f"config.schema.json project_json.scratch.content 不合: {broken or 'protected'}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", str(content.get("evidence_dir") or "")) or not content.get("copy_never"):
        raise SchemaLoadError("config.schema.json project_json.scratch.content 不合: evidence_dir / copy_never")
    return content


def content_spec(settings: dict[str, Any]) -> dict[str, Any]:
    """送给 helper 的内容分类声明: 产品自带的缓存认法在前, 项目补充的在后; 保留物的名字只由产品定。"""
    content = content_declaration()
    return {"caches": [*content["caches"], *settings["cache_rules"]], "protected": content["protected"], "evidence_dir": content["evidence_dir"],
            "copy_never": content["copy_never"], "pairs": settings["duplicate_rules"]}


def _verb_declaration(verb: str = VERB) -> dict[str, Any]:
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = (load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get(verb)
    if not isinstance(decl, dict) or not isinstance(decl.get("texts"), dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{verb}.texts 未声明")
    return decl


def text(key: str, /, *, lang: str | None = None, verb: str = VERB, **values: Any) -> str:
    """文案(verbs.schema <verb>.texts, 缺省 lybra_project_scratch; 中英双语经 i18n 唯一读取器)按用户语言填好。"""
    from tools.aipos_cli.i18n import fill, resolve_language, surface_texts
    from tools.schema_loader import SchemaLoadError

    where = f"verbs.schema.json verbs.{verb}.texts"
    lang = lang or resolve_language()
    node: Any = surface_texts(_verb_declaration(verb)["texts"], lang, where=where)
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    if not isinstance(node, str):
        raise SchemaLoadError(f"{where}.{lang}.{key} 未声明")
    return fill(node, values, where=f"{where}.{key}", lang=lang)


def _line_or_error(key: str, error: str, /, **values: Any) -> str:
    """失败出声一句; 文案声明自身读不出(正是失败原因时)= 直接给出错误原文——调用方(认领 / 结案)绝不因此失败。"""
    from tools.schema_loader import SchemaLoadError

    try:
        return text(key, error=error, **values)
    except SchemaLoadError as exc:
        return f"{key}: {error}; {exc}"


def _shown(name: str) -> str:
    """能印出来的名字(非 UTF-8 文件名的字节转写; 这类条目一律判读不出, 不参与删除)。"""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def size_text(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# ---------------------------------------------------------------------------
# project.json scratch 段: 读 / 写
# ---------------------------------------------------------------------------

def project_scratch(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """project.json scratch 唯一读取口: {retention_days, entries: [...], archive_root, auto_reclaim, cache_rules, duplicate_rules}(缺段 = 缺省保留期、无登记、没有归档位置、结案自动回收开着)。形不合 = ScratchRefused。只读。"""
    from tools.aipos_cli.workspace_config import read_project_json

    data = project if project is not None else read_project_json(governance_root)
    raw = data.get("scratch")
    default = int(declaration()["defaults"]["retention_days"])
    if raw is None:
        return {"retention_days": default, "entries": [], "archive_root": None, "auto_reclaim": True, "cache_rules": [], "duplicate_rules": []}

    def bad(problem: str) -> ScratchRefused:
        return ScratchRefused("declaration_invalid", problem=problem)

    if not isinstance(raw, dict) or set(raw) - {"retention_days", "entries", "archive_root", "auto_reclaim", "cache_rules", "duplicate_rules"}:
        raise bad("scratch: {retention_days, entries, archive_root, auto_reclaim, cache_rules, duplicate_rules}")
    auto = raw.get("auto_reclaim", True)
    if not isinstance(auto, bool):
        raise bad(f"scratch.auto_reclaim = {auto!r}")
    rules = raw.get("cache_rules", [])
    taken = {r["id"] for r in content_declaration()["caches"]} if rules else set()
    for index, rule in enumerate(rules if isinstance(rules, list) else [None]):
        problem = helper.content_rule_problem(rule)
        label = str(rule.get("label") or "").strip() if not problem else ""
        if problem or not label or "\n" in label or {"links", "code", "listed_in"} & set(rule) or rule["id"] in taken:
            raise bad(f"scratch.cache_rules[{index}]: {problem or ('id' if label and rule['id'] in taken else 'label / links / code / listed_in')}")
        taken.add(rule["id"])
    pairs = raw.get("duplicate_rules", [])
    content = content_declaration() if pairs else {}
    known: set[str] = set()
    for index, rule in enumerate(pairs if isinstance(pairs, list) else [None]):
        problem = helper.pair_rule_problem(rule, content) if isinstance(pairs, list) else "duplicate_rules"
        if problem or rule["id"] in known:
            raise bad(f"scratch.duplicate_rules[{index}]: {problem or 'id'}")
        known.add(rule["id"])
    archive_root = raw.get("archive_root")
    if archive_root is not None and (not isinstance(archive_root, str) or helper.canonical_problem(archive_root)):
        raise bad(f"scratch.archive_root = {archive_root!r}")
    days = raw.get("retention_days", default)
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        raise bad(f"scratch.retention_days = {days!r}")
    entries = raw.get("entries", [])
    if not isinstance(entries, list):
        raise bad("scratch.entries")
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        at = f"scratch.entries[{index}]"
        if not isinstance(entry, dict) or set(entry) != set(_ENTRY_KEYS):
            raise bad(f"{at}: {list(_ENTRY_KEYS)}")
        if entry["mode"] not in ("temporary", "keep") or not vr.is_host_label(entry["host"]):
            raise bad(f"{at}: mode = {entry['mode']!r}, host = {entry['host']!r}")
        if helper.canonical_problem(entry["path"]):
            raise bad(f"{at}.path {helper.canonical_problem(entry['path'])}")
        if any(not isinstance(entry[k], str) or not entry[k].strip() or "\n" in entry[k] for k in ("purpose", "registered_by", "registered_at")):
            raise bad(f"{at}: purpose / registered_by / registered_at")
        if (entry["expires_at"] is None) != (entry["mode"] == "keep") or (entry["expires_at"] is not None and _moment(entry["expires_at"]) is None):
            raise bad(f"{at}.expires_at = {entry['expires_at']!r}")
        key = (entry["host"].lower(), entry["path"])
        if key in seen:
            raise bad(f"{at}: {entry['path']}")
        seen.add(key)
    return {"retention_days": days, "entries": [dict(e) for e in entries], "archive_root": archive_root, "auto_reclaim": auto,
            "cache_rules": [dict(r) for r in rules], "duplicate_rules": [dict(r) for r in pairs]}


def _moment(value: Any) -> datetime | None:
    """时刻解析(ISO 带时区 / Z; 无时区按 UTC; 只有日期 = 该日结束, 宁晚勿早)。读不出 = None。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed += timedelta(days=1)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def apply_scratch_change(governance_root: str | Path, action: str, *, dry_run: bool, actor: str, host: str | None = None,
                         path: str | None = None, purpose: str | None = None, expires_at: str | None = None, days: int | None = None,
                         now: datetime | None = None, enabled: bool | None = None, rule: dict[str, Any] | None = None) -> dict[str, Any]:
    """register / keep / release / set-retention / set-archive-root / set-auto-reclaim / set-cache-rule / set-duplicate-rule(rule 只有 id = 删这一条)的唯一写入口(update_project_json: 预演 diff / 写前预检 / 写后复核)。"""
    from tools.aipos_cli.clock import iso_z, utc_now
    from tools.aipos_cli.file_layout import advisor_dir
    from tools.aipos_cli.workspace_config import update_project_json

    gov = Path(governance_root).expanduser().resolve()
    if action not in WRITE_ACTIONS:
        raise ScratchRefused("declaration_invalid", problem=repr(action))
    now = now or utc_now()
    current = project_scratch(gov)
    entry: dict[str, Any] | None = None
    clean: str | None = None
    allocated = False
    if action == "set-retention":
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            raise ScratchRefused("declaration_invalid", problem=f"--days {days!r}")
    elif action == "set-auto-reclaim":
        if not isinstance(enabled, bool):
            raise ScratchRefused("declaration_invalid", problem=repr(enabled))
    elif action in _RULE_KEYS:
        if set(rule or {}) == {"id"} and rule["id"] not in {r["id"] for r in current[_RULE_KEYS[action]]}:
            raise ScratchRefused("declaration_invalid", problem=f"--id {rule['id']}")
    elif action == "set-archive-root":
        from tools.aipos_cli.scratch_archive import archive_root_problem

        clean = str(Path(str(path or "").strip()).expanduser())
        problem = archive_root_problem(gov, clean)
        if problem:
            raise ScratchRefused("declaration_invalid", problem=f"{clean}: {problem}")
    else:
        target = resolve_scope(gov, host, releases=True)
        clean = str(path or "").strip()
        if not clean and action == "register":  # AIPOS-F334: 顾问临时目录的位置由产品给
            work = next((r["root"] for r in target["roots"] if "work" in r["kinds"]), None)
            if work is None:
                raise ScratchRefused("path_required", host=target["host"])
            clean = advisor_dir(work, iso_z(now)[:10], {e["path"] for e in current["entries"] if vr.same_host(e["host"], target["host"])})
            allocated = True
        if target["local"]:
            clean = str(Path(clean).expanduser()) if clean.startswith("~") else clean
        problem = helper.canonical_problem(clean)
        root = _root_of(target, clean) if not problem else None
        if problem or root is None:
            raise ScratchRefused("path_outside_roots", path=clean or "-", host=target["host"], roots=", ".join(r["root"] for r in target["roots"]) or "-")
        same = [e for e in current["entries"] if vr.same_host(e["host"], target["host"]) and e["path"] == clean]
        if action == "release":
            if not same:
                raise ScratchRefused("not_registered", path=clean, host=target["host"])
        else:
            why = str(purpose or "").strip()
            if not why or "\n" in why:
                raise ScratchRefused("purpose_required")
            until = None
            if action == "register":
                moment = _moment(expires_at)
                if moment is None or moment <= now:
                    raise ScratchRefused("expiry_invalid", value=str(expires_at or ""))
                until = iso_z(moment.astimezone(timezone.utc))
            entry = {"host": target["host"], "path": clean, "mode": "keep" if action == "keep" else "temporary", "purpose": why,
                     "expires_at": until, "registered_by": str(actor or "").strip() or "-", "registered_at": iso_z(now)}

    def mutate(data: dict[str, Any]) -> None:
        section = dict(data.get("scratch") or {})
        if action == "set-retention":
            section["retention_days"] = days
        elif action == "set-archive-root":
            section["archive_root"] = clean
        elif action == "set-auto-reclaim":
            section["auto_reclaim"] = enabled
        elif action in _RULE_KEYS:
            others = [r for r in section.get(_RULE_KEYS[action]) or [] if r["id"] != rule["id"]]
            section[_RULE_KEYS[action]] = others + ([rule] if set(rule) != {"id"} else [])
        else:
            kept = [e for e in section.get("entries") or [] if not (vr.same_host(e["host"], target["host"]) and e["path"] == clean)]
            section["entries"] = kept + ([entry] if entry else [])
        data["scratch"] = section

    created = allocated and target["local"] and not dry_run
    if created:
        Path(clean).parent.mkdir(parents=True, exist_ok=True)
        Path(clean).mkdir(mode=0o700)
    try:
        result = update_project_json(gov, mutate, verify=project_scratch, dry_run=dry_run)
    except BaseException:
        if created:
            Path(clean).rmdir()
        raise
    return {**result, "action": action, "entry": entry, "days": days, "path": clean,
            "make_on": target["host"] if allocated and not target["local"] else None}


# ---------------------------------------------------------------------------
# 件④ 认领 / 派审时建本卡草稿目录并写归属标记
# ---------------------------------------------------------------------------

def ensure_card_draft_dir(governance_root: str | Path, task_id: str, *, role: str, purpose: str = "card_draft") -> dict[str, Any]:
    """建好这张卡的工作目录(subagent_kickoff.card_scratch_dir 唯一推导: 草稿 / 日志 / 构建; 旧卡同一个目录)并在卡目录写归属标记。
    绝不抛(写不成不阻断认领): 原因进 error / line。path = 草稿目录。
    上线前已在的非空目录没有标记 = 不补标记(仍须走清单加确认)。返回 {path, created, marker, error, line}。"""
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.file_layout import work_dir
    from tools.aipos_cli.subagent_kickoff import KickoffRefused, card_scratch_dir
    from tools.aipos_cli.workspace_config import read_project_json
    from tools.schema_loader import SchemaLoadError

    out: dict[str, Any] = {"path": None, "created": False, "marker": False, "error": None, "line": ""}
    try:
        gov = Path(governance_root)
        scratch = card_scratch_dir(gov, task_id)
        out["path"] = str(scratch)
        directory = work_dir(gov, task_id)
        inner = [d for d in (scratch, *(card_scratch_dir(gov, task_id, kind) for kind in ("work_logs", "build"))) if d != directory]
        existed = directory.is_dir()
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        out["created"] = not existed
        marked = existed and any(directory.iterdir())
        for path in inner:
            path.mkdir(mode=0o700, exist_ok=True)
        if marked:
            out["marker"] = (directory / helper.SCRATCH_MARKER).is_file()
            return out
        helper.write_scratch_marker(str(directory), {"project": str(read_project_json(gov).get("project") or ""), "task_id": task_id,
                                                     "role": role, "purpose": purpose, "created_at": iso_z()})
        out["marker"] = True
    except (KickoffRefused, SchemaLoadError, OSError, ValueError) as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["line"] = _line_or_error("draft_dir_failed", out["error"], task_id=task_id, path=out["path"] or "-")
    return out


# ---------------------------------------------------------------------------
# 范围: 已声明的根
# ---------------------------------------------------------------------------

def _root_of(scope: dict[str, Any], path: str) -> dict[str, Any] | None:
    """path 严格落在其内的最深一个声明根(根本身 = None)。"""
    hits = [r for r in scope["roots"] if path != r["root"] and helper.is_within(path, r["root"])]
    return max(hits, key=lambda r: len(r["root"])) if hits else None


def host_access(governance_root: Path, host: str | None, entries: list[dict[str, Any]], *, live: bool = False) -> dict[str, Any]:
    """怎么到一台已声明的主机(entries = 本项目全部验证根声明): {host, local, alias, fingerprint}。本机 = 直接执行; 他机须有 ssh 别名与已登记指纹。
    live(AIPOS-F350, 发布目录与保留包所在主机)= 没有登记过指纹就用接管登记里的, 再没有就现场读一次(由确认码钉住)。"""
    if vr.is_local_host(host):
        return {"host": vr.local_host_label(), "local": True, "alias": None, "fingerprint": None}
    hosts = vr.project_validation_hosts(governance_root)
    label = next((h for h in hosts if h.lower() == str(host).strip().lower()), None)
    if label is None:
        raise ScratchRefused("host_undeclared", host=host, hosts=", ".join(sorted(hosts)) or "-")
    known = [e for e in entries if e["host_fingerprint"] and vr.same_host(e["host"], label)]
    access = {"host": label, "local": False, "alias": hosts[label]["ssh_alias"],
              "fingerprint": max(known, key=lambda e: e["declared_at"])["host_fingerprint"] if known else None}
    if live and not known:
        from tools.aipos_cli.release_dirs import known_fingerprint, live_fingerprint

        access["fingerprint"] = known_fingerprint(governance_root, label) or live_fingerprint(access)
    if not access["fingerprint"]:
        raise ScratchRefused("host_no_fingerprint", host=label)
    return access


def resolve_scope(governance_root: str | Path, host: str | None = None, *, releases: bool = False) -> dict[str, Any]:
    """一台主机上的扫描范围(只认声明): 本机 = 卡工作文件的根(file_layout.draft_roots)+ 本机 validation_roots 的 base; 他机 = 该主机 validation_roots 的 base。
    标准工作根(kinds 含 work)下一张卡一个条目(草稿、日志、构建、run 一起), 顾问目录往下一层列。
    他机须在 validation_roots.hosts 声明 ssh 别名且有已登记指纹。返回 {host, local, alias, fingerprint, roots, runs, guarded, services}。
    releases(AIPOS-F350)= 连同服务发布声明的发布目录与临时验证目录(kinds 含 releases / temporary, 分类见 release_dirs); 自动清理、归位与归档不带,
    那里碰到声明过的位置一律留下(guarded = 声明过的全部位置)。"""
    from tools.aipos_cli import release_dirs
    from tools.aipos_cli.file_layout import declaration as layout, draft_roots, is_work_root
    from tools.aipos_cli.subagent_kickoff import KickoffRefused, card_scratch_dir

    gov = Path(governance_root).expanduser().resolve()
    declared = vr.project_validation_roots(gov)
    entries = [e for e in declared if vr.same_host(e["host"], host)]
    services = release_dirs.services(gov, host)
    access = host_access(gov, host, declared, live=releases and bool(services))
    local = access["local"]
    scope: dict[str, Any] = {"governance_root": gov, **access, "roots": [], "runs": {}, "services": {},
                             # 接管过的旧验证目录(AIPOS-F356)不论发布目标还在不在都算声明过的位置
                             "guarded": [*(p for e in services.values() for p in release_dirs.places(e)), *(("releases", t["path"]) for t in vr.project_takeovers(gov, host=access["host"]))]}
    kinds: dict[str, set[str]] = {}
    if local:
        try:
            card_scratch_dir(gov, "x")
            for path, standard in draft_roots(gov):
                kinds.setdefault(str(path), set()).add("work" if standard else "draft")
        except KickoffRefused as exc:  # 草稿根落在治理根内: 开工稿同一拒因, 不扫
            raise ScratchRefused("declaration_invalid", problem=str(exc)) from exc
    for entry in entries:
        kinds.setdefault(entry["base"], set()).add("validation")
        if is_work_root(gov, entry["base"]):
            kinds[entry["base"]].add("work")
    for root in sorted(kinds):
        problem = helper.canonical_problem(root)
        forbidden = [problem] if problem else vr.base_problems(gov, root, local=local)
        scope["roots"].append({"root": root, "kinds": sorted(kinds[root]), "forbidden": forbidden,
                               "descend": [str(layout()["advisor_dir"])] if "work" in kinds[root] else [], "skip": []})
    if releases and services:
        release_dirs.extend_scope(scope, services, kinds)
    for root in scope["roots"]:
        for other in scope["roots"]:
            if other is not root and helper.is_within(other["root"], root["root"]):
                rel = other["root"][len(root["root"]) + 1:]
                root["skip"].append(rel)
                root["descend"] += _ancestors(rel)
    for entry in entries:
        for run in entry["runs"]:
            path = vr.run_directory(entry, run["run_id"])
            root = _root_of(scope, path)
            if root is None:
                continue
            rel = path[len(root["root"]) + 1:]
            if "work" in root["kinds"]:
                rel = rel.split("/")[0]
            root["descend"] = sorted(set(root["descend"]) | set(_ancestors(rel)))
            scope["runs"].setdefault((root["root"], rel), []).append((entry, run))
    return scope


def _ancestors(rel: str) -> list[str]:
    parts = rel.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


# ---------------------------------------------------------------------------
# 执行口: 本机直接调 helper, 他机经 ssh 送同一份 helper
# ---------------------------------------------------------------------------

_READ_OPS = {"scan": helper.scratch_scan, "inspect": helper.scratch_inspect, "usage": helper.scratch_usage, "hash": helper.scratch_hash,
             "refs": helper.scratch_refs, "find": helper.scratch_find}


def remote_helper(scope: dict[str, Any], op: str) -> tuple[list[str], bytes]:
    """在他机跑一个 helper 动作的 (命令, 先写进标准输入的 helper 原文); 主机核对摘要与自己的指纹后才执行。"""
    from tools.aipos_cli.enroll_deliver import ssh_argv

    source = vr.helper_source().encode("utf-8")
    return ssh_argv(scope["alias"], ["python3", "-c", _BOOT, str(len(source)), hashlib.sha256(source).hexdigest(), f"scratch-{op}",
                                     "--expect-fingerprint", scope["fingerprint"]]), source


def _run_op(scope: dict[str, Any], op: str, spec: dict[str, Any], on_row: Any = None, *, grace: float | None = None) -> dict[str, Any]:
    """跑一个 helper 动作。他机最多等 spec.seconds + grace 秒(缺省 scope.grace 或 60), 到时即停。scan / inspect / usage / hash 返回其结果;
    delete 逐项回调 on_row(行)(抛 = 停), 返回 {done: 是否正常走完, error}。"""
    if scope["local"]:
        if op == "delete":
            helper.scratch_delete(spec, on_row)
            return {"done": True, "error": None}
        return _READ_OPS[op](spec)
    argv, source = remote_helper(scope, op)
    rows: list[dict[str, Any]] = []
    noise: list[str] = []
    finished = False
    failure: BaseException | None = None
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise ScratchRefused("remote_failed", host=scope["host"], error=f"{type(exc).__name__}: {exc}") from exc
    errors: list[bytes] = []
    drain = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
    drain.start()
    limit = float(spec.get("limit", spec["seconds"])) + (grace if grace is not None else scope.get("grace", 60.0))
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        proc.kill()

    watchdog = threading.Timer(limit, expire)
    watchdog.start()
    try:
        proc.stdin.write(source + json.dumps(spec).encode("utf-8") + b"\n")
        proc.stdin.flush()
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            try:
                row = json.loads(line)
            except ValueError:
                noise.append(line)
                continue
            if set(row) == {"done"}:
                finished = True
                break
            rows.append(row)
            if op == "delete":
                on_row(row)
                proc.stdin.write(b"next\n")
                proc.stdin.flush()
    except OSError as exc:  # 含记录写不成(on_row)与断线(管道断): 关管道 = 远端停在当前项
        failure = exc
    finally:
        watchdog.cancel()
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except OSError as exc:
                noise.append(str(exc))
        try:
            proc.wait(timeout=min(30.0, limit))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        drain.join(timeout=min(5.0, limit))
    stderr_lines = [ln for ln in b"".join(errors).decode("utf-8", "replace").splitlines() if ln.strip()]
    detail = "; ".join([*([text("incomplete.time")] if expired.is_set() else []), *noise, *stderr_lines[-1:]])[:600]
    if op == "delete":
        if isinstance(failure, _RecordFailed):
            raise failure
        return {"done": finished, "error": None if finished else (detail or str(failure or f"exit {proc.returncode}"))}
    if not finished or not rows:
        raise ScratchRefused("remote_failed", host=scope["host"], error=detail or str(failure or f"exit {proc.returncode}"))
    return rows[0]


# ---------------------------------------------------------------------------
# 卡状态
# ---------------------------------------------------------------------------

def _cards(governance_root: Path) -> dict[str, Any]:
    """队列全部卡一次读成 {by_id: {小写卡号: [{task_id, state, fm}]}, unreadable: [在途但卡面读不出的路径],
    broken: {小写文件名: 卡面读不出的路径, 不论在途与否}, carried: {原卡: 承继卡}, open: [没结束的卡 {path, task_id, state}]}。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.next_resolver import card_carried_from
    from tools.aipos_cli.task_loader import QUEUE_TERMINAL_STATES, iter_queue_task_paths

    by_id: dict[str, list[dict[str, Any]]] = {}
    unreadable: list[str] = []
    broken: dict[str, str] = {}
    carried: dict[str, str] = {}
    unfinished: list[dict[str, Any]] = []
    for path in iter_queue_task_paths(governance_root):
        state = path.parent.name
        try:
            fm, _body = require_frontmatter(path)
        except (FrontmatterReadError, OSError, UnicodeError):
            broken[path.stem.lower()] = str(path)
            if state not in QUEUE_TERMINAL_STATES:
                unreadable.append(str(path))
            continue
        tid = str(fm.get("task_id") or path.stem)
        by_id.setdefault(tid.lower(), []).append({"task_id": tid, "state": state, "fm": fm})
        if state in QUEUE_TERMINAL_STATES:
            continue
        unfinished.append({"path": path, "task_id": tid, "state": state})
        try:
            source = card_carried_from(fm)
        except ValueError:
            unreadable.append(str(path))  # 承继引用形不合: 不知它护着谁
            continue
        if source:
            carried[str(source["task_id"]).lower()] = tid
    return {"by_id": by_id, "unreadable": unreadable, "broken": broken, "carried": carried, "open": unfinished, "terminal": QUEUE_TERMINAL_STATES}


def _card_verdict(cards: dict[str, Any], task_id: str, *, retention_days: int, now: datetime) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """一张卡能不能放手: (判定, 理由码, 理由参数, {task_id, state, closed_at})。审计卡看其被审卡(自身正被认领着 = 在途)。"""
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card

    found = cards["by_id"].get(task_id.lower()) or []
    if len(found) != 1:
        return PENDING, "owner_ambiguous" if found else "owner_unknown", {"name": task_id}, {"task_id": None, "state": None}
    card = found[0]
    chain = [card]
    owner = {"task_id": card["task_id"], "state": card["state"]}
    if is_audit_card(card["task_id"], card["fm"]):
        if card["state"] == "claimed":
            return KEEP, "in_flight", {"task_id": card["task_id"], "state": card["state"]}, owner
        reviewed = audit_card_reviewed_id(card["task_id"], card["fm"])
        parent = cards["by_id"].get(reviewed.lower()) or []
        if len(parent) != 1:
            return PENDING, "reviewed_unknown", {"task_id": card["task_id"]}, owner
        chain.append(parent[0])
        judged = parent[0]
    else:
        judged = card
    if judged["state"] not in cards["terminal"]:
        return KEEP, "in_flight", {"task_id": judged["task_id"], "state": judged["state"]}, owner
    for member in chain:
        heir = cards["carried"].get(member["task_id"].lower())
        if heir:
            return KEEP, "carried", {"task_id": member["task_id"], "by": heir}, owner
    fields = declaration()["closure_time_fields"]
    times = [m for member in chain for f in fields if (m := _moment(member["fm"].get(f)))]
    if not any(_moment(judged["fm"].get(f)) for f in fields):
        return KEEP, "closure_time_unknown", {"task_id": judged["task_id"]}, owner
    closed = max(times)
    owner["closed_at"] = closed.astimezone(timezone.utc).strftime("%Y-%m-%d")
    due = closed + timedelta(days=retention_days)
    values = {"task_id": judged["task_id"], "closed": owner["closed_at"], "days": retention_days, "due": due.astimezone(timezone.utc).strftime("%Y-%m-%d")}
    return (CLEARABLE, "closed", values, owner) if now >= due else (KEEP, "retention", values, owner)


# ---------------------------------------------------------------------------
# 引用: 治理仓文本里提到的路径(一次全文检索, 不逐条重搜)
# ---------------------------------------------------------------------------

def _path_forms(root: str, real: str, home: str, darwin: bool) -> list[str]:
    """同一个根在文本里的各种写法。"""
    plain = {root.rstrip("/"), real.rstrip("/")}
    if darwin:
        plain |= {p[len("/private"):] for p in plain if p.startswith("/private/")} | {f"/private{p}" for p in plain if not p.startswith("/private/")}
    forms = set(plain)
    for path in plain:
        if home and helper.is_within(path, home) and path != home:
            tail = path[len(home):]
            forms |= {f"~{tail}", f"$HOME{tail}", f"${{HOME}}{tail}"}
    return sorted(forms, key=len, reverse=True)


_NAME_CHAR = helper._NAME_CHAR
_SUB = re.compile(r"/([^\s\"'`<>|,，。；;、）】」』《》]*)")


class _References:
    """条目 → 引用点到的条目内路径, 值 = 首个引用它的文件。None 键 = 只笼统提到整个目录; "" 键 = 落点说不清(整个目录都按被点到处理)。
    sources = 条目 → {引用它的文件: 点到的路径}, 供分清在途卡点到了哪一部分。dotted = 条目 → [(文件, 途经的目录, 最窄的上级)]: 路径里写了 ..,
    先算说不清; vague = 另有别的说不清的条目。看过条目里的符号链接之后, narrowed 才把 dotted 收窄。"""

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], dict[str | None, str]] = {}
        self.sources: dict[tuple[str, str], dict[str, set[str | None]]] = {}
        self.dotted: dict[tuple[str, str], list[tuple[str, list[str], str]]] = {}
        self.vague: set[tuple[str, str]] = set()
        self.broad = 0

    def add(self, key: tuple[str, str], sub: str | None, source: str, dotted: tuple[list[str], str] | None = None) -> None:
        found = self.hits.setdefault(key, {})
        if sub is not None and sub not in found and len(found) >= _SUB_LIMIT:
            sub, dotted = "", None
        if dotted is not None:
            self.dotted.setdefault(key, []).append((source, *dotted))
        elif sub == "":
            self.vague.add(key)
        found.setdefault(sub, source)
        self.sources.setdefault(key, {}).setdefault(source, set()).add(sub)


    def narrowed(self, key: tuple[str, str], links: list[str] | None, ci: bool) -> tuple[dict[str | None, str], dict[str, set[str | None]]]:
        """这个条目的 (hits, sources)。说不清只因为路径里写了 ..、途经的目录又都不是符号链接 = 落点必在回退到的最上一层之下。"""
        found, sources = self.hits.get(key) or {}, self.sources.get(key) or {}
        dotted = self.dotted.get(key)
        if not dotted or key in self.vague or links is None or any(
                helper.is_within(helper.path_norm(place, ci), helper.path_norm(link, ci)) for _source, through, _top in dotted for place in through for link in links):
            return found, sources
        found, sources = {k: v for k, v in found.items() if k != ""}, {k: v - {""} for k, v in sources.items()}
        for source, _through, top in dotted:
            found.setdefault(top, source)
            sources[source].add(top)
        return found, sources


def _dotted_path(raw: str) -> tuple[list[str], str] | None:
    """带 .. 的条目内路径: (每次回退前所在的目录, 回退到的最上一层); 退出了条目、退到条目本身或有通配 = None。"""
    if re.search(r"[*?\[{$<…]", raw) or "..." in raw:
        return None
    stack: list[str] = []
    through: list[str] = []
    top: list[str] | None = None
    for part in raw.split("/"):
        if part == "..":
            through.append("/".join(stack))
            stack = stack[:-1]
            if not stack:
                return None
            top = stack[:] if top is None or len(stack) < len(top) else top
        elif part not in ("", "."):
            stack.append(part)
    return (through, "/".join(top)) if top else None


def _inner_path(raw: str) -> str | None:
    """条目名之后那段文字点到条目内哪里: None = 只提到整个目录, "" = 说不清, 其余 = 相对路径(通配写法 = 它上一层目录)。"""
    wild = re.search(r"[*?\[{$<]", raw)
    if wild:
        inner = raw[:wild.start()].rpartition("/")[0]
        if not inner and "/" in raw[wild.start():].rstrip("/*"):
            return ""
    else:
        inner = re.sub(r"(:\d+){1,2}$", "", raw.rstrip(".,:;!?)]}"))
    parts = [p for p in inner.split("/") if p not in ("", ".")]
    return "" if any(p in ("..", "...", "…") for p in parts) else "/".join(parts) or None


class _Pointed:
    """一批引用点到的条目内路径(已归一), 查一处有没有被点到: 与逐条 helper.paths_touch 同一结果, 引用再多也只看相关的几条。"""

    def __init__(self, subs: Any) -> None:
        self.known = set(subs)
        self.sorted = sorted(self.known)

    def hit(self, rel: str) -> str | None:
        if "" in self.known:
            return ""
        cuts = [i for i in range(1, len(rel) + 1) if (i == len(rel) or not _NAME_CHAR.match(rel[i])) and rel[:i] in self.known]
        if cuts:
            return rel[:cuts[-1]]
        for i in range(bisect.bisect_left(self.sorted, rel), len(self.sorted)):
            if not self.sorted[i].startswith(rel):
                return None
            if helper.paths_touch(rel, self.sorted[i]):
                return self.sorted[i]
        return None


def _git_toplevel(governance_root: Path) -> Path | None:
    proc = subprocess.run(["git", "-C", str(governance_root), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=30)
    return Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


def collect_references(governance_root: Path, forms: dict[str, list[str]], items: dict[str, list[str]], ancestors: dict[str, set[str]], *,
                       ignore_case: bool, deadline: float) -> _References:
    """forms = {根: [写法]}, items = {根: [条目 rel]}, ancestors = {根: 其下另有条目的中间目录}。检索失败 / 超时 = OSError(整份清单不完整)。"""
    refs = _References()
    where: dict[str, list[str]] = {}
    for root, names in forms.items():
        if items.get(root):
            for form in names:
                where.setdefault(helper.path_norm(form, ignore_case), []).append(root)
    if not where:
        return refs
    if time.monotonic() >= deadline:
        raise OSError(text("incomplete.time"))
    top = _git_toplevel(governance_root)
    base = top or governance_root
    index = {root: {helper.path_norm(rel, ignore_case): rel for rel in rels} for root, rels in items.items()}
    middle = {root: {helper.path_norm(a, ignore_case) for a in names} for root, names in ancestors.items()}
    try:
        names = reference_index.text_files(base, top is not None, reference_exclude_specs(), deadline)
        found = reference_index.mentions(governance_root, base, names, sorted(where, key=lambda f: (-len(f), f)), ignore_case=ignore_case, deadline=deadline)
    except subprocess.TimeoutExpired as exc:
        raise OSError(text("incomplete.time")) from exc
    for name, hits in found:
        if time.monotonic() > deadline:
            raise OSError(text("incomplete.time"))
        source = _shown(name.decode("utf-8", "surrogateescape"))
        for form, tail in hits:
            for root in where[form]:
                _match_reference(refs, root, tail, index[root], middle.get(root) or set(), source)
    return refs


def reference_exclude_specs() -> list[str]:
    """查引用时不看的产品自写文件(git pathspec)。"""
    from tools.aipos_cli.file_layout import machine_log_globs

    return [f":(exclude,glob){pattern}" for pattern in [*declaration()["reference_excludes"], *machine_log_globs()]]


def _match_reference(refs: _References, root: str, tail: str, index: dict[str, str], middle: set[str], source: str) -> None:
    """文本里「<根>/」之后的一段落在哪个条目上: 名字须完整匹配(后面紧跟字母数字 _ - 的是别的名字); 通配写法 = 命中的条目整目录。"""
    longest = min(len(tail), max((len(k) for k in index), default=0))
    for length in range(longest, 0, -1):
        rel = index.get(tail[:length])
        if rel is None or (length < len(tail) and _NAME_CHAR.match(tail[length])):
            continue
        sub = _SUB.match(tail, length)
        blank = re.match(r"<\S*", tail[sub.end():]) if sub else None  # 「<模块>」这样的占位写法同通配
        raw = sub.group(1) + (blank.group(0) if blank else "") if sub else ""
        inner = _inner_path(raw) if sub else None
        refs.add((root, rel), inner, source, _dotted_path(raw) if inner == "" else None)
        return
    head = re.match(r"[^\s\"'`|,，。；;、）】」』《》]*", tail).group(0).rstrip("/.")
    if head in middle:  # 提到的是上一层目录 = 其下条目都算被整个引用
        for key, rel in index.items():
            if key.startswith(head + "/"):
                refs.add((root, rel), None, source)
        return
    wild = re.search(r"[*?\[{$<]", head)
    if wild is None:
        return
    prefix = head[:wild.start()]
    if not prefix or prefix.endswith("/"):
        refs.broad += 1  # 「<根>/*」「<根>/<卡号>」: 泛指, 指不到具体条目
        return
    glob = head if head[wild.start()] in "*?[" else prefix + "*"
    for key, rel in index.items():
        depth = key.count("/") + 1
        if fnmatch.fnmatchcase(key, "/".join(glob.split("/")[:depth])) or key.startswith(prefix) and "{" in head:
            refs.add((root, rel), "" if head.count("/") >= depth else None, source)  # 通配之后还写了条目里的路径 = 说不清点到哪


# ---------------------------------------------------------------------------
# 件⑤ 清单与判定
# ---------------------------------------------------------------------------

def _once(shared: dict[str, Any] | None, key: str, make: Any) -> Any:
    """几次判定共用的一份事实: 有 shared 就只算一遍。"""
    if shared is None:
        return make()
    if key not in shared:
        shared[key] = make()
    return shared[key]


def assess(governance_root: str | Path, host: str | None = None, *, now: datetime | None = None, seconds: float | None = None,
           only_keys: set[str] | None = None, scope: dict[str, Any] | None = None, shared: dict[str, Any] | None = None, expired: bool = False,
           inside: bool = False, owner_ref: str | None = None, fresh: bool = False, chosen_rollback: list[str] | None = None) -> dict[str, Any]:
    """列一台主机上全部(或 only_keys 点名的)临时目录并逐项判定(只读, 唯一判据)。
    scope 带发布目录时(AIPOS-F350)那些目录总是全部看过(哪几版用于回退要一起比), 点名只影响列出哪些; fresh = 重复包的哈希都现算(执行前);
    chosen_rollback = 接管时点名用于回退的目录。
    返回 {host, scope, complete, problems: [清单不完整的原因], notes, items: [条目 + verdict / reasons / keep_files / reclaim / owner / clear], retention_days}。
    clear = 只清这几块可再生缓存(空 = 判为可清 / 待确认时删整个条目); content = 各类内容的 [文件数, 占用]。
    inside(AIPOS-F346)= 点到的目录都不整个删, 只看里面能单独清的部分: clear 之外再算 copies(与保留副本一致的构建副本; 没有 Owner 依据 owner_ref 就只列不清)与 passed(没清的部分与原因)。
    seconds = 遍历与查引用共用的总时限; 不给 = 各用各的(遍历再久, 查引用也有自己的时间)。
    shared = 同一次自动清理里几次判定共用的卡与引用(只读一遍)。expired = 只问到期草稿的自动清理(AIPOS-F342): 可清的条目按 helper.expired_plan 分出删与留, 写进 row["expired"]。"""
    from tools.aipos_cli.clock import utc_now

    gov = Path(governance_root).expanduser().resolve()
    now = now or utc_now()
    scope = scope or resolve_scope(gov, host, releases=True)
    managed = bool(scope.get("services"))
    if managed:
        from tools.aipos_cli import release_dirs

        scope.update(release_facts=release_dirs.owners(gov, scope), chosen_rollback=chosen_rollback)
    settings = project_scratch(gov)
    scope["content"] = content_spec(settings)
    limits = declaration()["defaults"]
    budget = float(seconds if seconds is not None else limits["inside_seconds" if inside else "list_seconds"])
    deadline = time.monotonic() + budget
    out: dict[str, Any] = {"host": scope["host"], "scope": scope, "complete": True, "problems": [], "notes": [], "items": [],
                           "retention_days": settings["retention_days"]}
    spec = {"roots": [{k: r[k] for k in ("root", "descend", "skip", "packages") if k in r} for r in scope["roots"]], "seconds": budget,
            "only_keys": sorted(only_keys) if only_keys is not None else None, "content": scope["content"]}
    scan = _run_op(scope, "scan", spec) if spec["roots"] else {"roots": [], "complete": True, "processes_visible": True, "home": "",
                                                               "platform": "", "case_insensitive": False}
    if not scan["complete"]:
        broken = [f"{r['root']}: {r['error']}" for r in scan["roots"] if r["error"]]
        out["problems"].append("; ".join(broken) if broken else text("incomplete.time"))
    cards = _once(shared, "cards", lambda: _cards(gov))
    if cards["unreadable"]:
        out["problems"].append(text("incomplete.cards", paths=", ".join(cards["unreadable"][:5])))
    ci = bool(scan["case_insensitive"])
    out["items"] = _judge_scan(scope, scan, cards, settings, now=now)
    if managed and scan["complete"]:
        try:
            release_dirs.classify(gov, scope, scan, out, now=now, retention_days=settings["retention_days"], seconds=float(limits["reference_seconds"]))
        except (OSError, subprocess.SubprocessError) as exc:
            out["problems"].append(text("incomplete.references", error=str(exc)))
        if only_keys:
            out["items"] = [r for r in out["items"] if r["key"] in only_keys or (r.get("class") in ("running", "rollback"))]
    live = [r for r in out["items"] if r["verdict"] in (CLEARABLE, PENDING) or _parts_open(r, inside)]
    if live and not out["problems"]:
        try:
            _judge_references(gov, scope, scan, out, live, cards, ci=ci, deadline=deadline if seconds is not None else time.monotonic() + limits["reference_seconds"],
                              shared=shared, expired=expired, inside=inside)
            if inside:
                _judge_copies(gov, scope, out, live, owner_ref=owner_ref, deadline=time.monotonic() + limits["hash_seconds"])
        except (OSError, subprocess.SubprocessError) as exc:
            out["problems"].append(text("incomplete.references", error=str(exc)))
    for row in live if not expired else []:
        if row.get("class") not in ("history", "unused_plan"):  # 历史版本: 看的是包, 不是内容分类
            _judge_content(row, checked=not out["problems"], inside=inside)
    if managed and not out["problems"]:
        release_dirs.finish(gov, scope, out, inside=inside, fresh=fresh, seconds=float(limits["hash_seconds"]))
    if only_keys:
        out["items"] = [r for r in out["items"] if r["key"] in only_keys]
    out["complete"] = not out["problems"]
    out["items"].sort(key=lambda r: (-r["reclaim"] if r["verdict"] in (CLEARABLE, PENDING) else 0, -r["size"], r["path"]))
    return out


def _judge_scan(scope: dict[str, Any], scan: dict[str, Any], cards: dict[str, Any], settings: dict[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    """扫描结果逐项按归属与自身事实判定。"""
    entries = [e for e in settings["entries"] if vr.same_host(e["host"], scope["host"])]
    declared = {r["root"]: r for r in scope["roots"]}
    rows = []
    for root in scan["roots"]:
        declared[root["root"]]["scan"] = {k: root[k] for k in ("real", "dev", "ino", "present")}
    scope["guarded_real"] = {path: declared[path]["scan"]["real"] for _kind, path in scope["guarded"] if "scan" in declared.get(path, {})}
    for root in scan["roots"]:
        meta = declared[root["root"]]
        for facts in root["items"]:
            row = {**facts, "root": root["root"], "path": _shown(f"{root['root']}/{facts['rel']}"), "key": helper.scratch_key(root["root"], facts["rel"]),
                   "reasons": [], "keep_files": [], "reclaim": facts["size"], "auto": False, "clear": [], "copies": [], "passed": [], "shut": False, "reserved": []}
            _judge_item(row, scope, meta, cards, entries, scan, retention_days=settings["retention_days"], now=now)
            rows.append(row)
    return rows


def owned(governance_root: Path, scope: dict[str, Any], *, now: datetime, deadline: float, shared: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """本机全部条目只凭归属与引用先判一遍(只列名字, 不遍历内容; 大小与文件数未知, 记 0): 判为保留的, 遍历后至多多出几块可单独清的缓存(要看就列临时目录清单), 目录本身仍是保留; 其余须再经 assess。"""
    spec = {"roots": [{k: r[k] for k in ("root", "descend", "skip")} for r in scope["roots"]], "seconds": max(1.0, min(60.0, deadline - time.monotonic())), "only_keys": []}
    if not spec["roots"]:
        return []
    scan = _run_op(scope, "scan", spec)
    for root in scan["roots"]:
        for name in root["names"]:
            if not os.path.lexists(f"{root['root']}/{name}"):
                continue  # 别人刚清掉
            root["items"].append({"rel": name, "size": 0, "files": 0, "mtime": 0, "fp": "", "git": [], "marker": None, "foreign": False, "mount": False,
                                  "device": False, "error": root["error"], "pids": [], "used": [], "mounts": [], "links": [], "trouble": [], "picks": [], "ident": [], "content": {}, "caches": [], "type": helper.node_type(f"{root['root']}/{name}")})
    cards = _once(shared, "cards", lambda: _cards(governance_root))
    rows = _judge_scan(scope, scan, cards, project_scratch(governance_root), now=now)
    live = [r for r in rows if r["verdict"] in (CLEARABLE, PENDING)]
    if live:
        _judge_references(governance_root, scope, scan, {"notes": []}, live, cards, ci=bool(scan["case_insensitive"]), deadline=deadline, shared=shared)
    return rows


def _judge_item(row: dict[str, Any], scope: dict[str, Any], meta: dict[str, Any], cards: dict[str, Any], entries: list[dict[str, Any]],
                scan: dict[str, Any], *, retention_days: int, now: datetime) -> None:
    """一个条目凭归属与自身事实的判定(引用与 git 仓另查)。写 row 的 verdict / reasons / owner / auto。"""
    from tools.aipos_cli.workspace_config import read_project_json

    def add(verdict: str, code: str, **values: Any) -> None:
        row["reasons"].append((verdict, code, values))

    name = row["rel"]
    owned: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    marker = row["marker"]
    runs = scope["runs"].get((row["root"], name)) or []
    if runs:
        for entry, run in runs:
            if not run.get("finished_at"):
                owned.append((KEEP, "run_open", {"run_id": run["run_id"], "task_id": entry["task_id"]}, {"task_id": entry["task_id"], "state": None}))
            owned.append(_card_verdict(cards, entry["task_id"], retention_days=retention_days, now=now))
    elif row["path"] in (scope.get("release_facts") or {}).get("owners", {}):  # AIPOS-F350: 发布与预演记录写明是哪张卡的
        owned.append(_card_verdict(cards, scope["release_facts"]["owners"][row["path"]], retention_days=retention_days, now=now))
    elif row["type"] == "dir" and "/" not in name and _names_card(cards, name, meta["kinds"]):
        owned.append(_card_verdict(cards, name, retention_days=retention_days, now=now))
        row["auto"] = bool(marker and marker["bound"])
    row["owner"] = next((o[3] for o in owned if o[3].get("task_id")), {"task_id": None, "state": None})
    for verdict, code, values, _owner in owned:
        add(verdict, code, **values)
    if marker is not None:  # 标记只用来互相印证: 与推导不符(复制来的 / 伪造的)= 不认, 降为待确认
        project = str(read_project_json(scope["governance_root"]).get("project") or "")
        same = (marker["bound"] and marker["fields"].get("project") == project
                and str(marker["fields"].get("task_id") or "").lower() == str(row["owner"].get("task_id") or "\0").lower())
        if not same:
            row["auto"] = False
            add(PENDING, "marker_mismatch", claimed=str(marker["fields"].get("task_id") or "-"))
    registered = [e for e in entries if e["path"] == row["path"]]
    for entry in (e for e in entries if e["path"] == row["path"] or helper.is_within(e["path"], row["path"]) or helper.is_within(row["path"], e["path"])):
        live = entry["mode"] == "keep" or _moment(entry["expires_at"]) > now
        if live and entry["path"] != row["path"] and helper.is_within(entry["path"], row["path"]):
            row["reserved"].append(entry["path"][len(row["path"]) + 1:])  # 只登记了里面一部分: 整个目录要留, 别的部分仍可单独清
        elif live:
            row["shut"] = True
        if entry["mode"] == "keep":
            add(KEEP, "marked_keep", why=entry["purpose"], by=entry["registered_by"])
        elif _moment(entry["expires_at"]) > now:
            add(KEEP, "registered_until", why=entry["purpose"], due=entry["expires_at"][:10], by=entry["registered_by"])
    if not owned:
        if registered:
            row["owner"] = {"task_id": None, "state": None, "registered_by": registered[0]["registered_by"], "purpose": registered[0]["purpose"]}
            if registered[0]["mode"] == "temporary" and _moment(registered[0]["expires_at"]) <= now:
                add(CLEARABLE, "registration_expired", why=registered[0]["purpose"], due=registered[0]["expires_at"][:10])
        else:
            lookalike = re.fullmatch(r"[A-Za-z][A-Za-z0-9]*-[A-Za-z0-9._-]+", name) is not None
            add(PENDING, "looks_like_card" if lookalike else "owner_unknown", name=name)
    if row["type"] in ("symlink", "other"):
        add(KEEP, "not_regular")
    if row["foreign"]:
        add(KEEP, "foreign_owner")
    if row["mount"]:
        add(KEEP, "mount")
    if row["device"]:
        add(KEEP, "not_regular")
    if row["pids"]:
        add(KEEP, "in_use", pids=", ".join(map(str, row["pids"][:5])))
    if not scan["processes_visible"]:
        add(KEEP, "in_use_unknown")
    if meta["forbidden"]:
        add(KEEP, "root_forbidden", why="; ".join(meta["forbidden"]))
    real = f"{meta['scan']['real']}/{name}" if "scan" in meta else row["path"]  # 同一批文件从另一个写法的根(符号链接)列出来也算
    near = next((path for _kind, path in scope["guarded"] for here, there in ((row["path"], path), (real, scope.get("guarded_real", {}).get(path, path)))
                 if helper.is_within(there, here) or helper.is_within(here, there)), None) if "packages" not in meta else None
    if near:
        row["shut"] = True
        add(KEEP, "declared_place", path=near)  # 发布目录与声明的配置、数据、证据位置: 不走平常的清理
    if row["error"]:
        add(UNREADABLE, "unreadable", error=row["error"])
    _settle(row)


def _names_card(cards: dict[str, Any], name: str, kinds: list[str]) -> bool:
    """目录名就是卡号: 标准工作根与发布目录 = 原样卡号, 旧草稿根 = 小写卡号。"""
    known = {c["task_id"] for c in cards["by_id"].get(name.lower()) or []}
    return bool(known) and (({"work", "releases", "temporary"} & set(kinds) and name in known) or ("draft" in kinds and name == name.lower()))


def _settle(row: dict[str, Any]) -> None:
    """多条理由取最保守的判定: 读不出 > 保留 > 待确认 > 可清; 无理由 = 待确认。理由按同一顺序排, 首条即主因。"""
    rank = {UNREADABLE: 0, KEEP: 1, PENDING: 2, CLEARABLE: 3}
    row["reasons"].sort(key=lambda r: rank[r[0]])
    row["verdict"] = row["reasons"][0][0] if row["reasons"] else PENDING


def _parts_open(row: dict[str, Any], inside: bool) -> bool:
    """留着整个目录的那些理由, 都护不住里面单独的几部分。"""
    return (row["type"] == "dir" and not row["shut"] and bool(row["caches"] or row["picks"])
            and all(v == CLEARABLE or code in _CONTENT_ONLY or (inside and code in _INSIDE_ONLY) or (code == "unreadable" and bool(row["trouble"])) for v, code, _x in row["reasons"]))


def _part_problem(row: dict[str, Any], part: dict[str, Any], pointed: _Pointed, sources: dict[str, str], user: dict[str, Any] | None, ci: bool) -> tuple[str, dict[str, Any]] | None:
    """条目里这一部分为什么不能单独清(原因码, 参数); None = 可以。只看它自己: 别处被引用、在用或在变都不影响它; 说不清的算有关。"""
    rel = helper.path_norm(part["rel"], ci)
    if user:
        return "needed_by", {"task_id": user["task_id"], "state": user["state"]}
    hit = pointed.hit(rel)
    if hit is not None:
        return "part_referenced", {"source": sources[hit], "path": hit or "*"}
    if any(helper.paths_touch(helper.path_norm(r, ci), rel) for r in row["reserved"]):
        return "part_reserved", {}
    if any(helper.paths_touch(helper.path_norm(t, ci), rel) for t in row["trouble"]):
        return "part_unreadable", {}
    if part["mount"] or any(helper.paths_touch(helper.path_norm(m, ci), rel) for m in row["mounts"]):
        return "mount", {}
    if part["foreign"]:
        return "foreign_owner", {}
    pids = helper.users_of(row["used"], helper.path_norm(helper.region_of(part["rel"], part["repo"]), ci))
    return ("in_use", {"pids": ", ".join(map(str, pids[:5]))}) if pids else None


def _repos_over(row: dict[str, Any], rel: str) -> list[str]:
    """条目里哪些 git 仓包着这一处(由外到内)。"""
    repos = set(row["git"])
    return [r for r in ("", *_ancestors(rel)) if r in repos and r.rpartition("/")[2] != ".git"]


def _judge_references(gov: Path, scope: dict[str, Any], scan: dict[str, Any], out: dict[str, Any], live: list[dict[str, Any]], cards: dict[str, Any], *,
                      ci: bool, deadline: float, shared: dict[str, Any] | None = None, expired: bool = False, inside: bool = False) -> None:
    """对仍可能删的条目查引用、在途卡与 git 仓。整个目录: 被引用 / 引用落不到具体文件 = 保留, 只引用到个别文件 = 那几个文件原地留下。
    其中能单独清的部分(可再生缓存 row["clear"], inside 时还有构建副本 row["copies"])逐块判(_part_problem), 不能清的连同原因进 row["passed"];
    没结束的卡要用这个目录、或只写了原卡号没说用哪部分 = 都不动。git 只看要删的文件自己有没有被跟踪, 不问仓里别处干不干净。"""
    darwin = scan["platform"] == "Darwin"
    forms = {r["root"]: _path_forms(r["root"], r["scan"]["real"], str(scan["home"]), darwin) for r in scope["roots"]}
    used = {row["root"] for row in live}
    names = {r["root"]: r["names"] for r in scan["roots"] if shared is not None or r["root"] in used}  # 认引用用全部条目的名字: 点名与全量得到同一归属
    refs, unfinished = _once(shared, "references", lambda: (
        collect_references(gov, forms, names, {r["root"]: set(r["descend"]) for r in scope["roots"]}, ignore_case=ci, deadline=deadline), _open_cards(gov, cards)))
    if refs.broad:
        out["notes"].append(text("note_broad", count=refs.broad))
    ask: list[dict[str, Any]] = []
    cited: dict[tuple[str, str], tuple[dict[str | None, str], dict[str, set[str | None]]]] = {}
    for row in live:
        key = (row["root"], row["rel"])
        found, by_file = cited[key] = refs.narrowed(key, row["links"], ci)
        user = _needed_by(row, by_file, unfinished)
        if user:
            row["reasons"].append((KEEP, "needed_by", {"task_id": user["task_id"], "state": user["state"]}))
        sources = {helper.path_norm(sub, ci): source for sub, source in found.items() if sub is not None}
        pointed = _Pointed(sources)
        copies = _pair_up(row) if inside else []
        for part, bucket in (*((c, "clear") for c in row["caches"]), *((c, "copies") for c in copies)):
            problem = _part_problem(row, part, pointed, sources, user, ci)
            if problem:
                _pass(row, part, *problem)
            else:
                row[bucket].append({**part, "keep": []} if bucket == "clear" else part)
        if row.get("class") in ("history", "unused_plan"):  # 治理文档提到旧版本是常事: 只作风险写明, 在途卡要用的上面已护住
            row["mentions"] = next(iter(found.values()), None)
            _settle(row)
            continue
        if None in found or "" in found or (found and row["type"] != "dir"):
            row["reasons"].append((KEEP, "referenced", {"source": found.get(None) or found.get("") or next(iter(found.values()))}))
        _settle(row)
        whole = row["verdict"] in (CLEARABLE, PENDING) and not inside
        files = sorted(s for s in found if s) if whole else []
        parts = [p["rel"] for p in (*row["clear"], *row["copies"])]
        if expired and row["verdict"] == CLEARABLE:
            ask.append({"root": row["root"], "rel": row["rel"], "stat": files, "git": [], "expired": {
                "fp": row["fp"], "content": scope["content"], "official": _official_repos(gov), "roots": [r["scan"]["real"] for r in scope["roots"]], "pointed": files,
                "memo": _once(shared, "repositories", dict)}})
        elif not expired and (files or parts or (row["git"] and whole)):
            repos: dict[str, list[str]] = {}
            for rel in parts:
                for repo in _repos_over(row, rel):
                    repos.setdefault(repo, []).append(rel)
            ask.append({"root": row["root"], "rel": row["rel"], "stat": files, "git": row["git"] if whole else [], "tracked": repos, "parts": parts})
    if not ask:
        return
    left = deadline - time.monotonic()
    if left <= 0:
        raise OSError(text("incomplete.time"))
    answer = _run_op(scope, "inspect", {"items": ask, "seconds": left})
    if not answer["complete"] or len(answer["items"]) != len(ask):
        raise OSError(text("incomplete.time"))
    rows = {(r["root"], r["rel"]): r for r in live}
    for facts in answer["items"]:
        row = rows[(facts["root"], facts["rel"])]
        found = cited[(row["root"], row["rel"])][0]
        loose = next((sub for sub, (kind, _size) in facts["stat"].items() if kind != "file"), None)
        if loose is not None:
            row["reasons"].append((KEEP, "referenced", {"source": found[loose]}))
        elif facts["stat"]:
            row["keep_files"] = sorted(facts["stat"])
            row["reclaim"] = max(0, row["size"] - sum(size for _kind, size in facts["stat"].values()))
            if 0 < row["files"] <= len({helper.path_norm(f, ci) for f in row["keep_files"]}):
                row["reasons"].append((KEEP, "only_evidence_left", {"count": row["files"]}))
        if facts["git"]:
            row["reasons"].append((KEEP, f"git_{facts['git']}", {}))
        if facts.get("tracked"):
            _drop_tracked(row, facts["tracked"])
        row["expired"] = facts.get("expired")
        _settle(row)


def _pass(row: dict[str, Any], part: dict[str, Any], code: str, values: dict[str, Any] | None = None) -> None:
    """这一部分不清: 连同原因记下(预演列给人看)。"""
    row["passed"].append({"rel": part["rel"], "size": part["size"], "code": code, "values": values or {}, **{k: part[k] for k in ("rule", "other", "sha256") if k in part}})


def _drop_tracked(row: dict[str, Any], tracked: dict[str, Any]) -> None:
    """受 git 跟踪的文件不删: 缓存里的 = 只留下那几个文件, 构建副本 = 整个不删; 仓的索引读不出 = 它管着的都不动。"""
    unreadable, files = set(tracked["unreadable"]), sorted(tracked["files"])
    clear, copies = row["clear"], row["copies"]
    row["clear"], row["copies"] = [], []
    for part in clear:
        if part["rel"] in unreadable:
            _pass(row, part, "git_unreadable")
            continue
        lo = bisect.bisect_left(files, part["rel"] + "/")
        part["keep"] = files[lo:bisect.bisect_left(files, part["rel"] + "0")]  # "0" = "/" 的下一个字符
        row["clear"].append(part)
    for part in copies:
        if part["rel"] in unreadable or part["rel"] in files:
            _pass(row, part, "git_unreadable" if part["rel"] in unreadable else "part_tracked")
        else:
            row["copies"].append(part)


# ---------------------------------------------------------------------------
# AIPOS-F346: 与保留副本一致的构建副本
# ---------------------------------------------------------------------------

def _pair_up(row: dict[str, Any]) -> list[dict[str, Any]]:
    """按项目声明的成对位置, 在同一构建目录里一对一配对(还没比内容); 配不上的连同原因进 row["passed"]。"""
    keeps: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for pick in row["picks"]:
        if pick["role"] == "keep":
            keeps.setdefault((pick["pair"], pick["home"]), []).append(pick)
    guarded = {k["rel"] for found in keeps.values() for k in found}
    paired: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    seen: set[str] = set()
    for copy in (p for p in row["picks"] if p["role"] == "copy"):
        part = {"rel": copy["rel"], "size": copy["blocks"], "length": copy["ident"][2], "ident": copy["ident"], "repo": copy["repo"], "foreign": not copy["mine"], "mount": False}
        there = keeps.get((copy["pair"], copy["home"])) or []
        named = [k for k in there if k["rel"].rpartition("/")[2] == copy["rel"].rpartition("/")[2]]
        match = named or [k for k in there if k["ident"][2] == copy["ident"][2]]
        if match:
            part["other"] = match[0]["rel"]
        if copy["rel"] in seen:  # 落在两条声明里: 说不清以哪份为准
            paired.pop(copy["rel"], None)
            _pass(row, part, "pair_ambiguous")
            continue
        seen.add(copy["rel"])
        if not copy["regular"]:
            _pass(row, part, "not_regular")
        elif copy["kept"]:
            _pass(row, part, "part_protected", {"kind": copy["kept"]})
        elif copy["links"] != 1:
            _pass(row, part, "hard_link")
        elif not match:
            _pass(row, part, "pair_missing")
        elif len(match) > 1 or copy["rel"] in guarded:
            _pass(row, part, "pair_ambiguous")
        elif not match[0]["regular"]:
            _pass(row, part, "pair_missing")
        elif match[0]["ident"][2] != copy["ident"][2]:
            _pass(row, part, "pair_differs")
        else:
            paired[copy["rel"]] = (part, match[0])
    shared = Counter(keep["rel"] for _part, keep in paired.values())
    out = []
    for part, keep in paired.values():
        if shared[keep["rel"]] > 1:
            _pass(row, part, "pair_ambiguous")
        else:
            out.append({**part, "keep_ident": keep["ident"]})
    return out


def _judge_copies(gov: Path, scope: dict[str, Any], out: dict[str, Any], live: list[dict[str, Any]], *, owner_ref: str | None, deadline: float) -> None:
    """配上对的逐对比 SHA-256: 一致且有 Owner 依据的留在 row["copies"], 其余连同原因进 row["passed"]。没比完 = 清单不完整, 进度已存, 重跑接着比。"""
    want: dict[tuple[str, str], dict[str, list[int]]] = {}
    for row in live:
        for part in row["copies"]:
            want.setdefault((row["root"], row["rel"]), {}).update({part["rel"]: part["ident"], part["other"]: part["keep_ident"]})
    known, left = _hashes(gov, scope, want, deadline)
    if left:
        out["problems"].append(text("incomplete.hashes", done=len(known), total=len(known) + left))
        return
    for row in live:
        copies, row["copies"] = row["copies"], []
        for part in copies:
            mine, other = (known[(row["root"], row["rel"], name)] for name in (part["rel"], part["other"]))
            if mine is None or other is None:
                _pass(row, part, "changed")
            elif mine != other:
                _pass(row, part, "pair_differs")
            elif not _owner_basis(owner_ref):
                _pass(row, {**part, "sha256": mine}, "part_owner_ref")
            else:
                row["copies"].append({**part, "sha256": mine})
        spare = [c["other"] for c in row["copies"]]
        for cache in row["clear"]:  # 保留副本若落在某块缓存里, 清缓存时也留下它
            cache["keep"] = sorted({*cache["keep"], *(k for k in spare if k.startswith(cache["rel"] + "/"))})


def _hashes(gov: Path, scope: dict[str, Any], want: dict[tuple[str, str], dict[str, list[int]]], deadline: float, *, fresh: bool = False) -> tuple[dict[tuple[str, str, str], str | None], int]:
    """这些文件的 SHA-256: ({(根, 条目, 路径): 值 | None(期间变了或读不出)}, 还剩几个没算)。算过且文件丝毫没变的直接用上次的——只用于预演; 删除前总是重读(fresh = 现在就全部重读)。"""
    path = reference_index.cache_dir(gov) / "hashes-content.json"
    key = ["hashes", scope["host"], scope["fingerprint"]]
    if key[2]:
        path = path.with_name(f"hashes-{key[2].split(':')[-1]}.json")
    memo: dict[str, str] = reference_index.load(path, key) or {}
    known: dict[tuple[str, str, str], str | None] = {}
    todo: dict[tuple[str, str], list[list[Any]]] = {}
    for (root, rel), files in want.items():
        for name, ident in files.items():
            digest = None if fresh else memo.get(":".join(map(str, ident)))
            if digest:
                known[(root, rel, name)] = digest
            else:
                todo.setdefault((root, rel), []).append([name, ident])
    left = sum(map(len, todo.values()))
    while left and (limit := deadline - time.monotonic()) > 0:
        started = time.time_ns()
        answer = _run_op(scope, "hash", {"items": [{"root": r, "rel": rel, "files": files} for (r, rel), files in todo.items()], "seconds": min(_HASH_STEP, limit), "limit": limit})
        if not answer["hashes"]:
            break
        for root, rel, name, digest in answer["hashes"]:
            known[(root, rel, name)] = digest
            ident = want[(root, rel)][name]
            if digest and scope["local"] and max(ident[3:]) + reference_index.SETTLED_NS < started:
                memo[":".join(map(str, ident))] = digest
            elif digest and not scope["local"]:
                memo[":".join(map(str, ident))] = digest
        todo = {place: rest for place, files in todo.items() if (rest := [f for f in files if (*place, f[0]) not in known])}
        left = sum(map(len, todo.values()))
        reference_index.save(path, key, dict(list(memo.items())[-20_000:]))
    return known, left


def _official_repos(gov: Path) -> list[str]:
    """项目声明的正式仓(真实路径)。"""
    from tools.aipos_cli.workspace_config import project_repos

    repos = project_repos(gov)
    return sorted({os.path.realpath(p) for p in (repos["code_repo"], *repos["items"].values()) if p})


def _open_cards(gov: Path, cards: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """没结束的卡: {相对治理仓的路径(引用检索里的写法): {task_id, state, text}}。"""
    base = (_git_toplevel(gov) or gov).resolve()
    return {Path(c["path"]).resolve().relative_to(base).as_posix(): {**c, "text": Path(c["path"]).read_text(encoding="utf-8", errors="replace").lower()} for c in cards["open"]}


def _needed_by(row: dict[str, Any], sources: dict[str, set[str | None]], unfinished: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """哪张没结束的卡要用这个条目: 写了整个目录或说不清哪部分; 或没写路径只写了原卡号(返工 / 审计 / 后续卡)。只点到具体部分的按普通引用护住那部分。"""
    owner = str(row["owner"].get("task_id") or "").lower()
    bare = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(owner)}(?![A-Za-z0-9_-])") if owner else None
    for path, card in unfinished.items():
        if card["task_id"].lower() == owner:
            continue
        pointed = sources.get(path)
        if pointed and {None, ""} & pointed or not pointed and bare and owner in card["text"] and bare.search(card["text"]):
            return card
    return None


def _judge_content(row: dict[str, Any], *, checked: bool, inside: bool = False) -> None:
    """最后看里面有什么: 整个条目都可再生才删整个; 有该留下的东西 = 只清其中的缓存; 没有缓存可清 = 待确认(归档, 或 Owner 点名)。
    checked = 引用与在途卡都查完了(没查完 = 不给任何部分)。inside = 只清里面的几部分, 从不删整个。写 row 的 clear / copies / reclaim / verdict。"""
    opened = _parts_open(row, inside)
    if not checked:
        row["clear"], row["copies"] = [], []
    kept = [k for k in helper.CONTENT_CLASSES if k in row["content"] and k not in helper.REGENERABLE]
    if row["verdict"] == CLEARABLE and not inside:
        if not kept:
            row["clear"] = []
            return
        row["reasons"].append((PENDING, "content_kept", {"kinds": kept}))
        _settle(row)
    elif not opened:
        row["clear"], row["copies"] = [], []
    if row["clear"] or row["copies"]:
        row["reasons"].insert(0, (CLEARABLE, "inside_only" if inside else "cache_only", {}))
        row.update(verdict=CLEARABLE, keep_files=[], reclaim=sum(c["size"] for c in (*row["clear"], *row["copies"])))
    elif inside:
        row["reasons"].insert(0, (KEEP, "inside_nothing", {}))
        row.update(verdict=KEEP, keep_files=[])


def reason_text(row: dict[str, Any], lang: str | None = None) -> str:
    """主因一句人话(附留下几个被引用文件); 别处判好的条目自带 reason。"""
    if row.get("reason"):
        return row["reason"]
    _verdict, code, values = row["reasons"][0]
    if code in ("cache_only", "inside_only", "inside_nothing"):  # 其余为什么留下 = 下一条理由
        return text(f"reasons.{code}", lang=lang, why=reason_text({**row, "reasons": row["reasons"][1:], "verdict": KEEP}, lang))
    if code == "content_kept":
        values = {"kinds": ", ".join(text(f"content.{k}", lang=lang) for k in values["kinds"])}
    line = text(f"reasons.{code}", lang=lang, **values)
    if row["keep_files"] and not row.get("expired") and row["verdict"] in (CLEARABLE, PENDING):
        line += text("keep_files_suffix", lang=lang, count=len(row["keep_files"]))
    return line


def part_reason(part: dict[str, Any], lang: str | None = None) -> str:
    """一部分为什么没清(人话)。"""
    values = {**part["values"], **({"kind": text(f"content.{part['values']['kind']}", lang=lang)} if "kind" in part["values"] else {})}
    return text(f"{'results' if part['code'] == 'changed' else 'reasons'}.{part['code']}", lang=lang, **values)


def _cache_label(scope: dict[str, Any], rule_id: str) -> str:
    """一条缓存认法的名字: 项目补充的用它自己的 label, 产品自带的走文案。"""
    own = next((r.get("label") for r in scope["content"]["caches"] if r["id"] == rule_id), None)
    return own or text(f"cache_rules.{rule_id}")


def content_line(row: dict[str, Any]) -> str | None:
    """各类内容各占多少(None = 没有分类结果)。"""
    parts = [text("content_part", kind=text(f"content.{k}"), size=size_text(row["content"][k][1]), files=row["content"][k][0]) for k in helper.CONTENT_CLASSES if k in row["content"]]
    return text("content_line", parts=", ".join(parts)) if parts else None


def item_view(row: dict[str, Any]) -> dict[str, Any]:
    """JSON 视图。发布目录另带 class 类别 / basis 依据 / risk 风险 / packages 要删的包。"""
    return {**({k: row[k] for k in ("class", "basis", "risk")} | {"packages": row["proof"], "whole": row["rows"] is None and row["verdict"] == CLEARABLE} if row.get("class") else {}), **{k: row[k] for k in ("path", "root", "type", "size", "files", "verdict", "reclaim", "keep_files", "owner")},
            "content": {k: {"files": n, "size": size} for k, (n, size) in row["content"].items()},
            "clear": [{**{k: c[k] for k in ("rel", "rule", "kind", "files", "size", "kept")}, "keep": c["keep"]} for c in row["clear"]],
            "duplicates": [{"path": f"{row['path']}/{c['rel']}", "kept_copy": f"{row['path']}/{c['other']}", "size": c["length"], "sha256": c["sha256"]} for c in row["copies"]],
            "skipped": [{"path": f"{row['path']}/{p['rel']}", "size": p["size"], "reason": part_reason(p), "reason_code": p["code"],
                         **({"kept_copy": f"{row['path']}/{p['other']}"} if "other" in p else {}), **({"sha256": p["sha256"]} if "sha256" in p else {})} for p in row["passed"]],
            "modified_at": _day(row["mtime"]), "reason": reason_text(row), "reason_codes": [code for _v, code, _values in row["reasons"]]}


def _day(mtime_ns: int) -> str:
    return datetime.fromtimestamp(mtime_ns / 1e9, timezone.utc).strftime("%Y-%m-%d") if mtime_ns else "-"


def _totals(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    out = {v: {"count": 0, "size": 0} for v in VERDICTS}
    for row in items:
        out[row["verdict"]]["count"] += 1
        out[row["verdict"]]["size"] += row["reclaim"] if row["verdict"] in (CLEARABLE, PENDING) else row["size"]
    return out


def render_list(report: dict[str, Any], *, workspace: str) -> list[str]:
    """人看的清单: 先一屏结论(占多少、可放心释放多少、哪些要看一眼), 再逐项。"""
    totals = _totals(report["items"])
    lines = [text("list_title", host=report["host"], total=size_text(sum(r["size"] for r in report["items"])), count=len(report["items"]))]
    lines += ["  " + text(f"summary.{v}", count=totals[v]["count"], size=size_text(totals[v]["size"])) for v in VERDICTS]
    if not report["complete"]:
        lines += [text("incomplete.line", why="; ".join(report["problems"]))]
    elif totals[CLEARABLE]["count"]:
        lines += [text("next_clean", command=_command(report, workspace, "clean"))]
    lines += [f"  {note}" for note in report["notes"]]
    for root in report["scope"]["roots"]:
        lines.append("  " + text("root_line" if root.get("scan", {}).get("present") else "root_absent", root=root["root"]))
    from tools.aipos_cli.release_dirs import render as render_releases

    for verdict in VERDICTS:
        rows = [r for r in report["items"] if r["verdict"] == verdict and not r.get("class")]
        if not rows:
            continue
        lines += ["", text(f"group.{verdict}")]
        for row in rows:
            owner = row["owner"].get("task_id")
            lines.append("  " + text("item_line", path=row["path"], size=size_text(row["size"]), files=row["files"], modified=_day(row["mtime"]),
                                     owner=(f"{owner} ({row['owner'].get('state') or '-'})" if owner else row["owner"].get("registered_by") or "-")))
            lines.append("      " + reason_text(row))
            if verdict != KEEP and content_line(row):
                lines.append("      " + content_line(row))
            spare = 0 if row["clear"] or verdict == CLEARABLE or not _parts_open(row, True) else sum(c["size"] for c in row["caches"]) + sum(p["blocks"] for p in row["picks"] if p["role"] == "copy")
            if spare:
                lines.append("      " + text("inside_hint", size=size_text(spare), command=f"{_command(report, workspace, 'clean')} --inside --path {shlex.quote(row['path'])}"))
    return lines + render_releases(report, workspace=workspace)


def _command(report: dict[str, Any], workspace: str, action: str) -> str:
    host = "" if report["scope"]["local"] else f" --host {report['host']}"
    return f"lybra project scratch {action} --workspace-root {workspace}{host}"


# ---------------------------------------------------------------------------
# 件⑥ 预演摘要 → 确认删除
# ---------------------------------------------------------------------------

def _part_lines(row: dict[str, Any]) -> list[str]:
    """只清几部分的条目: 每一部分一行(位置、按什么认的、当时的内容指纹、其中留下哪些; 副本另带保留副本与哈希), 确认时逐行比。"""
    return sorted([json.dumps(["cache", c["rel"], c["rule"], c["fp"], c["keep"]]) for c in row["clear"]]
                  + [json.dumps(["copy", c["rel"], c["other"], c["sha256"], c["ident"], c["keep_ident"]]) for c in row["copies"]])


def _item_digest(report: dict[str, Any], row: dict[str, Any], lines: list[str] | None = None) -> bytes:
    """一个条目在确认码里的摘要。整个删的 = 整个条目的内容指纹; 只清几部分的 = 只含那几部分, 别处的变化不影响它。"""
    root = next(r for r in report["scope"]["roots"] if r["root"] == row["root"])
    lines = _part_lines(row) if lines is None else lines
    if row.get("class") and not lines:
        from tools.aipos_cli.release_dirs import digest_body

        return hashlib.sha256(digest_body(row, root).encode("utf-8")).digest()[:_HASH_BYTES]
    body = json.dumps(["parts", root["scan"], row["ident"], lines, report["scope"]["content"]] if lines
                      else [row["verdict"], row["type"], row["fp"], root["scan"], sorted(row["keep_files"]), [], None], sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).digest()[:_HASH_BYTES]


def _plan_path(gov: Path, digest: bytes) -> Path:
    return reference_index.cache_dir(gov) / f"plan-{digest.hex()}.json"


def _still_planned(gov: Path, report: dict[str, Any], row: dict[str, Any], want: bytes) -> list[dict[str, Any]] | None:
    """预演之后有几部分变了: 按预演时存下的清单, 只留下一点没变的那些, 返回变了的 [{rel, …}]; 没有那份清单或对不上 = None(整个条目跳过)。"""
    lines = reference_index.load(_plan_path(gov, want), ["plan", want.hex()])
    if not isinstance(lines, list) or not lines or _item_digest(report, row, lines) != want:
        return None
    planned = set(lines)
    now = {line: json.loads(line)[1] for line in _part_lines(row)}
    fine = {rel for line, rel in now.items() if line in planned}
    why = {p["rel"]: part_reason(p) for p in row["passed"]}
    row["clear"] = [c for c in row["clear"] if c["rel"] in fine]
    row["copies"] = [c for c in row["copies"] if c["rel"] in fine]
    lost = [json.loads(line) for line in sorted(planned - set(now))]
    return [{"rel": rel, "result": "skipped", "bytes": 0, "files": 0, "reason": text("results.now_protected", reason=why[rel]) if rel in why else text("results.changed")}
            for _kind, rel, *_rest in lost]


def _token_head(report_scope: dict[str, Any], body: str, paths: list[str], owner_ref: str | None, inside: bool = False) -> str:
    context = json.dumps([str(report_scope["governance_root"]), report_scope["host"], report_scope["fingerprint"], vr.helper_sha256(), sorted(paths),
                          owner_ref or "", body, *(["inside"] if inside else [])])
    return hashlib.sha256(context.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def plan(governance_root: str | Path, host: str | None = None, *, paths: list[str] | None = None, owner_ref: str | None = None,
         now: datetime | None = None, inside: bool = False) -> dict[str, Any]:
    """预演(工作区零写入; 只清几部分的条目把清单存进用户缓存目录, 供确认时逐部分比): 要删哪些、摘要是什么。不点名 = 全部可清项; 点名 = 只扫描并只删这些
    (待确认项须附 Owner 依据; 保留 / 读不出 = 拒, 无强删)。inside(须点名)= 目录都留着, 只清里面的可再生缓存与重复的构建副本(后者须附 Owner 依据)。"""
    named = [str(p).strip().rstrip("/") for p in paths or []]
    if inside and not named:
        raise ScratchRefused("inside_needs_path")
    scope = resolve_scope(governance_root, host, releases=True)
    report = assess(governance_root, host, now=now, scope=scope, only_keys=_named_keys(scope, named) if named else None, inside=inside, owner_ref=owner_ref)
    chosen = _choose(report, named, owner_ref, inside) if report["complete"] else []
    limit = int(declaration()["defaults"]["max_confirm_items"])
    body = base64.urlsafe_b64encode(b"".join(bytes.fromhex(r["key"]) + _item_digest(report, r) for r in chosen[:limit])).decode("ascii")
    token = f"{_TOKEN_PREFIX}.{_token_head(report['scope'], body, named, owner_ref, inside)}.{body}" if chosen else None
    for row in chosen[:limit]:
        if lines := _part_lines(row):  # 写不成 = 确认时有任何一部分变了就整个跳过
            digest = _item_digest(report, row)
            reference_index.save(_plan_path(Path(governance_root), digest), ["plan", digest.hex()], lines)
    return {"report": report, "items": chosen[:limit], "more": max(0, len(chosen) - limit), "digest": token,
            "interrupted": interrupted_runs(Path(governance_root), report["host"])}


def _named_keys(scope: dict[str, Any], named: list[str]) -> set[str]:
    """点名路径 → 条目短键(AIPOS-F332 件③: 只遍历点到的目录)。清单里转写显示的非 UTF-8 名字同时按原字节认一次。不在任何根内的 = 无键。"""
    keys: set[str] = set()
    for path in named:
        raw = re.sub(r"\\udc([89a-f][0-9a-f])", lambda m: chr(0xDC00 + int(m.group(1), 16)), path)
        for form in {path, raw}:
            root = _root_of(scope, form)
            if root is not None:
                keys.add(helper.scratch_key(root["root"], form[len(root["root"]) + 1:]))
    return keys


def _choose(report: dict[str, Any], named: list[str], owner_ref: str | None, inside: bool = False) -> list[dict[str, Any]]:
    if not named:  # 发布目录没有 Owner 依据就不进清单(AIPOS-F350)
        return [r for r in report["items"] if r["verdict"] == CLEARABLE and (not r.get("class") or _owner_basis(owner_ref))]
    by_path = {r["path"]: r for r in report["items"]}
    chosen = []
    for path in dict.fromkeys(named):
        row = by_path.get(path)
        if row is None:
            raise ScratchRefused("path_not_listed", path=path)
        if inside and row["verdict"] == KEEP:
            continue  # 里面没有可清的: 预演照列原因
        if row["verdict"] in (KEEP, UNREADABLE):
            raise ScratchRefused("path_protected", path=path, reason=reason_text(row))
        if row.get("class") and not _owner_basis(owner_ref):
            raise ScratchRefused("release_owner_ref", path=path)
        if row["verdict"] == PENDING and not _owner_basis(owner_ref):
            raise ScratchRefused("owner_ref_required", path=path)
        chosen.append(row)
    return chosen


def _owner_basis(value: str | None) -> str:
    basis = str(value or "").strip()
    return "" if "\n" in basis else basis


def execute(governance_root: str | Path, host: str | None = None, *, digest: str, actor: str, paths: list[str] | None = None,
            owner_ref: str | None = None, now: datetime | None = None, trigger: str = "manual", record_key: str | None = None,
            prepared: dict[str, Any] | None = None, seconds: float | None = None, extra: dict[str, Any] | None = None, inside: bool = False) -> dict[str, Any]:
    """按预演摘要逐项重判并删除。摘要不符 / 主机 helper 已变 = ScratchRefused(零删除); 单项有变 = 只跳过该项。
    只清几部分的条目: 每部分各自复核, 变了的只跳过那一部分。先落意图记录, 写不成即拒; 每删一项把结果落进结果记录, 写不成即停。prepared = 别处已判好的 {report, items}
    (自动清理 / 归档后回收; 同一执行路径; 条目带 rows = 只按这份清单逐文件删)。extra = 一并写进记录的键。"""
    gov = Path(governance_root).expanduser().resolve()
    named = [str(p).strip().rstrip("/") for p in paths or []]
    skipped: list[dict[str, Any]] = []
    pinned: dict[str, Any] | None = None
    if prepared is None:
        scope = resolve_scope(gov, host, releases=True)
        expected = _decode_token(scope, digest, named, owner_ref, inside)
        if not scope["local"]:
            pinned = vr.pin_helper_snapshot(gov, dry_run=False)  # 本次送入目标主机的那份原文留底(内容寻址, 与 run 固定同一快照库)
        report = assess(gov, host, now=now, only_keys=set(expected), scope=scope, inside=inside, owner_ref=owner_ref, fresh=True)
        if not report["complete"]:
            raise ScratchRefused("incomplete", why="; ".join(report["problems"]))
        rows = {r["key"]: r for r in report["items"]}
        items = []
        for key, want in expected.items():
            row = rows.get(key)
            if row is None:
                skipped.append({"path": f"#{key}", "size": 0, "reason": text("results.gone"), "result": "skipped", "bytes": 0})
            elif _item_digest(report, row) != want:
                lost = _still_planned(gov, report, row, want)
                if lost is not None and (row["clear"] or row["copies"]):
                    items.append({**row, "lost": lost})
                    continue
                changed = row["verdict"] in (KEEP, UNREADABLE)
                skipped.append({"path": row["path"], "size": row["size"], "result": "skipped", "bytes": 0,
                                "reason": text("results.now_protected", reason=reason_text(row)) if changed else text("results.changed")})
            else:
                items.append(row)
    else:
        report, items = prepared["report"], prepared["items"]
    bare = next((r["path"] for r in items if r.get("class")), None)
    if bare and not _owner_basis(owner_ref):
        raise ScratchRefused("release_owner_ref", path=bare)
    record = _RunRecord(gov, report["host"], actor=actor, digest=digest, owner_ref=_owner_basis(owner_ref), trigger=trigger, key=record_key,
                        planned=items, skipped=skipped, **(extra or {}))
    if pinned and pinned["written"]:
        record.paths.append(str(Path(pinned["path"]).resolve().relative_to(gov)))
    out = {"host": report["host"], "results": record.results, "records": record.paths, "done": True, "error": None}
    if not items:
        record.finish(None)
        return out
    roots = {r["root"]: r for r in report["scope"]["roots"]}
    todo = {(r["root"], r["rel"], w.get("chunk")): r for r in items for w in _wants(r)}
    spec = {"seconds": float(seconds if seconds is not None else declaration()["defaults"]["clean_seconds"]), "items": [
        {"root": r["root"], "rel": r["rel"], **{k: roots[r["root"]]["scan"][k] for k in ("real", "dev", "ino")}, **w} for r in items for w in _wants(r)],
        "content": report["scope"].get("content")}
    try:
        done = _run_op(report["scope"], "delete", spec, lambda row: record.add(todo.pop((row["root"], row["rel"], row.get("chunk"))), row))
        out.update(done=done["done"] and not todo, error=done["error"])
    except _RecordFailed as exc:
        out.update(done=False, error=text("record_failed", error=str(exc)))
        return out
    except ScratchRefused as exc:
        out.update(done=False, error=str(exc))
    try:
        for (_root, _rel, chunk), row in todo.items():
            record.add(row, {"result": "unknown", "bytes": 0, "detail": "", "reason": "no_answer",
                             "chunk": chunk})
        record.finish(out["error"])
    except _RecordFailed as exc:
        out.update(done=False, error=text("record_failed", error=str(exc)))
    return out


def _wants(row: dict[str, Any]) -> list[dict[str, Any]]:
    """交给执行口的一步或几步。整个删 / 按归档清单删 = 一步; 只清几部分 = 同一范围的缓存一步, 每个构建副本各一步(每步做完即落记录), 缓存在前。"""
    if row.get("rows") is not None:
        return [{"fp": row["fp"], "keep": row["keep_files"], "rows": row["rows"]}]
    if not row.get("clear") and not row.get("copies"):
        return [{"fp": row["fp"], "keep": row["keep_files"], **({"whole": row["expired"]["whole"]} if row.get("expired") else {})}]
    groups: dict[str, list[dict[str, Any]]] = {}
    for c in row["clear"]:
        groups.setdefault(helper.region_of(c["rel"], c["repo"]), []).append({k: c[k] for k in ("rel", "rule", "fp", "keep")})
    steps = [*groups.items(), *((helper.region_of(c["rel"], c["repo"]), [{"rel": c["rel"], "keep": c["other"], **{k: c[k] for k in ("sha256", "ident", "keep_ident")}}]) for c in row["copies"])]
    return [{"ident": row["ident"], "region": region, "parts": parts, "chunk": n} for n, (region, parts) in enumerate(steps)]


def _decode_token(scope: dict[str, Any], digest: str, named: list[str], owner_ref: str | None, inside: bool = False) -> dict[str, bytes]:
    parts = str(digest or "").strip().split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX or parts[1] != _token_head(scope, parts[2], named, owner_ref, inside):
        raise ScratchRefused("digest_mismatch")
    raw = base64.urlsafe_b64decode(parts[2])
    step = _KEY_BYTES + _HASH_BYTES
    return {raw[i:i + _KEY_BYTES].hex(): raw[i + _KEY_BYTES:i + step] for i in range(0, len(raw), step)}


# ---------------------------------------------------------------------------
# 记录: 意图一份(写后不再改)+ 结果一份(每删一项改写)
# ---------------------------------------------------------------------------

RECORD_PREFIX = "scratch_cleanup"


class _RunRecord:
    """一次执行的记录(清理; 归位 = file_tidy 的子类, 换 prefix / kind / record_type)。key = 卡号(自动清理, 落 events/<卡>/ 随该卡落账)或 None(手动, 落 <kind>/<主机>/)。"""

    prefix, kind, record_type = RECORD_PREFIX, "scratch_cleanups", "SCRATCH_CLEANUP"

    def __init__(self, governance_root: Path, host: str, *, actor: str, digest: str, owner_ref: str, trigger: str, key: str | None,
                 planned: list[dict[str, Any]], skipped: list[dict[str, Any]], **extra: Any) -> None:
        from tools.aipos_cli.clock import file_slug, iso_z, utc_now

        self.root, self.key, self.host = governance_root, key, host
        self.results: list[dict[str, Any]] = list(skipped)
        self.told: dict[str, dict[str, dict[str, Any]]] = {}  # 只清几部分的条目: 路径 → 各部分到目前的结果
        self.paths: list[str] = []
        at = utc_now()
        name = key or host
        stem = f"{self.prefix}_{name}_{file_slug('compact', at)}"
        taken = {p.stem for p in self._directory().glob(f"{stem}*.md")} if self._directory().is_dir() else set()
        self.run_id = next(c for c in (stem if n == 0 else f"{stem}_{n}" for n in range(1000)) if c not in taken)
        self.base = {"host": host, "actor": actor or "-", "trigger": trigger, "plan_digest": digest, "owner_ref": owner_ref or "-",
                     "run_id": self.run_id, "started_at": iso_z(at), **extra}
        resumes = [r["run_id"] for r in interrupted_runs(governance_root, host, self.kind)] if key is None else []
        self._write(self.run_id, {**self.base, "phase": "intent", "resumes": resumes}, [self._planned(r) for r in planned])
        self._flush("running", None)

    def _planned(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"path": row["path"], "size": row["size"], "reason": reason_text(row), "keep_files": [_shown(name) for name in row["keep_files"][:_ROWS_KEPT]], **_cleared(row)}

    def _directory(self) -> Path:
        from tools.aipos_cli.record_writer import record_dir

        return record_dir(self.root, "events" if self.key else self.kind, self.key or self.host)

    def _write(self, record_id: str, meta: dict[str, Any], items: list[dict[str, Any]]) -> None:
        from tools.aipos_cli.record_writer import render_markdown, write_records_atomic
        from tools.schema_constants import RecordType

        kind = getattr(RecordType, self.record_type)
        metadata: dict[str, Any] = {"record_type": RecordType.TASK_PROGRESS_EVENT if self.key else kind,
                                    "event_type": self.prefix, **({"task_id": self.key} if self.key else {}), **meta,
                                    "items": [json.dumps(i, ensure_ascii=False, sort_keys=True) for i in items]}
        body = "\n".join([f"# {record_id}", "", *(f"- {i['path']}{' → ' + i['target'] if i.get('target') else ''} · {size_text(i['size'])} · {i.get('result', 'planned')} · {i['reason']}{_expired_lines(i)}{_copy_lines(i)}" for i in items), ""])
        try:
            written = write_records_atomic(self.root, [("event" if self.key else kind, record_id,
                                                        render_markdown(metadata, body, list(metadata)), self.key or self.host)])
        except (OSError, ValueError, RuntimeError) as exc:  # RuntimeError = 写入器回滚后上抛
            raise _RecordFailed(f"{type(exc).__name__}: {exc}") from exc
        if written["paths"][0] not in self.paths:
            self.paths.append(written["paths"][0])

    def _flush(self, status: str, error: str | None) -> None:
        from tools.aipos_cli.clock import iso_z

        self._write(f"{self.run_id}_result", {**self.base, "phase": "result", "status": status, "updated_at": iso_z(),
                                              "freed_bytes": sum(r["bytes"] for r in self.results), "error": error or "-"}, self.results)

    def add(self, row: dict[str, Any], outcome: dict[str, Any]) -> None:
        entry = next((r for r in self.results if r["path"] == row["path"]), None)
        if entry is None:
            entry = {"path": row["path"], "size": row["size"], "bytes": 0, "detail": "", "keep_files": [_shown(name) for name in row["keep_files"][:_ROWS_KEPT]]}
            self.results.append(entry)
        if row.get("clear") or row.get("copies"):
            told = self.told.setdefault(row["path"], {p["rel"]: p for p in row.get("lost") or []})
            entry.update(_parts_result(row, outcome, told))
        else:
            reason = reason_text(row) if outcome["result"] in ("deleted", "kept_files") else text(f"results.{outcome['reason']}")
            entry.update(reason=reason, result=outcome["result"], bytes=outcome["bytes"], detail=outcome.get("detail") or "", **_cleared(row))
        self._flush("running", None)

    def finish(self, error: str | None) -> None:
        self._flush("incomplete" if error else "finished", error)


def _cleared(row: dict[str, Any], told: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """只清几部分的条目在记录里写明清哪几块缓存、删哪些构建副本(连同保留副本与哈希, 一个不省)与各自结果(told), 到期草稿写明删什么、留什么(太多时按大小取前面的, 其余只记块数)。"""
    if row.get("expired"):
        return {k: v for key in ("removed", "kept") for k, v in (
            (key, [[_shown(rel), *facts] for rel, *facts in sorted(row["expired"][key], key=lambda e: -e[3])[:_ROWS_KEPT]]), (f"{key}_total", len(row["expired"][key])))}
    out: dict[str, Any] = {} if not row.get("class") else {"class": row["class"], "basis": row["basis"], "risk": row["risk"], "packages": row["proof"]}

    def result(rel: str) -> list[str]:
        return [] if told is None else [told[rel]["result"], told[rel]["reason"]] if rel in told else ["not_started", ""]

    if row.get("clear"):
        shown = sorted(row["clear"], key=lambda c: (told is None or told.get(c["rel"], {}).get("result") in ("deleted", "kept_files"), -c["size"]))[:_ROWS_KEPT]
        out.update(caches=[[c["rel"], c["rule"], c["size"], c["files"], *result(c["rel"])] for c in shown], caches_total=len(row["clear"]))
    if row.get("copies"):
        out["duplicates"] = [{"path": c["rel"], "kept_copy": c["other"], "size": c["length"], "sha256": c["sha256"], **dict(zip(("result", "reason"), result(c["rel"])))} for c in row["copies"]]
    return out


def _parts_result(row: dict[str, Any], outcome: dict[str, Any], told: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """一步做完: 其中每一部分的结果并进 told, 返回条目到目前的结果 = 全部部分合起来(有没做成或还没做的 = 只做了一部分)。"""
    parts = outcome.get("parts") or [{**outcome, "rel": p["rel"], "files": 0} for p in _wants(row)[outcome["chunk"]]["parts"]]  # 没有逐部分的结果 = 整个条目没进去, 或没有回报
    for part in parts:
        why = "" if part["result"] in ("deleted", "kept_files") else text(f"results.{part['reason']}") + (f" ({part['detail']})" if part.get("detail") else "")
        told[part["rel"]] = {**part, "reason": why}
    every = [c["rel"] for c in (*row["clear"], *row["copies"])] + [p["rel"] for p in row.get("lost") or []]
    undone = [told[rel] for rel in every if rel in told and told[rel]["reason"]]
    waiting = sum(rel not in told for rel in every)
    touched = any(p["result"] in ("deleted", "kept_files", "partial") for p in told.values())
    return {"bytes": sum(p["bytes"] for p in told.values()), "result": "kept_files" if not undone and not waiting else "partial" if touched else undone[0]["result"],
            "reason": undone[0]["reason"] if undone else reason_text(row), "detail": text("parts_undone", count=len(undone) + waiting, total=len(every)) if undone or waiting else "",
            "skipped_parts": [[_shown(p["rel"]), p["reason"]] for p in undone][:_ROWS_KEPT], **_cleared(row, told)}


def _copy_lines(item: dict[str, Any]) -> str:
    """重复的构建副本与发布目录里的包在记录正文里逐个列出: 删了哪个、保留的是哪个、大小与哈希。"""
    return "".join(f"\n  - {p['path']} · {size_text(p['size'])} · SHA-256 {p['sha256'] or '-'} · {p['kept_copy'] or '-'}" for p in item.get("packages") or []) + "".join(f"\n  - {text('duplicate_line', path=d['path'], keep=d['kept_copy'], size=size_text(d['size']), sha256=d['sha256'])}{' · ' + d['result'] if d.get('result') else ''}{' · ' + d['reason'] if d.get('reason') else ''}"
                   for d in item.get("duplicates") or [])


def _expired_lines(item: dict[str, Any]) -> str:
    """到期草稿在记录正文里逐条列出删什么、留什么。"""
    return "".join(f"\n  - {text(f'expired_{key}', path=rel or '.', what=text(f'expired_what.{why}'), files=files, size=size_text(size))}"
                   for key in ("removed", "kept") for rel, why, files, size in item.get(key) or [])


def interrupted_runs(governance_root: Path, host: str, kind: str = "scratch_cleanups") -> list[dict[str, Any]]:
    """本主机没走完的手动清理 / 归位(kind = 记录类; 意图在、结果不是 finished, 且后来没有别的清理接上): [{run_id, planned, deleted}]。读不出的记录点名为 0 项。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    base = record_dir(Path(governance_root), kind, host)
    if not base.is_dir():
        return []
    metas: dict[str, dict[str, Any]] = {}
    for path in sorted(base.glob("*.md")):
        try:
            metas[path.stem] = require_frontmatter(path)[0]
        except (FrontmatterReadError, OSError):
            metas[path.stem] = {}
    resumed = {str(r) for m in metas.values() for r in m.get("resumes") or []}
    out = []
    for stem, meta in metas.items():
        if stem.endswith("_result") or stem in resumed:
            continue
        result = metas.get(f"{stem}_result") or {}
        if result.get("status") == "finished":
            continue
        gone = [i for i in result.get("items") or [] if json.loads(i).get("result") in ("deleted", "kept_files", "moved")]
        out.append({"run_id": stem, "planned": len(meta.get("items") or []), "deleted": len(gone)})
    return out


# ---------------------------------------------------------------------------
# 结案 / 撤回 / 撤换后的自动清理: 本卡目录里的可再生缓存(AIPOS-F340), 接着是全项目到期的本机草稿目录(F331 件⑧, 判据见 AIPOS-F342)
# ---------------------------------------------------------------------------

_AUTO_ERRORS = (vr.ValidationRootError, OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def auto_clean(governance_root: str | Path, task_id: str, *, trigger: str, actor: str, now: datetime | None = None) -> dict[str, Any]:
    """刚结束的这张卡自己的目录(工作 / 草稿目录 + 它登记的验证运行目录, 不论哪台机)里, 明确可再生的缓存立即清掉, 其余一概不碰; 接着清本机全部到期的草稿目录(_clean_expired; worktree_cleanup.cleanup_after 调用)。
    判定与删除就是手动清理那一套。绝不抛; 没有可清的 = 不出声不写记录; 不能清 / 出错 / 超时 / 连不上 = 只提醒一句, 之后手动清理仍可做。
    project.json scratch.auto_reclaim = false 即关闭。总时限 defaults.auto_seconds。返回 {line, records, deleted, error}。"""
    from tools.schema_loader import SchemaLoadError

    out: dict[str, Any] = {"line": "", "records": [], "deleted": [], "error": None}
    lines: list[str] = []
    errors: list[str] = []
    try:
        gov = Path(governance_root).expanduser().resolve()
        if not project_scratch(gov)["auto_reclaim"]:
            return out
        deadline = time.monotonic() + float(declaration()["defaults"]["auto_seconds"])
        hosts = [None, *sorted({e["host"] for e in vr.project_validation_roots(gov) if e["task_id"].lower() == task_id.lower() and e["runs"] and not vr.is_local_host(e["host"])})]
        shared: dict[str, Any] = {}
        for step, host in (*((_reclaim_on, host) for host in hosts), (_clean_expired, None)):
            try:
                lines += step(gov, host, task_id, trigger=trigger, actor=actor, now=now, deadline=deadline, out=out, shared=shared if host is None else {})
            except (SchemaLoadError, *_AUTO_ERRORS) as exc:  # 一处不成不耽误别的
                errors.append(f"{host or vr.local_host_label()}: {type(exc).__name__}: {exc}")
    except (SchemaLoadError, *_AUTO_ERRORS) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    if errors:
        out["error"] = "; ".join(errors)
        lines.append(_line_or_error("auto_failed", out["error"]))
    out["line"] = "\n".join(lines)
    return out


def _reclaim_on(gov: Path, host: str | None, task_id: str, *, trigger: str, actor: str, now: datetime | None, deadline: float, out: dict[str, Any],
                shared: dict[str, Any]) -> list[str]:
    """一台主机上的自动回收; 返回要说的话。回收即落账(records/events/<卡>/), 中途停下也留着记录。"""
    scope = resolve_scope(gov, host)
    keys = _own_keys(gov, scope, task_id)
    if not keys:
        return []
    scope["grace"] = float(declaration()["defaults"]["auto_grace_seconds"])
    if deadline - time.monotonic() <= 1:
        raise ValueError(text("incomplete.time"))
    try:
        report = assess(gov, host, now=now, seconds=deadline - time.monotonic(), only_keys=keys, scope=scope, shared=shared)
        found = [r for r in report["items"] if r["caches"]]
        if not found:
            return []
        if not report["complete"]:
            raise ValueError(text("incomplete.line", why="; ".join(report["problems"])))
        items = [r if r["clear"] else {**r, "clear": [{**c, "keep": []} for c in r["caches"]]} for r in found
                 if r["verdict"] == CLEARABLE and not r["keep_files"] and (r["auto"] or (r["root"], r["rel"]) in scope["runs"])]
        lines = [text("auto_kept", path=r["path"], size=size_text(sum(c["size"] for c in r["caches"])), reason=reason_text(r))
                 for r in found if r["key"] not in {i["key"] for i in items}]
        if not items:
            return lines
        done = execute(gov, host, digest="auto", actor=actor, trigger=trigger, record_key=task_id, prepared={"report": report, "items": items},
                       seconds=max(1.0, deadline - time.monotonic()))
    except _RecordFailed:
        raise
    except _AUTO_ERRORS as exc:
        _record_failure(gov, scope["host"], task_id, exc, trigger=trigger, actor=actor, out=out)
        raise
    gone = [r for r in done["results"] if r["result"] in ("deleted", "kept_files")]
    out["records"] += done["records"]
    out["deleted"] += [f"{i['path']}/{c['rel']}" for i in items if i["path"] in {r["path"] for r in gone} for c in i["clear"]]
    lines.insert(0, text("auto_line", host=done["host"], count=len(gone), size=size_text(sum(r["bytes"] for r in done["results"])), rest=len(items) - len(gone)))
    lines += [text("auto_kept", path=r["path"], size=size_text(max(0, sum(c["size"] for i in items if i["path"] == r["path"] for c in i["clear"]) - r["bytes"])), reason=r["reason"])
              for r in done["results"] if r not in gone]
    if done["error"]:
        raise ValueError("\n".join([*lines, done["error"]]))
    return lines


def _record_failure(gov: Path, host: str, task_id: str, exc: BaseException, *, trigger: str, actor: str, out: dict[str, Any]) -> None:
    """自动清理没做成也留一份记录。"""
    record = _RunRecord(gov, host, actor=actor, digest="auto", owner_ref="", trigger=trigger, key=task_id, planned=[], skipped=[])
    record.finish(f"{type(exc).__name__}: {exc}")
    out["records"] += record.paths


_JUDGE_SHARE = 0.6  # 剩余时间里最多拿这么多来判定, 其余留给删除


def _clean_expired(gov: Path, host: str | None, task_id: str, *, trigger: str, actor: str, now: datetime | None, deadline: float, out: dict[str, Any],
                   shared: dict[str, Any]) -> list[str]:
    """本项目本机全部到期的卡草稿目录(AIPOS-F342): 删掉临时脚本、缓存和能证明内容都在正式仓里的 git 仓, 留下安装包、签名材料、日志与报告和证明不了的仓。
    一处一处判, 到时限就停, 剩下的下次继续(每次换个顺序, 一处特别大的不会一直挡着别的)。清完一处即摘掉它的归属标记: 留下的东西由人决定, 以后不再反复遍历。"""
    from tools.aipos_cli.clock import utc_now
    from tools.aipos_cli.workspace_config import FileLockBusy, exclusive_flock

    now = now or utc_now()
    scope = resolve_scope(gov, host)
    keys = _expired_keys(gov, scope, now=now, shared=shared)
    if not keys:
        return []
    if deadline - time.monotonic() <= 1:
        return [text("expired_later", count=len(keys))]
    with contextlib.ExitStack() as stack:
        lock = os.open(gov, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        stack.callback(os.close, lock)
        try:
            stack.enter_context(exclusive_flock(SimpleNamespace(fileno=lambda: lock, name=str(gov)), wait=False))
        except FileLockBusy:
            return []  # 另一次结案正在清
        try:
            report, items, later = _judge_expired(gov, scope, keys, task_id, now=now, until=time.monotonic() + _JUDGE_SHARE * (deadline - time.monotonic()), shared=shared)
            if not items:
                return [text("expired_later", count=later)] if later else []
            done = execute(gov, host, digest="auto", actor=actor, trigger=trigger, record_key=task_id, prepared={"report": report, "items": items},
                           seconds=max(1.0, deadline - time.monotonic()))
        except _RecordFailed:
            raise
        except _AUTO_ERRORS as exc:
            _record_failure(gov, scope["host"], task_id, exc, trigger=trigger, actor=actor, out=out)
            raise
    gone = {r["path"]: r["result"] for r in done["results"] if r["result"] in ("deleted", "kept_files")}
    out["records"] += done["records"]
    out["deleted"] += [p for i in items if i["path"] in gone for p in ([i["path"]] if gone[i["path"]] == "deleted" else [f"{i['path']}/{_shown(e[0])}" for e in i["expired"]["removed"]])]
    lines = [text("expired_line", count=len(gone), size=size_text(sum(r["bytes"] for r in done["results"])), kept=sum(r == "kept_files" for r in gone.values()),
                  rest=later + len(items) - len(gone))]
    if done["error"]:
        raise ValueError("\n".join([*lines, done["error"]]))
    return lines


def _expired_keys(gov: Path, scope: dict[str, Any], *, now: datetime, shared: dict[str, Any]) -> set[str]:
    """廉价预筛(没有到期的就到此为止, 不查引用也不遍历): 草稿根下带产品标记、以一张已结束且过了保留期的卡命名的目录。
    验证运行目录、与手工登记的路径有重叠的目录不在此列。之后仍走完整判定。"""
    settings = project_scratch(gov)
    entries = [e["path"] for e in settings["entries"] if vr.same_host(e["host"], scope["host"])]
    found = []
    for root in scope["roots"]:
        if root["forbidden"] or not {"draft", "work"} & set(root["kinds"]) or not os.path.isdir(root["root"]):
            continue
        for name in os.listdir(root["root"]):
            path = f"{root['root']}/{name}"
            if os.path.isfile(f"{path}/{helper.SCRATCH_MARKER}") and not os.path.islink(path) and (root["root"], name) not in scope["runs"] and not any(
                    helper.is_within(e, path) or helper.is_within(path, e) for e in entries):
                found.append((root, name))
    if not found:
        return set()
    cards = _once(shared, "cards", lambda: _cards(gov))
    return {helper.scratch_key(root["root"], name) for root, name in found
            if _names_card(cards, name, root["kinds"]) and _card_verdict(cards, name, retention_days=settings["retention_days"], now=now)[0] == CLEARABLE}


def _judge_expired(gov: Path, scope: dict[str, Any], keys: set[str], task_id: str, *, now: datetime, until: float,
                   shared: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int]:
    """到期目录逐处判定(只读), 最迟到 until: (一份清单报告, 可以清的条目, 没轮到的处数)。先只凭归属与引用筛一遍, 被引用或有卡要用的不遍历。"""
    rows = owned(gov, scope, now=now, deadline=until, shared=shared)
    todo = sorted((r["key"] for r in rows if r["key"] in keys and r["verdict"] == CLEARABLE), key=lambda k: hashlib.sha256(f"{task_id}{k}".encode()).digest())
    report, items, later = None, [], 0
    for index, key in enumerate(todo):
        if time.monotonic() >= until:
            return report, items, later + len(todo) - index
        one = assess(gov, scope["host"], now=now, seconds=until - time.monotonic(), only_keys={key}, scope=scope, shared=shared, expired=True)
        if not one["complete"]:
            if time.monotonic() >= until:
                return report, items, later + len(todo) - index
            raise ValueError(text("incomplete.line", why="; ".join(one["problems"])))
        report = one
        for row in one["items"]:
            split = row.get("expired")
            if row["verdict"] != CLEARABLE or not row["auto"] or not split or split["changed"]:
                continue
            if split["unfinished"] and not split["removed"]:
                later += 1
                continue
            row["keep_files"] = [*split["keep"], *([helper.SCRATCH_MARKER] if split["unfinished"] else [])]
            row.update(clear=[], reclaim=sum(e[3] for e in split["removed"]))  # 删与留已按整个目录分好, 不再单独清缓存
            items.append(row)
    return report, items, later


def _own_keys(gov: Path, scope: dict[str, Any], task_id: str) -> set[str]:
    """这张卡自己登记的目录(短键): 本机工作 / 草稿根下以它命名的那一个 + 它的验证运行目录。别的卡的一个不带。"""
    keys = {helper.scratch_key(root, rel) for (root, rel), runs in scope["runs"].items() if all(e["task_id"].lower() == task_id.lower() for e, _run in runs)}
    for root in scope["roots"] if scope["local"] else []:
        names = {n for kind, n in (("work", task_id), ("draft", task_id.lower())) if kind in root["kinds"]}
        keys |= {helper.scratch_key(root["root"], n) for n in names if os.path.isdir(f"{root['root']}/{n}")}
    return keys


# ---------------------------------------------------------------------------
# CLI 薄壳
# ---------------------------------------------------------------------------

def render_plan(outcome: dict[str, Any], *, workspace: str, paths: list[str] | None, owner_ref: str | None, inside: bool = False) -> list[str]:
    report = outcome["report"]
    lines = [text("interrupted", **run) for run in outcome["interrupted"]]
    if not report["complete"]:
        return lines + [text("incomplete.line", why="; ".join(report["problems"]))]
    items = outcome["items"]
    held = [r for r in report["items"] if r.get("class") and r["verdict"] == CLEARABLE] if not _owner_basis(owner_ref) else []
    if held:
        lines.append(text("release.needs_owner", count=len(held), size=size_text(sum(r["reclaim"] for r in held)), command=_command(report, workspace, "clean")))
    lines += [f"  {note}" for note in report["notes"]] if report["scope"].get("services") else []
    if not items:
        return lines + [text("plan_empty", host=report["host"])] + ([line for row in report["items"] for line in (f"  {row['path']}: {reason_text(row)}", *_passed_lines(row))] if inside else [])
    lines.append(text("plan_title", host=report["host"], count=len(items), size=size_text(sum(r["reclaim"] for r in items))))
    for row in items:
        if row.get("class") and not row["clear"]:
            from tools.aipos_cli.release_dirs import item_lines

            lines += ["  " + line if not line.startswith(" ") else line for line in item_lines(row)]
            lines += _passed_lines(row)
            continue
        lines.append("  " + text("item_line", path=row["path"], size=size_text(row["size"]), files=row["files"], modified=_day(row["mtime"]),
                                 owner=row["owner"].get("task_id") or row["owner"].get("registered_by") or "-"))
        lines.append("      " + reason_text(row))
        lines += ["      " + content_line(row)] if content_line(row) else []
        blocks = sorted(row["clear"], key=lambda c: -c["size"])
        lines += ["      " + text("cache_line", path=f"{row['path']}/{c['rel']}", label=_cache_label(report["scope"], c["rule"]), size=size_text(c["size"]), files=c["files"], kept=c["kept"])
                  for c in blocks[:_CACHES_SHOWN]]
        lines += ["      " + text("duplicate_line", path=f"{row['path']}/{c['rel']}", keep=f"{row['path']}/{c['other']}", size=size_text(c["length"]), sha256=c["sha256"]) for c in row["copies"]]
        if len(blocks) > _CACHES_SHOWN:
            lines.append("      " + text("cache_more", count=len(blocks) - _CACHES_SHOWN, size=size_text(sum(c["size"] for c in blocks[_CACHES_SHOWN:]))))
        lines += ["      " + text("keep_file_line", path=f"{row['path']}/{name}") for name in (*row["keep_files"], *(k for c in blocks for k in c.get("keep") or []))]
        lines += _passed_lines(row) if inside else []
    if outcome["more"]:
        lines.append(text("plan_more", count=outcome["more"]))
    extra = (" --inside" if inside else "") + "".join(f" --path {shlex.quote(p)}" for p in paths or []) + (f" --owner-ref {shlex.quote(owner_ref)}" if owner_ref else "")
    lines.append(text("plan_confirm", command=f"{_command(report, workspace, 'clean')}{extra} --confirm {outcome['digest']}"))
    return lines


def _passed_lines(row: dict[str, Any]) -> list[str]:
    """里面没清的部分: 按原因归在一起, 每种列几个例子(全部见 --json)。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for part in row["passed"]:
        groups.setdefault(part["code"], []).append(part)
    lines = []
    for parts in sorted(groups.values(), key=lambda g: -sum(p["size"] for p in g)):
        lines.append("      " + text("passed_group", count=len(parts), size=size_text(sum(p["size"] for p in parts)), reason=part_reason(parts[0])))
        lines += [f"        {row['path']}/{p['rel']}" + (f" ({text('passed_pair', keep=p['other'], sha256=p.get('sha256') or '-')})" if "other" in p else "")
                  for p in sorted(parts, key=lambda p: -p["size"])[:_CACHES_SHOWN if parts[0]["code"] != "part_owner_ref" else None]]
    return lines


def render_results(outcome: dict[str, Any]) -> list[str]:
    results = outcome["results"]
    gone = [r for r in results if r["result"] in ("deleted", "kept_files")]
    lines = [text("done_title", host=outcome["host"], count=len(gone), size=size_text(sum(r["bytes"] for r in results)), rest=len(results) - len(gone))]
    lines += ["  " + text("result_line", path=r["path"], result=text(f"outcomes.{r['result']}"), reason=r["reason"])
              + (f" ({r['detail']})" if r.get("detail") else "") for r in results]
    lines += [f"    {r['path']}/{rel}: {why}" for r in results for rel, why in r.get("skipped_parts") or []]
    if outcome["error"]:
        lines.append(text("stopped", error=outcome["error"]))
    return lines


def run_scratch_cli(args: Any, target: dict[str, Any]) -> int | dict[str, Any]:
    """`lybra project scratch list|clean|adopt|archive|restore|register|keep|release|set-retention|set-archive-root|set-auto-reclaim|set-cache-rule|set-duplicate-rule`。target = 目标项目解析结果。
    list / clean / 被拒 = 退出码; 写 project.json 的动作 = 交给两阶段输出包装的参数 {outcome, extra, details}(由 aipos_cli 薄壳落账与出声)。"""
    from tools.aipos_cli.verb_contract import declared_exit_codes
    from tools.schema_loader import SchemaLoadError

    codes = declared_exit_codes(VERB)
    root = Path(target["project_root"])
    as_json = bool(getattr(args, "json", False))
    try:
        if args.scratch_command == "list":
            report = assess(root, args.host)
            if as_json:
                print(json.dumps({"project": target["project"], "host": report["host"], "complete": report["complete"], "problems": report["problems"],
                                  "notes": report["notes"], "retention_days": report["retention_days"], "totals": _totals(report["items"]),
                                  "items": [item_view(r) for r in report["items"]]}, ensure_ascii=False, indent=2))
            else:
                print("\n".join(render_list(report, workspace=str(root))))
            return codes["ok"] if report["complete"] else codes["incomplete"]
        if args.scratch_command == "clean":
            if args.archive_id:  # AIPOS-F339: 已归档的原件
                from tools.aipos_cli.scratch_archive import reclaim_cli

                return reclaim_cli(args, root, codes)
            return _clean_cli(args, root, codes, as_json)
        if args.scratch_command == "adopt":  # AIPOS-F350: 接管存量发布目录
            from tools.aipos_cli.release_dirs import adopt_cli

            return adopt_cli(args, root, codes)
        if args.scratch_command in ("archive", "restore"):
            from tools.aipos_cli.scratch_archive import archive_cli, restore_cli

            return (archive_cli if args.scratch_command == "archive" else restore_cli)(args, root, codes)
        outcome = apply_scratch_change(root, args.scratch_command, dry_run=not args.confirm, actor=args.actor, host=getattr(args, "host", None),
                                       path=getattr(args, "path", None), purpose=getattr(args, "purpose", None) or getattr(args, "reason", None),
                                       expires_at=getattr(args, "expires_at", None), days=getattr(args, "days", None),
                                       enabled=getattr(args, "mode", "on") == "on", rule=_rule_from(args) if args.scratch_command in _RULE_KEYS else None)
    except (ScratchRefused, vr.ValidationRootError, SchemaLoadError, OSError, ValueError) as exc:
        print(text("refused", error=str(exc)), file=sys.stderr)
        return codes["refused"]
    changed = {"set-auto-reclaim": f"set_auto_reclaim_{getattr(args, 'mode', '')}", "set-cache-rule": "remove_cache_rule" if getattr(args, "remove", False) else "set_cache_rule",
               "set-duplicate-rule": "remove_duplicate_rule" if getattr(args, "remove", False) else "set_duplicate_rule"}
    details = [text(f"changed.{changed.get(args.scratch_command, args.scratch_command.replace('-', '_'))}", path=outcome["path"], days=outcome["days"], id=getattr(args, "id", None),
                    until=(outcome["entry"] or {}).get("expires_at") or "-", why=(outcome["entry"] or {}).get("purpose") or "-")]
    if outcome["make_on"]:
        details.append(text("make_dir", host=outcome["make_on"], path=outcome["path"]))
    payload = {k: outcome[k] for k in ("dry_run", "changed", "written", "diff", "project_json")}
    return {"outcome": payload, "extra": {"action": outcome["action"], "entry": outcome["entry"]}, "details": details}


def _rule_from(args: Any) -> dict[str, Any]:
    if args.remove:
        return {"id": args.id}
    if args.scratch_command == "set-duplicate-rule":
        return {"id": args.id, "label": str(args.label or ""), "copy": str(args.copy or ""), "keep": str(args.keep or "")}
    return {"id": args.id, "kind": args.kind, "label": str(args.label or ""), "names": args.dir_name or [], "beside": args.beside or [], "inside": args.inside or [], "holds": args.holds or []}


def _clean_cli(args: Any, root: Path, codes: dict[str, int], as_json: bool) -> int:
    if args.confirm is None:
        outcome = plan(root, args.host, paths=args.path, owner_ref=args.owner_ref, inside=args.inside)
        report = outcome["report"]
        if as_json:
            print(json.dumps({"host": report["host"], "complete": report["complete"], "problems": report["problems"], "digest": outcome["digest"],
                              "more": outcome["more"], "interrupted": outcome["interrupted"], "items": [item_view(r) for r in (report["items"] if args.inside else outcome["items"])]},
                             ensure_ascii=False, indent=2))
        else:
            print("\n".join(render_plan(outcome, workspace=str(root), paths=args.path, owner_ref=args.owner_ref, inside=args.inside)))
        return codes["ok"] if report["complete"] else codes["incomplete"]
    from tools.aipos_cli.board_adapter import land_after_write, landing_view

    done = execute(root, args.host, digest=args.confirm, actor=args.actor, paths=args.path, owner_ref=args.owner_ref, inside=args.inside)
    landing = land_after_write(root, done["records"], actor=args.actor, command="scratch_clean", host=done["host"])
    if as_json:
        print(json.dumps({**done, "landing": landing_view(landing)}, ensure_ascii=False, indent=2))
    else:
        print("\n".join(render_results(done)))
        if landing:
            print(landing["line"], file=sys.stdout if landing.get("landed") else sys.stderr)
    if not done["done"]:
        return codes["incomplete"]
    return codes["ok"] if landing is None or landing.get("landed") else int(landing.get("exit_code") or codes["landing_failed"])


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
