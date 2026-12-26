"""AIPOS-F339 — 临时目录归档到治理根所在机、校验落账后再回收原件、以后还能恢复(`lybra project scratch archive|clean --archive-id|restore`)。

顺序固定, 每步单独确认: 预演 → 归档(打包 → 传输 → 实际恢复一份逐项核对 → 落账)→ 再预演 → 回收(重读归档、重算原件、确认已推送, 才逐文件删)。
任何一步停下原件都不动, 同一条命令重跑接着做。

单一真相(不另立第二份):
- 范围 / 归属 / 卡状态 / 占用 / 登记 / 引用检索 / 删除记录与续做 = scratch_lifecycle; 逐项清单、打包、恢复、逐文件删 = validation_root_helper(两端同一份)。
- 归档位置 = project.json scratch.archive_root 下 <归档号>/{archive.tar.gz, manifest.jsonl}, 仅本人可读; 归档号由主机、原路径与清单推出, 内容没变就是同一个号。
- 「旧路径归档到哪」= 治理仓 records/scratch_archives/<主机>/, 一份归档一条, 写后不改; `project where --path` 读它。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from tools.aipos_cli import scratch_lifecycle as sl
from tools.aipos_cli import validation_root as vr
from tools.aipos_cli import validation_root_helper as helper
from tools.aipos_cli.clock import utc_now
from tools.aipos_cli.validation_root_helper import ArchiveFault

RECORD_KIND = "scratch_archives"
ARCHIVE_FILE, MANIFEST_FILE = "archive.tar.gz", "manifest.jsonl"
_PARTIAL, _ROWS_FILE, _SEGMENTS_FILE, _CHECK_DIR = ".partial", "rows.jsonl", "segments.jsonl", "restore-check"
_PUBLIC_KEYS = ("path", "type", "mode", "size", "mtime_ns", "sha256", "link", "hardlink_to")
_DELETE_KEYS = ("path", "type", "size", "mtime_ns", "node")
#: 连归档也不能做的原因(其余「保留」类理由只挡回收: 归档只读, 不影响原件)
_BLOCKS_ARCHIVE = {"in_flight", "run_open", "in_use", "in_use_unknown", "root_forbidden", "foreign_owner", "mount", "unreadable"}
#: 归属查不清、附 Owner 依据也不放行回收的
_BLOCKS_RECLAIM = {"owner_ambiguous", "reviewed_unknown"}
_SHOWN = 5


class ArchiveRefused(sl.ScratchRefused):
    """拒绝(原件不动); code ∈ verbs.schema lybra_project_scratch.texts.*.archive.refusals。"""

    def __init__(self, code: str, **values: Any) -> None:
        ValueError.__init__(self, text(f"refusals.{code}", **values))
        self.code = code


def text(key: str, /, **values: Any) -> str:
    return sl.text(f"archive.{key}", **values)


def fault_text(fault: ArchiveFault) -> str:
    return text(f"faults.{fault.code}", detail=fault.detail)


# ---------------------------------------------------------------------------
# 归档位置
# ---------------------------------------------------------------------------

def archive_root_problem(governance_root: str | Path, path: str) -> str | None:
    """一个目录能不能当归档位置: 规范绝对路径、不经符号链接、不在禁区 / 治理根 / 产品仓 / 任何 git 仓内, 且与本机临时目录根互不包含。"""
    problem = helper.canonical_problem(path)
    if problem:
        return problem
    if helper.real_target(path) != path:
        return text("root_problems.symlink", real=helper.real_target(path))
    gov = Path(governance_root).expanduser().resolve()
    forbidden = vr.base_problems(gov, path, local=True)
    if forbidden:
        return "; ".join(forbidden)
    inside = next((p for p in (Path(path), *Path(path).parents) if os.path.lexists(p / ".git")), None)
    if inside:
        return text("root_problems.in_git", repo=inside)
    for root in (r["root"] for r in sl.resolve_scope(gov)["roots"]):
        if any(helper.is_within(a, b) for real in {root, os.path.realpath(root)} for a, b in ((path, real), (real, path))):
            return text("root_problems.overlaps", root=root)
    if os.path.lexists(path) and (not os.path.isdir(path) or os.stat(path).st_uid != os.getuid()):
        return text("root_problems.not_own_directory")
    return None


def _archive_root(gov: Path) -> Path:
    declared = sl.project_scratch(gov)["archive_root"]
    if not declared:
        raise ArchiveRefused("root_undeclared", workspace=gov)
    problem = archive_root_problem(gov, declared)
    if problem:
        raise ArchiveRefused("root_invalid", path=declared, problem=problem)
    return Path(declared)


@contextlib.contextmanager
def _locked(root: Path) -> Iterator[None]:
    """同一归档位置一次只做一件(归档 / 回收 / 恢复); 进程结束锁即释放。"""
    from tools.aipos_cli.workspace_config import FileLockBusy, exclusive_flock

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+", encoding="utf-8") as handle:
        try:
            with exclusive_flock(handle, wait=False):
                yield
        except FileLockBusy as exc:
            raise ArchiveRefused("busy", path=root) from exc


# ---------------------------------------------------------------------------
# 与源机之间的数据流
# ---------------------------------------------------------------------------

def _frames(scope: dict[str, Any], op: str, spec: dict[str, Any], payload: Any = None) -> Iterator[tuple[dict[str, Any], bytes]]:
    """跑一个归档动作, 逐行给出 (行, 随行字节)。本机直接调用, 他机经 ssh 跑同一份 helper; 任何中断 = ArchiveFault。"""
    if scope["local"]:
        try:
            yield from helper.ARCHIVE_OPS[op](spec, payload)
        except helper.ARCHIVE_ERRORS as exc:
            raise helper.archive_fault(exc) from exc
        return
    argv, source = sl.remote_helper(scope, op)
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise ArchiveFault("connection", f"{type(exc).__name__}: {exc}") from exc
    errors: list[bytes] = []
    drain = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
    drain.start()
    watchdog = threading.Timer(float(spec["seconds"]) + 60, proc.kill)
    watchdog.start()
    noise: list[str] = []
    try:
        try:
            proc.stdin.write(source + json.dumps(spec).encode("ascii") + b"\n")
            if payload is not None:
                shutil.copyfileobj(payload, proc.stdin, 1 << 20)
            proc.stdin.close()
        except OSError as exc:  # 对方先停了: 原因在它的输出里
            noise.append(str(exc))
        while True:
            raw = proc.stdout.readline()
            try:
                row = json.loads(raw)
            except ValueError:
                row = None
            if raw and not isinstance(row, dict):
                noise.append(raw.decode("utf-8", "replace").strip())
                continue
            blob = proc.stdout.read(int(row.get("bytes") or 0)) if raw else b""
            if not raw or len(blob) != int(row.get("bytes") or 0):
                drain.join(timeout=5)
                last = [ln for ln in b"".join(errors).decode("utf-8", "replace").splitlines() if ln.strip()][-1:]
                raise ArchiveFault("connection", "; ".join([*noise[-2:], *last])[:400])
            if "fault" in row:
                raise ArchiveFault(str(row["fault"]), str(row.get("detail") or ""))
            if "done" in row:
                return
            yield row, blob
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        proc.kill()
        for pipe in (proc.stdin, proc.stdout):
            with contextlib.suppress(OSError):
                pipe.close()
        proc.wait()
        drain.join(timeout=5)
        proc.stderr.close()


def _seconds() -> float:
    return float(sl.declaration()["defaults"]["archive_seconds"])


def _manifest(scope: dict[str, Any], place: dict[str, Any], *, save: Any = None, **options: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """源目录的逐项清单 (行, 摘要)。save = 边收边存(中断后不用从头算校验值)。"""
    rows: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    for row, _blob in _frames(scope, "manifest", {**place["spec"], "seconds": _seconds(), **options}):
        if "summary" in row:
            summary = row["summary"]
            continue
        rows.append(row)
        if save:
            save.write(json.dumps(row) + "\n")
            save.flush()
    if not summary:
        raise ArchiveFault("connection", "")
    return rows, summary


# ---------------------------------------------------------------------------
# 定位与检查
# ---------------------------------------------------------------------------

def _locate(scope: dict[str, Any], path: str) -> dict[str, Any]:
    """路径 → 所在声明根与条目(整个条目或其中的子目录)。条目之上的目录、清单里没有的名字 = 拒。"""
    clean = path.rstrip("/")
    root = None if helper.canonical_problem(clean) else sl._root_of(scope, clean)
    if root is None:
        raise sl.ScratchRefused("path_outside_roots", path=clean or "-", host=scope["host"], roots=", ".join(r["root"] for r in scope["roots"]) or "-")
    scan = sl._run_op(scope, "scan", {"roots": [{k: root[k] for k in ("root", "descend", "skip")}], "seconds": 60, "only_keys": []})
    found = scan["roots"][0]
    if found["error"] or not scan["complete"]:
        raise sl.ScratchRefused("remote_failed", host=scope["host"], error=found["error"] or sl.text("incomplete.time"))
    rel = clean[len(root["root"]) + 1:]
    item = max((n for n in found["names"] if rel == n or rel.startswith(n + "/")), key=len, default=None)
    return {"path": clean, "root": root, "rel": rel, "item": item, "names": found["names"], "scan": scan,
            "spec": {"root": root["root"], "rel": rel, **{k: found[k] for k in ("real", "dev", "ino")}}}


def _survey(gov: Path, scope: dict[str, Any], path: str, now: datetime) -> dict[str, Any]:
    """只读: 一个目录的现状与检查结果 {place, rows, summary, archive_id, files, logical, occupied, sparse, blocks_archive, blocks_reclaim, notes, task_id}。"""
    place = _locate(scope, path)
    if place["item"] is None:
        raise sl.ScratchRefused("path_not_listed", path=place["path"])
    rows, summary = _manifest(scope, place, hash=False, context=True)
    out = {"place": place, "rows": rows, "summary": summary, "archive_id": _archive_id(gov, scope["host"], place["path"], rows),
           "files": sum(r["type"] == "file" for r in rows), "logical": sum(r["size"] for r in rows), "occupied": _occupied(rows),
           "sparse": sum(r["type"] == "file" and r["blocks"] + (1 << 20) <= r["size"] for r in rows)}
    return {**out, **_checks(gov, scope, place, summary, out, now)}


def _occupied(rows: list[dict[str, Any]]) -> int:
    return sum(r["blocks"] for r in rows if not r.get("hardlink_to"))


def _facts(rows: list[dict[str, Any]]) -> list[list[Any]]:
    """清单里决定「还是不是同一份内容」的部分。文件带上状态变更时刻(ctime): 改了内容再把修改时刻拨回去也看得出来;
    目录的时刻不算(里面多了少了文件它就变)。"""
    return [[r["path"], r["type"], r["mode"], r["size"], *([0, 0] if r["type"] == "dir" else [r["mtime_ns"], r["node"][2]]), r.get("link") or ""] for r in rows]


def _hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("ascii")).hexdigest()


def _archive_id(gov: Path, host: str, path: str, rows: list[dict[str, Any]]) -> str:
    from tools.aipos_cli.workspace_config import read_project_json

    return "arc_" + _hash(str(read_project_json(gov).get("project") or ""), host.lower(), path, _facts(rows))[:16]


def _checks(gov: Path, scope: dict[str, Any], place: dict[str, Any], summary: dict[str, Any], size: dict[str, Any], now: datetime) -> dict[str, Any]:
    """归档 / 回收各被什么挡住, 以及要让人知道的事。归属与登记 = scratch_lifecycle._judge_item 同一判定, 占用只看这一部分。"""
    settings, cards = sl.project_scratch(gov), sl._cards(gov)
    faults: dict[str, str] = {}
    for code, path in reversed(summary["faults"]):
        faults[code] = path
    row = {"rel": place["item"], "root": place["root"]["root"], "path": place["path"], "type": "dir", "marker": None, "reasons": [], "device": False,
           "foreign": "foreign_owner" in faults, "mount": "mount" in faults, "error": faults.get("unreadable"), "pids": summary["pids"], "auto": False}
    entries = [e for e in settings["entries"] if vr.same_host(e["host"], scope["host"])]
    sl._judge_item(row, scope, place["root"], cards, entries, {"processes_visible": summary["processes_visible"]},
                   retention_days=settings["retention_days"], now=now)
    blocks: dict[str, list[str]] = {"archive": [], "reclaim": []}
    notes: list[str] = []
    for verdict, code, values in row["reasons"]:
        line = sl.text(f"reasons.{code}", **values)
        if verdict == sl.CLEARABLE or (verdict == sl.PENDING and code not in _BLOCKS_RECLAIM):
            notes.append(line)
        else:
            blocks["archive" if code in _BLOCKS_ARCHIVE else "reclaim"].append(line)
    if summary["git"] in ("worktree", "has_worktrees", "unreadable"):  # 未提交 / 未推送的内容整份在归档里, 不挡; 与别处仓互相登记的才挡
        blocks["reclaim"].append(sl.text(f"reasons.git_{summary['git']}"))
    if cards["unreadable"]:
        blocks["reclaim"].append(sl.text("incomplete.cards", paths=", ".join(cards["unreadable"][:_SHOWN])))
    named, others = _card_mentions(gov, cards, scope, place, row["owner"].get("task_id"))
    blocks["reclaim"] += named
    notes += [*others, *_document_mentions(gov, scope, place), *_retention_lines(gov, row["owner"].get("task_id"))]
    if summary["skipped"]:
        notes.append(text("notes.skipped", count=len(summary["skipped"]), names=_some(summary["skipped"])))
    if size["sparse"]:
        notes.append(text("notes.sparse", count=size["sparse"]))
    return {"blocks_archive": blocks["archive"], "blocks_reclaim": blocks["archive"] + blocks["reclaim"], "notes": notes, "task_id": row["owner"].get("task_id")}


def _some(names: list[str]) -> str:
    return ", ".join(re.sub(r"[\x00-\x1f\x7f]", "?", n) or "." for n in names[:_SHOWN]) + (f" (+{len(names) - _SHOWN})" if len(names) > _SHOWN else "")


def _root_forms(scope: dict[str, Any], place: dict[str, Any]) -> list[str]:
    scan = place["scan"]
    return sl._path_forms(place["root"]["root"], place["spec"]["real"], str(scan["home"]), scan["platform"] == "Darwin")


def _card_mentions(gov: Path, cards: dict[str, Any], scope: dict[str, Any], place: dict[str, Any], task_id: str | None) -> tuple[list[str], list[str]]:
    """未结案的卡怎么提到它 → (挡住回收的, 只是说明的)。写了路径: 落在这一部分(或含它的整个目录)= 挡; 只写了同目录别的部分 = 说明。
    只提了原卡号、没写用哪一部分 = 说不清, 挡(出口: 在那张卡里写明用哪个子目录, 或先了结那张卡)。"""
    from tools.aipos_cli.task_loader import QUEUE_TERMINAL_STATES, iter_queue_task_paths

    ci = bool(place["scan"]["case_insensitive"])
    forms = _root_forms(scope, place)
    strict = re.compile("(?:" + "|".join(re.escape(helper.path_norm(f, ci)) for f in forms) + ")/+")
    loose = re.compile("(?:" + "|".join(sorted({re.escape(helper.path_norm(f.rsplit("/", 1)[-1], ci)) for f in forms})) + ")/+")
    target = helper.path_norm(place["rel"], ci)
    bare = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(task_id)}(?![A-Za-z0-9_-])", re.IGNORECASE) if task_id else None
    blocks, notes = [], []
    for path in iter_queue_task_paths(gov):
        if path.parent.name in QUEUE_TERMINAL_STATES or path.stem.lower() == str(task_id or "").lower():
            continue
        raw = path.read_text(encoding="utf-8", errors="replace").replace("\\ ", " ")
        body = helper.path_norm(raw, ci)
        card = {"task_id": path.stem.upper(), "state": path.parent.name}
        if "target" in {_hit(body[m.end():m.end() + 4096], target) for m in loose.finditer(body)}:
            blocks.append(text("mentions.named", path=place["path"], **card))
        elif "sibling" in {_hit(body[m.end():m.end() + 4096], target) for m in strict.finditer(body)}:
            notes.append(text("mentions.other_part", **card))
        elif bare and bare.search(raw):
            blocks.append(text("mentions.unclear", owner=task_id, **card))
    return blocks, notes


def _hit(tail: str, target: str) -> str | None:
    """「<根>/」之后的一段文字指到哪: target(要归档的部分, 或含它的目录整个)/ sibling(同目录别的部分)/ None(别处)。"""
    names = target.split("/")
    for depth in range(len(names), 0, -1):
        head = "/".join(names[:depth])
        if not tail.startswith(head) or sl._NAME_CHAR.match(tail[len(head):]):
            continue
        rest = tail[len(head):].lstrip("/")
        inside = tail[len(head):len(head) + 1] == "/" and rest and not re.match(r"[\s\"'`<>|,，。；;、）】」』》*?\[{$]|\.(?![A-Za-z0-9_])", rest)
        return "sibling" if depth < len(names) and inside else "target"
    return None


def _document_mentions(gov: Path, scope: dict[str, Any], place: dict[str, Any]) -> list[str]:
    """治理仓里提到这一部分的文字(不挡: 归档记录让旧路径仍查得到)。查不完 = ScratchRefused(清单不完整)。"""
    root, ci = place["root"]["root"], bool(place["scan"]["case_insensitive"])
    limit = float(sl.declaration()["defaults"]["list_seconds"])
    try:
        refs = sl.collect_references(gov, {root: _root_forms(scope, place)}, {root: place["names"]}, {root: set(place["root"]["descend"])},
                                     ignore_case=ci, deadline=time.monotonic() + limit)
    except (OSError, subprocess.SubprocessError) as exc:
        raise sl.ScratchRefused("incomplete", why=sl.text("incomplete.references", error=str(exc))) from exc
    inner = helper.path_norm(place["rel"][len(place["item"]):].strip("/"), ci)
    found = refs.hits.get((root, place["item"])) or {}
    sources = sorted({source for sub, source in found.items() if not inner or sub is None or helper.is_within(sub, inner) or helper.is_within(inner, sub)
                      or inner.startswith(sub + " ")})  # 文字里的路径遇空格就断, 只认得出前半段
    return [text("notes.documents", count=len(sources), names=_some(sources))] if sources else []


def _retention_lines(gov: Path, task_id: str | None) -> list[str]:
    """原卡里写到保留要求的原话(归档满足「留存」; 要求留在原处的由人看了再定)。"""
    from tools.aipos_cli.task_loader import iter_queue_task_paths

    words = [w.casefold() for w in sl.declaration()["retention_words"]]
    lines = [line.strip() for path in iter_queue_task_paths(gov) if task_id and path.stem.lower() == task_id.lower()
             for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if any(w in line.casefold() for w in words)]
    return [text("notes.retention", task_id=task_id, line=line[:160]) for line in lines[:3]]


# ---------------------------------------------------------------------------
# 归档记录(治理仓): 原路径 → 归档
# ---------------------------------------------------------------------------

def archive_records(governance_root: str | Path) -> list[dict[str, Any]]:
    """全部归档记录(记录元数据 + record = 治理根相对路径), 按时间; 同一归档号后写的在后。读不出 = FrontmatterReadError。"""
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    gov = Path(governance_root)
    rows = [{**require_frontmatter(p)[0], "record": p.relative_to(gov).as_posix()} for p in record_dir(gov, RECORD_KIND).glob("*/*.md")]
    return sorted(rows, key=lambda r: (str(r["created_at"]), r["record"]))


def _record(gov: Path, archive_id: str) -> dict[str, Any] | None:
    return next((r for r in reversed(archive_records(gov)) if r["archive_id"] == archive_id), None)


def _required_record(gov: Path, archive_id: str) -> dict[str, Any]:
    record = _record(gov, archive_id)
    if record is None:
        raise ArchiveRefused("archive_unknown", archive_id=archive_id)
    return record


def _reclaimed(gov: Path, record: dict[str, Any]) -> bool:
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    for path in record_dir(gov, sl._RunRecord.kind, record["host"]).glob("*_result.md"):
        meta = require_frontmatter(path)[0]
        if meta.get("archive_id") == record["archive_id"] and any(json.loads(i)["result"] in ("deleted", "kept_files") for i in meta.get("items") or []):
            return True
    return False


def restore_command(gov: Path, archive_id: str) -> str:
    return f"lybra project scratch restore --workspace-root {shlex.quote(str(gov))} --archive-id {archive_id} --to {text('empty_dir')}"


def with_archives(governance_root: str | Path, path: str, view: dict[str, Any], lines: list[str]) -> tuple[dict[str, Any], list[str]]:
    """`lybra project where --path` 的结果补上归档: 按原路径查(路径本身、其中的文件、或含归档部分的上级目录)。没有归档 = 原样返回。"""
    gov = Path(governance_root)
    plain = lambda p: re.sub(r"^/private/", "/", os.path.normpath(p))  # noqa: E731
    want = plain(os.path.expanduser(path)) if path.startswith(("/", "~")) else plain(str(gov / path))
    latest = {r["archive_id"]: r for r in archive_records(gov)}
    views, notes = [], []
    for record in latest.values():
        origin = plain(str(record["source_path"]))
        if not (helper.is_within(want, origin) or helper.is_within(origin, want)):
            continue
        gone = _reclaimed(gov, record)
        views.append({k: record[k] for k in ("archive_id", "host", "source_path", "archive_path", "verified_at", "record")}
                     | {"reclaimed": gone, "restore_command": restore_command(gov, record["archive_id"])})
        notes += [text("where", host=record["host"], path=record["source_path"], archive=record["archive_path"], at=str(record["verified_at"])[:10],
                       archive_id=record["archive_id"], state=text("where_gone" if gone else "where_present")),
                  "  " + text("where_restore", command=restore_command(gov, record["archive_id"]))]
    if not views:
        return view, lines
    return {**view, "archives": views}, [*(lines if view.get("kind") or view.get("moved_to") else []), *notes]


def _write_record(gov: Path, plan: dict[str, Any], facts: dict[str, Any], *, actor: str, owner_ref: str, digest: str) -> dict[str, Any]:
    """写一条归档记录(只写路径、大小、校验值, 不写内容)。写不成 = OSError。"""
    from tools.aipos_cli.clock import file_slug, iso_z
    from tools.aipos_cli.record_writer import record_dir, render_markdown, write_records_atomic
    from tools.schema_constants import RecordType

    scope, at = plan["scope"], utc_now()
    stem = f"scratch_archive_{scope['host']}_{file_slug('compact', at)}"
    record_id = next(c for c in (stem if n == 0 else f"{stem}_{n}" for n in range(1000)) if not (record_dir(gov, RECORD_KIND, scope["host"]) / f"{c}.md").exists())
    archive = plan["final"] / ARCHIVE_FILE
    manual = f"tar -xpzf {shlex.quote(str(archive))} -C {text('empty_dir')}"
    meta: dict[str, Any] = {
        "record_type": RecordType.SCRATCH_ARCHIVE, "archive_id": plan["archive_id"], "host": scope["host"], "host_fingerprint": _fingerprint(scope),
        "source_path": plan["path"], "task_id": plan["task_id"] or "-", "archive_host": vr.local_host_label(), "archive_path": str(archive),
        "archive_sha256": facts["archive_sha256"], "archive_bytes": facts["archive_bytes"], "manifest_path": str(plan["final"] / MANIFEST_FILE),
        "manifest_sha256": facts["manifest_sha256"], "entries": len(facts["rows"]), "files": plan["files"], "logical_bytes": plan["logical"],
        "occupied_bytes": plan["occupied"], "not_archived": plan["summary"]["skipped"], "verified_at": iso_z(at), "verification": "restored_and_compared",
        "restore_command": restore_command(gov, plan["archive_id"]), "manual_restore_command": manual, "actor": actor or "-", "owner_ref": owner_ref,
        "plan_digest": digest, "created_at": iso_z(at)}
    body = "\n".join([f"# {record_id}", "", *(f"- {line}" for line in [
        text("record.source", host=scope["host"], path=plan["path"]), text("record.archive", path=archive, size=sl.size_text(facts["archive_bytes"])),
        text("record.verified", count=len(facts["rows"])), text("record.restore", command=meta["restore_command"]), text("record.manual", command=manual)]), ""])
    try:
        written = write_records_atomic(gov, [(RecordType.SCRATCH_ARCHIVE, record_id, render_markdown(meta, body, list(meta)), scope["host"])])
    except (ValueError, RuntimeError) as exc:
        raise OSError(f"{type(exc).__name__}: {exc}") from exc
    return {**meta, "record": written["paths"][0]}


def _fingerprint(scope: dict[str, Any]) -> str:
    return scope["fingerprint"] or helper.host_fingerprint()


# ---------------------------------------------------------------------------
# 归档
# ---------------------------------------------------------------------------

def plan_archive(governance_root: str | Path, host: str | None, path: str, *, owner_ref: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """归档预演(零写入): 内容与大小、归档位置、谁在用 / 谁还提到它、空间够不够; 没有挡住的且附了 Owner 依据才给确认码。"""
    gov = Path(governance_root).expanduser().resolve()
    root = _archive_root(gov)
    scope = sl.resolve_scope(gov, host)
    plan = {"gov": gov, "scope": scope, "root": root, **_survey(gov, scope, path, now or utc_now())}
    plan.update(path=plan["place"]["path"], final=root / plan["archive_id"], staging=root / _PARTIAL / plan["archive_id"],
                record=_record(gov, plan["archive_id"]), need=_need(plan["occupied"]), free=_free(root))
    if plan["free"] < plan["need"] and not plan["final"].is_dir():
        plan["blocks_archive"].append(text("blocks.space", path=root, need=sl.size_text(plan["need"]), free=sl.size_text(plan["free"])))
    plan["segments"] = len(_journal(plan["staging"]))
    basis = sl._owner_basis(owner_ref)
    plan["digest"] = None if plan["blocks_archive"] or not basis else "sa1." + _hash(
        "archive", str(gov), scope["host"], _fingerprint(scope), vr.helper_sha256(), str(root), plan["archive_id"], basis)[:32]
    return plan


def _need(data_bytes: int) -> int:
    """归档本身(最坏不可压缩)+ 实际恢复一份核对 + 余量。"""
    return 2 * data_bytes + (int(sl.declaration()["defaults"]["archive_spare_mb"]) << 20)


def _free(path: Path) -> int:
    return shutil.disk_usage(next(p for p in (path, *path.parents) if p.is_dir())).free


def execute_archive(governance_root: str | Path, host: str | None, path: str, *, digest: str, owner_ref: str, actor: str,
                    now: datetime | None = None) -> dict[str, Any]:
    """按预演的确认码归档。原件只读。返回 {done, stage, error, plan, record, paths(待落账)}; 停下时已传的部分留着, 重跑接着做。"""
    plan = plan_archive(governance_root, host, path, owner_ref=owner_ref, now=now)
    if plan["blocks_archive"]:
        raise ArchiveRefused("blocked", why="; ".join(plan["blocks_archive"]))
    if not digest or digest != plan["digest"]:
        raise sl.ScratchRefused("digest_mismatch")
    out: dict[str, Any] = {"done": False, "stage": "verify", "error": None, "plan": plan, "record": plan["record"], "paths": []}
    with _locked(plan["root"]):
        try:
            facts = _settled(plan)
            if facts is None:
                _build(plan, out)
                facts = _read_final(plan["final"], None)
            out["stage"] = "record"
            pinned = None if plan["scope"]["local"] else vr.pin_helper_snapshot(plan["gov"], dry_run=False)  # 送到源机的那份原文留底
            record = plan["record"]
            if record is None or record["archive_sha256"] != facts["archive_sha256"]:
                record = _write_record(plan["gov"], plan, facts, actor=actor, owner_ref=sl._owner_basis(owner_ref), digest=digest)
            out.update(done=True, record=record, paths=[record["record"]])
            if pinned:
                out["paths"].append(str(Path(pinned["path"]).resolve().relative_to(plan["gov"])))
        except helper.ARCHIVE_ERRORS as exc:
            out["error"] = fault_text(helper.archive_fault(exc))
    return out


def _settled(plan: dict[str, Any]) -> dict[str, Any] | None:
    """已有的正式归档重读一遍; 坏了 = 改名留着(不删), 用还在的原件重做。"""
    if not plan["final"].is_dir():
        return None
    try:
        return _read_final(plan["final"], plan["record"])
    except (ArchiveFault, OSError, ValueError) as exc:
        aside = f"{plan['archive_id']}.damaged-{utc_now():%Y%m%d_%H%M%S_%f}"
        os.rename(plan["final"], plan["root"] / aside)
        print(text("damaged_aside", path=plan["root"] / aside, error=str(exc)), file=sys.stderr)
        return None


def _build(plan: dict[str, Any], out: dict[str, Any]) -> None:
    """清单 → 传输 → 恢复一份核对 → 确认原件没变 → 一次改名成为正式归档。"""
    staging, place, scope = plan["staging"], plan["place"], plan["scope"]
    for folder in (staging.parent, staging):
        folder.mkdir(mode=0o700, exist_ok=True)
    out["stage"] = "manifest"
    known = {r["path"]: r for r in _json_lines(staging / _ROWS_FILE)}
    with _private(staging / _ROWS_FILE, "a") as save:
        save.write("\n")  # 上次可能断在半行
        rows, summary = _manifest(scope, place, hash=True, known=list(known.values()), save=save)
    if summary["faults"] or _archive_id(plan["gov"], scope["host"], plan["path"], rows) != plan["archive_id"]:
        raise ArchiveFault("source_changed", "")
    data = sum(size for r in rows for _at, size in r.get("extents") or [])
    part = staging / ARCHIVE_FILE
    if _free(plan["root"]) < _need(data) - (part.stat().st_size if part.exists() else 0):
        raise ArchiveFault("no_space", str(plan["root"]))
    public = [{k: r[k] for k in _PUBLIC_KEYS if k in r} for r in rows]
    manifest = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in public).encode("utf-8")
    out["stage"] = "transfer"
    _receive(plan, rows, hashlib.sha256(manifest).hexdigest())
    out["stage"] = "verify"
    try:
        _prove_restorable(staging, part, public, data)
    except ArchiveFault as exc:
        if exc.code in ("archive_damaged", "restore_mismatch"):  # 传来的就不对: 下次从头传
            (staging / _SEGMENTS_FILE).unlink()
        raise
    out["stage"] = "recheck"
    again, _summary = _manifest(scope, place, hash=False)
    if _archive_id(plan["gov"], scope["host"], plan["path"], again) != plan["archive_id"]:
        raise ArchiveFault("source_changed", "")
    with _private(staging / MANIFEST_FILE, "w") as handle:
        handle.write(manifest.decode("utf-8"))
    for name in (ARCHIVE_FILE, MANIFEST_FILE):
        _sync(staging / name)
    for name in (_ROWS_FILE, _SEGMENTS_FILE):
        (staging / name).unlink()
    os.rename(staging, plan["final"])
    _sync(plan["root"])


def _private(path: Path, mode: str) -> Any:
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_APPEND if mode == "a" else os.O_TRUNC)
    return open(os.open(path, flags, 0o600), mode, encoding="utf-8")


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _json_lines(path: Path) -> list[dict[str, Any]]:
    """逐行 JSON; 断电 / 中断留下的半行跳过。"""
    rows = []
    if path.is_file():
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                with contextlib.suppress(ValueError):
                    row = json.loads(line)
                    if isinstance(row, dict):
                        rows.append(row)
    return rows


def _journal(staging: Path) -> list[dict[str, Any]]:
    return [r for r in _json_lines(staging / _SEGMENTS_FILE) if "segment" in r]


def _receive(plan: dict[str, Any], rows: list[dict[str, Any]], manifest_sha: str) -> None:
    """接着上次收完的段往后收: 已收的逐段重算校验值, 从第一段对不上的地方截断续传; 清单变了 = 从头。"""
    part, journal = plan["staging"] / ARCHIVE_FILE, plan["staging"] / _SEGMENTS_FILE
    segment_bytes = int(sl.declaration()["defaults"]["archive_segment_mb"]) << 20
    head = {"manifest": manifest_sha, "segment_bytes": segment_bytes}
    kept: list[dict[str, Any]] = []
    with open(os.open(part, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as out:
        if _json_lines(journal)[:1] == [head]:
            for row in _journal(plan["staging"]):
                if row["segment"] != len(kept) or hashlib.sha256(out.read(row["bytes"])).hexdigest() != row["sha256"]:
                    break
                kept.append(row)
        out.seek(sum(r["bytes"] for r in kept))
        out.truncate()
        with _private(journal, "w") as log:
            log.writelines(json.dumps(r) + "\n" for r in [head, *kept])
            log.flush()
            keys = ("path", "type", "mode", "size", "mtime_ns", "node", "link", "hardlink_to", "extents")
            spec = {**plan["place"]["spec"], "rows": [{k: r[k] for k in keys if k in r} for r in rows], "segment": len(kept), "segment_bytes": segment_bytes,
                    "seconds": _seconds()}
            total = None
            for row, blob in _frames(plan["scope"], "pack", spec):
                if "segments" in row:
                    total = row["segments"]
                elif row["segment"] != len(kept) or hashlib.sha256(blob).hexdigest() != row["sha256"]:
                    raise ArchiveFault("connection", f"segment {row['segment']}")
                else:
                    out.write(blob)
                    out.flush()
                    kept.append(row)
                    log.write(json.dumps(row) + "\n")
                    log.flush()
            if total != len(kept):
                raise ArchiveFault("connection", "")


def _prove_restorable(staging: Path, archive: Path, rows: list[dict[str, Any]], data: int) -> None:
    """把归档整份恢复到暂存处, 逐项与清单比对后删掉这份副本。"""
    check = staging / _CHECK_DIR
    helper.remove_own_tree(str(check))
    st = os.stat(staging)
    spec = {"root": str(staging), "real": str(staging), "dev": st.st_dev, "ino": st.st_ino, "rel": _CHECK_DIR, "rows": rows, "bytes": data, "tag": "check",
            "seconds": _seconds()}
    try:
        with open(archive, "rb") as stream:
            for _row in _frames({"local": True}, "restore", spec, stream):
                continue
    finally:
        helper.remove_own_tree(str(check))


def _read_final(final: Path, record: dict[str, Any] | None) -> dict[str, Any]:
    """正式归档从头读一遍: 归档与清单各自的 SHA-256(有记录则须与记录一致), 再逐文件核对大小与 SHA-256。任何不符 = ArchiveFault。"""
    raw = _bytes_of(final / MANIFEST_FILE)
    digest = hashlib.sha256()
    try:
        with open(os.open(final / ARCHIVE_FILE, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
            facts = {"archive_sha256": digest.hexdigest(), "archive_bytes": handle.tell(), "manifest_sha256": hashlib.sha256(raw).hexdigest()}
            if record and any(facts[k] != record[k] for k in facts):
                raise ArchiveFault("archive_damaged", str(final))
            rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
            handle.seek(0)
            helper.read_archive(handle, rows, deadline=time.monotonic() + _seconds())
    except (OSError, ValueError, KeyError) as exc:
        raise ArchiveFault("archive_damaged", f"{type(exc).__name__}: {exc}") from exc
    return {**facts, "rows": rows}


def _bytes_of(path: Path) -> bytes:
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            return handle.read()
    except OSError as exc:
        raise ArchiveFault("archive_damaged", str(exc)) from exc


# ---------------------------------------------------------------------------
# 回收(归档之后的第二次独立确认)
# ---------------------------------------------------------------------------

def plan_reclaim(governance_root: str | Path, archive_id: str, *, owner_ref: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """回收预演(零写入): 归档记录已提交并推送、归档还在、原件与归档时一致、没有人在用或点名要用, 才给确认码(与归档的确认码互不通用)。"""
    gov = Path(governance_root).expanduser().resolve()
    record = _required_record(gov, archive_id)
    final = _archive_root(gov) / archive_id
    scope = sl.resolve_scope(gov, record["host"])
    if _fingerprint(scope) != record["host_fingerprint"]:
        raise ArchiveRefused("other_host", host=record["host"])
    try:
        survey = _survey(gov, scope, record["source_path"], now or utc_now())
    except (sl.ScratchRefused, ArchiveFault) as exc:
        if exc.code not in ("path_not_listed", "target_missing"):
            raise
        raise ArchiveRefused("source_missing", path=record["source_path"], archive=record["archive_path"]) from exc
    plan = {**survey, "gov": gov, "scope": scope, "record": record, "final": final, "archive_id": archive_id}
    blocks = plan["blocks_reclaim"]
    raw, packed = _bytes_of(final / MANIFEST_FILE), final / ARCHIVE_FILE
    if hashlib.sha256(raw).hexdigest() != record["manifest_sha256"] or not packed.is_file() or packed.stat().st_size != record["archive_bytes"]:
        raise ArchiveFault("archive_damaged", str(final))
    plan["archived"] = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    known = {r["path"]: r.get("sha256") for r in plan["archived"]}
    plan["diff"] = helper.manifest_diff(plan["archived"], [{**r, "sha256": known.get(r["path"])} for r in plan["rows"]])
    if plan["diff"]["changed"]:
        blocks.append(text("blocks.source_changed", count=len(plan["diff"]["changed"]), names=_some(plan["diff"]["changed"])))
    blocks += _landing_problem(gov, record)
    present = [r for r in plan["rows"] if r["path"] in known]
    plan.update(path=record["source_path"], reclaim=_occupied(present), extra=[*plan["diff"]["extra"], *plan["summary"]["skipped"]])
    basis = sl._owner_basis(owner_ref)
    plan["digest"] = None if blocks or not basis else "sr1." + _hash(
        "reclaim", str(gov), scope["host"], record["host_fingerprint"], vr.helper_sha256(), archive_id, record["archive_sha256"], record["record"],
        _facts(plan["rows"]), plan["summary"]["skipped"], basis)[:32]
    return plan


def _landing_problem(gov: Path, record: dict[str, Any]) -> list[str]:
    """归档记录是否已提交并推送(governance_landing 同一判据; 治理仓没有远端 = 证明不了已推送, 不放行)。"""
    from tools.aipos_cli.governance_commit import governance_commit_paths_command, governance_landing

    landed = governance_landing(gov, {"archive": [record["record"]]})["archive"]
    if landed["landed"] and landed["push_applicable"]:
        return []
    return [text("blocks.not_landed", reason=landed["reason"] or text("blocks.no_remote"),
                 command=governance_commit_paths_command([record["record"]], str(record["actor"]), gov))]


def execute_reclaim(governance_root: str | Path, archive_id: str, *, digest: str, owner_ref: str, actor: str, now: datetime | None = None) -> dict[str, Any]:
    """按回收确认码删原件: 先重读归档逐文件核对, 再重算原件的 SHA-256, 然后把全部检查重做一遍, 都对得上才逐文件删。返回形同 scratch_lifecycle.execute。"""
    def confirmed() -> dict[str, Any]:
        plan = plan_reclaim(governance_root, archive_id, owner_ref=owner_ref, now=now)
        if plan["blocks_reclaim"]:
            raise ArchiveRefused("blocked", why="; ".join(plan["blocks_reclaim"]))
        if not digest or digest != plan["digest"]:
            raise sl.ScratchRefused("digest_mismatch")
        return plan

    with _locked(_archive_root(Path(governance_root).expanduser().resolve())):
        plan = confirmed()
        archived = _read_final(plan["final"], plan["record"])["rows"]
        have, summary = _manifest(plan["scope"], plan["place"], hash=True)
        changed = helper.manifest_diff(archived, have)["changed"] + [path for _code, path in summary["faults"]]
        if changed:
            raise ArchiveRefused("blocked", why=text("blocks.source_changed", count=len(changed), names=_some(changed)))
        plan = confirmed()  # 上面可能跑了几分钟: 卡、引用、占用、落账重查
        listed = {r["path"] for r in archived}
        place, scope = plan["place"], plan["scope"]
        place["root"]["scan"] = {k: place["spec"][k] for k in ("real", "dev", "ino")}
        item = {"root": place["root"]["root"], "rel": place["rel"], "path": plan["path"], "size": plan["reclaim"], "fp": "", "keep_files": [],
                "reason": text("reclaim_reason", archive_id=archive_id), "rows": [{k: r[k] for k in _DELETE_KEYS} for r in have if r["path"] in listed]}
        pinned = None if scope["local"] else vr.pin_helper_snapshot(plan["gov"], dry_run=False)
        done = sl.execute(plan["gov"], digest=digest, actor=actor, owner_ref=owner_ref, trigger="archived", extra={"archive_id": archive_id},
                          prepared={"report": {"host": scope["host"], "scope": scope}, "items": [item]})
        if pinned:
            done["records"].append(str(Path(pinned["path"]).resolve().relative_to(plan["gov"])))
    results = done["results"]
    done["done"] = done["done"] and all(r["result"] in ("deleted", "kept_files") for r in results)
    return done


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------

def plan_restore(governance_root: str | Path, archive_id: str, host: str | None, to: str) -> dict[str, Any]:
    """恢复预演(零写入): 目标须在该主机已声明的临时目录根内, 不存在或为空, 空间够。"""
    gov = Path(governance_root).expanduser().resolve()
    record = _required_record(gov, archive_id)
    final = _archive_root(gov) / archive_id
    scope = sl.resolve_scope(gov, host)
    place = _locate(scope, str(Path(to).expanduser()) if scope["local"] else to)
    need = record["occupied_bytes"] + (int(sl.declaration()["defaults"]["archive_spare_mb"]) << 20)
    spec = {**place["spec"], "rows": [], "bytes": need, "tag": archive_id, "seconds": _seconds()}
    for _row in _frames(scope, "restore", {**spec, "check_only": True}):
        continue
    digest = "so1." + _hash("restore", str(gov), scope["host"], _fingerprint(scope), vr.helper_sha256(), archive_id, record["archive_sha256"], place["path"])[:32]
    return {"scope": scope, "record": record, "final": final, "path": place["path"], "spec": spec, "digest": digest}


def execute_restore(governance_root: str | Path, archive_id: str, host: str | None, to: str, *, digest: str) -> dict[str, Any]:
    plan = plan_restore(governance_root, archive_id, host, to)
    if digest != plan["digest"]:
        raise sl.ScratchRefused("digest_mismatch")
    with _locked(plan["final"].parent):
        rows = _read_final(plan["final"], plan["record"])["rows"]
        with open(plan["final"] / ARCHIVE_FILE, "rb") as stream:
            result = [row for row, _blob in _frames(plan["scope"], "restore", {**plan["spec"], "rows": rows}, stream)]
    return {**plan, **result[-1]}


# ---------------------------------------------------------------------------
# CLI 薄壳(由 scratch_lifecycle.run_scratch_cli 调用; 拒绝在那里统一出声)
# ---------------------------------------------------------------------------

def _command(gov: Path, action: str, *options: str) -> str:
    return " ".join([f"lybra project scratch {action} --workspace-root", shlex.quote(str(gov)), *options])


def _emit(args: Any, view: dict[str, Any], lines: list[str]) -> None:
    print(json.dumps(view, ensure_ascii=False, indent=2) if args.json else "\n".join(lines))


def _stopped(args: Any, codes: dict[str, int], line: str) -> int:
    print(json.dumps({"done": False, "error": line}, ensure_ascii=False) if args.json else line, file=sys.stdout if args.json else sys.stderr)
    return codes["incomplete"]


def _review_lines(plan: dict[str, Any], blocks: list[str], head: str) -> list[str]:
    return [*([text("blocked_title", title=head), *(f"  - {b}" for b in blocks)] if blocks else []),
            *([text("notes_title"), *(f"  - {n}" for n in plan["notes"])] if plan["notes"] else [])]


def _landed_write(gov: Path, paths: list[str], args: Any, command: str, host: str) -> tuple[Any, bool]:
    from tools.aipos_cli.board_adapter import land_after_write

    landing = land_after_write(gov, paths, actor=args.actor, command=command, host=host)
    return landing, bool(landing and landing.get("landed"))


def archive_cli(args: Any, gov: Path, codes: dict[str, int]) -> int:
    where = [f"--path {shlex.quote(args.path)}", *([f"--host {args.host}"] if args.host else [])]
    if args.confirm is None:
        try:
            plan = plan_archive(gov, args.host, args.path, owner_ref=args.owner_ref)
        except ArchiveFault as fault:
            return _stopped(args, codes, text("unreadable_plan", error=fault_text(fault)))
        later = [b for b in plan["blocks_reclaim"] if b not in plan["blocks_archive"]]
        lines = [text("plan_title", host=plan["scope"]["host"], path=plan["path"]),
                 "  " + text("plan_size", files=plan["files"], logical=sl.size_text(plan["logical"]), occupied=sl.size_text(plan["occupied"])),
                 "  " + text("plan_target", path=plan["final"], free=sl.size_text(plan["free"])), "  " + text("plan_attributes"),
                 *_review_lines(plan, plan["blocks_archive"], text("cannot_archive"))]
        if later:
            lines += [text("blocked_later"), *(f"  - {b}" for b in later)]
        if plan["segments"]:
            lines.append(text("partial", count=plan["segments"]))
        if plan["record"]:
            lines += [text("already", archive_id=plan["archive_id"], record=plan["record"]["record"]),
                      text("next_reclaim", command=_command(gov, "clean", f"--archive-id {plan['archive_id']}"))]
        if plan["digest"]:
            lines.append(text("plan_confirm", command=_command(gov, "archive", *where, f"--owner-ref {shlex.quote(args.owner_ref)}", f"--confirm {plan['digest']}")))
        elif not plan["blocks_archive"]:
            lines.append(text("needs_owner"))
        _emit(args, {"host": plan["scope"]["host"], "record": (plan["record"] or {}).get("record"), "archive_path": str(plan["final"] / ARCHIVE_FILE),
                     **{k: plan[k] for k in ("path", "task_id", "archive_id", "files", "logical", "occupied", "sparse", "need", "free", "segments", "blocks_archive",
                                             "blocks_reclaim", "notes", "digest")}}, lines)
        return codes["refused"] if plan["blocks_archive"] else codes["ok"]
    try:
        done = execute_archive(gov, args.host, args.path, digest=args.confirm, owner_ref=args.owner_ref or "", actor=args.actor)
    except ArchiveFault as fault:
        return _stopped(args, codes, text("unreadable_plan", error=fault_text(fault)))
    if not done["done"]:
        return _stopped(args, codes, text("stopped", stage=text(f"stages.{done['stage']}"), error=done["error"]))
    record = done["record"]
    landing, landed = _landed_write(gov, done["paths"], args, "scratch_archive", record["host"])
    _emit(args, {"done": True, "landing": {k: v for k, v in landing.items() if k != "line"}, **{k: v for k, v in record.items() if k != "record_type"}},
          [text("done", archive_id=record["archive_id"], path=record["archive_path"], count=record["entries"], size=sl.size_text(record["archive_bytes"])),
           landing["line"], text("next_reclaim", command=_command(gov, "clean", f"--archive-id {record['archive_id']}"))])
    return codes["ok"] if landed else int(landing.get("exit_code") or codes["landing_failed"])


def reclaim_cli(args: Any, gov: Path, codes: dict[str, int]) -> int:
    if args.path or args.host:
        raise ArchiveRefused("archive_id_alone")
    where = f"--archive-id {args.archive_id}"
    try:
        if args.confirm is None:
            plan = plan_reclaim(gov, args.archive_id, owner_ref=args.owner_ref)
            lines = [sl.text("interrupted", **run) for run in sl.interrupted_runs(gov, plan["scope"]["host"])]
            lines += [text("reclaim_title", host=plan["scope"]["host"], path=plan["path"], size=sl.size_text(plan["reclaim"]), archive_id=args.archive_id),
                      "  " + text("plan_target", path=plan["final"], free=sl.size_text(_free(plan["final"]))),
                      *_review_lines(plan, plan["blocks_reclaim"], text("cannot_reclaim"))]
            if plan["diff"]["missing"]:
                lines.append(text("already_gone", count=len(plan["diff"]["missing"])))
            if plan["extra"]:
                lines.append(text("extra", count=len(plan["extra"]), names=_some(plan["extra"])))
            if plan["digest"]:
                lines.append(text("reclaim_confirm", command=_command(gov, "clean", where, f"--owner-ref {shlex.quote(args.owner_ref)}", f"--confirm {plan['digest']}")))
            elif not plan["blocks_reclaim"]:
                lines.append(text("needs_owner"))
            _emit(args, {"host": plan["scope"]["host"], "missing": plan["diff"]["missing"], "record": plan["record"]["record"],
                         **{k: plan[k] for k in ("path", "archive_id", "reclaim", "extra", "blocks_reclaim", "notes", "digest")}}, lines)
            return codes["refused"] if plan["blocks_reclaim"] else codes["ok"]
        done = execute_reclaim(gov, args.archive_id, digest=args.confirm, owner_ref=args.owner_ref or "", actor=args.actor)
    except ArchiveFault as fault:
        return _stopped(args, codes, text("reclaim_stopped", error=fault_text(fault)))
    landing, landed = _landed_write(gov, done["records"], args, "scratch_clean", done["host"])
    _emit(args, {**done, "landing": {k: v for k, v in landing.items() if k != "line"}}, [*sl.render_results(done), landing["line"]])
    if not done["done"]:
        return codes["incomplete"]
    return codes["ok"] if landed else int(landing.get("exit_code") or codes["landing_failed"])


def restore_cli(args: Any, gov: Path, codes: dict[str, int]) -> int:
    options = [f"--archive-id {args.archive_id}", f"--to {shlex.quote(args.to)}", *([f"--host {args.host}"] if args.host else [])]
    try:
        if args.confirm is None:
            plan = plan_restore(gov, args.archive_id, args.host, args.to)
            _emit(args, {k: plan[k] for k in ("path", "digest")} | {"host": plan["scope"]["host"], "archive_path": plan["record"]["archive_path"]},
                  [text("restore_title", archive_id=args.archive_id, source=plan["record"]["source_path"], host=plan["scope"]["host"], path=plan["path"],
                        size=sl.size_text(plan["record"]["occupied_bytes"])),
                   text("restore_confirm", command=_command(gov, "restore", *options, f"--confirm {plan['digest']}"))])
            return codes["ok"]
        done = execute_restore(gov, args.archive_id, args.host, args.to, digest=args.confirm)
    except ArchiveFault as fault:
        return _stopped(args, codes, text("restore_stopped", error=fault_text(fault)))
    _emit(args, {"done": True, "host": done["scope"]["host"], "path": done["path"], "restored": done["restored"], "occupied": done["blocks"]},
          [text("restored", count=done["restored"], host=done["scope"]["host"], path=done["path"], size=sl.size_text(done["blocks"]))])
    return codes["ok"]


from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
