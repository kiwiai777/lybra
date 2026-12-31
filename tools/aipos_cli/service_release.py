"""AIPOS-F349: 更新运行中的服务(发布目标的「服务」一类): 参数默认一项不变, 未写明的变化在停服务之前拦下。

一句话: 顾问用一份 JSON 声明服务怎么认、发布目录、配置文件和业务检查; 之后只需 `lybra release plan → apply → verify`, 需要时 `rollback`。

与静态发布共用: 声明存取与两阶段写入、卡与授权判定、计划记录与计划哈希、ssh 送入、部署记录(release_target); 主机侧 = service_release_helper。
本模块只做: 声明形校验、组织一次更新的四步、把主机侧的问题码翻成用户语言。文案 = verbs.schema lybra_release.texts(中英双语)。
参数原值只在目标主机的状态目录; 这里收到的、写进记录的只有名字和「变了 / 少了 / 多了」(声明 visible 的几项带值)。
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
import secrets
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.aipos_cli import release_helper as base_helper
from tools.aipos_cli import release_target as rt
from tools.aipos_cli import service_release_helper as helper
from tools.aipos_cli import validation_root as vr

KIND = "service"
PLAN_SCHEMA = "lybra-service-release-plan-v1"
PLAN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}")
ENVIRONMENTS = ("test", rt.PRODUCTION_ZONE)
#: 声明文件里可省的键与缺省值
OPTIONAL = {"config_files": [], "visible": [], "keep_running": [], "checks": [], "start_recipe": None, "stop_seconds": 60, "ready_seconds": 180}
REQUIRED = ("environment", "release_root", "run", "package")
#: AIPOS-F350: 发布目录管理用的键; 不写就不进声明(以前的声明照样有效), 读取口 = release_dirs
PLACES = ("directories", "keep_rollback", "kept_packages")
_REFUSAL_CODES = {"params": "RELEASE_PARAMS_CHANGED", "state": "RELEASE_STATE_CHANGED", "basis": "RELEASE_ROLLBACK_UNRELIABLE",
                  "unsupported": "RELEASE_SERVICE_UNSUPPORTED", "request": "RELEASE_PLAN_REFUSED"}

_BOOTSTRAP = ("import sys,hashlib,json\n"
              "b=sys.stdin.buffer\n"
              "p=[b.read(int(n)) for n in b.readline().split()]\n"
              "if hashlib.sha256(b''.join(p)).hexdigest()!='@SHA@':\n"
              " sys.stdout.write(json.dumps({'ok':False,'code':'HELPER_SHA256_MISMATCH','reason':'helper sha256 != pinned @SHA@'})+'\\n')\n"
              " sys.exit(3)\n"
              "g={'__name__':'lybra_release_helper'}\n"
              "for s in p: exec(compile(s,'lybra_release_helper','exec'),g)\n"
              f"sys.exit(g['{helper.serve_service.__name__}'](b))\n")


def text(key: str, /, **values: Any) -> str:
    """文案(verbs.schema lybra_release.texts)按用户语言填好。"""
    from tools.aipos_cli.i18n import fill, resolve_language, surface_texts
    from tools.schema_loader import SchemaLoadError

    where, lang = "verbs.schema.json verbs.lybra_release.texts", resolve_language()
    node: Any = surface_texts(rt.verb_declaration().get("texts"), lang, where=where)
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    if not isinstance(node, str):
        raise SchemaLoadError(f"{where}.{lang}.{key} 未声明")
    return fill(node, values, where=f"{where}.{key}", lang=lang)


# ---------------------------------------------------------------------------
# 声明
# ---------------------------------------------------------------------------

def _is_strings(value: Any, *, empty: bool = True) -> bool:
    return isinstance(value, list) and (empty or bool(value)) and all(isinstance(v, str) and v.strip() for v in value)


def _run_problems(run: Any, at: str, extra: tuple[str, ...] = ()) -> list[str]:
    """怎么认出一个服务: {manager: systemd, unit, scope?} 或 {manager: process, args, exe?}。"""
    if not isinstance(run, dict) or run.get("manager") not in ("systemd", "process"):
        return [text("declare.run", at=at)]
    keys = {"systemd": {"manager", "unit", "scope"}, "process": {"manager", "exe", "args"}}[run["manager"]] | set(extra)
    ok = not set(run) - keys and all(isinstance(run.get(k), str) and run[k].strip() for k in extra)
    if run["manager"] == "systemd":
        ok = ok and bool(re.match(r"^[A-Za-z0-9@_.:\\-]+\.service$", str(run.get("unit") or ""))) and run.get("scope", "system") in ("system", "user")
    else:
        ok = ok and _is_strings(run.get("args"), empty=False) and isinstance(run.get("exe", ""), str)
    return [] if ok else [text("declare.run", at=at)]


def _check_problems(check: Any, at: str) -> list[str]:
    if not isinstance(check, dict) or not isinstance(check.get("id"), str) or ("url" in check) == ("command" in check):
        return [text("declare.check", at=at)]
    allowed = {"id", "contains", "timeout_seconds"} | ({"url", "status"} if "url" in check else {"command"})
    ok = (not set(check) - allowed and (_is_strings(check["command"], empty=False) if "command" in check else
                                       isinstance(check["url"], str) and check["url"].startswith(("http://", "https://")))
          and all(isinstance(check.get(k, 1), int) for k in ("status", "timeout_seconds")) and isinstance(check.get("contains", ""), str))
    return [] if ok else [text("declare.check", at=at)]


def service_problems(entry: dict[str, Any], at: str) -> list[str]:
    """一条服务声明里服务自己的那些键(公共键由 release_target.entry_problems 核)。"""
    problems: list[str] = []
    if entry["environment"] not in ENVIRONMENTS:
        problems.append(text("declare.environment", at=at, allowed=" / ".join(ENVIRONMENTS)))
    problems += _run_problems(entry["run"], f"{at}.run")
    if not isinstance(entry["package"], str) or not entry["package"].strip() or "/" in entry["package"]:
        problems.append(text("declare.package", at=at))
    if not _is_strings(entry["config_files"]) or any(vr.helper.canonical_problem(p) for p in entry["config_files"]):
        problems.append(text("declare.config_files", at=at))
    if not _is_strings(entry["visible"]):
        problems.append(text("declare.visible", at=at))
    from tools.aipos_cli.release_dirs import place_problems

    problems += place_problems(entry, at)
    if entry["start_recipe"] is not None and not _is_strings(entry["start_recipe"], empty=False):
        problems.append(text("declare.start_recipe", at=at))
    for key in ("stop_seconds", "ready_seconds"):
        if isinstance(entry[key], bool) or not isinstance(entry[key], int) or not 1 <= entry[key] <= 1800:
            problems.append(text("declare.seconds", at=f"{at}.{key}"))
    for key in ("keep_running", "checks"):
        items = entry[key]
        if not isinstance(items, list):
            problems.append(text("declare.list", at=f"{at}.{key}"))
            continue
        for index, item in enumerate(items):
            where = f"{at}.{key}[{index}]"
            problems += _run_problems(item, where, ("id",)) if key == "keep_running" else _check_problems(item, where)
        ids = [item.get("id") for item in items if isinstance(item, dict)]
        if len(set(map(str, ids))) != len(ids):
            problems.append(text("declare.duplicate", at=f"{at}.{key}"))
    return problems


def declared_service(governance_root: Path, path: str) -> dict[str, Any]:
    """读声明文件 → 服务自己的键(补缺省)。认不得的键 = 拒。"""
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise rt._err("RT_DECLARATION_INVALID", text("declare.file", path=path, error=exc)) from exc
    known = {*REQUIRED, *OPTIONAL, *PLACES, "repo"}
    unknown = sorted(set(data) - known) if isinstance(data, dict) else ["?"]
    missing = [k for k in REQUIRED if k not in data] if isinstance(data, dict) else []
    if unknown or missing:
        raise rt._err("RT_DECLARATION_INVALID", text("declare.keys", path=path, missing=", ".join(missing) or "-", unknown=", ".join(unknown) or "-"))
    from tools.aipos_cli.workspace_config import project_repos

    return {"repo": data.get("repo") or project_repos(governance_root).get("default") or "", **{k: data[k] for k in REQUIRED},
            **{k: data.get(k, default) for k, default in OPTIONAL.items()}, **{k: data[k] for k in PLACES if k in data}}


# ---------------------------------------------------------------------------
# AIPOS-F356: 发布目录与验证目录不能同时管一批文件; 存量的旧验证目录可以接管
# ---------------------------------------------------------------------------

def _overlaps(left: str, right: str) -> bool:
    return vr.helper.is_within(left, right) or vr.helper.is_within(right, left)


def _asked_paths(gov: Path, entry: dict[str, Any], asked: list[str], known: set[str], entries: list[dict[str, Any]]) -> list[str]:
    """`--take-over` 给的目录逐个核对: 须正好是这台主机上登记过的验证目录、这份声明用得上, 且不是本项目放工作文件的标准目录。"""
    from tools.aipos_cli import file_layout
    from tools.aipos_cli.release_dirs import places

    here = {e["base"] for e in entries if vr.same_host(e["host"], entry["host"])}
    used = [p for _kind, p in places(entry) if p != entry["release_root"]]
    out, problems = [], []
    for raw in asked:
        path = raw.strip().rstrip("/") or raw
        work = file_layout.is_work_root(gov, path) or (vr.is_local_host(entry["host"]) and any(_overlaps(path, str(root)) for root, _standard in file_layout.draft_roots(gov)))
        if vr.helper.canonical_problem(path):
            problems.append(f"--take-over {vr.helper.canonical_problem(path)}")
        elif path not in here | known:
            others = sorted({e["host"] for e in entries if e["base"] == path})
            problems.append(text("take_over.other_host", path=path, host=entry["host"], others=", ".join(others)) if others else
                            text("take_over.not_registered", path=path, host=entry["host"], known=", ".join(sorted(here)) or "-"))
        elif work:
            problems.append(text("take_over.work_root", path=path))
        elif not any(_overlaps(path, p) for p in used):
            problems.append(text("take_over.not_used", path=path))
        out.append(path)
    if problems:
        raise rt._err("RT_DECLARATION_INVALID", *problems)
    return list(dict.fromkeys(out))


def _affected(entries: list[dict[str, Any]], cards: dict[str, Any], host: str, path: str) -> dict[str, Any]:
    """接管一个旧验证目录会牵涉哪些登记与运行(只读): 逐条的卡状态、到期、收口情况, 与拦住接管的(登记没到期、卡没结束、运行没收口)。"""
    from tools.aipos_cli.validation_run_finish import _card_reason

    rows, blocked = [], []
    for e in entries:
        if e["base"] != path or not vr.same_host(e["host"], host) or e["revoked_at"]:
            continue
        state, reason = _card_reason(cards, e["task_id"])
        open_runs = [r["run_id"] for r in e["runs"] if not r["finished_at"]]
        row = {"id": e["id"], "task_id": e["task_id"], "card": state, "ended": reason is None, "expires_at": e["expires_at"],
               "expired": vr.declaration_status(e) == "expired", "runs": [r["run_id"] for r in e["runs"]], "open_runs": open_runs}
        rows.append(row)
        if open_runs and not row["expired"] and not row["ended"]:
            blocked.append(row)
    return {"path": path, "declarations": rows, "blocked": blocked,
            "revoked": sum(1 for e in entries if e["base"] == path and vr.same_host(e["host"], host) and e["revoked_at"])}


def _affected_lines(item: dict[str, Any]) -> list[str]:
    rows = item["declarations"]
    out = [text("take_over.summary", path=item["path"], count=len(rows), expired=sum(r["expired"] for r in rows), runs=sum(len(r["runs"]) for r in rows),
                open=sum(len(r["open_runs"]) for r in rows), revoked=item["revoked"])]
    for r in rows:
        runs = text("take_over.runs_open" if r["open_runs"] else "take_over.runs_done", runs=", ".join(r["open_runs"])) if r["runs"] else text("take_over.no_runs")
        out.append("  " + text("take_over.line", id=r["id"], task_id=r["task_id"], state=r["card"] or text("take_over.no_card"), expires=r["expires_at"],
                               expiry=text("take_over.expired" if r["expired"] else "take_over.valid"), runs=runs))
    unended = list(dict.fromkeys(r["task_id"] for r in rows if not r["ended"]))
    return out + ([text("take_over.unended", cards=", ".join(unended))] if unended else [])


def take_over(gov: Path, entry: dict[str, Any], asked: list[str], *, target_id: str, actor: str, taken_at: str, command: str,
              project: dict[str, Any] | None = None) -> dict[str, Any]:
    """发布目录与未撤销的验证登记重叠时怎么办(只读判定, 预演与锁内写入同一份; project = 盘上现状)。
    没重叠 = 照旧; 重叠而没写 `--take-over` = 拒并给出接管命令; 写了 = 核对后返回 {taken: [新增的接管标记], affected: [各目录的登记与运行], already: [以前接管过的]}。
    旧登记与运行记录一条不改。新版本的发布目录任何时候都不能放在旧验证目录里。"""
    from tools.aipos_cli import scratch_lifecycle as sl
    from tools.aipos_cli.release_dirs import places

    try:
        entries = vr.project_validation_roots(gov, project=project)
        known = {t["path"] for t in vr.project_takeovers(gov, project=project, host=entry["host"])}
    except vr.ValidationRootError as exc:
        raise rt._err("RT_DECLARATION_INVALID", *exc.problems) from exc
    paths = _asked_paths(gov, entry, asked, known, entries)
    live = {e["base"] for e in entries if not e["revoked_at"] and vr.same_host(e["host"], entry["host"])}
    root, others = entry["release_root"], [p for _kind, p in places(entry) if p != entry["release_root"]]
    inside = sorted(b for b in live | known | set(paths) if _overlaps(root, b))
    shared = [(p, b) for p in dict.fromkeys(others) for b in sorted(live - known - set(paths)) if _overlaps(p, b)]
    problems = [text("declare.validation_overlap", root=root, base=b) for b in inside] + [text("take_over.shared", root=p, base=b) for p, b in shared]
    if shared:
        need = [*paths, *dict.fromkeys(b for _p, b in shared)]
        problems.append(text("take_over.command", command=command + "".join(f" --take-over {shlex.quote(b)}" for b in need)))
    if problems:
        raise rt._err("RT_ROOT_FORBIDDEN", *problems)
    cards = sl._cards(gov) if set(paths) - known else {}
    affected = [_affected(entries, cards, entry["host"], p) for p in paths if p not in known]
    blocked = [r for item in affected for r in item["blocked"]]
    if blocked:
        finish = f"lybra project validation-root run-finish --workspace-root {shlex.quote(str(gov))}"
        raise rt._err("RT_STATE_CONFLICT", text("take_over.blocked", count=len(blocked)), *(
            text("take_over.blocked_line", id=r["id"], task_id=r["task_id"], state=r["card"] or text("take_over.no_card"), run=", ".join(r["open_runs"]), expires=r["expires_at"],
                 command=f"{finish} --id {r['id']} --run-id {r['open_runs'][0]} --actor {shlex.quote(actor)} --confirm") for r in blocked),
            *(line for item in affected for line in _affected_lines(item)))
    taken = [{"host": entry["host"], "path": p, "target_id": target_id, "owner_ref": entry["owner_ref"], "taken_by": actor, "taken_at": taken_at} for p in paths if p not in known]
    return {"taken": taken, "affected": affected, "already": [p for p in paths if p in known]}


def take_over_notes(gov: Path, entry: dict[str, Any], plan: dict[str, Any]) -> list[str]:
    """声明输出里关于接管的几行: 牵涉什么、接管后归谁管、下一步。"""
    lines = [text("take_over.already", path=p) for p in plan["already"]] + [line for item in plan["affected"] for line in _affected_lines(item)]
    if not plan["taken"]:
        return lines
    fresh = {t["path"] for t in plan["taken"]}
    listed = {p for kind in ("releases", "temporary") for p in (entry.get("directories") or {}).get(kind) or []}
    lines += [text("take_over.not_listed", path=p) for p in sorted(fresh - listed)]
    host = "" if vr.is_local_host(entry["host"]) else f" --host {entry['host']}"
    return [*lines, text("take_over.after"), text("take_over.next", command=f"lybra project scratch adopt --workspace-root {shlex.quote(str(gov))}{host}")]


def owned_path(entry: dict[str, Any], target_id: str, path: str) -> str | None:
    """发布面判定用: 这个路径是不是服务发布会写的位置 → 说法, 不是 = None。"""
    root = entry["release_root"]
    if path == root:
        return text("paths.root")
    first = path[len(root) + 1:].split("/")[0] if path.startswith(root + "/") else ""
    if first == helper.STATE_DIRNAME:
        return text("paths.state")
    if first.startswith(target_id + "-") and PLAN_ID.fullmatch(first[len(target_id) + 1:]):
        return text("paths.release")
    return None


# ---------------------------------------------------------------------------
# 主机侧
# ---------------------------------------------------------------------------

def host_op(governance_root: Path, entry: dict[str, Any], op: str, request: dict[str, Any], *, upload: Path | None = None) -> dict[str, Any]:
    """在目标主机执行一个 op。返回 {result, command, helper_sha256}。"""
    sources = [Path(module.__file__).read_bytes() for module in (base_helper, helper)]
    sha = hashlib.sha256(b"".join(sources)).hexdigest()
    service = {k: entry[k] for k in ("release_root", "run", "package", *OPTIONAL)}
    line = json.dumps({"schema": helper.SERVICE_SCHEMA, "op": op, "service": service, **request}, ensure_ascii=True).encode("ascii") + b"\n"
    head = (" ".join(str(len(s)) for s in sources) + "\n").encode("ascii") + b"".join(sources) + line
    seconds = int(rt.declaration()["upload_timeout_seconds"]) if upload else 2 * (entry["stop_seconds"] + entry["ready_seconds"]) + 180
    return rt.run_program(governance_root, entry, _BOOTSTRAP.replace("@SHA@", sha), sha, head, upload=upload, timeout=seconds)


def _item(problem: dict[str, Any]) -> str:
    """说出是哪一项参数。"""
    kind, name = problem["kind"], problem.get("name") or ""
    if kind in ("arg", "env"):
        return text(f"items.{kind}", name=name) if name else text(f"items.{kind}_unnamed")
    return name if kind == "path" else text(f"items.{kind}")


def problem_line(problem: dict[str, Any]) -> str:
    """一个问题码 → 一句话(哪一项、怎么了、怎么办)。"""
    values = {k: v for k, v in problem.items() if k != "code"}
    if "kind" in values:
        values["item"] = _item(problem)
    if problem["code"].startswith("param_"):
        shown = [str(problem.get(k, "-")) for k in ("before", "after")]
        values["values"] = text("values", before=shown[0], after=shown[1]) if "before" in problem or "after" in problem else ""
    if "step" in problem:
        values["step"] = text(f"steps.{problem['step']}")
    if problem["code"] == "check_failed":
        values["why"] = text(f"check_why.{problem['why']}", got=problem.get("got"))
    line = text(f"problems.{problem['code']}", **values)
    return text("after_rollback", line=line) if problem.get("after_rollback") else line


def _refuse(result: dict[str, Any], command: str) -> rt.ReleaseTargetError:
    """主机侧的拒绝 → 拒因码 + 逐条说明。都发生在切换之前。"""
    if result.get("code") != "REFUSED":
        return rt._err("RELEASE_HOST_FAILED", text("untouched"), text("no_answer", reason=result.get("reason") or result.get("code") or "-"), command_line=command)
    return rt._err(_REFUSAL_CODES[result["kind"]], text("untouched"), *(problem_line(p) for p in result["problems"]))


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------

def parse_changes(sets: list[str] | None, files: list[str] | None, unsets: list[str] | None) -> list[dict[str, Any]]:
    """`--set / --set-from / --unset <arg:|env:><名字>[=值]` → 改动清单。报错只带名字, 不带值。"""
    out: list[dict[str, Any]] = []
    for action, raw in [("set", v) for v in sets or []] + [("set_from", v) for v in files or []] + [("unset", v) for v in unsets or []]:
        kind, sep, rest = raw.partition(":")
        name, given, value = rest.partition("=")
        bare = action == "set" and kind == "arg" and not given
        if not sep or kind not in ("arg", "env") or not name or any(ch.isspace() for ch in name) or (action != "unset" and not given and not bare):
            raise rt._err("RELEASE_PLAN_REFUSED", text("change_form"))
        if action == "set_from":
            try:
                value = Path(value).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
            except (OSError, ValueError) as exc:
                raise rt._err("RELEASE_PLAN_REFUSED", text("change_file", name=name, error=type(exc).__name__)) from exc
        if "\0" in value:
            raise rt._err("RELEASE_PLAN_REFUSED", text("change_form"))
        out.append({"kind": kind, "name": name, "action": "unset" if action == "unset" else "set", "value": value if given and action != "unset" else None})
    return out


def _file_digest(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _verdict_at(gov: Path, coverage: dict[str, Any]) -> str | None:
    from tools.aipos_cli.deployment_authorization import find_gate_pass_verdict_for_task

    task = coverage.get("covering_task_id") if coverage.get("covered") else None
    return find_gate_pass_verdict_for_task(task, gov).get("verdict_at") if task else None


def plan_service(gov: Path, entry: dict[str, Any], *, task_id: str, target_id: str, commit: str, tree: str | None, actor: str,
                 package: str | None = None, host_package: str | None = None, sets: list[str] | None = None, set_from: list[str] | None = None,
                 unsets: list[str] | None = None, accept: list[str] | None = None, reason: str | None = None, auto_rollback: bool = False) -> dict[str, Any]:
    """预演: 读现状、算出换包后的参数、比对项目自己的启动配方, 写计划记录。服务不受影响。"""
    from tools.aipos_cli.deployment_authorization import commit_pass_coverage
    from tools.aipos_cli import card_deploy
    from tools.aipos_cli.write_boundary import check_access, load_write_boundary_declaration
    from tools.schema_loader import code_repo_schema_root

    fm, _queue = rt._card(gov, task_id)
    repo = rt._source_repo(gov, entry)
    tree_got = rt.commit_tree(repo, commit, tree)
    if package and host_package:
        raise rt._err("RELEASE_PLAN_REFUSED", text("one_package"))
    changes = parse_changes(sets, set_from, unsets)
    why = str(reason or "").strip()
    if (changes or accept) and (not why or "\n" in why):
        raise rt._err("RELEASE_PLAN_REFUSED", text("reason_required"))
    coverage = commit_pass_coverage(repo, gov, commit, schema_root=code_repo_schema_root())
    if not coverage.get("covered") and entry["environment"] == rt.PRODUCTION_ZONE:
        raise rt._err("RELEASE_COMMIT_NOT_AUDITED", text("not_audited", commit=commit[:12]))
    plan_id = f"{rt._now().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
    root = entry["release_root"]
    state_dir, new_dir = f"{root}/{helper.STATE_DIRNAME}/{target_id}/{plan_id}", f"{root}/{target_id}-{plan_id}"
    refused, by_class = [], load_write_boundary_declaration()["executor_class_surfaces"]["code"]
    for path in (state_dir, new_dir):
        verdict = check_access(gov, role="executor", path=path, level="append", host=entry["host"], task_id=task_id)
        # AIPOS-F352: 卡面声明的测试部署由产品执行, 不受「该面只认 pi」限制
        if not verdict["allowed"] and not (verdict["code"] == by_class and card_deploy.covers(gov, {**fm, "task_id": task_id}, target_id, commit)):
            refused.append(f"{path}: [{verdict['code']}] {verdict['reason']}")
    if refused:
        raise rt._err("RELEASE_PLAN_REFUSED", *refused)
    given: dict[str, Any] | None = None
    if package:
        local = Path(package).expanduser().resolve()
        if not local.is_file():
            raise rt._err("RELEASE_PLAN_REFUSED", text("package_missing", path=package))
        sha256, size = _file_digest(local)
        given = {"source": "upload", "path": f"{new_dir}/{local.name}", "sha256": sha256}
    elif host_package:
        bad = vr.helper.canonical_problem(host_package)
        if bad:
            raise rt._err("RELEASE_PLAN_REFUSED", bad)
        given = {"source": "host", "path": host_package}
    ran = host_op(gov, entry, "svc_plan", {"state_dir": state_dir, "package": given, "changes": changes, "accept": list(accept or [])})
    found = ran["result"]
    if not found.get("ok"):
        raise _refuse(found, ran["command"])
    package_note = []
    if given:  # AIPOS-F355: 部署用的就是审计核对过的那份制品; 登记过却对不上 = 停
        from tools.aipos_cli.evidence_reuse import package_check

        ok, line = package_check(gov, repo, tree=tree_got, verdict_at=_verdict_at(gov, coverage),
                                 path=str(package or host_package), sha256=str(found["package"]["sha256"]))
        if not ok:
            raise rt._err("RELEASE_PLAN_REFUSED", line)
        package_note = [line]
    notes = [problem_line(n) for n in found["notes"]] + package_note + ([] if coverage.get("covered") else [text("not_audited_note", commit=commit[:12])])
    previous = found["previous"]
    release_dir = new_dir if package else posixpath.join(root, host_package[len(root) + 1:].split("/")[0]) if host_package else previous["release_dir"]
    plan = {
        "schema": PLAN_SCHEMA, "kind": KIND, "task_id": task_id, "target_id": target_id, "host": entry["host"], "environment": entry["environment"],
        "declaration_digest": rt.entry_digest(entry), "repo": entry["repo"], "commit": commit, "tree": tree_got,
        "covering_verdict": coverage.get("verdict_id") if coverage.get("covered") else None, "planned_by": actor, "helper_sha256": ran["helper_sha256"],
        "plan_id": plan_id, "run": entry["run"], "state_dir": state_dir, "release_dir": release_dir, "auto_rollback": bool(auto_rollback), "reason": why or None,
        "package": {"source": given["source"] if given else "same", **found["package"], **({"from": str(local), "size": size} if package else {})},
        "previous": previous, "process": found["process"], "params": found["params"], "changes": found["changes"], "config_files": found["config_files"],
        "kept": found["kept"], "checks_before": found["checks"], "counts": found["counts"], "notes": notes,
    }
    digest = base_helper.plan_hash(plan)
    out = {"kind": KIND, "ok": True, "plan": plan, "plan_hash": digest, "authorization": rt.release_authorization(gov, task_id, fm, entry, target_id=target_id)}
    lines = plan_lines(out)
    body = f"# Release Plan: {task_id} → {target_id}\n\n" + "\n".join(f"- {line.strip()}" for line in lines) + (
        f"\n\n```json\n{json.dumps(plan, ensure_ascii=False, indent=1, sort_keys=True)}\n```\n")
    out["record"] = rt._write_event(gov, task_id, "plan", {
        "actor": actor, "target_id": target_id, "release_kind": KIND, "host": entry["host"], "commit": commit, "tree": tree_got, "plan_hash": digest,
        "covering_verdict": plan["covering_verdict"], "production_changed": False}, body)
    return out


# ---------------------------------------------------------------------------
# apply / rollback / verify
# ---------------------------------------------------------------------------

def _versions(plan: dict[str, Any]) -> dict[str, Any]:
    """记录里固定的几项(AIPOS-F350 据此判断哪一版在跑、能退回哪一版)。"""
    return {"release_kind": KIND, "service": plan["target_id"], "host": plan["host"], "environment": plan["environment"],
            "release_dir": plan["release_dir"], "package_path": plan["package"]["path"], "package_sha256": plan["package"]["sha256"],
            "previous_release_dir": plan["previous"]["release_dir"], "previous_package_path": plan["previous"]["package_path"],
            "previous_package_sha256": plan["previous"]["package_sha256"], "state_dir": plan["state_dir"]}


def _load(gov: Path, entry: dict[str, Any], task_id: str, target_id: str, plan_hash: str, *, applied: bool = False) -> tuple[dict[str, Any], str]:
    """取计划。applied = 已执行过(核对 / 退回): 声明事后改过也照样能退, 只要还是同一台主机、同一个发布目录。"""
    plan, record = rt.find_plan(gov, task_id, target_id, plan_hash)
    same = (plan.get("host") == entry["host"] and str(plan.get("state_dir")).startswith(entry["release_root"] + "/") if applied else
            plan.get("declaration_digest") == rt.entry_digest(entry))
    if plan.get("schema") != PLAN_SCHEMA or not same:
        raise rt._err("RELEASE_PLAN_MISMATCH", text("declaration_changed", target=target_id))
    return plan, record


def _records(gov: Path, plan_hash: str | None = None) -> list[tuple[dict[str, Any], Path]]:
    """服务发布的部署记录, 按时刻先后。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    out = []
    directory = record_dir(gov, "deployments")
    for path in directory.rglob("deployment_*.md") if directory.is_dir() else []:
        try:
            meta, _body = require_frontmatter(path)
        except FrontmatterReadError:
            continue
        if meta.get("release_kind") == KIND and (plan_hash is None or meta.get("plan_hash") == plan_hash):
            out.append((meta, path))
    return sorted(out, key=lambda item: (str(item[0].get("deployed_at")), item[1].name))


def _commands(gov: Path, task_id: str, target_id: str) -> dict[str, str]:
    head = f"{vr._gov_cmd(gov)} release"
    return {name: f"{head} {name} --task-id {task_id} --target {target_id}" for name in ("plan", "apply", "verify", "rollback")}


def _problem_lines(result: dict[str, Any]) -> list[str]:
    return [problem_line(p) for p in result.get("problems") or []]


def apply_service(gov: Path, entry: dict[str, Any], *, task_id: str, target_id: str, plan_hash: str, actor: str) -> dict[str, Any]:
    """执行计划: 上传(需要时)→ 主机侧核对后切换 → 落部署记录。同一计划重跑只报告结果, 不会再切。"""
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.deployment_record import write_deployment_record

    fm, queue = rt._card(gov, task_id)
    if queue != "claimed":
        raise rt._err("RELEASE_CARD_INVALID", text("card_not_claimed", task_id=task_id, queue=queue or "-"))
    auth = rt._require_authorized(gov, task_id, fm, entry, target_id)
    plan, plan_record = _load(gov, entry, task_id, target_id, plan_hash)
    package, started = plan["package"], iso_z()
    if package["source"] == "upload":
        stage = {"path": package["path"], "sha256": package["sha256"], "size": package["size"], "mode": plan["previous"]["mode"]}
        ran = host_op(gov, entry, "svc_stage", {**stage, "probe": True})
        if ran["result"].get("ok") and not ran["result"]["present"]:
            local = Path(package["from"])
            if not local.is_file() or _file_digest(local)[0] != package["sha256"]:
                raise rt._err("RELEASE_PLAN_MISMATCH", text("package_changed", path=package["from"]))
            ran = host_op(gov, entry, "svc_stage", stage, upload=local)
        if not ran["result"].get("ok"):
            raise _refuse(ran["result"], ran["command"])
    ran = host_op(gov, entry, "svc_apply", {"plan": plan, "plan_hash": plan_hash})
    result = ran["result"]
    if result.get("code") == "REFUSED":
        raise _refuse(result, ran["command"])
    outcome = str(result.get("outcome") or "unknown")
    problems = _problem_lines(result) or ([] if result.get("ok") else [text("no_answer", reason=result.get("reason") or "-")])
    release = {
        "operation": "release", "release_task_id": task_id, "release_target": target_id, "repo": entry["repo"], "source_tree": plan["tree"],
        "plan_hash": plan_hash, "plan_record": str(Path(plan_record).relative_to(gov)), **_versions(plan), "outcome": outcome,
        "running": result.get("running") or "unknown", "service_changed": True,
        "production_changed": entry["environment"] == rt.PRODUCTION_ZONE,
        "created": [plan["release_dir"] if package["source"] == "upload" else plan["state_dir"]], "param_changes": plan["changes"],
        "change_reason": plan["reason"], "problems": problems, "checks": result.get("checks") or [], "exit_code": 0 if outcome == "active" else 3,
        "started_at": started, "finished_at": iso_z(), "authorization": auth["authorization_id"] and f"{auth['authorization_id']}@r{auth['revision']}",
        "helper_sha256": ran["helper_sha256"],
    }
    same = [(meta, path) for meta, path in _records(gov, plan_hash) if meta.get("outcome") == outcome and meta.get("running") == release["running"]]
    if same:  # 重跑得到同一个结果: 不再多记一份
        record = str(same[-1][1])
    else:
        covered = plan["covering_verdict"]
        record = write_deployment_record(governance_root=gov, commit=plan["commit"], actor=actor, authorization_type="verdict_ref" if covered else "dev_override",
                                         authorization_ref=str(covered or entry["owner_ref"]), runtime_directory=plan["release_dir"], release=release,
                                         deployed_at=rt._free_deployed_at(gov, plan["commit"], release["finished_at"]))["path"]
    out = {"kind": KIND, "ok": outcome == "active", "release": release, "record": record, "command": ran["command"], "replayed": bool(result.get("replayed")),
           "next": _commands(gov, task_id, target_id)}
    if outcome != "active":
        raise _failed(out, outcome, problems)
    return out


def _failed(out: dict[str, Any], outcome: str, problems: list[str]) -> rt.ReleaseTargetError:
    """切换过但结果不对: 说清现在跑着哪一份、差在哪, 需要时给回退命令。"""
    running = out["release"]["running"]
    lines = [text(f"outcomes.{outcome}"), text(f"running.{running}"), *problems]
    command = out["next"]["apply"] + f" --plan-hash {out['release']['plan_hash']}" if outcome == "unknown" else (
        out["next"]["rollback"] if outcome == "stop_failed" or running != "previous" else None)
    if command:
        lines.append(text("rerun_hint" if outcome == "unknown" else "rollback_hint", command=command))
    return rt._err("RELEASE_SERVICE_FAILED", *lines, text("record", path=out["record"]), command=command,
                   **{k: v for k, v in out.items() if k not in ("ok", "command")})


def rollback_service(gov: Path, entry: dict[str, Any], *, task_id: str, target_id: str, actor: str, accept: list[str] | None = None) -> dict[str, Any]:
    """按更新前保存的参数和旧包退回去; 旧包、保存的参数或配置文件不对 = 停在切换之前。"""
    fm, _queue = rt._card(gov, task_id)
    rt._require_authorized(gov, task_id, fm, entry, target_id)
    meta, record = rt.latest_release_record(gov, task_id, target_id)
    plan, _plan_record = _load(gov, entry, task_id, target_id, str(meta.get("plan_hash") or ""), applied=True)
    entry = {**entry, "run": plan["run"]}  # 按更新时的认法找那个进程
    ran = host_op(gov, entry, "svc_rollback", {"plan": plan, "plan_hash": meta["plan_hash"], "accept": list(accept or [])})
    result = ran["result"]
    if result.get("code") == "REFUSED":
        raise _refuse(result, ran["command"])
    outcome, running = str(result.get("outcome") or "unknown"), str(result.get("running") or "unknown")
    problems = _problem_lines(result) or ([] if result.get("ok") else [text("no_answer", reason=result.get("reason") or "-")])
    lines = [text(f"outcomes.{outcome}"), text(f"running.{running}"), *problems]
    event = rt._write_event(gov, task_id, "rollback", {
        "actor": actor, "target_id": target_id, "commit": plan["commit"], "plan_hash": meta["plan_hash"], "deployment_record": record.name, **_versions(plan),
        "outcome": outcome, "running": running, "exit_code": 0 if outcome == "rolled_back" else 3,
        "production_changed": entry["environment"] == rt.PRODUCTION_ZONE}, f"# Release Rollback: {task_id} → {target_id}\n\n" + "\n".join(f"- {x}" for x in lines) + "\n")
    out = {"kind": KIND, "ok": outcome == "rolled_back", "outcome": outcome, "running": running, "record": event, "command": ran["command"],
           "previous": plan["previous"], "next": _commands(gov, task_id, target_id)}
    if not out["ok"]:
        raise rt._err("RELEASE_SERVICE_FAILED", *lines, text("rerun_hint", command=out["next"]["rollback"]), text("record", path=event), extra_outcome=outcome)
    return out


def verify_service(gov: Path, entry: dict[str, Any], *, task_id: str, target_id: str) -> dict[str, Any]:
    """只读核对(审计同用): 运行中的参数、包、配置文件、业务检查、不许动的服务。不写记录。"""
    meta, record = rt.latest_release_record(gov, task_id, target_id)
    plan, _plan_record = _load(gov, entry, task_id, target_id, str(meta.get("plan_hash") or ""), applied=True)
    entry = {**entry, "run": plan["run"]}  # 按更新时的认法找那个进程
    ran = host_op(gov, entry, "svc_verify", {"plan": plan, "plan_hash": meta["plan_hash"]})
    result = ran["result"]
    if not result.get("ok"):
        raise _refuse(result, ran["command"])
    items = [{"path": text(f"verify.{key}"), "kind": key, "ok": not result[key], "problem": "; ".join(problem_line(p) for p in result[key]) or None}
             for key in ("params", "package", "configs")]
    items += [{"path": c["id"], "kind": "check", "ok": c["ok"], "problem": None if c["ok"] else text(f"check_why.{c['why']}", got=c.get("got"))}
              for c in result["checks"]]
    if result["kept_ids"]:
        items.append({"path": ", ".join(result["kept_ids"]), "kind": "kept", "ok": not result["kept"],
                      "problem": "; ".join(problem_line(p) for p in result["kept"]) or None})
    return {"kind": KIND, "ok": all(i["ok"] for i in items), "items": items, "record": str(record), "command": ran["command"], "commit": plan["commit"],
            "plan_hash": meta["plan_hash"], "outcome": result["outcome"], "running": result["running"], "process": result["process"]}


# ---------------------------------------------------------------------------
# 哪一版在跑 / 能退回哪一版
# ---------------------------------------------------------------------------

def service_versions(governance_root: Path) -> dict[str, dict[str, Any]]:
    """每个服务目标按发布与回退记录推出的 {host, running, rollback, outcome, at, record}; running / rollback = {release_dir, package_path,
    package_sha256} 或 None(没在跑 / 说不准 / 没有可退的); earlier = 更早在跑过的各版, 新的在前(AIPOS-F350)。只读记录, 不连主机。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter

    governance_root = Path(governance_root)
    rows = [(str(meta.get("deployed_at")), 0, meta, path) for meta, path in _records(governance_root)]
    event = str(rt.declaration()["event_types"]["rollback"])
    for task_id in {str(meta.get("release_task_id")) for _at, _n, meta, _path in rows}:
        for path in rt._events_dir(governance_root, task_id).glob(f"{event}_*.md"):
            try:
                meta, _body = require_frontmatter(path)
            except FrontmatterReadError:
                continue
            if meta.get("release_kind") == KIND:
                rows.append((str(meta.get("timestamp")), 1, meta, path))
    out: dict[str, dict[str, Any]] = {}
    before: dict[tuple[str, str], dict[str, Any]] = {}
    ran: dict[str, list[dict[str, Any]]] = {}
    keys = ("release_dir", "package_path", "package_sha256")
    for at, _n, meta, path in sorted(rows, key=lambda row: (row[0], row[1], row[3].name)):
        service = str(meta.get("service"))
        new, old = ({k: meta.get(prefix + k) for k in keys} for prefix in ("", "previous_"))
        running = {"new": new, "previous": old}.get(str(meta.get("running")))
        if running is new and new != old:
            before[(service, new["package_path"])] = old
        rollback = old if running is not old else before.get((service, old["package_path"]))
        trail = [v for v in ran.get(service, []) if v not in (old, running)]
        ran[service] = [*([running] if running else [new]), *([old] if old != running else []), *trail]
        out[service] = {"host": meta.get("host"), "running": running, "rollback": rollback, "outcome": meta.get("outcome"), "at": at, "record": path.name,
                        "earlier": [v for v in ran[service] if v not in (running, rollback)]}
    return out


# ---------------------------------------------------------------------------
# 给人看的行
# ---------------------------------------------------------------------------

def _change_line(change: dict[str, Any]) -> str:
    values = text("values", before=change.get("before", "-"), after=change.get("after", "-")) if "before" in change or "after" in change else ""
    kind = "path" if change["kind"] == "config" else change["kind"]
    return text(f"changes.{change['action']}", item=_item({"kind": kind, "name": change["name"]}), values=values)


def plan_lines(out: dict[str, Any]) -> list[str]:
    plan = out["plan"]
    lines = [text("plan.title", task_id=plan["task_id"], target=plan["target_id"], host=plan["host"], pid=plan["process"]["pid"])]
    same = plan["package"]["source"] == "same"
    lines.append("  " + text("plan.package_same" if same else "plan.package", old=plan["previous"]["package_path"], new=plan["package"]["path"],
                             sha256=plan["package"]["sha256"][:12]))
    lines.append("  " + text("plan.params_changed" if plan["changes"] else "plan.params", count=len(plan["changes"]), **plan["counts"]))
    lines += ["    " + _change_line(c) for c in plan["changes"]]
    lines += ["  " + text("plan.note", line=n) for n in plan["notes"]]
    for check in plan["checks_before"]:
        lines.append("  " + (text("plan.check_ok", id=check["id"]) if check["ok"] else
                             text("plan.check_bad", id=check["id"], why=text(f"check_why.{check['why']}", got=check.get("got")))))
    lines.append("  " + text("plan.auto_rollback" if plan["auto_rollback"] else "plan.manual_rollback"))
    return lines


def output_lines(governance_root: Path, command: str, out: dict[str, Any]) -> list[str]:
    """`lybra release` 四个子命令的文本输出(服务一类)。"""
    if command == "plan":
        plan, auth = out["plan"], out["authorization"]
        lines = plan_lines(out) + ([] if auth["ok"] else [f"  {auth['reason']}", f"  {auth['command']}"])
        apply_command = _commands(governance_root, plan["task_id"], plan["target_id"])["apply"]
        return lines + ["  " + text("next", command=f"{apply_command} --plan-hash {out['plan_hash']}"), f"PLAN_OK plan_hash={out['plan_hash']}"]
    if command == "apply":
        rel = out["release"]
        lines = [text("outcomes.replayed" if out["replayed"] else "outcomes.active"), "  " + text("running.new") + f" {rel['package_path']}"]
        return lines + ["  " + text("next", command=out["next"]["verify"]), f"APPLY_OK record={out['record']}"]
    if command == "verify":
        lines = [text(f"outcomes.{out['outcome']}"), "  " + text(f"running.{out['running']}")]
        lines += [f"  {'✓' if i['ok'] else '✗'} {i['path']}" + (f": {i['problem']}" if i["problem"] else "") for i in out["items"]]
        return lines + [f"{'VERIFY_OK' if out['ok'] else 'VERIFY_MISMATCH'} commit={out['commit']} record={out['record']}"]
    return [text("outcomes.rolled_back"), "  " + text("running.previous") + f" {out['previous']['package_path']}", f"ROLLBACK_OK record={out['record']}"]


def list_lines(target_id: str, entry: dict[str, Any], versions: dict[str, dict[str, Any]], adopted: dict[str, Any] | None = None) -> list[str]:
    """`release-target list` 里一个服务的几行: 怎么认、现在跑哪版、能退回哪版(还没用 lybra 发布过的 = 看接管登记 adopted)。"""
    run = entry["run"]
    how = run["unit"] if run["manager"] == "systemd" else " ".join([run.get("exe") or "", *run["args"]]).strip()
    lines = ["  " + text("list.service", environment=text(f"environments.{entry['environment']}"), how=how)]
    seen = versions.get(target_id)
    if not seen:
        known = ((adopted or {}).get("services") or {}).get(target_id)
        return lines + ["  " + (text("list.adopted", at=adopted["created_at"], running=", ".join(known["running"]) or "-", rollback=", ".join(known["rollback"]) or "-")
                                if known else text("list.no_record"))]
    paths = {k: (seen[k] or {}).get("release_dir") or "-" for k in ("running", "rollback")}
    return lines + ["  " + text("list.versions", outcome=text(f"outcomes.{seen['outcome']}"), at=seen["at"], **paths)]


def kickoff_lines(governance_root: Path, *, target_id: str, entry: dict[str, Any], task_id: str, auditing: bool) -> list[str]:
    commands = _commands(governance_root, task_id, target_id)
    if auditing:
        return [text("kickoff.auditor", target=target_id, command=commands["verify"])]
    return [text("kickoff.executor", target=target_id, host=entry["host"], **commands)]
