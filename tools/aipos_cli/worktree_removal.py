"""AIPOS-F347 — 删一棵卡工作树: 先看清 Git 不跟踪的东西, 再整棵移出、复核、注销、最后才删内容。

判定(look): 树里除受控文件外, 每个文件都要按缓存认法(config.schema scratch.content + 项目补充, 解释器 validation_root_helper.ContentRules)认得出
可再生; 有一个认不出, 整棵保留。只看名字、位置、类型, 不跟符号链接。
删除(remove_tree): 同一文件系统内改名移进 <工作树根>/.lybra-removing/ → 在新位置再判一次 → 记下看见的每个文件 → 注销登记 → 只删记下的那些。
移不走 / 复核不过 / 注销失败 = 原样放回。任何一步被杀, 树要么在原位完好, 要么整棵在移出处, 由 held_items 接着走完; 移出后新写进来的文件不在清单上, 不删。
本模块不碰分支; `git worktree remove` 只在 worktree_cleanup.remove_worktree 一处调用。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

from tools.aipos_cli import validation_root_helper as helper

HOLD_DIR = ".lybra-removing"
_ORIGIN, _SEAL, _TREE = "origin.json", "sealed.json", "tree"
_ROWS_SHOWN = 20
#: 这些原因 = 连有什么都没看全, 不能凭清单确认删除
_UNSEEN = ("unreadable", "mount", "foreign")
_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


class Undecided(ValueError):
    """时限内没看完: 不动这棵树。"""


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------

def content_rules(governance_root: Path) -> helper.ContentRules:
    from tools.aipos_cli.scratch_lifecycle import content_spec, project_scratch

    return helper.ContentRules(content_spec(project_scratch(governance_root)))


def _stem(name: str) -> str:
    """名字里第一个点或 $ 之前的部分(编译产物 A$1.class 来自 A)。"""
    return helper._stem(name).split("$", 1)[0]


class _TreeWalk(helper._ScratchWalk):
    """工作树的只读遍历: 每个文件记下为什么要留(why; None = 受控文件或可再生缓存)。"""

    def __init__(self, deadline: float, rules: helper.ContentRules, tracked: dict[str, tuple[str, str, str]], is_log: Any) -> None:
        super().__init__(deadline, keep_tree=True, rules=rules)
        self.tracked, self.is_log = tracked, is_log
        self.folders = {"/".join(parts[:i]) for parts in (rel.split("/") for rel in tracked) for i in range(1, len(parts))}
        self.names = {rel.rsplit("/", 1)[-1] for rel in tracked}
        self.own = {_stem(part) for rel in tracked for part in rel.split("/")} - {""}
        self.logs: list[str] = []
        self.unsure: list[tuple[str, dict[str, Any]]] = []

    def _folder(self, parent_fd: int, name: str, dev: int, rel: str, place: Any, st: os.stat_result) -> dict[str, Any] | None:
        try:
            node = super()._folder(parent_fd, name, dev, rel, place, st)
        except PermissionError:
            return {"kind": stat.S_IFMT(st.st_mode), "dev": st.st_dev, "ino": st.st_ino, "size": 0, "mtime_ns": st.st_mtime_ns, "children": None,
                    "why": "unreadable"}
        if st.st_uid != self.uid:
            node["why"] = "foreign"  # 别人的目录: 里面的东西本用户删不动
        return node

    def _odd(self, name: str, cache: dict[str, Any]) -> bool:
        """缓存里名字像证据、签名材料、安装包或源码的: 由同名受控文件生成的不算。"""
        kind = self.rules.named(name)
        if kind is None or (kind == "source" and cache["rule"].get("code")):
            return False
        return cache["packages"] is not None or _stem(name) not in self.own

    def _enter(self, fd: int, name: str, rel: str, names: frozenset[str], place: Any) -> Any:
        repo = rel if self.git and self.git[-1] == rel else place.repo
        if place.cache is not None or repo:
            forced = place.forced or (name if place.cache is not None and self._odd(name, place.cache) else None)
            return helper._Place(forced, place.cache, repo, True)
        sealed = place.sealed or (bool(rel) and rel not in self.folders and self.rules.named(name) not in (None, "source"))
        found = self.rules.cache_at(fd, name, names, place.around) if rel and not sealed else None
        if found is None:
            return helper._Place(None, None, repo, sealed, names)
        cache = {"rel": rel, "rule": found[0], "marks": found[1], "repo": repo, "packages": _packages(fd, name, found[0].get("listed_in"))}
        return helper._Place(None, cache, repo, True)

    def _classify(self, st: os.stat_result, rel: str, name: str, place: Any, blocks: int) -> dict[str, Any]:
        if rel == ".git":
            return {"why": None}
        known = self.tracked.get(rel)
        if known is not None:
            if known[0] == "H":
                return {"why": None}
            return self._later(rel, {"why": "unchecked"})  # 被标成「不查改动」的受控文件: git status 不报, 自己比
        if place.repo:
            return {"why": "git"}
        regular, link = stat.S_ISREG(st.st_mode), stat.S_ISLNK(st.st_mode)
        if regular and self.is_log(rel):
            self.logs.append(rel)
            return {"why": None}
        cache = place.cache
        if cache is not None:
            inner = rel[len(cache["rel"]) + 1:]
            if (regular or (link and cache["rule"].get("links"))) and cache["rule"]["holds_re"].fullmatch(inner):
                odd = place.forced or self._odd(name, cache)
                if cache["packages"] is None:
                    if not odd:
                        return {"why": None}
                elif _from_package(inner, cache["packages"][1]) and (not odd or st.st_mtime_ns <= cache["packages"][0]):
                    return {"why": None}
            if regular and st.st_size and name in self.names:
                return self._later(rel, {"why": "unknown"})  # 构建时原样拷进来的受控文件?
        return {"why": "link" if link else "unknown"}

    def _later(self, rel: str, marks: dict[str, Any]) -> dict[str, Any]:
        self.unsure.append((rel, marks))
        return marks


def _packages(fd: int, name: str, listing: str | None) -> tuple[int, frozenset[str]] | None:
    """依赖目录自己的安装清单(规则 listed_in): (清单写成的时刻, 装了哪些包)。规则没声明 / 清单里一个包都没列 = None(按一般缓存认)。"""
    if not listing:
        return None
    with open(os.open(listing, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd), "rb") as handle:
        at = os.fstat(handle.fileno()).st_mtime_ns
        try:
            listed = json.loads(handle.read()).get("packages")
        except (ValueError, AttributeError):
            return None
    found = frozenset(key[len(name) + 1:] for key in listed if key.startswith(name + "/")) if isinstance(listed, dict) else frozenset()
    return (at, found) if found else None


def _from_package(inner: str, packages: frozenset[str]) -> bool:
    """在清单列出的某个包里, 或在工具自己的点开头位置(.bin、.cache……)。"""
    parts = inner.split("/")
    return parts[0].startswith(".") or any("/".join(parts[:i]) in packages for i in range(1, len(parts)))


def _tracked(tree: Path, admin: Path, *, half_built: bool, left: Any) -> dict[str, tuple[str, str, str]]:
    """受控文件: 相对路径 → (H = git status 会查改动, 否则是别的标记; 模式; 对象)。没建完的树没有索引, 按它要检出的提交列。"""
    where = (f"--git-dir={admin}", f"--work-tree={tree}")
    out: dict[str, tuple[str, str, str]] = {}
    if half_built:
        for line in helper._git_run(*where, "ls-tree", "-r", "-z", "--full-tree", "HEAD", timeout=left()).stdout.split(b"\0")[:-1]:
            meta, _tab, name = line.partition(b"\t")
            mode, _kind, sha = meta.decode("ascii").split()
            out[os.fsdecode(name)] = ("H", mode, sha)
        return out
    for line in helper._git_run("-C", str(tree), *where, "ls-files", "-v", "-s", "-z", "--full-name", timeout=left()).stdout.split(b"\0")[:-1]:
        meta, _tab, name = line.partition(b"\t")
        tag, mode, sha, _stage = meta.decode("ascii").split()
        out[os.fsdecode(name)] = (tag, mode, sha)
    return out


def look(worktree: Path, *, rules: helper.ContentRules, decl: dict[str, Any], deadline: float, half_built: bool = False) -> dict[str, Any]:
    """看一棵树(原位或移出处, 只读): {action: dirty | evidence | log_only | remove, uncommitted, logs, content, node, seconds}。
    读不出 = ValueError / OSError, 时限内没看完 = Undecided。"""
    from tools.aipos_cli.worktree_cleanup import _admin_dir, is_product_log, product_log_patterns, remaining_product_logs, uncommitted_count

    started = time.monotonic()

    def left() -> float:
        rest = deadline - time.monotonic()
        if rest <= 0:
            raise helper.ScratchTimeUp()
        return rest

    admin = _admin_dir(worktree)
    if admin is None or not admin.is_dir():
        raise ValueError(f"{worktree}/.git: not a linked work tree")
    out: dict[str, Any] = {"action": "remove", "uncommitted": 0, "logs": [], "content": None, "node": None, "seconds": 0.0}
    try:
        if not half_built:
            out["uncommitted"] = uncommitted_count(worktree, admin=admin)
            if out["uncommitted"] and not remaining_product_logs(worktree, decl, admin=admin):
                return {**out, "action": "dirty"}
        real = os.path.realpath(worktree.parent)
        parent = helper.open_dir_chain(real)
        try:
            patterns = product_log_patterns(decl)
            walk = _TreeWalk(deadline, rules, _tracked(worktree, admin, half_built=half_built, left=left), lambda rel: is_product_log(rel, patterns))
            dev = os.fstat(parent).st_dev
            helper._read_ahead(f"{real}/{worktree.name}", dev, deadline)
            node = walk.walk(parent, worktree.name, dev)
        finally:
            os.close(parent)
        if node is None or not stat.S_ISDIR(node["kind"]) or node["children"] is None:
            raise ValueError(f"{worktree}: not a readable directory on this file system")
        _settle(walk, node, worktree, left)
    except helper.ScratchTimeUp as exc:
        raise Undecided(str(worktree)) from exc
    except (helper.ScratchChanged, RecursionError) as exc:
        raise ValueError(f"{type(exc).__name__}: {exc}") from exc
    for mount in helper._mount_points():
        if mount != f"{real}/{worktree.name}" and helper.is_within(mount, f"{real}/{worktree.name}"):
            _node_at(node, os.path.relpath(mount, f"{real}/{worktree.name}"))["why"] = "mount"
    out.update(node=node, logs=sorted(walk.logs), content=listing(node), seconds=time.monotonic() - started)
    out["action"] = "evidence" if out["content"]["rows"] else "log_only" if walk.logs else "remove"
    return out


def _settle(walk: _TreeWalk, node: dict[str, Any], worktree: Path, left: Any) -> None:
    """名字对得上受控文件的, 逐字节比过才算同一份。"""
    by_name: dict[str, set[tuple[str, str]]] = {}
    for rel, (_tag, mode, sha) in walk.tracked.items() if walk.unsure else ():
        by_name.setdefault(rel.rsplit("/", 1)[-1], set()).add((mode, sha))
    for rel, _marks in walk.unsure:
        known = walk.tracked.get(rel)
        found = _node_at(node, rel)
        wanted = [known[1:]] if known is not None else by_name.get(rel.rsplit("/", 1)[-1], ())
        if any(helper._same_blob(str(worktree / rel), found, mode, sha, left) for mode, sha in wanted):
            found["why"] = None


def _node_at(node: dict[str, Any], rel: str) -> dict[str, Any]:
    for part in rel.split("/"):
        node = (node["children"] or {}).get(part, node)
    return node


def _kept(node: dict[str, Any], rel: str) -> dict[str, Any] | None:
    """这一处要留下的东西(没有 = None): whole = 其下全都要留。"""
    folder = stat.S_ISDIR(node["kind"])
    if node["children"] is None:
        why = node.get("why", "mount" if folder else "unknown")
        return None if why is None else {"path": rel, "folder": folder, "files": 0 if folder else 1, "bytes": node["size"], "why": why, "whole": True,
                                         "inner": [], "seen": [(rel, node["size"], node["mtime_ns"], node["ino"], why)]}
    inner = [k for name, child in node["children"].items() if (k := _kept(child, f"{rel}/{name}" if rel else name))]
    if not inner and not node.get("why"):
        return None
    whys = {k["why"] for k in inner}
    return {"path": rel, "folder": True, "files": sum(k["files"] for k in inner), "bytes": sum(k["bytes"] for k in inner),
            "why": node.get("why") or (whys.pop() if len(whys) == 1 else "unknown"), "inner": inner,
            "whole": bool(rel) and (bool(node.get("why")) or (len(inner) == len(node["children"]) and all(k["whole"] for k in inner))),
            "seen": [*(s for k in inner for s in k["seen"]), *([(rel, 0, 0, node["ino"], node["why"])] if node.get("why") else [])]}


def listing(node: dict[str, Any]) -> dict[str, Any]:
    """要留下的东西的清单: {files, bytes, rows: [{path, folder, files, bytes, why}], more: 没列出的条数, digest: 凭它确认不要这些文件; None = 没看全, 不能凭清单确认}。
    不多时逐个文件列; 多了, 整个都要留的目录只列目录。"""
    top = _kept(node, "")
    if top is None:
        return {"files": 0, "bytes": 0, "rows": [], "more": 0, "digest": None}
    rows, level = [], top["inner"]
    if top["whole"] or not level:
        rows = [top]
    while level:  # 先到「整个都要留」的目录为止
        rows += [k for k in level if k["whole"]]
        level = [i for k in level if not k["whole"] for i in k["inner"]]
    while True:  # 放得下就再展开一层
        open_ups = [k for k in rows if k["inner"] and len(rows) - 1 + len(k["inner"]) <= _ROWS_SHOWN]
        if not open_ups:
            break
        pick = max(open_ups, key=lambda k: k["files"])
        rows.remove(pick)
        rows += pick["inner"]
    rows.sort(key=lambda k: (-k["bytes"], k["path"]))
    digest = hashlib.sha256("\n".join(sorted("\0".join(map(str, s)) for s in top["seen"])).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    shown = [{k: r[k] for k in ("path", "folder", "files", "bytes", "why")} for r in rows[:_ROWS_SHOWN]]
    return {"files": top["files"], "bytes": top["bytes"], "rows": shown, "more": len(rows) - len(shown),
            "digest": None if any(s[4] in _UNSEEN for s in top["seen"]) else digest}


# ---------------------------------------------------------------------------
# 移出、复核、注销、删除
# ---------------------------------------------------------------------------

def _identity(rel: str, node: dict[str, Any]) -> str:
    return hashlib.sha256(f"{rel}\0{node['kind']}\0{node['ino']}\0{node['size']}\0{node['mtime_ns']}".encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _files(node: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {rel: n for rel, n in helper._flat(node).items() if not n.get("gone")}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    partial = path.with_name(path.name + ".partial")
    with open(partial, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(partial, path)


@contextlib.contextmanager
def _held_lock(entry: Path) -> Iterator[None]:
    """一处移出的树同一时刻只由一个进程处理(FileLockBusy = 别的进程正在处理)。"""
    from tools.aipos_cli.workspace_config import exclusive_flock

    fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        with exclusive_flock(SimpleNamespace(fileno=lambda: fd, name=str(entry)), wait=False):
            yield
    finally:
        os.close(fd)


def _discard_entry(entry: Path) -> None:
    """收掉一处已经没有树的移出目录(只删产品自己写的两个文件与空目录)。"""
    for name in (_SEAL, _ORIGIN, _SEAL + ".partial", _ORIGIN + ".partial"):
        (entry / name).unlink(missing_ok=True)
    entry.rmdir()
    with contextlib.suppress(OSError):
        entry.parent.rmdir()  # 还有别的移出目录时留着


def _put_back(entry: Path, worktree: Path) -> str | None:
    """整棵放回原位。成功 = None, 放不回 = 原因(树仍完整地在移出处)。"""
    if os.path.lexists(worktree):
        return f"{worktree} exists"
    try:
        os.rename(entry / _TREE, worktree)
        _discard_entry(entry)
    except OSError as exc:
        return None if worktree.is_dir() else f"{type(exc).__name__}: {exc}"
    return None


def remove_tree(item: dict[str, Any], repo: Path, *, governance_root: Path, rules: helper.ContentRules, decl: dict[str, Any], deadline: float,
                discard: str | None = None, half_built: bool = False) -> None:
    """删一棵已判为可删的树, 就地改 item: removed / leftover(已移出并注销, 没删完)/ failed(原样在原位)/ 复核后的新判定(原样在原位)。"""
    worktree = Path(item["worktree"])
    hold = worktree.parent / HOLD_DIR
    entry = hold / f"{worktree.name}.{secrets.token_hex(4)}"
    try:
        hold.mkdir(mode=0o700, exist_ok=True)
        entry.mkdir(mode=0o700)
        with _held_lock(entry):
            _write_json(entry / _ORIGIN, {"kind": "lybra-removing-v1", "worktree": str(worktree), "task_id": item["task_id"], "repo": str(repo),
                                          "branch": item.get("branch") or "", "half_built": half_built, "discard": discard})
            try:
                os.rename(worktree, entry / _TREE)
            except OSError:
                _discard_entry(entry)
                raise
            _verify_and_delete(item, entry, worktree, repo, governance_root=governance_root, rules=rules, decl=decl, deadline=deadline, discard=discard,
                               half_built=half_built)
    except _ERRORS as exc:
        if item["action"] not in ("removed", "leftover"):
            item.update(action="failed", error=f"{type(exc).__name__}: {exc}")


def _verify_and_delete(item: dict[str, Any], entry: Path, worktree: Path, repo: Path, *, governance_root: Path, rules: helper.ContentRules,
                       decl: dict[str, Any], deadline: float, discard: str | None, half_built: bool) -> None:
    from tools.aipos_cli.worktree_cleanup import move_product_logs, release_build_lock, remove_worktree, tree_text, uncommitted_count, _admin_dir

    tree = entry / _TREE
    verdict: dict[str, Any] | None = None
    try:
        now = look(tree, rules=rules, decl=decl, deadline=deadline, half_built=half_built)
        agreed = discard is not None and now["content"] is not None and now["content"]["digest"] == discard
        if now["action"] == "log_only" or (agreed and now["logs"]):
            item["logs_moved_to"] = move_product_logs(governance_root, item["task_id"], tree, now["logs"])
            now = look(tree, rules=rules, decl=decl, deadline=deadline, half_built=half_built)
        if now["action"] == "remove" or (now["action"] == "evidence" and agreed and now["content"]["digest"] == discard):
            changed = 0 if half_built else uncommitted_count(tree, admin=_admin_dir(tree))
            if changed:  # 遍历期间受控文件被改
                verdict = {"action": "dirty", "uncommitted": changed}
        else:
            verdict = {"action": now["action"], "uncommitted": now["uncommitted"], "content": now["content"]}
    except Undecided:
        verdict = {"action": "unreadable", "error": tree_text("undecided", task_id=item["task_id"])}
    except _ERRORS as exc:
        verdict = {"action": "failed", "error": f"{type(exc).__name__}: {exc}"}
    if verdict is None:
        try:
            _write_json(entry / _SEAL, {"seen": [_identity(rel, n) for rel, n in _files(now["node"]).items()]})
            problem = release_build_lock(repo, worktree, tree, decl) or remove_worktree(repo, worktree)
        except _ERRORS as exc:
            problem = f"{type(exc).__name__}: {exc}"
        if problem:
            (entry / _SEAL).unlink(missing_ok=True)
            verdict = {"action": "failed", "error": problem}
    if verdict is not None:
        stuck = _put_back(entry, worktree)
        item.update(verdict)
        if stuck:
            item.update(action="leftover", held=str(tree), state_of_leftover="stuck", error=stuck)
        return
    _delete_sealed(item, entry, now["node"], deadline, discard=None)


def _delete_sealed(item: dict[str, Any], entry: Path, node: dict[str, Any] | None, deadline: float, *, discard: str | None) -> None:
    """删清单上的文件(已注销之后)。node = 刚看过的整棵树; None = 重新看一遍, 不在清单上的(移出后新写入的)留下, 除非 discard 与它们的摘要一致。"""
    freed = {"bytes": 0, "files": 0}
    ci = helper._is_case_insensitive()
    late: dict[str, Any] | None = None
    state, error = "time", ""
    parent = helper.open_dir_chain(os.path.realpath(entry))
    try:
        dev = os.fstat(parent).st_dev
        for attempt in (node, None) if node is not None else (None,):
            keep: set[str] = set()
            try:
                if attempt is None:
                    attempt, late = _compare(parent, entry, dev, deadline)
                    if late["files"] and late["digest"] != discard:
                        keep = {helper.path_norm(rel, ci) for rel, n in _files(attempt).items() if n.get("why")}
                if helper._remove_seen(parent, _TREE, attempt, "", keep, freed, ci, stop=(deadline, set())):
                    break
                state = "late"
            except FileNotFoundError:
                if not os.path.lexists(entry / _TREE):
                    break
                state, error = "error", "FileNotFoundError"
            except helper.ScratchTimeUp:
                state = "time"
                break
            except (OSError, helper.ScratchChanged, RecursionError) as exc:
                state, error = "error", f"{type(exc).__name__}: {exc}"
    finally:
        os.close(parent)
    item["freed"] = freed
    if os.path.lexists(entry / _TREE):
        item.update(action="leftover", held=str(entry / _TREE), state_of_leftover=state, error=error or None, content=late)
        return
    item["action"] = "removed"
    with contextlib.suppress(OSError):
        _discard_entry(entry)


def _compare(parent: int, entry: Path, dev: int, deadline: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """移出处现在有什么: (整棵树, 清单上没有的那些的清单)。"""
    seen = set(json.loads((entry / _SEAL).read_text(encoding="utf-8"))["seen"])
    node = helper._ScratchWalk(deadline, keep_tree=True).walk(parent, _TREE, dev)
    for rel, found in _files(node).items():
        found["why"] = None if _identity(rel, found) in seen else "late"
    return node, listing(node)


# ---------------------------------------------------------------------------
# 上次没走完的
# ---------------------------------------------------------------------------

def held_items(root: Path, *, governance_root: Path, rules: helper.ContentRules, decl: dict[str, Any], deadline: float, confirm: bool,
               task_id: str | None = None, discard: str | None = None) -> list[dict[str, Any]]:
    """工作树根下上次没走完的移出目录, 逐个列出(confirm = 接着走完)。别的进程正在处理的不列。"""
    from tools.aipos_cli.workspace_config import FileLockBusy

    hold = Path(root) / HOLD_DIR
    try:
        entries = sorted(p for p in hold.iterdir() if p.is_dir() and not p.is_symlink())
    except (FileNotFoundError, NotADirectoryError):
        return []
    out: list[dict[str, Any]] = []
    for entry in entries:
        item: dict[str, Any] = {"task_id": entry.name.rsplit(".", 1)[0], "worktree": str(Path(root) / entry.name.rsplit(".", 1)[0]), "code_repo": "", "state": "-",
                                "branch": "", "action": "leftover", "uncommitted": None, "error": None, "by": None, "held": str(entry / _TREE)}
        try:
            with _held_lock(entry):
                origin = json.loads((entry / _ORIGIN).read_text(encoding="utf-8")) if (entry / _ORIGIN).is_file() else {}
                item.update({k: str(origin.get(o) or item[k]) for k, o in (("task_id", "task_id"), ("worktree", "worktree"), ("code_repo", "repo"), ("branch", "branch"))})
                if task_id and item["task_id"] != task_id:
                    continue
                if not os.path.lexists(entry / _TREE):  # 树没移进来或已删完, 只剩空壳
                    if confirm:
                        _discard_entry(entry)
                    continue
                _go_on(item, entry, origin, governance_root=governance_root, rules=rules, decl=decl, deadline=deadline, confirm=confirm, discard=discard)
        except FileLockBusy:
            continue
        except helper.ScratchTimeUp:
            item.update(state_of_leftover="time")
        except _ERRORS as exc:
            item.update(state_of_leftover="error", error=f"{type(exc).__name__}: {exc}")
        out.append(item)
    return out


def _go_on(item: dict[str, Any], entry: Path, origin: dict[str, Any], *, governance_root: Path, rules: helper.ContentRules, decl: dict[str, Any],
           deadline: float, confirm: bool, discard: str | None) -> None:
    """接着走一处: 复核过的 = 补注销、删剩下的; 还没复核的 = 从复核做起(不过 = 放回原位)。"""
    from tools.aipos_cli.worktree_cleanup import _admin_dir, release_build_lock, remove_worktree

    tree, worktree = entry / _TREE, Path(item["worktree"])
    admin = _admin_dir(tree)
    registered = _registered(admin)
    if (entry / _SEAL).is_file():
        if confirm:
            if registered == worktree and not os.path.lexists(worktree):
                repo = Path(item["code_repo"])
                problem = release_build_lock(repo, worktree, tree, decl) or remove_worktree(repo, worktree)
                if problem:
                    item.update(state_of_leftover="error", error=problem)
                    return
            _delete_sealed(item, entry, None, deadline, discard=discard)
            if item["action"] == "removed":
                item["action"] = "leftover_removed"
            return
        parent = helper.open_dir_chain(os.path.realpath(entry))
        try:
            node, late = _compare(parent, entry, os.fstat(parent).st_dev, deadline)
        finally:
            os.close(parent)
        item.update(content=late, state_of_leftover="late" if late["files"] else "resume", left=len(_files(node)))
        return
    if registered != worktree or os.path.lexists(worktree):
        item.update(state_of_leftover="stuck", error=f"{registered or 'unregistered'}; {worktree} {'exists' if os.path.lexists(worktree) else 'missing'}")
        return
    if not confirm:
        item.update(state_of_leftover="recheck")
        return
    _verify_and_delete(item, entry, worktree, Path(item["code_repo"]), governance_root=governance_root, rules=rules, decl=decl, deadline=deadline,
                       discard=origin.get("discard"), half_built=bool(origin.get("half_built")))
    if item["action"] == "removed":
        item["action"] = "leftover_removed"
    elif item["action"] != "leftover":
        item["action"] = "restored"  # 放回原位, 由同一次的逐树判定说明为什么留


def _registered(admin: Path | None) -> Path | None:
    """管理目录登记的工作树位置; 已注销 = None。"""
    try:
        text = (admin / "gitdir").read_text(encoding="utf-8", errors="surrogateescape").strip() if admin is not None else ""
    except OSError:
        return None
    return Path(text).parent if text else None
