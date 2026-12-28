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
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tools.aipos_cli import validation_root as vr
from tools.aipos_cli import validation_root_helper as helper

VERB = "lybra_project_scratch"
WRITE_ACTIONS = ("register", "keep", "release", "set-retention", "set-archive-root", "set-auto-reclaim", "set-cache-rule")
CLEARABLE, KEEP, PENDING, UNREADABLE = "clearable", "keep", "pending", "unreadable"
VERDICTS = (CLEARABLE, PENDING, KEEP, UNREADABLE)
#: 这些理由只护住其他内容, 护不住可再生的缓存(没结案、有人在用、还没收口、读不出等一律连缓存也不动; git 仓有问题时仓外的缓存仍可清)
_CONTENT_ONLY = frozenset({"retention", "closure_time_unknown", "referenced", "only_evidence_left", "content_kept", "git_worktree", "git_has_worktrees", "git_dirty", "git_unpushed",
                           "git_unreadable"})
_ENTRY_KEYS = ("host", "path", "mode", "purpose", "expires_at", "registered_by", "registered_at")
_TOKEN_PREFIX = "sc1"
_KEY_BYTES, _HASH_BYTES = 6, 9
_SUB_LIMIT = 200
_CACHES_SHOWN = 20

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
    keys = ("retention_days", "list_seconds", "clean_seconds", "auto_seconds", "auto_grace_seconds", "max_confirm_items", "archive_seconds", "archive_segment_mb", "archive_spare_mb")
    if not isinstance(defaults, dict) or any(not isinstance(defaults.get(k), int) or isinstance(defaults[k], bool) or defaults[k] < 1 for k in keys):
        raise SchemaLoadError(f"{where}.defaults 须为 {list(keys)} 各一个正整数")
    for key in ("closure_time_fields", "reference_excludes", "retention_words"):
        if not isinstance(decl.get(key), list) or not decl[key] or not all(isinstance(v, str) and v for v in decl[key]):
            raise SchemaLoadError(f"{where}.{key} 须为非空字符串列表")
    return decl


def content_declaration() -> dict[str, Any]:
    """config.schema project_json.scratch.content 唯一读取口: caches(缓存认法)、protected(保留物名字)。形不合 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError

    content = declaration().get("content") or {}
    broken = next((f"caches[{i}] {p}" for i, rule in enumerate(content.get("caches") or []) if (p := helper.content_rule_problem(rule))), None)
    named = content.get("protected") or {}
    if not content.get("caches") or broken or set(named) != set(helper.PROTECTED) or any(
            not named[k] or any(not re.fullmatch(r"\*?[^*?\[/]+\*?", g) for g in named[k]) for k in named):
        raise SchemaLoadError(f"config.schema.json project_json.scratch.content 不合: {broken or 'protected'}")
    return content


def content_spec(settings: dict[str, Any]) -> dict[str, Any]:
    """送给 helper 的内容分类声明: 产品自带的缓存认法在前, 项目补充的在后; 保留物的名字只由产品定。"""
    content = content_declaration()
    return {"caches": [*content["caches"], *settings["cache_rules"]], "protected": content["protected"]}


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
    """project.json scratch 唯一读取口: {retention_days, entries: [...], archive_root, auto_reclaim, cache_rules}(缺段 = 缺省保留期、无登记、没有归档位置、结案自动回收开着)。形不合 = ScratchRefused。只读。"""
    from tools.aipos_cli.workspace_config import read_project_json

    data = project if project is not None else read_project_json(governance_root)
    raw = data.get("scratch")
    default = int(declaration()["defaults"]["retention_days"])
    if raw is None:
        return {"retention_days": default, "entries": [], "archive_root": None, "auto_reclaim": True, "cache_rules": []}

    def bad(problem: str) -> ScratchRefused:
        return ScratchRefused("declaration_invalid", problem=problem)

    if not isinstance(raw, dict) or set(raw) - {"retention_days", "entries", "archive_root", "auto_reclaim", "cache_rules"}:
        raise bad("scratch: {retention_days, entries, archive_root, auto_reclaim, cache_rules}")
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
            "cache_rules": [dict(r) for r in rules]}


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
    """register / keep / release / set-retention / set-archive-root / set-auto-reclaim / set-cache-rule(rule 只有 id = 删这一条)的唯一写入口(update_project_json: 预演 diff / 写前预检 / 写后复核)。"""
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
    elif action == "set-cache-rule":
        if set(rule or {}) == {"id"} and rule["id"] not in {r["id"] for r in current["cache_rules"]}:
            raise ScratchRefused("declaration_invalid", problem=f"--id {rule['id']}")
    elif action == "set-archive-root":
        from tools.aipos_cli.scratch_archive import archive_root_problem

        clean = str(Path(str(path or "").strip()).expanduser())
        problem = archive_root_problem(gov, clean)
        if problem:
            raise ScratchRefused("declaration_invalid", problem=f"{clean}: {problem}")
    else:
        target = resolve_scope(gov, host)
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
        elif action == "set-cache-rule":
            others = [r for r in section.get("cache_rules") or [] if r["id"] != rule["id"]]
            section["cache_rules"] = others + ([rule] if set(rule) != {"id"} else [])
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


def host_access(governance_root: Path, host: str | None, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """怎么到一台已声明的主机(entries = 本项目全部验证根声明): {host, local, alias, fingerprint}。本机 = 直接执行; 他机须有 ssh 别名与已登记指纹。"""
    if vr.is_local_host(host):
        return {"host": vr.local_host_label(), "local": True, "alias": None, "fingerprint": None}
    hosts = vr.project_validation_hosts(governance_root)
    label = next((h for h in hosts if h.lower() == str(host).strip().lower()), None)
    if label is None:
        raise ScratchRefused("host_undeclared", host=host, hosts=", ".join(sorted(hosts)) or "-")
    known = [e for e in entries if e["host_fingerprint"] and vr.same_host(e["host"], label)]
    if not known:
        raise ScratchRefused("host_no_fingerprint", host=label)
    return {"host": label, "local": False, "alias": hosts[label]["ssh_alias"],
            "fingerprint": max(known, key=lambda e: e["declared_at"])["host_fingerprint"]}


def resolve_scope(governance_root: str | Path, host: str | None = None) -> dict[str, Any]:
    """一台主机上的扫描范围(只认声明): 本机 = 卡工作文件的根(file_layout.draft_roots)+ 本机 validation_roots 的 base; 他机 = 该主机 validation_roots 的 base。
    标准工作根(kinds 含 work)下一张卡一个条目(草稿、日志、构建、run 一起), 顾问目录往下一层列。
    他机须在 validation_roots.hosts 声明 ssh 别名且有已登记指纹。返回 {host, local, alias, fingerprint, roots, runs}。"""
    from tools.aipos_cli.file_layout import declaration as layout, draft_roots, is_work_root
    from tools.aipos_cli.subagent_kickoff import KickoffRefused, card_scratch_dir

    gov = Path(governance_root).expanduser().resolve()
    declared = vr.project_validation_roots(gov)
    entries = [e for e in declared if vr.same_host(e["host"], host)]
    access = host_access(gov, host, declared)
    local = access["local"]
    scope: dict[str, Any] = {"governance_root": gov, **access, "roots": [], "runs": {}}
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

_READ_OPS = {"scan": helper.scratch_scan, "inspect": helper.scratch_inspect, "usage": helper.scratch_usage}


def remote_helper(scope: dict[str, Any], op: str) -> tuple[list[str], bytes]:
    """在他机跑一个 helper 动作的 (命令, 先写进标准输入的 helper 原文); 主机核对摘要与自己的指纹后才执行。"""
    from tools.aipos_cli.enroll_deliver import ssh_argv

    source = vr.helper_source().encode("utf-8")
    return ssh_argv(scope["alias"], ["python3", "-c", _BOOT, str(len(source)), hashlib.sha256(source).hexdigest(), f"scratch-{op}",
                                     "--expect-fingerprint", scope["fingerprint"]]), source


def _run_op(scope: dict[str, Any], op: str, spec: dict[str, Any], on_row: Any = None, *, grace: float | None = None) -> dict[str, Any]:
    """跑一个 helper 动作。他机最多等 spec.seconds + grace 秒(缺省 scope.grace 或 60), 到时即停。scan / inspect / usage 返回其结果;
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
    limit = float(spec["seconds"]) + (grace if grace is not None else scope.get("grace", 60.0))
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


_NAME_CHAR = re.compile(r"[A-Za-z0-9_-]")
_SUB = re.compile(r"/([^\s\"'`<>|,，。；;、）】」』《》]*)")


class _References:
    """条目 → 引用点到的条目内路径, 值 = 首个引用它的文件。None 键 = 只笼统提到整个目录; "" 键 = 落点说不清(整个目录都按被点到处理)。
    sources = 条目 → {引用它的文件: 点到的路径}, 供分清在途卡点到了哪一部分。"""

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], dict[str | None, str]] = {}
        self.sources: dict[tuple[str, str], dict[str, set[str | None]]] = {}
        self.broad = 0

    def add(self, key: tuple[str, str], sub: str | None, source: str) -> None:
        found = self.hits.setdefault(key, {})
        if sub is not None and sub not in found and len(found) >= _SUB_LIMIT:
            sub = ""
        found.setdefault(sub, source)
        self.sources.setdefault(key, {}).setdefault(source, set()).add(sub)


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


def _touches(one: str, other: str) -> bool:
    """两个条目内路径是否互相包含。文字里的路径遇空格就断, 所以断在名字边界上的前半段也算。"""
    short, long = sorted((one, other), key=len)
    return long.startswith(short) and (not short or len(short) == len(long) or not _NAME_CHAR.match(long[len(short):]))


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
    top = _git_toplevel(governance_root)
    base = top or governance_root
    argv = ["git", "-C", str(base), "grep", *([] if top else ["--no-index"]), "-l", "-z", "-I", "-F", *(["-i"] if ignore_case else []),
            *(["--untracked"] if top else [])]
    for form in sorted({f for root in items for f in forms.get(root, [])}):
        argv += ["-e", form]
    argv += ["--", ".", *reference_exclude_specs()]
    left = deadline - time.monotonic()
    if left <= 0:
        raise OSError(text("incomplete.time"))
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=left)
    except subprocess.TimeoutExpired as exc:
        raise OSError(text("incomplete.time")) from exc
    if proc.returncode not in (0, 1):
        raise OSError(proc.stderr.decode("utf-8", "replace").strip()[:300])
    index = {root: {helper.path_norm(rel, ignore_case): rel for rel in rels} for root, rels in items.items()}
    middle = {root: {helper.path_norm(a, ignore_case) for a in names} for root, names in ancestors.items()}
    pattern = re.compile("(" + "|".join(re.escape(f) for f in sorted(where, key=len, reverse=True)) + r")/+(?=([^\n]{0,2048}))")
    for name in sorted(n for n in proc.stdout.split(b"\0") if n):
        if time.monotonic() > deadline:
            raise OSError(text("incomplete.time"))
        source = _shown(name.decode("utf-8", "surrogateescape"))
        try:
            body = (base / name.decode("utf-8", "surrogateescape")).read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        for match in pattern.finditer(helper.path_norm(body, ignore_case)):
            for root in where[match.group(1)]:
                _match_reference(refs, root, match.group(2), index[root], middle.get(root) or set(), source)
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
        refs.add((root, rel), _inner_path(sub.group(1) + (blank.group(0) if blank else "")) if sub else None, source)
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
           only_keys: set[str] | None = None, scope: dict[str, Any] | None = None, shared: dict[str, Any] | None = None, expired: bool = False) -> dict[str, Any]:
    """列一台主机上全部(或 only_keys 点名的)临时目录并逐项判定(只读, 唯一判据)。
    返回 {host, scope, complete, problems: [清单不完整的原因], notes, items: [条目 + verdict / reasons / keep_files / reclaim / owner / clear], retention_days}。
    clear = 只清这几块可再生缓存(空 = 判为可清 / 待确认时删整个条目); content = 各类内容的 [文件数, 占用]。
    shared = 同一次自动清理里几次判定共用的卡与引用(只读一遍)。expired = 只问到期草稿的自动清理(AIPOS-F342): 可清的条目按 helper.expired_plan 分出删与留, 写进 row["expired"]。"""
    from tools.aipos_cli.clock import utc_now

    gov = Path(governance_root).expanduser().resolve()
    now = now or utc_now()
    scope = scope or resolve_scope(gov, host)
    settings = project_scratch(gov)
    scope["content"] = content_spec(settings)
    budget = float(seconds if seconds is not None else declaration()["defaults"]["list_seconds"])
    deadline = time.monotonic() + budget
    out: dict[str, Any] = {"host": scope["host"], "scope": scope, "complete": True, "problems": [], "notes": [], "items": [],
                           "retention_days": settings["retention_days"]}
    spec = {"roots": [{k: r[k] for k in ("root", "descend", "skip")} for r in scope["roots"]], "seconds": budget,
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
    live = [r for r in out["items"] if r["verdict"] in (CLEARABLE, PENDING) or _only_cache_open(r)]
    if live and not out["problems"]:
        try:
            _judge_references(gov, scope, scan, out, live, cards, ci=ci, deadline=deadline, shared=shared, expired=expired)
        except (OSError, subprocess.SubprocessError) as exc:
            out["problems"].append(text("incomplete.references", error=str(exc)))
    for row in live if not expired else []:
        _judge_content(row, checked=not out["problems"])
    out["complete"] = not out["problems"]
    out["items"].sort(key=lambda r: (-r["reclaim"] if r["verdict"] in (CLEARABLE, PENDING) else 0, -r["size"], r["path"]))
    return out


def _judge_scan(scope: dict[str, Any], scan: dict[str, Any], cards: dict[str, Any], settings: dict[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    """扫描结果逐项按归属与自身事实判定。"""
    entries = [e for e in settings["entries"] if vr.same_host(e["host"], scope["host"])]
    declared = {r["root"]: r for r in scope["roots"]}
    rows = []
    for root in scan["roots"]:
        meta = declared[root["root"]]
        meta["scan"] = {k: root[k] for k in ("real", "dev", "ino", "present")}
        for facts in root["items"]:
            row = {**facts, "root": root["root"], "path": _shown(f"{root['root']}/{facts['rel']}"), "key": helper.scratch_key(root["root"], facts["rel"]),
                   "reasons": [], "keep_files": [], "reclaim": facts["size"], "auto": False, "clear": []}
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
                                  "device": False, "error": root["error"], "pids": [], "content": {}, "caches": [], "type": helper.node_type(f"{root['root']}/{name}")})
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
    if row["error"]:
        add(UNREADABLE, "unreadable", error=row["error"])
    _settle(row)


def _names_card(cards: dict[str, Any], name: str, kinds: list[str]) -> bool:
    """目录名就是卡号: 标准工作根 = 原样卡号, 旧草稿根 = 小写卡号。"""
    known = {c["task_id"] for c in cards["by_id"].get(name.lower()) or []}
    return bool(known) and (("work" in kinds and name in known) or ("draft" in kinds and name == name.lower()))


def _settle(row: dict[str, Any]) -> None:
    """多条理由取最保守的判定: 读不出 > 保留 > 待确认 > 可清; 无理由 = 待确认。理由按同一顺序排, 首条即主因。"""
    rank = {UNREADABLE: 0, KEEP: 1, PENDING: 2, CLEARABLE: 3}
    row["reasons"].sort(key=lambda r: rank[r[0]])
    row["verdict"] = row["reasons"][0][0] if row["reasons"] else PENDING


def _only_cache_open(row: dict[str, Any]) -> bool:
    """整个条目要留着, 但留它的理由护不住里面的可再生缓存。"""
    return row["verdict"] == KEEP and bool(row["caches"]) and all(v in (KEEP, CLEARABLE) and (v == CLEARABLE or code in _CONTENT_ONLY) for v, code, _x in row["reasons"])


def _judge_references(gov: Path, scope: dict[str, Any], scan: dict[str, Any], out: dict[str, Any], live: list[dict[str, Any]], cards: dict[str, Any], *,
                      ci: bool, deadline: float, shared: dict[str, Any] | None = None, expired: bool = False) -> None:
    """对仍可能删的条目查引用、在途卡与 git 仓。整个目录: 被引用 / 引用落不到具体文件 = 保留, 只引用到个别文件 = 那几个文件原地留下。
    其中的可再生缓存(row["clear"]): 引用点到的那一块不动, 其余仍可清; 没结束的卡要用这个目录、或只写了原卡号没说用哪部分 = 都不动。"""
    darwin = scan["platform"] == "Darwin"
    forms = {r["root"]: _path_forms(r["root"], r["scan"]["real"], str(scan["home"]), darwin) for r in scope["roots"]}
    used = {row["root"] for row in live}
    names = {r["root"]: r["names"] for r in scan["roots"] if shared is not None or r["root"] in used}  # 认引用用全部条目的名字: 点名与全量得到同一归属
    refs, unfinished = _once(shared, "references", lambda: (
        collect_references(gov, forms, names, {r["root"]: set(r["descend"]) for r in scope["roots"]}, ignore_case=ci, deadline=deadline), _open_cards(gov, cards)))
    if refs.broad:
        out["notes"].append(text("note_broad", count=refs.broad))
    ask: list[dict[str, Any]] = []
    for row in live:
        key = (row["root"], row["rel"])
        found = refs.hits.get(key) or {}
        user = _needed_by(row, refs.sources.get(key) or {}, unfinished)
        if user:
            row["reasons"].append((KEEP, "needed_by", {"task_id": user["task_id"], "state": user["state"]}))
        pointed = [helper.path_norm(sub, ci) for sub in found if sub is not None]
        row["clear"] = [c for c in row["caches"] if not user and not any(_touches(p, helper.path_norm(c["rel"], ci)) for p in pointed)]
        if None in found or "" in found or (found and row["type"] != "dir"):
            row["reasons"].append((KEEP, "referenced", {"source": found.get(None) or found.get("") or next(iter(found.values()))}))
        _settle(row)
        files = sorted(s for s in found if s) if row["verdict"] in (CLEARABLE, PENDING) else []
        if expired and row["verdict"] == CLEARABLE:
            ask.append({"root": row["root"], "rel": row["rel"], "stat": files, "git": [], "expired": {
                "fp": row["fp"], "content": scope["content"], "official": _official_repos(gov), "roots": [r["scan"]["real"] for r in scope["roots"]], "pointed": files,
                "memo": _once(shared, "repositories", dict)}})
        elif not expired and (files or (row["git"] and (row["clear"] or row["verdict"] in (CLEARABLE, PENDING)))):
            ask.append({"root": row["root"], "rel": row["rel"], "stat": files, "git": row["git"]})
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
        found = refs.hits.get((row["root"], row["rel"])) or {}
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
            row["clear"] = [c for c in row["clear"] if c["repo"] is None]
        row["expired"] = facts.get("expired")
        _settle(row)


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


def _judge_content(row: dict[str, Any], *, checked: bool) -> None:
    """最后看里面有什么: 整个条目都可再生才删整个; 有该留下的东西 = 只清其中的缓存; 没有缓存可清 = 待确认(归档, 或 Owner 点名)。
    checked = 引用与在途卡都查完了(没查完 = 不给任何缓存)。写 row 的 clear / reclaim / verdict。"""
    if not checked:
        row["clear"] = []
    kept = [k for k in helper.CONTENT_CLASSES if k in row["content"] and k not in helper.REGENERABLE]
    if row["verdict"] == CLEARABLE:
        if not kept:
            row["clear"] = []
            return
        row["reasons"].append((PENDING, "content_kept", {"kinds": kept}))
        _settle(row)
    elif not _only_cache_open(row):
        row["clear"] = []
    if row["clear"]:
        row["reasons"].insert(0, (CLEARABLE, "cache_only", {}))
        row.update(verdict=CLEARABLE, keep_files=[], reclaim=sum(c["size"] for c in row["clear"]))


def reason_text(row: dict[str, Any], lang: str | None = None) -> str:
    """主因一句人话(附留下几个被引用文件); 别处判好的条目自带 reason。"""
    if row.get("reason"):
        return row["reason"]
    _verdict, code, values = row["reasons"][0]
    if code == "cache_only":  # 其余为什么留下 = 下一条理由
        return text("reasons.cache_only", lang=lang, why=reason_text({**row, "reasons": row["reasons"][1:], "verdict": KEEP}, lang))
    if code == "content_kept":
        values = {"kinds": ", ".join(text(f"content.{k}", lang=lang) for k in values["kinds"])}
    line = text(f"reasons.{code}", lang=lang, **values)
    if row["keep_files"] and not row.get("expired") and row["verdict"] in (CLEARABLE, PENDING):
        line += text("keep_files_suffix", lang=lang, count=len(row["keep_files"]))
    return line


def _cache_label(scope: dict[str, Any], rule_id: str) -> str:
    """一条缓存认法的名字: 项目补充的用它自己的 label, 产品自带的走文案。"""
    own = next((r.get("label") for r in scope["content"]["caches"] if r["id"] == rule_id), None)
    return own or text(f"cache_rules.{rule_id}")


def content_line(row: dict[str, Any]) -> str | None:
    """各类内容各占多少(None = 没有分类结果)。"""
    parts = [text("content_part", kind=text(f"content.{k}"), size=size_text(row["content"][k][1]), files=row["content"][k][0]) for k in helper.CONTENT_CLASSES if k in row["content"]]
    return text("content_line", parts=", ".join(parts)) if parts else None


def item_view(row: dict[str, Any]) -> dict[str, Any]:
    """JSON 视图。"""
    return {**{k: row[k] for k in ("path", "root", "type", "size", "files", "verdict", "reclaim", "keep_files", "owner")},
            "content": {k: {"files": n, "size": size} for k, (n, size) in row["content"].items()},
            "clear": [{k: c[k] for k in ("rel", "rule", "kind", "files", "size", "kept")} for c in row["clear"]],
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
    for verdict in VERDICTS:
        rows = [r for r in report["items"] if r["verdict"] == verdict]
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
    return lines


def _command(report: dict[str, Any], workspace: str, action: str) -> str:
    host = "" if report["scope"]["local"] else f" --host {report['host']}"
    return f"lybra project scratch {action} --workspace-root {workspace}{host}"


# ---------------------------------------------------------------------------
# 件⑥ 预演摘要 → 确认删除
# ---------------------------------------------------------------------------

def _item_digest(report: dict[str, Any], row: dict[str, Any]) -> bytes:
    root = next(r for r in report["scope"]["roots"] if r["root"] == row["root"])
    body = json.dumps([row["verdict"], row["type"], row["fp"], root["scan"], sorted(row["keep_files"]),
                       [c["rel"] for c in row["clear"]], report["scope"]["content"] if row["clear"] else None], sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).digest()[:_HASH_BYTES]


def _token_head(report_scope: dict[str, Any], body: str, paths: list[str], owner_ref: str | None) -> str:
    context = json.dumps([str(report_scope["governance_root"]), report_scope["host"], report_scope["fingerprint"], vr.helper_sha256(), sorted(paths),
                          owner_ref or "", body])
    return hashlib.sha256(context.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def plan(governance_root: str | Path, host: str | None = None, *, paths: list[str] | None = None, owner_ref: str | None = None,
         now: datetime | None = None) -> dict[str, Any]:
    """预演(零写入): 要删哪些、摘要是什么。不点名 = 全部可清项; 点名 = 只扫描并只删这些(待确认项须附 Owner 依据; 保留 / 读不出 = 拒, 无强删)。"""
    named = [str(p).strip().rstrip("/") for p in paths or []]
    scope = resolve_scope(governance_root, host)
    report = assess(governance_root, host, now=now, scope=scope, only_keys=_named_keys(scope, named) if named else None)
    chosen = _choose(report, named, owner_ref) if report["complete"] else []
    limit = int(declaration()["defaults"]["max_confirm_items"])
    body = base64.urlsafe_b64encode(b"".join(bytes.fromhex(r["key"]) + _item_digest(report, r) for r in chosen[:limit])).decode("ascii")
    token = f"{_TOKEN_PREFIX}.{_token_head(report['scope'], body, named, owner_ref)}.{body}" if chosen else None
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


def _choose(report: dict[str, Any], named: list[str], owner_ref: str | None) -> list[dict[str, Any]]:
    if not named:
        return [r for r in report["items"] if r["verdict"] == CLEARABLE]
    by_path = {r["path"]: r for r in report["items"]}
    chosen = []
    for path in dict.fromkeys(named):
        row = by_path.get(path)
        if row is None:
            raise ScratchRefused("path_not_listed", path=path)
        if row["verdict"] in (KEEP, UNREADABLE):
            raise ScratchRefused("path_protected", path=path, reason=reason_text(row))
        if row["verdict"] == PENDING and not _owner_basis(owner_ref):
            raise ScratchRefused("owner_ref_required", path=path)
        chosen.append(row)
    return chosen


def _owner_basis(value: str | None) -> str:
    basis = str(value or "").strip()
    return "" if "\n" in basis else basis


def execute(governance_root: str | Path, host: str | None = None, *, digest: str, actor: str, paths: list[str] | None = None,
            owner_ref: str | None = None, now: datetime | None = None, trigger: str = "manual", record_key: str | None = None,
            prepared: dict[str, Any] | None = None, seconds: float | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """按预演摘要逐项重判并删除。摘要不符 / 主机 helper 已变 = ScratchRefused(零删除); 单项有变 = 只跳过该项。
    先落意图记录, 写不成即拒; 每删一项把结果落进结果记录, 写不成即停。prepared = 别处已判好的 {report, items}
    (自动清理 / 归档后回收; 同一执行路径; 条目带 rows = 只按这份清单逐文件删)。extra = 一并写进记录的键。"""
    gov = Path(governance_root).expanduser().resolve()
    named = [str(p).strip().rstrip("/") for p in paths or []]
    skipped: list[dict[str, Any]] = []
    pinned: dict[str, Any] | None = None
    if prepared is None:
        scope = resolve_scope(gov, host)
        expected = _decode_token(scope, digest, named, owner_ref)
        if not scope["local"]:
            pinned = vr.pin_helper_snapshot(gov, dry_run=False)  # 本次送入目标主机的那份原文留底(内容寻址, 与 run 固定同一快照库)
        report = assess(gov, host, now=now, only_keys=set(expected), scope=scope)
        if not report["complete"]:
            raise ScratchRefused("incomplete", why="; ".join(report["problems"]))
        rows = {r["key"]: r for r in report["items"]}
        items = []
        for key, want in expected.items():
            row = rows.get(key)
            if row is None:
                skipped.append({"path": f"#{key}", "size": 0, "reason": text("results.gone"), "result": "skipped", "bytes": 0})
            elif _item_digest(report, row) != want:
                changed = row["verdict"] in (KEEP, UNREADABLE)
                skipped.append({"path": row["path"], "size": row["size"], "result": "skipped", "bytes": 0,
                                "reason": text("results.now_protected", reason=reason_text(row)) if changed else text("results.changed")})
            else:
                items.append(row)
    else:
        report, items = prepared["report"], prepared["items"]
    record = _RunRecord(gov, report["host"], actor=actor, digest=digest, owner_ref=_owner_basis(owner_ref), trigger=trigger, key=record_key,
                        planned=items, skipped=skipped, **(extra or {}))
    if pinned and pinned["written"]:
        record.paths.append(str(Path(pinned["path"]).resolve().relative_to(gov)))
    out = {"host": report["host"], "results": record.results, "records": record.paths, "done": True, "error": None}
    if not items:
        record.finish(None)
        return out
    roots = {r["root"]: r for r in report["scope"]["roots"]}
    todo = {(r["root"], r["rel"]): r for r in items}
    spec = {"seconds": float(seconds if seconds is not None else declaration()["defaults"]["clean_seconds"]), "items": [
        {"root": r["root"], "rel": r["rel"], "fp": r["fp"], "keep": r["keep_files"],
         **{k: roots[r["root"]]["scan"][k] for k in ("real", "dev", "ino")}, **({"rows": r["rows"]} if "rows" in r else {}),
         **({"caches": [c["rel"] for c in r["clear"]]} if r.get("clear") else {}), **({"whole": r["expired"]["whole"]} if r.get("expired") else {})} for r in items], "content": report["scope"].get("content")}
    try:
        done = _run_op(report["scope"], "delete", spec, lambda row: record.add(todo.pop((row["root"], row["rel"])), row))
        out.update(done=done["done"] and not todo, error=done["error"])
    except _RecordFailed as exc:
        out.update(done=False, error=text("record_failed", error=str(exc)))
        return out
    except ScratchRefused as exc:
        out.update(done=False, error=str(exc))
    try:
        for row in todo.values():
            record.add(row, {"result": "unknown", "bytes": 0, "detail": "", "reason": "no_answer"})
        record.finish(out["error"])
    except _RecordFailed as exc:
        out.update(done=False, error=text("record_failed", error=str(exc)))
    return out


def _decode_token(scope: dict[str, Any], digest: str, named: list[str], owner_ref: str | None) -> dict[str, bytes]:
    parts = str(digest or "").strip().split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX or parts[1] != _token_head(scope, parts[2], named, owner_ref):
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
        return {"path": row["path"], "size": row["size"], "reason": reason_text(row), "keep_files": [_shown(name) for name in row["keep_files"][:_SUB_LIMIT]], **_cleared(row)}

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
        body = "\n".join([f"# {record_id}", "", *(f"- {i['path']}{' → ' + i['target'] if i.get('target') else ''} · {size_text(i['size'])} · {i.get('result', 'planned')} · {i['reason']}{_expired_lines(i)}" for i in items), ""])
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
        reason = reason_text(row) if outcome["result"] in ("deleted", "kept_files") else text(f"results.{outcome['reason']}")
        self.results.append({"path": row["path"], "size": row["size"], "reason": reason, "result": outcome["result"], "bytes": outcome["bytes"],
                             "detail": outcome.get("detail") or "", "keep_files": [_shown(name) for name in row["keep_files"][:_SUB_LIMIT]], **_cleared(row)})
        self._flush("running", None)

    def finish(self, error: str | None) -> None:
        self._flush("incomplete" if error else "finished", error)


def _cleared(row: dict[str, Any]) -> dict[str, Any]:
    """只清缓存的条目在记录里写明清哪几块, 到期草稿写明删什么、留什么(太多时按大小取前面的, 其余只记块数)。"""
    if row.get("expired"):
        return {k: v for key in ("removed", "kept") for k, v in (
            (key, [[_shown(rel), *facts] for rel, *facts in sorted(row["expired"][key], key=lambda e: -e[3])[:_SUB_LIMIT]]), (f"{key}_total", len(row["expired"][key])))}
    if not row.get("clear"):
        return {}
    shown = sorted(row["clear"], key=lambda c: -c["size"])[:_SUB_LIMIT]
    return {"caches": [[c["rel"], c["rule"], c["size"], c["files"]] for c in shown], "caches_total": len(row["clear"])}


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
        items = [r if r["clear"] else {**r, "clear": r["caches"]} for r in found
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

def render_plan(outcome: dict[str, Any], *, workspace: str, paths: list[str] | None, owner_ref: str | None) -> list[str]:
    import shlex

    report = outcome["report"]
    lines = [text("interrupted", **run) for run in outcome["interrupted"]]
    if not report["complete"]:
        return lines + [text("incomplete.line", why="; ".join(report["problems"]))]
    items = outcome["items"]
    if not items:
        return lines + [text("plan_empty", host=report["host"])]
    lines.append(text("plan_title", host=report["host"], count=len(items), size=size_text(sum(r["reclaim"] for r in items))))
    for row in items:
        lines.append("  " + text("item_line", path=row["path"], size=size_text(row["size"]), files=row["files"], modified=_day(row["mtime"]),
                                 owner=row["owner"].get("task_id") or row["owner"].get("registered_by") or "-"))
        lines.append("      " + reason_text(row))
        lines += ["      " + content_line(row)] if content_line(row) else []
        blocks = sorted(row["clear"], key=lambda c: -c["size"])
        lines += ["      " + text("cache_line", path=f"{row['path']}/{c['rel']}", label=_cache_label(report["scope"], c["rule"]), size=size_text(c["size"]), files=c["files"], kept=c["kept"])
                  for c in blocks[:_CACHES_SHOWN]]
        if len(blocks) > _CACHES_SHOWN:
            lines.append("      " + text("cache_more", count=len(blocks) - _CACHES_SHOWN, size=size_text(sum(c["size"] for c in blocks[_CACHES_SHOWN:]))))
        lines += ["      " + text("keep_file_line", path=f"{row['path']}/{name}") for name in row["keep_files"]]
    if outcome["more"]:
        lines.append(text("plan_more", count=outcome["more"]))
    extra = "".join(f" --path {shlex.quote(p)}" for p in paths or []) + (f" --owner-ref {shlex.quote(owner_ref)}" if owner_ref else "")
    lines.append(text("plan_confirm", command=f"{_command(report, workspace, 'clean')}{extra} --confirm {outcome['digest']}"))
    return lines


def render_results(outcome: dict[str, Any]) -> list[str]:
    results = outcome["results"]
    gone = [r for r in results if r["result"] in ("deleted", "kept_files")]
    lines = [text("done_title", host=outcome["host"], count=len(gone), size=size_text(sum(r["bytes"] for r in gone)), rest=len(results) - len(gone))]
    lines += ["  " + text("result_line", path=r["path"], result=text(f"outcomes.{r['result']}"), reason=r["reason"])
              + (f" ({r['detail']})" if r.get("detail") else "") for r in results]
    if outcome["error"]:
        lines.append(text("stopped", error=outcome["error"]))
    return lines


def run_scratch_cli(args: Any, target: dict[str, Any]) -> int | dict[str, Any]:
    """`lybra project scratch list|clean|archive|restore|register|keep|release|set-retention|set-archive-root|set-auto-reclaim|set-cache-rule`。target = 目标项目解析结果。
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
        if args.scratch_command in ("archive", "restore"):
            from tools.aipos_cli.scratch_archive import archive_cli, restore_cli

            return (archive_cli if args.scratch_command == "archive" else restore_cli)(args, root, codes)
        outcome = apply_scratch_change(root, args.scratch_command, dry_run=not args.confirm, actor=args.actor, host=getattr(args, "host", None),
                                       path=getattr(args, "path", None), purpose=getattr(args, "purpose", None) or getattr(args, "reason", None),
                                       expires_at=getattr(args, "expires_at", None), days=getattr(args, "days", None),
                                       enabled=getattr(args, "mode", "on") == "on", rule=_rule_from(args) if args.scratch_command == "set-cache-rule" else None)
    except (ScratchRefused, vr.ValidationRootError, SchemaLoadError, OSError, ValueError) as exc:
        print(text("refused", error=str(exc)), file=sys.stderr)
        return codes["refused"]
    changed = {"set-auto-reclaim": f"set_auto_reclaim_{getattr(args, 'mode', '')}", "set-cache-rule": "remove_cache_rule" if getattr(args, "remove", False) else "set_cache_rule"}
    details = [text(f"changed.{changed.get(args.scratch_command, args.scratch_command.replace('-', '_'))}", path=outcome["path"], days=outcome["days"], id=getattr(args, "id", None),
                    until=(outcome["entry"] or {}).get("expires_at") or "-", why=(outcome["entry"] or {}).get("purpose") or "-")]
    if outcome["make_on"]:
        details.append(text("make_dir", host=outcome["make_on"], path=outcome["path"]))
    payload = {k: outcome[k] for k in ("dry_run", "changed", "written", "diff", "project_json")}
    return {"outcome": payload, "extra": {"action": outcome["action"], "entry": outcome["entry"]}, "details": details}


def _rule_from(args: Any) -> dict[str, Any]:
    if args.remove:
        return {"id": args.id}
    return {"id": args.id, "kind": args.kind, "label": str(args.label or ""), "names": args.dir_name or [], "beside": args.beside or [], "inside": args.inside or [], "holds": args.holds or []}


def _clean_cli(args: Any, root: Path, codes: dict[str, int], as_json: bool) -> int:
    if args.confirm is None:
        outcome = plan(root, args.host, paths=args.path, owner_ref=args.owner_ref)
        report = outcome["report"]
        if as_json:
            print(json.dumps({"host": report["host"], "complete": report["complete"], "problems": report["problems"], "digest": outcome["digest"],
                              "more": outcome["more"], "interrupted": outcome["interrupted"], "items": [item_view(r) for r in outcome["items"]]},
                             ensure_ascii=False, indent=2))
        else:
            print("\n".join(render_plan(outcome, workspace=str(root), paths=args.path, owner_ref=args.owner_ref)))
        return codes["ok"] if report["complete"] else codes["incomplete"]
    from tools.aipos_cli.board_adapter import land_after_write, landing_view

    done = execute(root, args.host, digest=args.confirm, actor=args.actor, paths=args.path, owner_ref=args.owner_ref)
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
