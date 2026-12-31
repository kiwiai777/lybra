"""AIPOS-F350 — 服务器上的发布目录: 每个目录答得出「正在运行 / 用于回退 / 历史 / 临时验证 / 证据 / 认不出」, 历史版本按清单回收。

一句话: 先看实际进程和启动配置, 再看发布记录、接管登记与卡状态; 说不清的一律留下。

不另立登记和清理工具:
- 位置 = 服务发布声明(project.json release_targets 里 kind=service 的条目: release_root 与 directories / keep_rollback / kept_packages);
- 哪一版在跑、能退回哪版 = service_release.service_versions(部署与退回记录); 现状 = 主机侧 svc_where;
- 列举、归属、占用、预演、确认码、逐项删除、记录、续做 = scratch_lifecycle(`lybra project scratch list | clean`), 本模块只给它补上发布目录的分类与依据;
- 存量接管 = `lybra project scratch adopt`: 只读目录, 写一份登记(records/release_adoptions/<主机>/), 不搬动、不改名。
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tools.aipos_cli import reference_index
from tools.aipos_cli import scratch_lifecycle as sl
from tools.aipos_cli import validation_root as vr
from tools.aipos_cli import validation_root_helper as helper

#: 五类位置; releases / temporary 里的目录进清单, 其余三类只保护、从不进回收清单
KINDS = ("releases", "temporary", "config", "data", "evidence")
MANAGED = ("releases", "temporary")
CLASSES = ("running", "rollback", "history", "unused_plan", "temporary", "evidence", "config", "data", "unknown")
RECORD_KIND = "release_adoptions"
_TOKEN_PREFIX = "ra1"
#: 没执行过的预演只会留下这几样; 多出别的 = 用过
_PLAN_FILES = frozenset({"salt", "before.json", "after.json", "configs.json", "configs"})
#: 这些理由只护住目录, 护不住里面与别处保留副本一模一样的包
_COPY_OPEN = frozenset({"referenced", "content_kept", "only_evidence_left", "release_evidence"})


#: 只说明「先别清」、不说明「不是旧版」的理由: 这样的目录仍可认作回退版本(AIPOS-F356)
_UNSETTLED = frozenset({"in_flight", "carried"})
_STILL_ROLLBACK = _UNSETTLED | {"marked_keep", "registered_until", "run_open", "retention", "closure_time_unknown"}


class AdoptRefused(sl.ScratchRefused):
    """接管被拒(零写入); code ∈ verbs.schema lybra_project_scratch.texts.*.release.refusals。"""

    def __init__(self, code: str, **values: Any) -> None:
        ValueError.__init__(self, text(f"refusals.{code}", **values))
        self.code = code


def text(key: str, /, **values: Any) -> str:
    return sl.text(f"release.{key}", **values)


# ---------------------------------------------------------------------------
# 声明
# ---------------------------------------------------------------------------

def _settings() -> dict[str, Any]:
    """config.schema project_json.scratch.release: 启动配置在哪找、多大的文件才算旧包备份、系统目录里允许放发布目录的几处。"""
    from tools.schema_loader import SchemaLoadError

    found = sl.declaration().get("release") or {}
    lists = ("launch_places", "allowed_system_places")
    if any(not isinstance(found.get(k), list) or not found[k] for k in lists) or any(not isinstance(found.get(k), int) or found[k] < 1 for k in ("launch_file_bytes", "backup_min_bytes")):
        raise SchemaLoadError("config.schema.json project_json.scratch.release 未声明齐")
    return found


def places(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """一条服务声明里的全部位置 [(类别, 路径)]。"""
    return [("releases", entry["release_root"]), *((kind, path) for kind in KINDS for path in (entry.get("directories") or {}).get(kind) or [])]


def _place_problem(path: str) -> str | None:
    """会进回收清单的位置能不能用。"""
    from tools.aipos_cli.release_target import declaration as release_declaration
    from tools.schema_loader import code_repo_schema_root, load_schema

    problem = helper.canonical_problem(path)
    if problem:
        return problem
    bases = load_schema("roles", code_repo_schema_root())["write_boundary"]["validation_root"]["forbidden_bases"]
    allowed = _settings()["allowed_system_places"]
    if path in (*release_declaration()["forbidden_roots"], *bases["exact"], *bases["system_prefixes"], *allowed) or posixpath.dirname(path) in bases["home_roots"] or any(
            helper.is_within(path, p) and not any(helper.is_within(path, a) for a in allowed) for p in bases["system_prefixes"]):
        return sl.text("release.place_forbidden", path=path)
    return None


def place_problems(entry: dict[str, Any], at: str) -> list[str]:
    """声明里 directories / keep_rollback / kept_packages 的形与值校验(不写 = 没问题)。"""
    from tools.aipos_cli.service_release import text as release_text

    out: list[str] = []
    folders = entry.get("directories", {})
    if not isinstance(folders, dict) or set(folders) - set(KINDS) or any(not isinstance(v, list) or any(not isinstance(p, str) or helper.canonical_problem(p) for p in v) for v in folders.values()):
        return [release_text("declare.directories", at=at, kinds=" / ".join(KINDS))]
    keep = entry.get("keep_rollback", 1)
    if isinstance(keep, bool) or not isinstance(keep, int) or not 1 <= keep <= 50:
        out.append(release_text("declare.keep_rollback", at=at))
    kept = entry.get("kept_packages", [])
    if not isinstance(kept, list) or any(not isinstance(k, dict) or set(k) != {"host", "path"} or not vr.is_host_label(k["host"]) or not isinstance(k["path"], str)
                                         or helper.canonical_problem(k["path"]) for k in kept):
        out.append(release_text("declare.kept_packages", at=at))
    if not folders or helper.canonical_problem(str(entry["release_root"])):
        return out
    known: dict[str, str] = {}
    for kind, path in places(entry):
        if known.setdefault(path, kind) != kind:
            out.append(release_text("declare.place_twice", at=at, path=path))
        problem = _place_problem(path) if kind in MANAGED and path != entry["release_root"] else None
        if problem:
            out.append(f"{at}.directories: {problem}")
    out += [release_text("declare.place_inside", at=at, path=path, outer=outer) for kind, path in places(entry) if kind in MANAGED
            for other, outer in places(entry) if other not in MANAGED and helper.is_within(path, outer)]
    return out


def services(gov: Path, host: str | None, *, project: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """这台主机上有效的服务发布目标。project = 将写入的 project.json 内容(缺省读盘)。"""
    from tools.aipos_cli.release_target import is_service, project_release_targets, target_status

    return {tid: e for tid, e in project_release_targets(gov, project=project).items() if is_service(e) and target_status(e) == "active" and vr.same_host(e["host"], host)}


def extend_scope(scope: dict[str, Any], found: dict[str, dict[str, Any]], kinds: dict[str, set[str]]) -> None:
    """把发布目录加进扫描范围(resolve_scope 调用, 在算根之间的包含关系之前)。"""
    from tools.aipos_cli.release_target import _protected_problems
    from tools.aipos_cli.service_release_helper import STATE_DIRNAME

    patterns = sorted({e["package"] for e in found.values()})
    for tid, entry in found.items():
        for kind, path in places(entry):
            if kind not in MANAGED:
                continue
            root = next((r for r in scope["roots"] if r["root"] == path), None)
            if root is None:
                problem = _place_problem(path)
                forbidden = [problem] if problem else _protected_problems(scope["governance_root"], [path]) if scope["local"] else []
                root = {"root": path, "kinds": [], "forbidden": forbidden, "descend": [], "skip": []}
                scope["roots"].append(root)
            root["kinds"] = sorted({*root["kinds"], kind, *kinds.get(path, ())})
            root["packages"] = patterns
            if path == entry["release_root"]:
                root["descend"] = sorted({*root["descend"], STATE_DIRNAME, f"{STATE_DIRNAME}/{tid}"})
                root["skip"] = sorted({*root["skip"], f"{STATE_DIRNAME}/{tid}/lock"})
    scope["services"] = found


# ---------------------------------------------------------------------------
# 记录: 接管登记、计划
# ---------------------------------------------------------------------------

def latest_adoption(gov: str | Path, host: str) -> dict[str, Any] | None:
    """这台主机最近一次接管登记(元数据; paths = 当时登记过的目录 → 类别)。读不出 = FrontmatterReadError(不当作没登记)。"""
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    base = record_dir(Path(gov), RECORD_KIND)
    metas = [require_frontmatter(p)[0] for p in base.glob("*/*.md")] if base.is_dir() else []
    mine = [m for m in metas if vr.same_host(str(m.get("host")), host)]
    if not mine:
        return None
    meta = max(mine, key=lambda m: (str(m["created_at"]), str(m["adoption_id"])))
    items = [json.loads(i) for m in mine for i in m.get("items") or []]
    return {**meta, "services": json.loads(meta["services"]), "fingerprints": json.loads(meta["fingerprints"]), "paths": {i["path"]: i["class"] for i in items}}


def _plans(gov: Path) -> dict[str, dict[str, Any]]:
    """全部服务发布的预演记录: 计划号 → 计划原文。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.record_writer import record_dir
    from tools.aipos_cli.release_target import _JSON_BLOCK_RE, declaration as release_declaration
    from tools.aipos_cli.service_release import PLAN_SCHEMA

    out = {}
    base = record_dir(gov, "events")
    for path in base.glob(f"*/{release_declaration()['event_types']['plan']}_*.md") if base.is_dir() else []:
        try:
            _meta, body = require_frontmatter(path)
        except FrontmatterReadError:
            continue
        block = _JSON_BLOCK_RE.search(body or "")
        plan = json.loads(block.group(1)) if block else {}
        if plan.get("schema") == PLAN_SCHEMA:
            out[plan["plan_id"]] = plan
    return out


def live_fingerprint(scope: dict[str, Any]) -> str:
    """还没登记过指纹的主机: 现场读一次(同一份 helper 经同一条 ssh 送入), 钉进确认码与接管登记。"""
    from tools.aipos_cli.enroll_deliver import ssh_argv

    source = vr.helper_source().encode("utf-8")
    argv = ssh_argv(scope["alias"], ["python3", "-c", sl._BOOT, str(len(source)), hashlib.sha256(source).hexdigest(), "fingerprint"])
    try:
        done = subprocess.run(argv, input=source, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise sl.ScratchRefused("remote_failed", host=scope["host"], error=f"{type(exc).__name__}: {exc}") from exc
    found = re.search(r"hfp1:[0-9a-f]+", done.stdout.decode("utf-8", "replace"))
    if done.returncode or not found:
        raise sl.ScratchRefused("remote_failed", host=scope["host"], error=done.stderr.decode("utf-8", "replace").strip()[-300:] or f"exit {done.returncode}")
    return found.group(0)


def known_fingerprint(gov: Path, host: str) -> str | None:
    """接管登记里记下的这台主机(或保留包所在主机)的指纹。"""
    from tools.aipos_cli.record_writer import record_dir

    base = record_dir(gov, RECORD_KIND)
    for name in sorted(p.name for p in base.iterdir()) if base.is_dir() else []:
        pinned = {h.lower(): f for h, f in ((latest_adoption(gov, name) or {}).get("fingerprints") or {}).items()}
        if host.lower() in pinned:
            return pinned[host.lower()]
    return None


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------

def _holds(row: dict[str, Any], path: str | None) -> bool:
    return bool(path) and any(helper.is_within(path, form) for form in (row["path"], row["real"]))


def _where(gov: Path, tid: str, entry: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
    """服务现在用着哪些包、启动参数指到发布目录里的哪些地方(连同留着退回用的那几份保存的参数, AIPOS-F356)。看不清 = state unclear 与原因。"""
    from tools.aipos_cli.service_release import host_op, problem_line
    from tools.aipos_cli.service_release_helper import STATE_DIRNAME

    result = host_op(gov, entry, "svc_where", {
        "state_root": f"{entry['release_root']}/{STATE_DIRNAME}/{tid}", "places": sorted({p for r in scope["roots"] if "packages" in r for p in (r["root"], r["scan"]["real"])}),
        "saved": [m["state_dir"] for m in scope["release_facts"]["records"] if m.get("service") == tid][-int(entry.get("keep_rollback", 1)):]})["result"]
    if result.get("ok"):
        return result
    why = "; ".join(problem_line(p) for p in result.get("problems") or []) or str(result.get("reason") or result.get("code") or "-")
    return {"state": "unclear", "why": why, "packages": [], "unit": [], "configs": [], "cwd": None, "switching": False, "named": None, "unsaved": []}


def _packages(row: dict[str, Any], pattern: str | None = None, *, exact: bool = False) -> list[dict[str, Any]]:
    """目录里的服务包: 名字正好对上的, 加上名字里带着包名、又足够大的(旧包备份)。日志、签名材料不算。"""
    least = _settings()["backup_min_bytes"]
    return [p for p in row.get("packages") or [] if p["kept"] not in ("evidence", "signing") and (
        (p["exact"] and (pattern is None or pattern in p["exact"])) or (not exact and p["ident"][2] >= least and (pattern is None or pattern in p["patterns"])))]


def owners(gov: Path, scope: dict[str, Any]) -> dict[str, Any]:
    """发布与预演记录里的归属: owners = 目录 → 卡; 另带 plans / versions / deployed / adoption 供分类。"""
    from tools.aipos_cli.service_release import _records, service_versions

    plans = {k: p for k, p in _plans(gov).items() if vr.same_host(str(p.get("host")), scope["host"])}
    records = [meta for meta, _path in _records(gov) if vr.same_host(str(meta.get("host")), scope["host"])]
    by_path: dict[str, str] = {}
    for plan in plans.values():
        by_path[plan["state_dir"]] = plan["task_id"]
        if plan["package"]["source"] == "upload":
            by_path[plan["release_dir"]] = plan["task_id"]
    return {"owners": by_path, "plans": plans, "records": records, "versions": service_versions(gov), "adoption": latest_adoption(gov, scope["host"])}


def classify(gov: Path, scope: dict[str, Any], scan: dict[str, Any], out: dict[str, Any], *, now: datetime, retention_days: int, seconds: float) -> None:
    """给发布目录里的每一项定类别、依据和风险, 并把该留下的理由补进 row["reasons"](只读)。"""
    facts = scope["release_facts"]
    managed = {r["root"]: r for r in scope["roots"] if "packages" in r}
    rows = [r for r in out["items"] if r["root"] in managed]
    for row in rows:
        row.update({"class": "", "basis": "", "risk": [], "real": f"{managed[row['root']]['scan']['real']}/{row['rel']}", "rows": None, "proof": []})
    where = {tid: _where(gov, tid, entry, scope) for tid, entry in scope["services"].items()}
    unclear: dict[str, str] = {}
    for tid, entry in scope["services"].items():
        _versions(gov, scope, tid, where[tid], rows, unclear, deadline=time.monotonic() + seconds)
    facts["uses"] = {tid: _uses(scope, tid, where[tid], unclear) for tid in scope["services"]}
    hits, unreadable = _launch_refs(scope, scan, rows, where, seconds)
    if unreadable:
        out["notes"].append(text("note_unreadable", count=len(unreadable), paths=", ".join(unreadable[:5])))
    for tid, entry in scope["services"].items():  # 声明过的配置读不全 = 说不准它写到了谁
        told = [*entry["config_files"], *((entry.get("directories") or {}).get("config") or []), *where[tid]["configs"]]
        blind = next((p for p in unreadable if any(helper.is_within(p, t) for t in told)), None)
        if blind and tid not in unclear:
            unclear[tid] = text("config_unreadable", path=blind)
    unseen = scan.get("unseen") or {"count": 0, "users": [], "names": []}
    if unseen["count"]:
        out["notes"].append(text("note_unseen", count=unseen["count"], users=", ".join(unseen["users"][:5])))
    out["notes"] += [text("note_unclear", service=tid, why=why) for tid, why in sorted(unclear.items())]
    linked: dict[str, str] = {}
    for row in out["items"]:
        for target in row.get("links_to") or []:
            linked.setdefault(target, row["path"])
    latest = {tid: v["record"] for tid, v in facts["versions"].items()}
    states = {str(m["state_dir"]): m for m in facts["records"]}
    for row in rows:
        _place(row, scope, facts, now=now, retention_days=retention_days, states=states, latest=latest, rows=rows)
        guard = lambda code, **values: row["reasons"].append((sl.KEEP, code, values))  # noqa: E731
        used = next(((tid, path) for tid, paths in facts["uses"].items() for path in paths if _holds(row, path) or any(helper.is_within(form, path) for form in (row["path"], row["real"]))), None)
        if used and row["class"] not in ("running", "rollback"):
            guard("release_params", service=used[0], path=used[1])
        source = hits.get(posixpath.basename(row["rel"]))
        if source and row["class"] not in ("running", "rollback"):
            guard("release_launch_ref", source=source)
        pointed = next((by for target, by in linked.items() if _holds(row, target)), None)
        if pointed and row["class"] not in ("running", "rollback"):
            guard("release_linked", source=pointed)
        if row["class"] in ("history", "temporary", "evidence", "unused_plan"):
            for tid, why in unclear.items():
                if tid in facts.get("params_unknown", {}) or _packages(row, scope["services"][tid]["package"]) or f"/{tid}/" in row["rel"]:
                    guard("release_unclear", service=tid, why=why)
            same = {posixpath.basename(p["rel"]) for p in row.get("packages") or []} & set(unseen["names"])
            if same:
                guard("release_unseen", name=sorted(same)[0], users=", ".join(unseen["users"][:5]))
        if row["class"] in ("history", "unused_plan"):
            row["caches"], row["picks"] = [], []  # 要么整个删, 要么只删包; 不另清缓存
        sl._settle(row)


def _versions(gov: Path, scope: dict[str, Any], tid: str, seen: dict[str, Any], rows: list[dict[str, Any]], unclear: dict[str, str], *, deadline: float) -> None:
    """一个服务: 哪些目录在跑、留哪几版用于回退。实际进程与启动配置优先, 登记与实际不符时两边都护住。"""
    entry, facts = scope["services"][tid], scope["release_facts"]
    known, adoption = facts["versions"].get(tid) or {}, facts["adoption"] or {}
    adopted = (adoption.get("services") or {}).get(tid) or {}
    dirs = [r for r in rows if not _is_state(r)]
    at = lambda paths: [r for r in dirs if any(_holds(r, p) for p in paths)]  # noqa: E731
    package = lambda version: [(version or {}).get("package_path")]  # noqa: E731

    def mark(found: list[dict[str, Any]], kind: str, basis: str) -> None:
        for row in found:
            if row["class"] != "running" and not (row["class"] == "rollback" and kind == "rollback"):
                row.update({"class": kind, "basis": basis})
                row["reasons"].append((sl.KEEP, f"release_{kind}", {"service": tid}))

    live, unit = at(seen["packages"]), at(seen["unit"])
    recorded = at(package(known.get("running"))) or ([] if known else at(adopted.get("running") or []))
    mark(live, "running", text("basis.process", service=tid, pid=seen.get("pid")))
    mark(unit, "running", text("basis.unit", service=tid))
    if seen["state"] == "unclear" or seen["switching"]:
        unclear[tid] = seen.get("why") or text("switching")
    elif seen["state"] == "stopped":
        if not recorded and not unit:
            unclear[tid] = text("stopped_unknown")
        elif not live:
            mark(recorded, "running", text("basis.stopped", service=tid))
    elif not live:
        unclear[tid] = text("outside", path=seen["packages"][0])
    if unclear.get(tid):
        mark(recorded, "running", text("basis.record", service=tid))
    must = [(at([p]), text("basis.chosen")) for p in scope.get("chosen_rollback") or []]  # 一定留的: 点名的、实际不在跑的登记版本、正式可退的那版
    order: list[tuple[list[dict[str, Any]], str]] = []
    if live and recorded and not {r["key"] for r in recorded} & {r["key"] for r in live}:
        must.append((recorded, text("basis.mismatch", service=tid, path=live[0]["path"])))
        for row in live:
            row["risk"].append(text("risk.mismatch", path=recorded[0]["path"]))
    must.append((at(package(known.get("rollback"))), text("basis.rollback_record", service=tid)))
    earlier = [(at(package(v)), text("basis.earlier", service=tid)) for v in known.get("earlier") or []]
    chosen = [(at([p]), text("basis.adopted", at=adoption.get("created_at"))) for p in [*(adopted.get("running") or []), *(adopted.get("rollback") or [])]]
    newer = str(known.get("at") or "") >= str(adoption.get("created_at") or "")  # 接管之后又发布过
    if adopted.get("chosen") and not newer:
        must += chosen
    order = earlier + chosen if newer else chosen + earlier
    keep, mine = int(entry.get("keep_rollback", 1)), set()
    for index, (found, basis) in enumerate(must + order):
        if index >= len(must) and len(mine) >= keep:
            break
        usable = [r for r in found if r["class"] != "running" and _packages(r, entry["package"])]
        mark(usable, "rollback", basis)
        mine |= {r["key"] for r in usable}
    if len(mine) < keep:  # 记录和登记都不够: 按现有的包推断, 宁可多留
        rest = [r for r in dirs if not r["class"] and _packages(r, entry["package"], exact=True) and not any(v == sl.KEEP and c not in _STILL_ROLLBACK for v, c, _x in r["reasons"])]
        same = _same_as_backup(gov, scope, [r for r in dirs if r["class"] == "running"], rest, entry["package"], deadline)
        rest.sort(key=lambda r: (r["key"] in same, max(p["ident"][4] for p in _packages(r, entry["package"], exact=True))), reverse=True)
        short = keep - len(mine)
        for row in rest:
            if short < 1:
                break
            opened = any(c in _UNSETTLED for _v, c, _x in row["reasons"]) and row["key"] not in same
            mark([row], "rollback", text("basis.same_backup" if row["key"] in same else "basis.guessed", service=tid))
            if opened:  # 卡还没结束: 可能是没正式跑过的新包, 留下它但不占名额
                row["risk"].append(text("risk.unsettled"))
            short -= not opened


def _uses(scope: dict[str, Any], tid: str, seen: dict[str, Any], unclear: dict[str, str]) -> list[str]:
    """服务的启动参数与声明的配置文件指到的地方(AIPOS-F356): 服务停着时没有进程占用可看, 靠这个留住临时目录、配置所在的目录。
    依据 = 现在的参数、单元、最近几次发布保存的参数、接管时记下的参数; 都没有 = 说不清, 那时没有包的目录也一起留下。"""
    entry, facts = scope["services"][tid], scope["release_facts"]
    adoption = facts["adoption"] or {}
    noted = ((adoption.get("services") or {}).get(tid) or {}).get("uses") if str((facts["versions"].get(tid) or {}).get("at") or "") < str(adoption.get("created_at") or "") else None
    facts.setdefault("named", {})[tid] = seen["named"] if seen["named"] is not None else noted
    why = text("params_missing", path=seen["unsaved"][0]) if seen["unsaved"] else text("params_unknown") if seen["named"] is None and noted is None else None
    if why:
        facts.setdefault("params_unknown", {})[tid] = why
        unclear.setdefault(tid, why)
    roots = {r["root"] for r in scope["roots"]} | {r["scan"]["real"] for r in scope["roots"] if "scan" in r}
    return sorted({*(seen["named"] or []), *(noted or []), *entry["config_files"]} - roots)


def _same_as_backup(gov: Path, scope: dict[str, Any], live: list[dict[str, Any]], rest: list[dict[str, Any]], pattern: str, deadline: float) -> set[str]:
    """在跑目录里若另有一份旧包备份, 与它一模一样的那一版就是上一版。没比完 = 当没有(只影响先后, 不影响保护谁)。"""
    want: dict[tuple[str, str], dict[str, list[int]]] = {}
    backups = [(r, p) for r in live for p in _packages(r, pattern) if not p["exact"]]
    sizes = {p["ident"][2] for _r, p in backups}
    peers = [(r, p) for r in rest for p in _packages(r, pattern, exact=True) if p["ident"][2] in sizes]
    if not peers:
        return set()
    for row, p in backups + peers:
        want.setdefault((row["root"], row["rel"]), {})[p["rel"]] = p["ident"]
    known, _left = sl._hashes(gov, scope, want, deadline)
    old = {known.get((r["root"], r["rel"], p["rel"])) for r, p in backups} - {None}
    return {r["key"] for r, p in peers if known.get((r["root"], r["rel"], p["rel"])) in old}


def _is_state(row: dict[str, Any]) -> bool:
    from tools.aipos_cli.service_release_helper import STATE_DIRNAME

    return row["rel"].split("/")[0] == STATE_DIRNAME


def _place(row: dict[str, Any], scope: dict[str, Any], facts: dict[str, Any], *, now: datetime, retention_days: int, states: dict[str, Any], latest: dict[str, str],
           rows: list[dict[str, Any]]) -> None:
    """除在跑与回退以外的一项归哪类。"""
    def settle(kind: str, basis: str, code: str | None = None, **values: Any) -> None:
        row.update({"class": kind, "basis": basis})
        if code:
            row["reasons"].append((sl.KEEP, code, values))

    declared = next(((kind, path) for kind, path in scope["guarded"] if kind not in MANAGED and (helper.is_within(row["path"], path) or helper.is_within(path, row["path"]))), None)
    if declared and not row["class"]:
        return settle(declared[0], text("basis.declared", path=declared[1]), "declared_place", path=declared[1])
    if row["class"]:
        return None
    if _is_state(row):
        return _place_state(row, facts, settle, now=now, retention_days=retention_days, states=states, rows=rows)
    pending = [r for r in row["reasons"] if r[0] == sl.PENDING]
    expired = any(code == "registration_expired" for _v, code, _x in row["reasons"])
    if row["type"] != "dir" or pending or not row["reasons"] or not (row["owner"].get("task_id") or expired or row["owner"].get("registered_by")):
        row["reasons"] = [r for r in row["reasons"] if r[0] != sl.PENDING]
        return settle("unknown", text("basis.unknown", why=sl.reason_text({**row, "reasons": pending}) if pending else text("no_record")), "release_unknown")
    basis = text("basis.card", task_id=row["owner"]["task_id"]) if row["owner"].get("task_id") else text("basis.registered", why=row["owner"].get("purpose") or "-")
    mine = _packages(row)
    if mine and "releases" in next(r["kinds"] for r in scope["roots"] if r["root"] == row["root"]) and not expired:
        plan = next((p for p in facts["plans"].values() if p["release_dir"] == row["path"]), None)
        ran = [m for m in facts["records"] if row["path"] in (m.get("release_dir"), m.get("previous_release_dir"))]
        if plan and plan["package"]["source"] == "upload" and not ran:
            return settle("unused_plan", text("basis.never_ran", plan_id=plan["plan_id"]))
        settle("history", text("basis.recorded", task_id=ran[-1].get("release_task_id")) if ran else basis)
        if not ran and row["path"] not in ((facts["adoption"] or {}).get("paths") or {}):
            row["reasons"].append((sl.KEEP, "release_not_adopted", {}))
        return None
    if {"evidence", "signing"} & set(row["content"]):
        return settle("evidence", basis)
    return settle("temporary", basis)


def _place_state(row: dict[str, Any], facts: dict[str, Any], settle: Any, *, now: datetime, retention_days: int, states: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """保存启动参数的小目录: 在跑与回退版本用着的不动; 证明没执行过的预演可清; 其余是当时参数与日志的唯一一份。"""
    parts = row["rel"].split("/")
    row["reasons"] = [r for r in row["reasons"] if r[0] != sl.PENDING]
    if len(parts) != 3 or row["type"] != "dir":
        return settle("unknown", text("no_record"), "release_unknown")
    tid, plan_id = parts[1:]
    record, plan = states.get(row["path"]), facts["plans"].get(plan_id)
    last = [m for m in facts["records"] if m.get("service") == tid][-1:]
    if record is not None:
        if record in last:
            return settle("running", text("basis.state", service=tid), "release_state_used", service=tid)
        user = next((r for r in rows if r["class"] in ("running", "rollback") and not _is_state(r) and r["path"] == record.get("release_dir")), None)
        if user:
            return settle(user["class"], text("basis.state", service=tid), "release_state_used", service=tid)
        return settle("evidence", text("basis.state_old"), "release_state_record")
    if set(row.get("tops") or []) - _PLAN_FILES:
        return settle("evidence", text("basis.state_old"), "release_state_record")
    settle("unused_plan", text("basis.never_ran", plan_id=plan_id))
    if plan is None:  # 预演没做完, 没有记录: 只凭「没执行过」与放了多久
        due = datetime.fromtimestamp(row["mtime"] / 1e9, timezone.utc) + timedelta(days=retention_days)
        row["reasons"].append((sl.CLEARABLE, "release_never_ran", {}) if now >= due else (sl.KEEP, "release_recent", {"due": due.strftime("%Y-%m-%d")}))
    return None


def _launch_refs(scope: dict[str, Any], scan: dict[str, Any], rows: list[dict[str, Any]], where: dict[str, dict[str, Any]], seconds: float) -> tuple[dict[str, str], list[str]]:
    """启动配置里写到了哪些目录名: {名字: 来源}, 与读不出的位置。"""
    settings = _settings()
    declared = [p for e in scope["services"].values() for p in (*e["config_files"], *((e.get("directories") or {}).get("config") or []))]
    pointed = [p for w in where.values() for p in w["configs"]]
    around = [w["cwd"] for w in where.values() if w["cwd"]] + [r["real"] for r in rows if r["class"] in ("running", "rollback") and r["type"] == "dir"]
    names = sorted({posixpath.basename(r["rel"]) for r in rows})
    found = sl._run_op(scope, "refs", {"places": list(dict.fromkeys([*settings["launch_places"], *declared, *pointed])), "shallow": sorted(set(around)), "names": names,
                                       "file_bytes": settings["launch_file_bytes"], "seconds": seconds})
    if not found["complete"]:
        raise sl.ScratchRefused("incomplete", why=sl.text("incomplete.time"))
    own = {(r["real"], posixpath.basename(r["rel"])) for r in rows}
    hits: dict[str, str] = {}
    for name, source in found["hits"]:
        if not any(name == n and helper.is_within(source, real) for real, n in own):  # 自己目录里的脚本提到自己, 不算别处在用
            hits.setdefault(name, source)
    return hits, found["unreadable"]


# ---------------------------------------------------------------------------
# 能回收什么: 历史版本的包、与保留副本一模一样的包
# ---------------------------------------------------------------------------

def finish(gov: Path, scope: dict[str, Any], out: dict[str, Any], *, inside: bool, fresh: bool, seconds: float) -> None:
    """内容判完之后收尾: 定下每个发布目录整个删、只删其中的包, 还是留下, 并写明风险(row["rows"] / verdict / reclaim)。"""
    rows = [r for r in out["items"] if r.get("class")]
    kept = [k for e in scope["services"].values() for k in e.get("kept_packages") or []]
    ask: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for row in rows:
        if row["class"] == "evidence" and row["verdict"] == sl.PENDING:
            row["reasons"].append((sl.KEEP, "release_evidence", {}))
            sl._settle(row)
        found = [p for p in _packages(row)] if row["class"] in ("history", "temporary", "evidence", "unused_plan") and not _is_state(row) else []
        loose = [p for p in found if p["links"] == 1 and p["mine"]]
        if row["class"] in ("history", "unused_plan"):
            row["passed"] += [{"rel": p["rel"], "size": p["blocks"], "code": "hard_link" if p["links"] != 1 else "foreign_owner", "values": {}} for p in found if p not in loose]
            if row["verdict"] == sl.CLEARABLE and found and (kept or not loose):
                ask.append((row, loose))
            elif row["verdict"] == sl.CLEARABLE and found:
                _take(row, loose, [], inside)
            elif row["verdict"] == sl.CLEARABLE:
                row["reasons"].insert(0, (sl.CLEARABLE, "release_unused_plan", {}))
        elif loose and all(v == sl.CLEARABLE or code in _COPY_OPEN for v, code, _x in row["reasons"]) and not row["clear"]:
            ask.append((row, loose))
    if ask:
        _prove(gov, scope, out, rows, ask, kept, inside=inside, fresh=fresh, deadline=time.monotonic() + seconds)
    for row in rows:
        row["basis"] = row["basis"] or "-"
        if row["class"] in ("history", "unused_plan") and row["verdict"] == sl.CLEARABLE and row.get("mentions"):
            row["risk"].append(text("risk.mentioned", source=row["mentions"]))


def _take(row: dict[str, Any], packages: list[dict[str, Any]], proof: list[dict[str, Any]], inside: bool) -> None:
    """定下这一项删哪些: 除了包没有别的文件 = 整个删; 否则只删这几个包, 其余原样留下。"""
    copies = {p["rel"]: p for p in proof}
    whole = len(packages) == row["files"] and not inside and not row["passed"] and row["class"] in ("history", "unused_plan")
    row["proof"] = [{"path": p["rel"], "size": p["ident"][2], "bytes": p["blocks"], "sha256": copies.get(p["rel"], {}).get("sha256"), "kept_copy": copies.get(p["rel"], {}).get("kept_copy")} for p in packages]
    if not whole:
        row["rows"] = [{"path": p["rel"], "type": "file", "node": [p["ident"][0], p["ident"][1], p["ident"][4], p["links"]], "mtime_ns": p["ident"][3], "size": p["ident"][2]} for p in packages]
        row["risk"].append(text("risk.rest_stays", count=row["files"] - len(packages)))
    row.update(clear=[], copies=[], keep_files=[], verdict=sl.CLEARABLE, reclaim=row["size"] if whole else sum(p["blocks"] for p in packages))
    code = "release_duplicate" if row["class"] in ("temporary", "evidence") else f"release_{row['class']}"
    row["reasons"].insert(0, (sl.CLEARABLE, code, {}))
    if row["class"] == "history" and not proof:
        row["risk"].append(text("risk.no_copy_checked"))


def _prove(gov: Path, scope: dict[str, Any], out: dict[str, Any], rows: list[dict[str, Any]], ask: list[tuple[dict[str, Any], list[dict[str, Any]]]], kept: list[dict[str, str]], *,
           inside: bool, fresh: bool, deadline: float) -> None:
    """逐个包找一份保留副本: 本机在跑 / 回退目录里的, 或声明的保留位置里的; 大小与 SHA-256 都一致才算。连不上、没算完、对不上 = 不算, 包留下。"""
    want: dict[tuple[str, str], dict[str, list[int]]] = {}
    sizes = {p["ident"][2] for _row, packages in ask for p in packages}
    held: list[tuple[tuple[str, str], str, str, int]] = []  # (哈希表里的位置, 包, 给人看的位置, 大小)
    for row in rows:
        if row["class"] in ("running", "rollback") and not _is_state(row):
            for p in _packages(row):
                if p["ident"][2] in sizes:
                    want.setdefault((row["root"], row["rel"]), {})[p["rel"]] = p["ident"]
                    held.append(((row["root"], row["rel"]), p["rel"], f"{scope['host']}:{row['path']}/{p['rel']}", p["ident"][2]))
    away, trouble = _kept_hashes(gov, scope, kept, sizes, fresh=fresh, deadline=deadline)
    there = {size for *_x, size in held} | {size for size, _sha in away}
    for row, packages in ask:
        for p in packages:
            if p["ident"][2] in there:
                want.setdefault((row["root"], row["rel"]), {})[p["rel"]] = p["ident"]
    known, left = sl._hashes(gov, scope, want, deadline, fresh=fresh) if want else ({}, 0)
    if left:
        trouble.append(sl.text("incomplete.hashes", done=len(known), total=len(known) + left))
    copies: dict[tuple[int, str], str] = {}
    for place, rel, shown, size in held:
        if known.get((*place, rel)):
            copies.setdefault((size, known[(*place, rel)]), shown)
    for key, shown in away.items():
        copies.setdefault(key, shown)
    if trouble:
        out["notes"].append(text("note_copies", why="; ".join(trouble)))
    for row, packages in ask:
        proof, bare = [], []
        for p in packages:
            sha = known.get((row["root"], row["rel"], p["rel"]))
            match = copies.get((p["ident"][2], sha)) if sha else None
            (proof if match else bare).append({**p, "sha256": sha, "kept_copy": match})
        history = row["class"] in ("history", "unused_plan")
        if history and not kept:
            proof, bare = [*proof, *bare], []
        why = ("release_copy_unreachable", {"why": "; ".join(trouble)}) if trouble else ("release_no_copy", {})
        if history:
            row["passed"] += [{"rel": p["rel"], "size": p["blocks"], "code": why[0], "values": why[1], **({"sha256": p["sha256"]} if p["sha256"] else {})} for p in bare]
        if proof:
            _take(row, proof, proof, inside)
        elif history:
            row["reasons"].append((sl.KEEP, *why) if bare else (sl.KEEP, row["passed"][0]["code"], {}))
            sl._settle(row)


def _kept_hashes(gov: Path, scope: dict[str, Any], kept: list[dict[str, str]], sizes: set[int], *, fresh: bool, deadline: float) -> tuple[dict[tuple[int, str], str], list[str]]:
    """声明的保留位置里, 同样大小的包: {(大小, sha256): 主机:路径} 与没查成的原因。"""
    found: dict[tuple[int, str], str] = {}
    trouble: list[str] = []
    for host in sorted({k["host"] for k in kept}):
        spots = [k["path"] for k in kept if k["host"] == host]
        try:
            access = {"governance_root": gov, "roots": [], "grace": 60.0, **sl.host_access(gov, host, vr.project_validation_roots(gov), live=True)}
            scope.setdefault("fingerprints", {})[access["host"]] = access["fingerprint"] or helper.host_fingerprint()
            same = (access["fingerprint"] or helper.host_fingerprint()) == (scope["fingerprint"] or helper.host_fingerprint())
            own = [r["scan"]["real"] for r in scope["roots"] if "packages" in r] if same else []  # 同一台机器: 发布目录里的包不能给自己作证
            listing = sl._run_op(access, "find", {"places": spots, "sizes": sorted(sizes), "seconds": max(1.0, deadline - time.monotonic())})
            want: dict[tuple[str, str], dict[str, list[int]]] = {}
            for place, entry in listing["places"].items():
                if entry["error"]:
                    trouble.append(f"{host}:{place}: {entry['error']}")
                files = {rel: ident for rel, ident in entry["files"] if not any(helper.is_within(f"{entry['real']}/{rel}", root) for root in own)}
                if files:
                    want[(entry["real"], "")] = files
            if not listing["complete"]:
                trouble.append(f"{host}: {sl.text('incomplete.time')}")
            known, left = sl._hashes(gov, access, want, deadline, fresh=fresh) if want else ({}, 0)
            if left:
                trouble.append(f"{host}: {sl.text('incomplete.hashes', done=len(known), total=len(known) + left)}")
            for (place, _rel, rel), sha in known.items():
                if sha:
                    found.setdefault((want[(place, "")][rel][2], sha), f"{host}:{place}/{rel}")
        except (sl.ScratchRefused, OSError) as exc:
            trouble.append(str(exc))
    return found, trouble


def reclaimable(row: dict[str, Any]) -> bool:
    return bool(row.get("class")) and row["verdict"] == sl.CLEARABLE


def digest_body(row: dict[str, Any], root: dict[str, Any]) -> str:
    """一个发布目录在确认码里的内容: 整个删 = 整个目录的指纹; 只删几个包 = 只含那几个包(连同对应的保留副本)。"""
    return json.dumps(["release", row["class"], row["verdict"], root["scan"], row["ident"], row["rows"] or row["fp"], [[p["path"], p["size"], p["sha256"], p["kept_copy"]] for p in row["proof"]]], sort_keys=True)


# ---------------------------------------------------------------------------
# 给人看的清单
# ---------------------------------------------------------------------------

def item_lines(row: dict[str, Any], *, brief: bool = False) -> list[str]:
    """一项的几行: 类别与依据、为什么留或能删、风险。"""
    lines = [text("item", name=text(f"classes.{row['class']}"), path=row["path"], size=sl.size_text(row["size"]), files=row["files"], modified=sl._day(row["mtime"]))]
    lines.append("      " + text("because", basis=row["basis"], reason=sl.reason_text(row)))
    if row["verdict"] == sl.CLEARABLE and not brief:
        lines += ["      " + text("package_line", path=f"{row['path']}/{p['path']}", size=sl.size_text(p["bytes"]), copy=text("copy", path=p["kept_copy"], sha256=p["sha256"]) if p["kept_copy"] else "")
                  for p in row["proof"]]
    lines += ["      " + text("risk_line", risk=r) for r in row["risk"]]
    return lines


def render(report: dict[str, Any], *, workspace: str) -> list[str]:
    """清单里发布目录那一节: 先各类多少, 再按类逐项。"""
    rows = [r for r in report["items"] if r.get("class")]
    if not report["scope"].get("services"):
        return []
    lines = ["", text("title", services=", ".join(sorted(report["scope"]["services"])), count=len(rows), size=sl.size_text(sum(r["size"] for r in rows)))]
    for kind in CLASSES:
        found = [r for r in rows if r["class"] == kind]
        if found:
            lines.append("  " + text("class_line", name=text(f"classes.{kind}"), count=len(found), size=sl.size_text(sum(r["size"] for r in found)),
                                     reclaim=sl.size_text(sum(r["reclaim"] for r in found if reclaimable(r)))))
    outside = [f"{text(f'classes.{kind}')} {path}" for kind, path in report["scope"]["guarded"] if kind not in MANAGED]
    if outside:
        lines.append("  " + text("protected_places", paths=", ".join(outside)))
    command = sl._command(report, shlex.quote(workspace), "adopt")
    if any(code == "release_not_adopted" for r in rows for _v, code, _x in r["reasons"]):
        lines.append("  " + text("next_adopt", command=command))
    if any(map(reclaimable, rows)):
        lines.append("  " + text("next_clean", command=sl._command(report, shlex.quote(workspace), "clean")))
    for kind in CLASSES:
        found = [r for r in rows if r["class"] == kind]
        lines += ["", text("group", name=text(f"classes.{kind}"))] if found else []
        lines += ["  " + line if not line.startswith(" ") else line for row in found for line in item_lines(row, brief=True)]
    return lines


# ---------------------------------------------------------------------------
# 接管
# ---------------------------------------------------------------------------

def plan_adoption(gov: Path, host: str | None, *, rollback: list[str] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """接管预演(零写入): 每个目录归哪类、依据是什么; 确认码只认这份结果。rollback = Owner 指定用于回退的目录(按先后)。"""
    scope = sl.resolve_scope(gov, host, releases=True)
    if not scope["services"]:
        raise AdoptRefused("no_service", host=scope["host"])
    chosen = [str(p).strip().rstrip("/") for p in rollback or []]
    report = sl.assess(gov, host, now=now, scope=scope, chosen_rollback=chosen, only_keys=set())
    if not report["complete"]:
        raise sl.ScratchRefused("incomplete", why="; ".join(report["problems"]))
    rows = [r for r in report["items"] if r.get("class")]
    bad = [p for p in chosen if not any(r["path"] == p and r["class"] == "rollback" for r in rows)]
    if bad:
        raise AdoptRefused("not_rollback", path=bad[0])
    found: dict[str, Any] = {}
    for tid, entry in scope["services"].items():
        by = {kind: [r for r in rows if r["class"] == kind and not _is_state(r) and _packages(r, entry["package"])] for kind in ("running", "rollback")}
        spots = {r["path"]: r for r in by["rollback"]}
        order = [p for p in chosen if p in spots] + sorted((p for p in spots if p not in chosen), key=lambda p: max(k["ident"][4] for k in _packages(spots[p], entry["package"])), reverse=True)
        unsure = any(code in _UNSETTLED for r in by["rollback"] for _v, code, _x in r["reasons"])  # 有拿不准的 = 登记的几个都留到下次发布
        uses = scope["release_facts"]["named"][tid]
        found[tid] = {"running": [r["path"] for r in by["running"]], "rollback": order, "chosen": unsure or any(p in spots for p in chosen), **({"uses": uses} if uses is not None else {})}
    items = sorted(({"path": r["path"], "class": r["class"], "basis": r["basis"], "size": r["size"]} for r in rows), key=lambda i: i["path"])
    prints = {scope["host"]: scope["fingerprint"] or helper.host_fingerprint(), **_kept_prints(gov, scope)}
    body = json.dumps([str(gov), prints, vr.helper_sha256(), found, [[i["path"], i["class"]] for i in items]], sort_keys=True)
    return {"report": report, "services": found, "items": items, "fingerprints": prints, "digest": f"{_TOKEN_PREFIX}.{hashlib.sha256(body.encode('utf-8')).hexdigest()[:32]}"}


def _kept_prints(gov: Path, scope: dict[str, Any]) -> dict[str, str]:
    """保留包所在主机的指纹(连不上的这次不登记)。"""
    out = {}
    for host in sorted({k["host"] for e in scope["services"].values() for k in e.get("kept_packages") or []}):
        try:
            access = sl.host_access(gov, host, vr.project_validation_roots(gov), live=True)
        except sl.ScratchRefused:
            continue
        out[access["host"]] = access["fingerprint"] or helper.host_fingerprint()
    return out


def execute_adoption(gov: Path, host: str | None, *, digest: str, actor: str, rollback: list[str] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """按预演的确认码写一份接管登记(只写治理仓; 主机上什么都不动)。"""
    from tools.aipos_cli.clock import file_slug, iso_z, utc_now
    from tools.aipos_cli.record_writer import record_dir, render_markdown, write_records_atomic
    from tools.schema_constants import RecordType

    plan = plan_adoption(gov, host, rollback=rollback, now=now)
    if digest != plan["digest"]:
        raise sl.ScratchRefused("digest_mismatch")
    label, at = plan["report"]["host"], utc_now()
    stem = f"release_adoption_{label}_{file_slug('compact', at)}"
    record_id = next(c for c in (stem if n == 0 else f"{stem}_{n}" for n in range(1000)) if not (record_dir(gov, RECORD_KIND, label) / f"{c}.md").exists())
    dump = lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True)  # noqa: E731
    meta = {"record_type": RecordType.RELEASE_ADOPTION, "adoption_id": record_id, "host": label, "created_at": iso_z(at), "actor": actor or "-", "plan_digest": digest,
            "services": dump(plan["services"]), "fingerprints": dump(plan["fingerprints"]), "items": [dump(i) for i in plan["items"]]}
    names = {kind: text(f"classes.{kind}") for kind in CLASSES}
    body = "\n".join([f"# {record_id}", "", *(" · ".join([f"- {names[i['class']]}", i["path"], sl.size_text(i["size"]), i["basis"]]) for i in plan["items"]), ""])
    try:
        written = write_records_atomic(gov, [(RecordType.RELEASE_ADOPTION, record_id, render_markdown(meta, body, list(meta)), label)])
    except (ValueError, RuntimeError) as exc:
        raise OSError(f"{type(exc).__name__}: {exc}") from exc
    return {**plan, "record": written["paths"][0]}


def adopt_cli(args: Any, gov: Path, codes: dict[str, int]) -> int:
    if args.confirm is None:
        plan = plan_adoption(gov, args.host, rollback=args.rollback)
    else:
        plan = execute_adoption(gov, args.host, digest=args.confirm, actor=args.actor, rollback=args.rollback)
    report = plan["report"]
    view = {"host": report["host"], "services": plan["services"], "items": plan["items"], "notes": report["notes"], "digest": plan["digest"], "record": plan.get("record")}
    if args.confirm is None:
        options = "".join(f" --rollback {shlex.quote(p)}" for p in args.rollback or [])
        lines = [text("adopt_title", host=report["host"], count=len(plan["items"])), *(f"  {n}" for n in report["notes"]), *render(report, workspace=str(gov))[2:], "",
                 text("adopt_confirm", command=f"{sl._command(report, shlex.quote(str(gov)), 'adopt')}{options} --confirm {plan['digest']}")]
        print(json.dumps(view, ensure_ascii=False, indent=2) if args.json else "\n".join(lines))
        return codes["ok"]
    from tools.aipos_cli.board_adapter import land_after_write

    landing = land_after_write(gov, [plan["record"]], actor=args.actor, command="scratch_adopt", host=report["host"])
    view["landing"] = {k: v for k, v in landing.items() if k != "line"}
    counts = ", ".join(f"{text(f'classes.{kind}')} {n}" for kind in CLASSES if (n := sum(i["class"] == kind for i in plan["items"])))
    print(json.dumps(view, ensure_ascii=False, indent=2) if args.json else "\n".join([text("adopt_done", host=report["host"], counts=counts, record=plan["record"]), landing["line"]]))
    return codes["ok"] if landing.get("landed") else int(landing.get("exit_code") or codes["landing_failed"])


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
