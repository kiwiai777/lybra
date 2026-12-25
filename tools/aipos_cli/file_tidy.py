"""AIPOS-F337 — 旧文件整理: 存量文件按统一目录标准归位, 不用的清掉(`lybra project tidy …`)。

一句话: 先列清单(归位 / 可清 / 保持原样 / 需要人判断), 带摘要确认后才动; 归位过的旧路径一直查得到新位置, 整批可退回。

不另立第二份:
- 该放哪 = file_layout(locate / governance_dir / standard_card_root); 认旧文件的词表 = config.schema file_layout.existing。
- 工作目录的归属、引用、在用、git 保护与删除 = scratch_lifecycle(owned / assess / execute); 治理根内的删除走同一个 execute。
- 归位记录 records/file_tidies/<主机>/ 同时是旧路径 → 新位置的唯一登记(moved_paths 按记录重放), 不另存对照表。
"""
from __future__ import annotations

import base64
import bisect
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from tools.aipos_cli import file_layout as fl
from tools.aipos_cli import scratch_lifecycle as sl
from tools.aipos_cli import validation_root_helper as helper

VERB = "lybra_project_tidy"
RECORD_KIND = "file_tidies"
MOVE, CLEAN, KEEP, ASK = "move", "clean", "keep", "ask"
CATEGORIES = (MOVE, CLEAN, ASK, KEEP)
_TOKEN_PREFIX = "ft1"
_KEY_BYTES, _HASH_BYTES = 6, 9

#: 判定理由 → (单独成立时归哪类, 点名归位, 点名清理); 后两格 True = 点名即可, False = 点名也不行
_CODES: dict[str, tuple[str, bool, bool]] = {
    "misplaced": (MOVE, True, True), "regenerable": (CLEAN, False, True),
    # 产品管的位置
    "product_file": (KEEP, False, False), "session_dir": (KEEP, False, False), "task_area": (KEEP, False, False), "card_dirs": (KEEP, False, False),
    "standard_place": (KEEP, False, False), "draft_companion": (KEEP, False, False),
    # 看名字判
    "standing_doc": (KEEP, True, False), "stage_note": (ASK, True, True), "dated_unknown": (ASK, True, True), "several_kinds": (ASK, True, True),
    "card_material": (ASK, True, True), "root_other": (ASK, True, True), "draft_other": (ASK, True, True), "card_unknown": (ASK, False, False),
    "restricted": (ASK, True, False), "deliverable": (ASK, True, False),
    # 保护
    "in_flight": (KEEP, False, False), "cited_in_flight": (KEEP, False, False), "project_setting": (KEEP, False, False), "in_use": (KEEP, False, False),
    "in_use_unknown": (KEEP, False, False), "not_regular": (KEEP, False, False), "foreign_owner": (KEEP, False, False), "has_git": (KEEP, False, False),
    "recent": (KEEP, False, False), "referenced": (ASK, True, False), "uncommitted": (ASK, False, False), "untracked": (ASK, True, False),
    "unpushed": (ASK, True, False), "ignored_only_copy": (ASK, True, True), "unreadable": (ASK, False, False), "unfinished": (ASK, False, False),
    "reading_changes": (ASK, False, False), "relative_links": (ASK, True, True),
    # 只拦归位
    "target_exists": (ASK, False, True), "target_shared": (ASK, False, True), "target_loses_history": (ASK, False, True),
    "target_enters_git": (ASK, False, True), "target_code": (ASK, False, True), "no_target": (ASK, False, True),
}
_TARGET_CODES = {c for c in _CODES if c.startswith("target_") or c == "no_target"}
_DATE = re.compile(r"(?<!\d)(20\d{2})-?(0[1-9]|1[0-2])-?(?:0[1-9]|[12]\d|3[01])(?!\d)")
_CARD_LIKE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+")


class TidyRefused(ValueError):
    """拒绝(什么都没动); code ∈ verbs.schema lybra_project_tidy.texts.*.refusals。"""

    def __init__(self, code: str, **values: Any) -> None:
        super().__init__(text(f"refusals.{code}", **values))
        self.code = code


def text(key: str, /, **values: Any) -> str:
    return sl.text(key, verb=VERB, **values)


def _rules() -> dict[str, Any]:
    """config.schema file_layout.existing 唯一读取口(缺 / 形不合 = SchemaLoadError)。"""
    from tools.schema_loader import SchemaLoadError

    rules = fl.declaration().get("existing")
    lists = ("product_files", "disposable", "restricted_words", "restricted_suffixes", "document_suffixes", "stage_words")
    if (not isinstance(rules, dict) or any(not isinstance(rules.get(k), list) for k in lists) or not isinstance(rules.get("kind_words"), dict)
            or not set(rules["kind_words"]) <= set(fl.document_kinds()) or rules.get("stage_kind") not in fl.document_kinds()
            or not isinstance(rules.get("preview_seconds"), int)):
        raise SchemaLoadError("config.schema.json governance_structure.file_layout.existing is missing or malformed")
    return rules


# ---------------------------------------------------------------------------
# 旧路径 → 新位置(归位记录按时间重放)
# ---------------------------------------------------------------------------

_MOVED: dict[str, tuple[Any, dict[str, tuple[str, str]]]] = {}


def _run_records(governance_root: Path) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """归位 / 退回的全部执行 [(run_id, 意图, 结果)], 按开始时刻。读不出 = FrontmatterReadError。"""
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    metas = {p.stem: require_frontmatter(p)[0] for p in sorted(record_dir(governance_root, RECORD_KIND).glob("*/*.md"))}
    runs = [(stem, meta, metas.get(f"{stem}_result") or {}) for stem, meta in metas.items() if not stem.endswith("_result")]
    return sorted(runs, key=lambda r: (str(r[1].get("started_at")), r[0]))


def _moved_items(governance_root: Path, intent: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    """一次执行真正移动了的项。中断时没来得及记结果的, 看盘上: 旧路径没了而新位置在 = 已移动。"""
    known = {i["path"]: i["result"] for i in map(json.loads, result.get("items") or [])}

    def moved(item: dict[str, Any]) -> bool:
        if item["path"] in known:
            return known[item["path"]] == "moved"
        return not os.path.lexists(governance_root / item["path"]) and os.path.lexists(governance_root / item["target"])

    return [i for i in map(json.loads, intent.get("items") or []) if moved(i)]


def moved_paths(governance_root: str | Path) -> dict[str, tuple[str, str]]:
    """唯一对照: {旧路径: (新位置, 执行编号)}(治理根相对)。退回 = 反向再记一次, 重放后旧路径重新有效。"""
    from tools.aipos_cli.record_writer import record_dir

    gov = Path(governance_root)
    base = record_dir(gov, RECORD_KIND)
    if not base.is_dir():
        return {}
    signature = [(str(p), st.st_mtime_ns, st.st_size) for p in sorted(base.glob("*/*.md")) for st in [p.stat()]]
    hit = _MOVED.get(str(gov))
    if hit and hit[0] == signature:
        return hit[1]
    table: dict[str, tuple[str, str]] = {}
    for run_id, intent, result in _run_records(gov):
        for item in _moved_items(gov, intent, result):
            table.pop(item["target"], None)
            table[item["path"]] = (item["target"], run_id)
    _MOVED[str(gov)] = (signature, table)
    return table


def current_path(governance_root: str | Path, ref: str | Path) -> tuple[Path, str] | None:
    """一个旧路径(治理根相对或绝对; 可以是被移目录里的文件)现在在哪 = (绝对路径, 执行编号); 没归位过 = None。"""
    gov = Path(governance_root)
    table = moved_paths(gov)
    rel = _gov_rel(gov, ref) if table else None
    run_id = ""
    for _hop in range(len(table) + 1 if rel is not None else 0):
        parts = rel.split("/")
        head = next((h for h in ("/".join(parts[:i]) for i in range(len(parts), 0, -1)) if h in table), None)
        if head is None:
            break
        rel, run_id = table[head][0] + rel[len(head):], table[head][1]
    return (gov / rel, run_id) if rel is not None and run_id else None


def resolve(governance_root: str | Path, ref: str | Path) -> Path:
    """产品读文件用: 路径在 = 原样; 不在而归位过 = 新位置; 否则原样。"""
    path = Path(governance_root) / ref
    found = None if os.path.lexists(path) else current_path(governance_root, ref)
    return found[0] if found else path


def moved_matching(governance_root: str | Path, words: list[str]) -> list[dict[str, str]]:
    """历史查询用: 旧路径里含任一关键字的归位项。"""
    needles = [w.casefold() for w in words if len(w) >= 3]
    return [{"path": old, "target": _gov_rel(Path(governance_root), current_path(governance_root, old)[0]), "run_id": run_id}
            for old, (_new, run_id) in sorted(moved_paths(governance_root).items()) if any(n in old.casefold() for n in needles)] if needles else []


def _gov_rel(gov: Path, path: str | Path) -> str | None:
    raw = os.path.normpath(os.path.join(gov, os.path.expanduser(str(path))))
    for base in (str(gov), str(gov.resolve())):
        if helper.is_within(raw, base) and raw != base:
            return raw[len(base) + 1:]
    return None


# ---------------------------------------------------------------------------
# 清点治理根(只读): 哪些要逐项判, 哪些整块保留
# ---------------------------------------------------------------------------

def _row(rel: str, code: str, *, inside: str = "", **values: Any) -> dict[str, Any]:
    return {"area": "governance", "path": rel, "size": None, "files": 0, "mtime": 0, "task_id": None, "kind": None, "target": None, "git": None, "inside": inside,
            "citations": [], "codes": [(code, values)], "bulk": False}


class _Cards:
    """卡号索引: 从名字认出卡(整号, 或唯一的号尾如 build12 → PROJ-BUILD12)。"""

    def __init__(self, gov: Path) -> None:
        self.raw = sl._cards(gov)
        self.by_id = self.raw["by_id"]
        tails = Counter(tid.split("-", 1)[1] for tid in self.by_id if "-" in tid)
        self.tail = {tid.split("-", 1)[1]: tid for tid in self.by_id if "-" in tid and tails[tid.split("-", 1)[1]] == 1
                     and len(tid.split("-", 1)[1]) >= 6 and re.search(r"[a-z]", tid.split("-", 1)[1]) and re.search(r"\d", tid.split("-", 1)[1])}

    def named(self, name: str) -> list[dict[str, Any]]:
        found: dict[str, None] = {}
        for match in _CARD_LIKE.finditer(name.lower()):
            parts = match.group(0).split("-")
            for start in range(len(parts)):
                hit = next((c for end in range(len(parts), start + 1, -1) if (c := "-".join(parts[start:end])) in self.by_id), None)
                hit = hit or next((self.tail[c] for end in range(len(parts), start, -1) if (c := "-".join(parts[start:end])) in self.tail), None)
                if hit:
                    found.setdefault(hit)
                    break
        return [card for tid in found for card in self.by_id[tid]]

    def known(self, name: str) -> str | None:
        cards = self.by_id.get(name.lower()) or []
        return cards[0]["task_id"] if len(cards) == 1 and cards[0]["task_id"] == name else None

    def open(self, card: dict[str, Any]) -> bool:
        return card["state"] not in self.raw["terminal"]


def _disposable(name: str, rules: dict[str, Any]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in rules["disposable"])


def _has_word(name: str, listed: list[str]) -> bool:
    words = set(re.findall(r"[a-z]+", name.lower()))
    return any(w in words if w.isascii() else w in name for w in listed)


def _by_name(gov: Path, path: Path, cards: _Cards, rules: dict[str, Any], *, inside: str = "", at_root: bool = False) -> dict[str, Any]:
    """治理文档(或名字带日期的整个目录)按名字判: 有日期 = 一次性材料, 该进某一类; 没日期 = 常用文档。认不准就说明为什么, 不猜。"""
    rel, name = path.relative_to(gov).as_posix(), path.name

    def has(listed: list[str]) -> bool:
        return _has_word(name, listed)

    if has(rules["restricted_words"]) or path.suffix.lower() in rules["restricted_suffixes"]:
        return _row(rel, "restricted", inside=inside)
    kinds = [k for k, listed in rules["kind_words"].items() if has(listed)]
    dated, document = _DATE.search(name) is not None, path.suffix.lower() in rules["document_suffixes"] and path.is_file()
    if dated and document and len(kinds) == 1:
        row = _row(rel, "misplaced", inside=inside)
        row.update(kind=kinds[0], target=_document_target(gov, kinds[0], inside, name))
        return row
    if dated and document and kinds:
        return _row(rel, "several_kinds", inside=inside, kinds=", ".join(fl.text(f"kinds.{k}") for k in kinds))
    if dated and document and has(rules["stage_words"]):
        row = _row(rel, "stage_note", inside=inside, kind=fl.text(f"kinds.{rules['stage_kind']}"))
        row.update(kind=rules["stage_kind"], target=_document_target(gov, rules["stage_kind"], inside, name))
        return row
    if not document and (found := cards.named(name)):
        return _row(rel, "card_material", inside=inside, task_id=found[0]["task_id"])
    if dated:
        return _row(rel, "dated_unknown", inside=inside)
    return _row(rel, "root_other" if at_root else "standing_doc", inside=inside)


def _document_target(gov: Path, kind: str, inside: str, name: str) -> str:
    return (fl.governance_dir(gov, kind) / inside / name).relative_to(gov).as_posix()


def _survey(gov: Path, cards: _Cards, rules: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """治理根内每一项的初判。整块保留的(队列、记录、标准位置…)一项到底, 不逐个列。"""
    from tools.aipos_cli.workspace_config import project_paths, stage_archive_root

    paths = project_paths(gov)
    docs, tasks = fl._governance_rel("governance_docs"), fl._governance_rel("tasks_root")
    card_root = fl.standard_card_root()
    deliverables = fl.governance_dir(gov, "deliverable", "x").parent
    standard = {fl.governance_dir(gov, k) for k in (*fl.document_kinds(), "decision")} | {Path(stage_archive_root(gov)), deliverables}
    declared = {p for key in fl.CARD_ROOT_KEYS if (p := Path(paths[key])) and helper.is_within(str(p), str(gov))}

    def bulk(path: Path, code: str, **values: Any) -> dict[str, Any]:
        return {**_row(path.relative_to(gov).as_posix(), code, **values), "bulk": True}

    def walk(directory: Path, inside: str) -> Iterator[dict[str, Any]]:
        for entry in sorted(directory.iterdir()):
            real_dir = entry.is_dir() and not entry.is_symlink()
            if _disposable(entry.name, rules):
                yield _row(entry.relative_to(gov).as_posix(), "regenerable")
            elif entry == deliverables:
                yield from delivered(entry)
            elif not inside and entry.name in rules["product_files"]:
                yield bulk(entry, "product_file")
            elif entry in standard or entry in declared:
                yield bulk(entry, "standard_place")
            elif real_dir and not _DATE.search(entry.name) and not _has_word(entry.name, rules["restricted_words"]) and not (entry / ".git").exists():
                yield from walk(entry, f"{inside}{entry.name}/")
            else:
                yield _by_name(gov, entry, cards, rules, inside=inside)

    def delivered(directory: Path) -> Iterator[dict[str, Any]]:
        for entry in sorted(directory.iterdir()):
            filed = directory == deliverables and entry.is_dir() and cards.known(entry.name)
            yield bulk(entry, "standard_place") if filed else _row(entry.relative_to(gov).as_posix(), "deliverable")

    def stray(directory: Path) -> Iterator[dict[str, Any]]:
        for entry in sorted(directory.iterdir()):
            task_id = cards.known(entry.name) if entry.is_dir() and not entry.is_symlink() else None
            row = _row(entry.relative_to(gov).as_posix(), "misplaced" if task_id else "card_unknown", name=entry.name)
            row.update(kind="report", task_id=task_id, target=f"{card_root}/{entry.name}" if task_id else None)
            yield row

    def drafts(directory: Path) -> Iterator[dict[str, Any]]:
        stems = {p.stem.lower() for p in directory.iterdir() if p.suffix == ".md"}
        companions = {}
        for entry in sorted(directory.iterdir()):
            if entry.suffix == ".md" or entry.is_dir() or entry.name.startswith("."):
                continue
            low = entry.name.lower()
            if any(low[:i] in stems or low[:i] in cards.by_id for i, ch in enumerate(low) if ch in "-._"):
                companions[entry.name] = entry
            else:
                yield _row(entry.relative_to(gov).as_posix(), "draft_other")
        yield bulk(directory, "task_area")
        if companions:
            yield {**bulk(directory, "draft_companion", count=len(companions)), "members": sorted(companions), "size": 0}

    for entry in sorted(gov.iterdir()):
        name = entry.name
        if _disposable(name, rules):
            yield _row(name, "regenerable")
        elif name == docs and entry.is_dir():
            yield from walk(entry, "")
        elif name == tasks and entry.is_dir():
            for child in sorted(entry.iterdir()):
                if child.name == card_root and child not in declared:
                    yield from stray(child)
                elif child == gov / tasks / fl._governance_rel("drafts") and child.is_dir():
                    yield from drafts(child)
                else:
                    yield bulk(child, "task_area")
        elif name == card_root or entry in declared:
            yield bulk(entry, "card_dirs")
        elif entry in standard:
            yield bulk(entry, "standard_place")
        elif name == deliverables.name and entry.is_dir():
            yield from delivered(entry)
        elif name in rules["product_files"]:
            yield bulk(entry, "product_file")
        elif name.startswith("."):
            yield bulk(entry, "session_dir")
        else:
            yield _by_name(gov, entry, cards, rules, at_root=True)


def _measure(path: str, deadline: float) -> tuple[int, int, int] | None:
    """(占用字节, 文件数, 最近修改); 到时限 / 读不出 = None。"""
    size = files = mtime = 0
    stack = [path]
    try:
        while stack:
            if time.monotonic() > deadline:
                return None
            current = stack.pop()
            st = os.lstat(current)
            size += st.st_blocks * 512
            mtime = max(mtime, st.st_mtime_ns)
            if not os.path.isdir(current) or os.path.islink(current):
                files += 1
                continue
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    st = entry.stat(follow_symlinks=False)
                    size += st.st_blocks * 512
                    mtime = max(mtime, st.st_mtime_ns)
                    files += 1
    except OSError:
        return None
    return size, files, mtime


# ---------------------------------------------------------------------------
# 事实: git / 引用 / 子项目
# ---------------------------------------------------------------------------

class _Git:
    """治理仓里每个路径的入库状态(治理根相对)。不在 git 仓 = repo False。"""

    def __init__(self, gov: Path) -> None:
        self.gov, self.repo = gov, sl._git_toplevel(gov) is not None
        self.tracked: list[str] = []
        self.status: list[tuple[str, str]] = []
        self.unpushed: list[str] = []
        self.ignored_dirs: set[str] = set()
        if not self.repo:
            return
        self.tracked = sorted(self._names("ls-files", "-z", "--", "."))
        prefix = self._run("rev-parse", "--show-prefix").decode().strip()
        for entry in self._names("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored=traditional", "--", "."):
            self.status.append((entry[3:][len(prefix):], entry[:2]))
        self.status.sort()
        self.ignored_dirs = {path.rstrip("/") for path, code in self.status if code == "!!" and path.endswith("/")}
        if subprocess.run(["git", "-C", str(gov), "rev-parse", "-q", "--verify", "@{upstream}"], capture_output=True, timeout=60).returncode == 0:
            self.unpushed = sorted({n[len(prefix):] for n in self._names("log", "--format=", "--name-only", "-z", "@{upstream}..HEAD", "--", ".")})

    def _run(self, *args: str, given: bytes | None = None, ok: tuple[int, ...] = (0,)) -> bytes:
        proc = subprocess.run(["git", "--no-optional-locks", "-C", str(self.gov), *args], input=given, capture_output=True, timeout=120)
        if proc.returncode not in ok:
            raise OSError(proc.stderr.decode("utf-8", "replace").strip()[:300])
        return proc.stdout

    def _names(self, *args: str) -> list[str]:
        return [n.decode("utf-8", "surrogateescape") for n in self._run(*args).split(b"\0") if n]

    @staticmethod
    def _under(names: list[str], rel: str) -> list[str]:
        found = [rel] if (i := bisect.bisect_left(names, rel)) < len(names) and names[i] == rel else []
        lo = bisect.bisect_left(names, rel + "/")
        return found + names[lo:bisect.bisect_left(names, rel + "0")]  # "0" = "/" 的下一个字符

    def state(self, rel: str) -> str:
        """tracked(已提交且没改)/ uncommitted / untracked / ignored / mixed / none(空目录或不在 git 仓)。"""
        lo = bisect.bisect_left(self.status, (rel, ""))
        codes = {code for path, code in self.status[lo:bisect.bisect_left(self.status, (rel + "0", ""))] if path.rstrip("/") == rel or path.startswith(rel + "/")}
        if not codes and any(parent in self.ignored_dirs for parent in sl._ancestors(rel)):
            codes = {"!!"}
        if codes - {"??", "!!"}:
            return "uncommitted"
        kinds = [k for k, on in (("tracked", bool(self._under(self.tracked, rel))), ("untracked", "??" in codes), ("ignored", "!!" in codes)) if on]
        return "mixed" if len(kinds) > 1 else kinds[0] if kinds else "none"

    def ignored(self, rels: list[str]) -> set[str]:
        if not self.repo or not rels:
            return set()
        given = "\0".join(rels).encode("utf-8", "surrogateescape") + b"\0"
        return {n.decode("utf-8", "surrogateescape") for n in self._run("check-ignore", "-z", "--stdin", "--no-index", given=given, ok=(0, 1)).split(b"\0") if n}


def _citation_patterns(rows: list[dict[str, Any]], tracked_names: Counter, former: dict[str, list[str]]) -> dict[str, list[dict[str, Any]]]:
    """按什么字样找引用: 名字本身; 名字太普通(不止一处用 / 没有后缀也没有数字)或卡目录 = 带上一级目录名。归位过的连旧名一起找。"""
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        for rel in [row["path"], *former.get(row["path"], [])]:
            parts = rel.split("/")
            broad = row["kind"] == "report" or tracked_names[parts[-1]] > 1 or not re.search(r"[.\d]", parts[-1])
            out.setdefault("/".join(parts[-2:]) if broad else parts[-1], []).append(row)
    return out


def _find_citations(gov: Path, rows: list[dict[str, Any]], git: _Git, deadline: float) -> None:
    """治理仓全部文本里谁提到了这些文件(一次检索; 排除项同临时目录清理)。做不完 = OSError。"""
    top = sl._git_toplevel(gov)
    base = top or gov
    if top:
        argv = ["git", "-C", str(top), "ls-files", "-z", "-c", "-o", "--exclude-standard", "--", ".", *sl.reference_exclude_specs()]
        names = sorted({n for n in subprocess.run(argv, capture_output=True, timeout=120, check=True).stdout.split(b"\0") if n})
    else:
        names = [os.path.relpath(os.path.join(d, f), base).encode() for d, _dirs, files in os.walk(base) for f in files]
    former: dict[str, list[str]] = {}
    for old in moved_paths(gov):
        former.setdefault(_gov_rel(gov, current_path(gov, old)[0]), []).append(old)
    patterns = _citation_patterns(rows, Counter(os.path.basename(n) for n in git.tracked), former)
    if not patterns or not names:
        return
    own = b"" if base == gov else os.fsencode(os.path.relpath(gov.resolve(), base.resolve())) + b"/"
    env = {**os.environ, "LC_ALL": "C"}
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", errors="surrogateescape") as wanted:
        wanted.write("\n".join(sorted(patterns)) + "\n")
        wanted.flush()

        def grep(chunk: list[bytes]) -> bytes:
            argv = [b"grep", b"-F", b"-o", b"-H", b"-I", b"-s", b"--null", b"-f", os.fsencode(wanted.name), b"--", *chunk]
            proc = subprocess.run(argv, cwd=base, env=env, capture_output=True, timeout=max(0.1, deadline - time.monotonic()))
            if proc.returncode > 1 and any(os.path.exists(p) and not os.access(p, os.R_OK) for p in (os.path.join(os.fsencode(base), n) for n in chunk)):
                raise OSError(text("unreadable_files"))
            return proc.stdout

        with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
            try:
                found = list(pool.map(grep, [names[i:i + 1500] for i in range(0, len(names), 1500)]))
            except subprocess.TimeoutExpired as exc:
                raise OSError(sl.text("incomplete.time")) from exc
    seen: set[tuple[bytes, bytes]] = set()
    for line in b"".join(found).split(b"\n"):
        source, sep, word = line.partition(b"\0")
        if not sep or (source, word) in seen:
            continue
        seen.add((source, word))
        cite = sl._shown(os.fsdecode(source[len(own):] if own and source.startswith(own) else source))
        for row in patterns.get(word.decode("utf-8", "surrogateescape"), []):
            if cite != row["path"] and not cite.startswith(row["path"] + "/") and cite not in row["citations"][-1:]:
                row["citations"].append(cite)


class _Subprojects:
    """子项目 = 出卡的顾问实例。文件归谁: 卡的归属 > 路径里写着子项目名 > 卡号前缀多数归谁; 都认不出 = None。"""

    def __init__(self, gov: Path, cards: _Cards) -> None:
        from tools.aipos_cli.machine_zone import card_owner, publish_index, subproject_label

        publishes = publish_index(gov)
        self.owner: dict[str, str] = {}
        votes: dict[str, Counter] = {}
        for tid, found in cards.by_id.items():
            owner = card_owner(gov, found[0]["task_id"], found[0]["fm"], publishes=publishes)["owner"] if len(found) == 1 else None
            if owner:
                self.owner[tid] = str(owner)
                votes.setdefault(tid.split("-")[0], Counter())[str(owner)] += 1
        self.prefix = {p: c.most_common(1)[0][0] for p, c in votes.items() if c.most_common(1)[0][1] * 2 > sum(c.values())}
        labels = {owner: subproject_label(owner) for owner in set(self.owner.values())}
        common = set.intersection(*(set(label.split("-")) for label in labels.values())) if len(labels) > 1 else set()
        self.names = {owner: "-".join(p for p in label.split("-") if p not in common) or label for owner, label in labels.items()}
        self.labels = labels
        self.cards = cards

    def of(self, path: str, task_id: str | None) -> str | None:
        found = [task_id] if task_id else [c["task_id"] for c in self.cards.named(os.path.basename(path))]
        for tid in found:
            if owner := self.owner.get(tid.lower()):
                return owner
        words = set(re.findall(r"[a-z0-9]+", path.lower()))
        named = [owner for owner, name in self.names.items() if name.lower() in words]
        if len(named) == 1:
            return named[0]
        heads = {self.prefix[m.group(0).split("-")[0]] for m in _CARD_LIKE.finditer(path.lower()) if m.group(0).split("-")[0] in self.prefix}
        return heads.pop() if len(heads) == 1 else None

    def pick(self, wanted: list[str]) -> set[str]:
        """--subproject 的写法: 实例名 / 显示名 / 简称。"""
        out = set()
        for value in wanted:
            hits = {o for o in self.names if value.lower() in (o.lower(), self.names[o].lower(), self.labels[o].lower())}
            if not hits:
                raise TidyRefused("subproject_unknown", value=value, names=", ".join(sorted(set(self.names.values()))) or "-")
            out |= hits
        return out


# ---------------------------------------------------------------------------
# 清单
# ---------------------------------------------------------------------------

def assess(governance_root: str | Path, *, subprojects: list[str] | None = None, seconds: float | None = None, now: datetime | None = None,
           work: bool | set[str] = True) -> dict[str, Any]:
    """一个项目的整理清单(只读, 唯一判据)。work = True 连本机工作目录一起; 短键集合 = 只复核这几个工作目录; False = 只看治理根。
    返回 {items, problems, notes, unattributed, scope, seconds}。"""
    from tools.aipos_cli.clock import utc_now

    started = time.monotonic()
    gov = Path(governance_root).expanduser().resolve()
    rules, now = _rules(), now or utc_now()
    budget = float(seconds or rules["preview_seconds"])
    deadline = started + budget
    cards = _Cards(gov)
    owners = _Subprojects(gov, cards)
    wanted = owners.pick(subprojects or [])
    out: dict[str, Any] = {"governance_root": gov, "problems": [], "notes": [], "unattributed": 0, "scope": None}
    if cards.raw["unreadable"]:
        out["problems"].append(sl.text("incomplete.cards", paths=", ".join(cards.raw["unreadable"][:5])))
    rows = list(_survey(gov, cards, rules))
    git = _Git(gov)
    _governance_facts(gov, rows, cards, git, rules, out, now=now, deadline=deadline)
    if work is not False:
        rows += _work_rows(gov, out, now=now, deadline=deadline, keys=None if work is True else work)
    for row in rows:
        row["subproject"] = owners.of(row.get("rel") if row["area"] == "work" else row["path"], row["task_id"]) if not row["bulk"] else None
        _settle(row)
    if wanted:
        out["unattributed"] = sum(r["subproject"] is None and not r["bulk"] for r in rows)
        rows = [r for r in rows if r["subproject"] in wanted]
    if count := sum(r["area"] == "work" and r["size"] is None for r in rows):
        out["notes"].append(text("work_unmeasured", count=count))
    out["names"] = owners.names
    out["items"] = sorted(rows, key=lambda r: (-(r["size"] or 0), r["path"]))
    if not fl._paths(gov).get("adopted_at"):
        out["notes"].append(text("not_adopted"))
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def _governance_facts(gov: Path, rows: list[dict[str, Any]], cards: _Cards, git: _Git, rules: dict[str, Any], out: dict[str, Any], *,
                      now: datetime, deadline: float) -> None:
    judged = [r for r in rows if not r["bulk"]]
    for row in rows:
        if row["bulk"] and row["size"] is None:
            facts = _measure(str(gov / row["path"]), deadline)
            row.update(zip(("size", "files", "mtime"), facts) if facts else ())
    # 自身事实: 与临时目录清理同一个只读扫描(指纹 / 大小 / 在用进程 / 内含 git 仓)
    ancestors = sorted({a for r in judged for a in sl._ancestors(r["path"])})
    keys = {helper.scratch_key(str(gov), r["path"]): r for r in judged}
    scan = helper.scratch_scan({"roots": [{"root": str(gov), "descend": ancestors, "skip": []}], "only_keys": sorted(keys), "seconds": max(1.0, deadline - time.monotonic())})
    root = scan["roots"][0]
    out["root"] = {"root": str(gov), "kinds": [], "forbidden": [], "descend": ancestors, "skip": [], "scan": {k: root[k] for k in ("real", "dev", "ino", "present")}}
    if not scan["complete"]:
        out["problems"].append(root["error"] or sl.text("incomplete.time"))
    seen = {}
    for facts in root["items"]:
        row = seen[facts["rel"]] = keys[helper.scratch_key(str(gov), facts["rel"])]
        row.update({k: facts[k] for k in ("type", "size", "files", "mtime", "fp")})
        row["facts"] = facts
        blocks = [("unreadable", {"error": facts["error"]})] if facts["error"] else []
        blocks += [("not_regular", {})] if facts["type"] in ("symlink", "other") or facts["device"] else []
        blocks += [("foreign_owner", {})] if facts["foreign"] or facts["mount"] else []
        blocks += [("in_use", {"pids": ", ".join(map(str, facts["pids"][:5]))})] if facts["pids"] else []
        blocks += [("in_use_unknown", {})] if not scan["processes_visible"] else []
        blocks += [("has_git", {})] if facts["git"] else []
        row["codes"] += blocks
    settings = {os.path.basename(v) for v in re.findall(r'"((?:[^"\\]|\\.)*)"', (gov / "project.json").read_text(encoding="utf-8"))}
    keep_days = timedelta(days=int(sl.project_scratch(gov)["retention_days"]))
    for row in judged:
        if row["path"] not in seen:
            row["codes"].append(("unfinished", {}))
            continue
        if cards.raw["unreadable"]:
            row["codes"].append(("unfinished", {}))
        name = os.path.basename(row["path"])
        if name in settings:
            row["codes"].append(("project_setting", {}))
        busy = next((c for c in (cards.by_id[row["task_id"].lower()] if row["task_id"] else cards.named(name)) if cards.open(c)), None)
        if busy:
            row["codes"].append(("in_flight", {"task_id": busy["task_id"], "state": busy["state"]}))
        row["git"] = state = git.state(row["path"])
        regenerable = row["codes"][0][0] == "regenerable"
        if state == "uncommitted" or (state == "mixed" and not regenerable):
            row["codes"].append(("uncommitted", {}))
        elif not regenerable:
            row["codes"] += [("untracked", {})] if state == "untracked" else [("ignored_only_copy", {})] if state == "ignored" else []
            row["codes"] += [("unpushed", {})] if git._under(git.unpushed, row["path"]) else []
        if regenerable and now.timestamp() - row["mtime"] / 1e9 < keep_days.total_seconds():
            row["codes"].append(("recent", {"days": keep_days.days}))
        if row["target"] and (count := _relative_links(gov / row["path"])):
            row["codes"].append(("relative_links", {"count": count}))
        if row["kind"] == "report" and row["task_id"] and _reading_changes(gov, row["task_id"]):
            row["codes"].append(("reading_changes", {"task_id": row["task_id"]}))
    cited = [r for r in judged if r["codes"][0][0] != "regenerable" and r["path"] in seen]
    try:
        _find_citations(gov, cited, git, deadline)
        _path_references(gov, [r for r in judged if r not in cited and r["path"] in seen], out["root"], deadline)
    except (OSError, subprocess.SubprocessError) as exc:
        out["problems"].append(sl.text("incomplete.references", error=str(exc)))
        for row in judged:
            row["codes"].append(("unfinished", {}))
    open_queue = _open_queue(gov)
    for row in judged:
        busy = next((c for c in row["citations"] if c.startswith(open_queue)), None)
        if busy:
            row["codes"].append(("cited_in_flight", {"source": busy}))
        elif row["citations"]:
            row["codes"].append(("referenced", {"count": len(row["citations"]), "source": row["citations"][0]}))
    _check_targets(gov, judged, git)


def _relative_links(path: Path) -> int:
    """文档里按自己位置写、现在有效的相对链接数: 换了目录就断, 而内容不许改。"""
    if path.suffix != ".md" or not path.is_file():
        return 0
    links = re.findall(r"\]\((?![a-z]+:|[/#])([^)\s#]+)", path.read_text(encoding="utf-8", errors="replace"))
    return sum((path.parent / link).exists() for link in links)


def _open_queue(gov: Path) -> tuple[str, ...]:
    """未结束的卡面所在目录(治理根相对)。"""
    from tools.aipos_cli.task_loader import QUEUE_STATES, QUEUE_TERMINAL_STATES, queue_root_for

    base = queue_root_for(gov).relative_to(gov).as_posix()
    return tuple(f"{base}/{state}/" for state in QUEUE_STATES if state not in QUEUE_TERMINAL_STATES)


def _reading_changes(gov: Path, task_id: str) -> bool:
    """没有出卡时刻的旧卡, 产品靠「目录在哪边」判断读哪一份(file_layout.follows_standard): 往标准目录放东西会改变它。"""
    standard = gov / fl.standard_card_root()
    return fl._created(gov, task_id) is None and any((root / task_id).is_dir() for _key, root in fl.card_roots(gov) if root != standard)


def _path_references(gov: Path, rows: list[dict[str, Any]], root: dict[str, Any], deadline: float) -> None:
    """可再生的缓存按完整路径查引用(名字太普通, 按名字查没有意义); 与临时目录清理同一检索。"""
    if not rows:
        return
    forms = {str(gov): sl._path_forms(str(gov), root["scan"]["real"], str(Path.home()), sys.platform == "darwin")}
    refs = sl.collect_references(gov, forms, {str(gov): [r["path"] for r in rows]}, {}, ignore_case=False, deadline=deadline)
    for row in rows:
        row["citations"] = sorted(refs.hits.get((str(gov), row["path"]), {}).values())


def _check_targets(gov: Path, rows: list[dict[str, Any]], git: _Git) -> None:
    """新位置能不能放(每项写 row 的 target_* 理由; 点名改了去处后重查一遍)。"""
    from tools.aipos_cli.governance_guardrails import is_code_file, load_guardrail_declarations

    going = [r for r in rows if r["target"]]
    for row in rows:
        row["codes"] = [c for c in row["codes"] if c[0] not in _TARGET_CODES]
        if not row["target"] and all(_CODES[c][1] for c, _v in row["codes"]):
            row["codes"].append(("no_target", {}))
    shared = Counter(r["target"] for r in going)
    ignored = git.ignored([r["target"] + ("/x" if (gov / r["path"]).is_dir() else "") for r in going])
    code = load_guardrail_declarations()
    for row in going:
        source, target = gov / row["path"], gov / row["target"]
        names = [source.name] if source.is_file() else [f for _d, _s, files in os.walk(source) for f in files]
        hidden = row["target"] in ignored or f"{row['target']}/x" in ignored
        if os.path.lexists(target) and not (source.is_file() and target.is_file() and os.path.samefile(source, target)):
            row["codes"].append(("target_exists", {"target": row["target"]}))
        if shared[row["target"]] > 1:
            row["codes"].append(("target_shared", {"target": row["target"]}))
        if git.repo and hidden and row["git"] in ("tracked", "mixed", "uncommitted"):
            row["codes"].append(("target_loses_history", {"target": row["target"]}))
        if git.repo and not hidden and row["git"] == "ignored":
            row["codes"].append(("target_enters_git", {"target": row["target"]}))
        if git.repo and not hidden and any(is_code_file(n, code) for n in names):
            row["codes"].append(("target_code", {"target": row["target"]}))


def _work_rows(gov: Path, out: dict[str, Any], *, now: datetime, deadline: float, keys: set[str] | None) -> list[dict[str, Any]]:
    """本机临时 / 工作目录: 判定全部来自 scratch_lifecycle。先只凭归属与引用判一遍, 只有可能清掉的才遍历。只清不搬: 里面多是构建产物和工作树, 搬了就坏。"""
    from tools.aipos_cli import validation_root as vr

    try:
        scope = out["scope"] = sl.resolve_scope(gov)
        first = sl.owned(gov, scope, now=now, deadline=deadline) if keys is None else []
        kept = [r for r in first if r["verdict"] == sl.KEEP]
        only = {r["key"] for r in first if r["verdict"] != sl.KEEP} if keys is None else keys
        report = sl.assess(gov, now=now, seconds=max(1.0, deadline - time.monotonic()), only_keys=only, scope=scope) if only else {"items": [], "problems": []}
    except (sl.ScratchRefused, vr.ValidationRootError, OSError, ValueError, subprocess.SubprocessError) as exc:
        out["problems"].append(str(exc))
        return []
    out["problems"] += report["problems"]
    judged = {r["key"]: r for r in report["items"]}
    rows = kept + [judged.get(r["key"], r) for r in first if r["verdict"] != sl.KEEP] if keys is None else list(judged.values())
    out_rows = []
    for row in rows:
        done = row["key"] in judged and not report["problems"]
        kind = KEEP if row["verdict"] == sl.KEEP else CLEAN if done and row["verdict"] == sl.CLEARABLE else ASK
        out_rows.append({**row, "area": "work", "task_id": row["owner"].get("task_id"), "size": row["reclaim"] if row["key"] in judged else None, "scratch": row,
                         "bulk": False, "target": None, "inside": "", "citations": [], "git": None, "category": kind, "kind": None,
                         "codes": [(c, v) for _verdict, c, v in row["reasons"]], "open_for": {CLEAN} if done and kind != KEEP else set()})
        if not done and kind != KEEP:
            out_rows[-1].update(reason=text("reasons.unfinished"))
    return out_rows


def _settle(row: dict[str, Any]) -> None:
    """多条理由取最保守的一类: 保持原样 > 需要人判断 > 归位 / 可清; 理由按同一顺序排, 首条即主因。open_for = 点名后允许做的事。"""
    if row["area"] == "work":
        return
    rank = {KEEP: 0, ASK: 1, MOVE: 2, CLEAN: 2}
    row["codes"].sort(key=lambda c: rank[_CODES[c[0]][0]])
    row["category"] = _CODES[row["codes"][0][0]][0]
    row["open_for"] = {action for action, slot in ((MOVE, 1), (CLEAN, 2)) if all(_CODES[c][slot] for c, _v in row["codes"])}


def _main_code(row: dict[str, Any]) -> str:
    return "unfinished" if "reason" in row else row["codes"][0][0]


def reason_text(row: dict[str, Any]) -> str:
    """一句人话。归位项另说依据; 工作目录沿用临时目录清理的说法。"""
    if row["area"] == "work":
        return row.get("reason") or sl.reason_text(row["scratch"])
    codes = [c for c in row["codes"] if c[0] != "no_target"] or row["codes"]
    return "; ".join(text(f"reasons.{code}", **values) for code, values in codes[:1 if row["category"] == KEEP else 2])


# ---------------------------------------------------------------------------
# 预演摘要
# ---------------------------------------------------------------------------

def _key(row: dict[str, Any], gov: Path) -> str:
    return row["key"] if row["area"] == "work" else helper.scratch_key(str(gov), row["path"])


def _digest(row: dict[str, Any]) -> bytes:
    body = json.dumps([row["area"], row["path"], row["target"], row["category"], sorted({c for c, _v in row["codes"]}), row.get("fp"), row.get("keep_files")])
    return hashlib.sha256(body.encode("utf-8", "surrogateescape")).digest()[:_HASH_BYTES]


def _token(gov: Path, action: str, options: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    body = base64.urlsafe_b64encode(b"".join(bytes.fromhex(_key(r, gov)) + _digest(r) for r in rows)).decode("ascii")
    return f"{_TOKEN_PREFIX}.{_token_head(gov, action, options, body)}.{body}"


def _token_head(gov: Path, action: str, options: dict[str, Any], body: str) -> str:
    context = json.dumps([str(gov), helper.host_label(), action, options, body], sort_keys=True)
    return hashlib.sha256(context.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _expected(gov: Path, action: str, options: dict[str, Any], digest: str) -> dict[str, bytes]:
    parts = str(digest or "").strip().split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX or parts[1] != _token_head(gov, action, options, parts[2]):
        raise TidyRefused("digest_mismatch")
    raw, step = base64.urlsafe_b64decode(parts[2]), _KEY_BYTES + _HASH_BYTES
    return {raw[i:i + _KEY_BYTES].hex(): raw[i + _KEY_BYTES:i + step] for i in range(0, len(raw), step)}


def _choose(gov: Path, report: dict[str, Any], action: str, options: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(要做的, 点到但不能做的)。不点名 = 该类全部; 逐个点名的有一项不能动 = 整批拒; 通配点到的不能动项列出来跳过。"""
    if not options["paths"]:
        return [r for r in report["items"] if r["category"] == action], []
    exact: set[str] = set()
    chosen: dict[str, dict[str, Any]] = {}
    for pattern in options["paths"]:
        wanted = _gov_rel(gov, pattern) or str(pattern).rstrip("/")
        hits = [r for r in report["items"] if not r["bulk"] and (r["path"] == wanted or fnmatch.fnmatchcase(r["path"], wanted))]
        if not hits:
            raise TidyRefused("path_not_listed", path=pattern)
        exact |= {r["path"] for r in hits if r["path"] == wanted}
        chosen.update({r["path"]: r for r in hits})
    _retarget(gov, list(chosen.values()), options)
    ready, blocked = [], []
    for row in chosen.values():
        if action in row["open_for"]:
            if action == CLEAN and row["category"] != CLEAN and not options.get("owner_ref"):
                raise TidyRefused("owner_ref_required", path=row["path"])
            ready.append(row)
        elif row["path"] in exact:
            raise TidyRefused("path_protected", path=row["path"], reason=reason_text(row))
        else:
            blocked.append({"path": row["path"], "reason": reason_text(row)})
    return ready, blocked


def _retarget(gov: Path, rows: list[dict[str, Any]], options: dict[str, Any]) -> None:
    """--to: 换成指定用途的位置, 再查一遍新位置能不能放。"""
    rows = [r for r in rows if r["area"] == "governance"]
    if not options.get("to") or not rows:
        return
    for row in rows:
        row["target"] = _target_for(gov, row, options["to"], options.get("task_id"))
    _check_targets(gov, rows, _Git(gov))
    for row in rows:
        _settle(row)


def _target_for(gov: Path, row: dict[str, Any], kind: str, task_id: str | None) -> str:
    """点名时指定用途: 新位置仍由 file_layout 给出。"""
    spec = fl.declaration()["kinds"].get(kind)
    if spec is None or spec["scope"] == "work" or kind in ("report", "decision"):
        raise TidyRefused("kind_unknown", kind=kind, kinds=", ".join(k for k, v in fl.declaration()["kinds"].items() if v["scope"] != "work" and k not in ("report", "decision")))
    base = fl.locate(gov, kind, task_id)
    keep_tree = spec["scope"] == "project" and not spec.get("per_card")
    return (base / (row["inside"] if keep_tree else "") / os.path.basename(row["path"])).resolve().relative_to(gov).as_posix()


def _full(gov: Path, options: dict[str, Any], now: datetime | None, *, work: bool | set[str]) -> dict[str, Any]:
    """归位 / 清理的预演与复核要查完整, 时限同临时目录清单(清单本身求快, 用 preview_seconds)。"""
    return assess(gov, subprojects=options["subprojects"], now=now, work=work, seconds=float(sl.declaration()["defaults"]["list_seconds"]))


def plan(governance_root: str | Path, action: str, *, options: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """归位 / 清理的预演(零写入): {report, items, more, digest, pending: 上次没落账的文件数}。"""
    gov = Path(governance_root).expanduser().resolve()
    report = _full(gov, options, now, work=action == CLEAN)
    chosen, blocked = _choose(gov, report, action, options)
    limit = int(sl.declaration()["defaults"]["max_confirm_items"])
    pending = _unlanded(gov) if action == MOVE else []
    return {"report": report, "items": chosen[:limit], "more": max(0, len(chosen) - limit), "pending": len(pending), "skipped": blocked,
            "digest": _token(gov, action, options, chosen[:limit]) if chosen or pending else None}


def _recheck(gov: Path, report: dict[str, Any], options: dict[str, Any], action: str, expected: dict[str, bytes]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """确认时逐项重判: (照做的, 有变化而跳过的)。"""
    rows = {_key(r, gov): r for r in report["items"] if not r["bulk"]}
    _retarget(gov, [rows[k] for k in expected if k in rows], options)
    items, skipped = [], []
    for key, want in expected.items():
        row = rows.get(key)
        if row is None or _digest(row) != want or action not in row["open_for"]:
            why = text("results.gone") if row is None else text("results.changed", reason=reason_text(row))
            skipped.append({"path": row["path"] if row else f"#{key}", "target": row["target"] if row else None, "size": (row or {}).get("size") or 0,
                            "reason": why, "result": "skipped", "bytes": 0})
        else:
            items.append(row)
    return items, skipped


# ---------------------------------------------------------------------------
# 归位与退回
# ---------------------------------------------------------------------------

class _MoveRecord(sl._RunRecord):
    """一次归位 / 退回的记录: 意图先写, 每移一项刷新结果。旧路径 → 新位置由这些记录重放得出。"""

    prefix, kind, record_type = "file_tidy", RECORD_KIND, "FILE_TIDY"

    def _planned(self, row: dict[str, Any]) -> dict[str, Any]:
        return {k: row.get(k) for k in ("path", "target", "size", "reason", "git")}

    def add(self, row: dict[str, Any], outcome: dict[str, Any]) -> None:
        self.results.append({**self._planned(row), "bytes": 0, **outcome})
        self._flush("running", None)


def _move_one(gov: Path, item: dict[str, Any]) -> dict[str, Any]:
    """移动一项: 目标已有同名绝不覆盖(文件用硬链接占位, 目录先查再改名); 前后各算一次内容摘要。"""
    source, target = gov / item["path"], gov / item["target"]
    try:
        before = helper.deliverable_digest(str(source))
        if not before["ok"]:
            return {"result": "skipped", "reason": str(before["problem"])}
        if item.get("sha256") and before["sha256"] != item["sha256"]:
            return {"result": "skipped", "reason": text("results.content_changed")}
        target.parent.mkdir(parents=True, exist_ok=True)
        if not helper.is_within(str(target.parent.resolve()), str(gov)):
            return {"result": "skipped", "reason": text("reasons.target_exists", target=item["target"])}
        if before["kind"] == "file":
            if not (target.is_file() and os.path.samefile(source, target)):
                os.link(source, target, follow_symlinks=False)
            source.unlink()
        elif os.path.lexists(target):
            raise FileExistsError(str(target))
        else:
            os.rename(source, target)
        after = helper.deliverable_digest(str(target))
    except FileExistsError:
        return {"result": "skipped", "reason": text("reasons.target_exists", target=item["target"])}
    except OSError as exc:
        return {"result": "failed", "reason": f"{type(exc).__name__}: {exc}"}
    if after["sha256"] != before["sha256"]:
        return {"result": "moved", "reason": text("results.content_changed"), "sha256": after["sha256"]}
    return {"result": "moved", "sha256": after["sha256"]}


def _run_moves(gov: Path, items: list[dict[str, Any]], skipped: list[dict[str, Any]], *, digest: str, actor: str, undo_of: str | None = None) -> dict[str, Any]:
    record = _MoveRecord(gov, helper.host_label(), actor=actor, digest=digest, owner_ref="", trigger="undo" if undo_of else "move", key=None,
                         planned=items, skipped=skipped, undo_of=undo_of or "-")
    out = {"host": helper.host_label(), "run_id": record.run_id, "results": record.results, "records": record.paths, "done": True, "error": None}
    try:
        for item in items:
            record.add(item, _move_one(gov, item))
        record.finish(None)
    except sl._RecordFailed as exc:
        out.update(done=False, error=sl.text("record_failed", error=str(exc)))
    return out


def move(governance_root: str | Path, *, digest: str, actor: str, options: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """按预演摘要归位: 逐项重判, 有变化的跳过。摘要不符 = TidyRefused(什么都没动)。"""
    gov = Path(governance_root).expanduser().resolve()
    expected = _expected(gov, MOVE, options, digest)
    items, skipped = _recheck(gov, _full(gov, options, now, work=False), options, MOVE, expected) if expected else ([], [])
    done = _run_moves(gov, [{**r, "reason": reason_text(r)} for r in items], skipped, digest=digest, actor=actor) if expected else \
        {"host": helper.host_label(), "run_id": None, "results": [], "records": [], "done": True, "error": None}
    return {**done, "landing_paths": sorted({*done["records"], *_unlanded(gov)})}


def _unlanded(gov: Path) -> list[str]:
    """归位过但治理仓还没记下的路径: 旧路径仍在索引里而盘上已没有 → 旧路径 + 新位置; 加上没入库的归位记录。中断或落账失败后由下次补上。"""
    from tools.aipos_cli.record_writer import record_dir

    git = _Git(gov)
    if not git.repo:
        return []
    out: set[str] = set()
    for old, (new, _run) in moved_paths(gov).items():
        gone = [n for n in git._under(git.tracked, old) if not os.path.lexists(gov / n)]
        out |= set(gone) | {new + n[len(old):] for n in gone if os.path.lexists(gov / (new + n[len(old):]))}
    base = record_dir(gov, RECORD_KIND).relative_to(gov).as_posix()
    lo = bisect.bisect_left(git.status, (base + "/", ""))
    return sorted(out | {path for path, code in git.status[lo:bisect.bisect_left(git.status, (base + "0", ""))] if code != "!!"})


def plan_undo(governance_root: str | Path, run_id: str) -> dict[str, Any]:
    """退回一次归位的预演: 该次移过、现在仍在新位置、旧位置空着的项。"""
    gov = Path(governance_root).expanduser().resolve()
    run = next((r for r in _run_records(gov) if r[0] == run_id), None)
    if run is None:
        raise TidyRefused("run_unknown", run_id=run_id, runs=", ".join(r[0] for r in _run_records(gov)[-5:]) or "-")
    shas = {i["path"]: i.get("sha256") for i in map(json.loads, run[2].get("items") or [])}
    table = moved_paths(gov)
    items, skipped = [], []
    for item in _moved_items(gov, run[1], run[2]):
        row = {"path": item["target"], "target": item["path"], "size": item.get("size") or 0, "git": item.get("git"), "sha256": shas.get(item["path"]),
               "area": "governance", "category": MOVE, "codes": [], "reason": text("undo_reason", run_id=run_id)}
        now = helper.deliverable_digest(str(gov / row["path"])) if os.path.lexists(gov / row["path"]) else {"ok": False, "sha256": None}
        why = (text("results.gone") if table.get(item["path"]) is None or not now["ok"] else
               text("reasons.target_exists", target=row["target"]) if os.path.lexists(gov / row["target"]) else
               text("results.content_changed") if row["sha256"] and now["sha256"] != row["sha256"] else None)
        row["fp"] = now["sha256"]
        (skipped if why else items).append({**row, "reason": why, "result": "skipped", "bytes": 0} if why else row)
    limit = int(sl.declaration()["defaults"]["max_confirm_items"])
    return {"items": items[:limit], "skipped": skipped, "more": max(0, len(items) - limit), "digest": _token(gov, "undo", {"run": run_id}, items[:limit]) if items else None}


def undo(governance_root: str | Path, run_id: str, *, digest: str, actor: str) -> dict[str, Any]:
    gov = Path(governance_root).expanduser().resolve()
    expected = _expected(gov, "undo", {"run": run_id}, digest)
    now = plan_undo(gov, run_id)
    items = [r for r in now["items"] if expected.get(_key(r, gov)) == _digest(r)]
    done = _run_moves(gov, items, [{k: r[k] for k in ("path", "target", "size", "reason", "result", "bytes")} for r in now["skipped"]],
                      digest=digest, actor=actor, undo_of=run_id)
    return {**done, "landing_paths": sorted({*done["records"], *_unlanded(gov)})}


# ---------------------------------------------------------------------------
# 清理(删除只走 scratch_lifecycle.execute)
# ---------------------------------------------------------------------------

def clean(governance_root: str | Path, *, digest: str, actor: str, options: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    gov = Path(governance_root).expanduser().resolve()
    expected = _expected(gov, CLEAN, options, digest)
    report = _full(gov, options, now, work=set(expected))
    items, skipped = _recheck(gov, report, options, CLEAN, expected)
    index = _Git(gov).tracked
    tracked = [n for r in items if r["area"] == "governance" for n in _Git._under(index, r["path"])]
    ready = [r["scratch"] if r["area"] == "work" else
             {**r["facts"], "root": str(gov), "path": str(gov / r["path"]), "keep_files": [], "reason": reason_text(r)} for r in items]
    scope = report["scope"] or {"governance_root": gov, "host": helper.host_label(), "local": True, "alias": None, "fingerprint": None, "roots": [], "runs": {}}
    scope = {**scope, "roots": [*scope["roots"], report["root"]]}
    done = sl.execute(gov, digest=digest, actor=actor, owner_ref=options.get("owner_ref"), prepared={"report": {"host": scope["host"], "scope": scope}, "items": ready})
    done["results"] += skipped
    return {**done, "landing_paths": sorted({*done["records"], *(n for n in tracked if not os.path.lexists(gov / n))})}


# ---------------------------------------------------------------------------
# 给人看
# ---------------------------------------------------------------------------

def totals(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    out = {c: {"count": 0, "size": 0, "unmeasured": 0} for c in CATEGORIES}
    for row in items:
        slot = out[row["category"]]
        slot["count"] += 1
        slot["size"] += row["size"] or 0
        slot["unmeasured"] += row["size"] is None
    return out


def item_view(row: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    return {**{k: row.get(k) for k in ("area", "path", "category", "target", "kind", "task_id", "size", "files", "git")}, "modified_at": sl._day(row["mtime"]),
            "subproject": names.get(row["subproject"] or "", row["subproject"]), "reason": reason_text(row), "reason_codes": [c for c, _v in row["codes"]],
            "cited_by": row["citations"][:20], "can": sorted(row["open_for"]), "members": row.get("members") or []}


def _item_lines(row: dict[str, Any], *, reason: bool = True) -> list[str]:
    size = text("size_unknown") if row["size"] is None else sl.size_text(row["size"])
    line = "  " + text("item_line", path=row["path"], size=size, modified=sl._day(row["mtime"]))
    line += text("item_target", target=row["target"]) if row["target"] else ""
    return [line] + (["      " + reason_text(row)] if reason else [])


def render_list(report: dict[str, Any], *, base: str, picked: str, full: bool) -> list[str]:
    """先一屏结论, 再按类、按主因分组列明细, 组内大的在前。"""
    count = totals(report["items"])
    lines = [text("list_title", root=report["governance_root"], seconds=report["seconds"])]
    for name in CATEGORIES:
        unmeasured = text("unmeasured", count=count[name]["unmeasured"]) if count[name]["unmeasured"] else ""
        lines.append("  " + text(f"summary.{name}", count=count[name]["count"], size=sl.size_text(count[name]["size"])) + unmeasured)
    lines += [text("problem", why=p) for p in report["problems"]]
    lines += [text("unattributed", count=report["unattributed"])] if report["unattributed"] else []
    lines += [text("note", note=n) for n in report["notes"]]
    lines += [text(f"next_{a}", command=base.format(a) + picked) for a in (MOVE, CLEAN) if count[a]["count"]]
    shown = None if full else 8
    for name in CATEGORIES:
        rows = [r for r in report["items"] if r["category"] == name]
        if rows:
            lines += ["", text(f"group.{name}")]
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(text(f"work_{name}") if row["area"] == "work" and "reason" not in row else text(f"groups.{_main_code(row)}"), []).append(row)
        for label, members in sorted(groups.items(), key=lambda g: -sum(r["size"] or 0 for r in g[1])):
            lines.append(text("group_line", label=label, count=len(members), size=sl.size_text(sum(r["size"] or 0 for r in members))))
            for row in members[:shown]:
                lines += ["  " + ln for ln in _item_lines(row)]
            if shown and len(members) > shown:
                lines.append("    " + text("group_more", count=len(members) - shown))
    return lines


def render_plan(outcome: dict[str, Any], action: str, *, command: str) -> list[str]:
    items = outcome["items"]
    lines = [text("problem", why=p) for p in (outcome.get("report") or {}).get("problems", [])]
    if outcome.get("pending"):
        lines.append(text("plan_pending", count=outcome["pending"]))
    if not items and not outcome["digest"]:
        lines += [text(f"plan_empty_{action}")]
    if items:
        lines.append(text(f"plan_{action}", count=len(items), size=sl.size_text(sum(r["size"] or 0 for r in items))))
        for row in items:
            lines += _item_lines({"mtime": 0, **row}, reason=action != "undo")
    lines += ["  " + text("result_line", path=r["path"], result=text("outcomes.skipped"), reason=r["reason"]) for r in outcome.get("skipped", [])]
    if outcome["more"]:
        lines.append(sl.text("plan_more", count=outcome["more"]))
    return lines + ([text("plan_confirm", command=f"{command} --confirm {outcome['digest']}")] if outcome["digest"] else [])


def render_results(outcome: dict[str, Any], action: str, *, command: str) -> list[str]:
    results = outcome["results"]
    good = [r for r in results if r["result"] in ("moved", "deleted", "kept_files")]
    lines = [text(f"done_{action}", count=len(good), rest=len(results) - len(good))]
    for row in results:
        path = f"{row['path']} → {row['target']}" if row.get("target") else row["path"]
        word = text(f"outcomes.{row['result']}") if row["result"] in ("moved", "skipped", "failed") else sl.text(f"outcomes.{row['result']}")
        lines.append("  " + text("result_line", path=path, result=word, reason=row["reason"]))
    if action == MOVE and good:
        lines.append(text("undo_hint", command=f"{command} --run {outcome['run_id']}"))
    return lines + ([text("stopped", error=outcome["error"])] if outcome["error"] else [])


def run_tidy_cli(args: Any, target: dict[str, Any]) -> int:
    """`lybra project tidy list|move|clean|undo`。target = 目标项目解析结果。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError
    from tools.aipos_cli.verb_contract import declared_exit_codes
    from tools.schema_loader import SchemaLoadError

    codes = declared_exit_codes(VERB)
    gov = Path(target["project_root"]).expanduser().resolve()
    base = f"lybra project tidy {{}} --workspace-root {shlex.quote(str(gov))}"
    picked = "".join(f" --subproject {shlex.quote(s)}" for s in getattr(args, "subproject", None) or [])
    action = args.tidy_command
    try:
        if action == "list":
            report = assess(gov, subprojects=args.subproject, seconds=args.seconds)
            if args.json:
                print(json.dumps({"governance_root": str(gov), "seconds": report["seconds"], "complete": not report["problems"], "problems": report["problems"],
                                  "notes": report["notes"], "unattributed": report["unattributed"], "totals": totals(report["items"]),
                                  "items": [item_view(r, report["names"]) for r in report["items"]]}, ensure_ascii=False, indent=2))
            else:
                print("\n".join(render_list(report, base=base, picked=picked, full=args.full)))
            return codes["incomplete"] if report["problems"] else codes["ok"]
        options: dict[str, Any] = {"subprojects": getattr(args, "subproject", None) or [], "paths": getattr(args, "path", None) or [],
                                   "to": getattr(args, "to", None), "task_id": getattr(args, "task_id", None), "owner_ref": sl._owner_basis(getattr(args, "owner_ref", None))}
        if options["to"] and not options["paths"]:
            raise TidyRefused("to_needs_path")
        command = base.format(action) + picked + "".join(f" --path {shlex.quote(p)}" for p in options["paths"])
        command += "".join(f" --{k.replace('_', '-')} {shlex.quote(options[k])}" for k in ("to", "task_id", "owner_ref") if options[k])
        command += f" --run {args.run}" if action == "undo" else ""
        if args.confirm is None:
            outcome = plan_undo(gov, args.run) if action == "undo" else plan(gov, action, options=options)
            problems = (outcome.get("report") or {}).get("problems") or []
            if args.json:
                view = {k: outcome.get(k) for k in ("more", "pending", "digest")}
                print(json.dumps({**view, "problems": problems, "items": [{"path": r["path"], "target": r["target"], "size": r["size"]} for r in outcome["items"]]},
                                 ensure_ascii=False, indent=2))
            else:
                print("\n".join(render_plan(outcome, action, command=command)))
            return codes["incomplete"] if problems else codes["ok"]
        outcome = undo(gov, args.run, digest=args.confirm, actor=args.actor) if action == "undo" else \
            {MOVE: move, CLEAN: clean}[action](gov, digest=args.confirm, actor=args.actor, options=options)
    except (TidyRefused, sl.ScratchRefused, sl._RecordFailed, SchemaLoadError, FrontmatterReadError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(text("refused", error=str(exc)), file=sys.stderr)
        return codes["refused"]
    from tools.aipos_cli.board_adapter import land_after_write, landing_view

    landing = land_after_write(gov, outcome["landing_paths"], actor=args.actor, command=f"project_tidy_{action}", host=outcome["host"], count=len(outcome["results"]))
    if args.json:
        print(json.dumps({**outcome, "landing": landing_view(landing)}, ensure_ascii=False, indent=2))
    else:
        print("\n".join(render_results(outcome, action, command=base.format("undo"))))
        if landing:
            print(landing["line"], file=sys.stdout if landing.get("landed") else sys.stderr)
    if not outcome["done"]:
        return codes["incomplete"]
    return codes["ok"] if landing is None or landing.get("landed") else int(landing.get("exit_code") or codes["landing_failed"])


from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
