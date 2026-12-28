"""AIPOS-F346 — 治理仓文本里提到了哪些路径: 一份可增量更新的索引, 只为快, 不为准。

判据从来不是索引: 有哪些文件每次都现列(git ls-files, 与 git grep --untracked 同一范围), 一个文件只有设备号、inode、大小、修改与状态变更时刻全都没变,
且上次读它时已静止一段时间, 才用上次读出的结果; 其余当场重读。索引不在 / 读不出 / 校验不符 / 为别的根而建 = 当作没有索引, 全部重读, 绝不当作没有引用。
查到一半到时限 = OSError(清单不完整), 已读过的先存下, 下次接着读。索引放在用户缓存目录(config.schema scratch.cache_dir), 随时可删, 写不成不影响结果。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from tools.aipos_cli import validation_root_helper as helper

_FORMAT = 1
_TAIL = 2048
SETTLED_NS = 3_000_000_000  # 离上次变动不到这么久的文件, 下次仍重读: 同一时刻里的再次改写, 时间戳看不出来
_BINARY_PROBE = 8000  # 开头这么多字节里有 NUL = 二进制(与 git grep -I 同一判法)
_KEPT = {"plan": 500}  # 每类缓存最多留几份, 没写的 12


def cache_dir(governance_root: Path) -> Path:
    """本治理根的产品缓存目录(只放随时可删、可重算的东西)。"""
    from tools.aipos_cli.scratch_lifecycle import declaration

    root = os.environ.get("XDG_CACHE_HOME") or ""
    base = Path(root) / "lybra" if os.path.isabs(root) else Path(declaration()["cache_dir"]).expanduser()
    return base / "scratch" / hashlib.sha256(os.fsencode(Path(governance_root).resolve())).hexdigest()[:16]


def load(path: Path, key: Any) -> Any:
    """读一份缓存: 属于别的用途 / 残缺 / 被改过 = None。"""
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as handle:
            if os.fstat(handle.fileno()).st_uid != os.getuid():
                return None
            head, _newline, body = handle.read().partition(b"\n")
        found = json.loads(head)
        if found != {"format": _FORMAT, "key": key, "sha256": hashlib.sha256(body).hexdigest()}:
            return None
        return json.loads(body)
    except (OSError, ValueError, RecursionError):
        return None


def save(path: Path, key: Any, data: Any) -> bool:
    """整份写到旁边再改名换上(读的人看不到半份)。写不成 = False, 只是下次慢一些。"""
    body = json.dumps(data, separators=(",", ":")).encode("ascii")
    spare = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(os.open(spare, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "wb") as handle:
            handle.write(json.dumps({"format": _FORMAT, "key": key, "sha256": hashlib.sha256(body).hexdigest()}).encode("ascii") + b"\n" + body)
        os.replace(spare, path)
        family = path.name.split("-")[0]
        siblings = sorted(path.parent.glob(f"{family}-*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for old in siblings[_KEPT.get(family, 12):]:
            old.unlink(missing_ok=True)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            spare.unlink(missing_ok=True)
        return False


def text_files(base: Path, in_git: bool, excludes: list[str], deadline: float) -> list[bytes]:
    """要看的文件(相对 base)。在 git 仓里 = 跟踪的 + 没被忽略的; 不在 = 目录下全部。列不成 = OSError。"""
    left = max(0.1, deadline - time.monotonic())
    if in_git:
        argv = ["git", "-C", str(base), "ls-files", "-z", "-c", "-o", "--exclude-standard", "--", ".", *excludes]
    else:
        argv = ["git", "-C", str(base), "grep", "--no-index", "-l", "-z", "-I", "-e", "", "--", ".", *excludes]
    proc = subprocess.run(argv, capture_output=True, timeout=left)
    if proc.returncode not in ((0,) if in_git else (0, 1)):
        raise OSError(proc.stderr.decode("utf-8", "replace").strip()[:300] or f"git exit {proc.returncode}")
    return sorted({n for n in proc.stdout.split(b"\0") if n})


def _identity(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def mentions(governance_root: Path, base: Path, names: list[bytes], forms: list[str], *, ignore_case: bool, deadline: float) -> list[tuple[bytes, list[tuple[str, str]]]]:
    """这些文件里「<写法>/」之后跟着什么: [(文件, [(写法, 其后同一行的文字)…])…], 只列提到的文件, 按文件名排序。forms = 已归一的写法, 长的在前。
    读不出的文件 = OSError(除了刚被删掉的); 到时限 = subprocess.TimeoutExpired。"""
    pattern = re.compile("(" + "|".join(re.escape(f) for f in forms) + r")/+(?=([^\n]{0,%d}))" % _TAIL)
    needles = [f.encode("utf-8") for f in forms] if all(f.isascii() for f in forms) else None
    key = [str(base), forms, ignore_case, _TAIL]
    path = cache_dir(governance_root) / f"references-{hashlib.sha256(json.dumps(key).encode('utf-8')).hexdigest()[:20]}.json"
    known = load(path, key) or {"tails": [], "files": {}}
    tails: list[str] = known["tails"]
    numbers = {tail: i for i, tail in enumerate(tails)}
    files: dict[str, Any] = {}
    todo: list[tuple[int, bytes, str]] = []
    root = os.fsencode(base) + b"/"
    for name in names:
        try:
            st = os.lstat(root + name)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        label = name.decode("utf-8", "surrogateescape")
        seen = known["files"].get(label)
        if seen is not None and seen[0] == _identity(st):
            files[label] = seen
        else:
            todo.append((st.st_ino, name, label))
    changed = bool(todo) or len(files) != len(known["files"])
    fresh: dict[str, Any] = {}
    late = False
    for count, (_ino, name, label) in enumerate(sorted(todo)):  # 按盘上顺序读: 机械盘不来回寻道
        if count % 64 == 0 and time.monotonic() > deadline:
            late = True
            break
        started = time.time_ns()
        try:
            with open(os.open(root + name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as handle:
                before = os.fstat(handle.fileno())
                data = handle.read()
                after = os.fstat(handle.fileno())
        except FileNotFoundError:
            continue
        hits: list[list[int]] = []
        hay = data.lower() if ignore_case else data
        if b"\0" not in data[:_BINARY_PROBE] and (needles is None or any(n in hay for n in needles)):
            body = helper.path_norm(data.decode("utf-8", "replace"), ignore_case)
            for form, tail in dict.fromkeys(match.groups() for match in pattern.finditer(body)):
                if tail not in numbers:
                    numbers[tail] = len(tails)
                    tails.append(tail)
                hits.append([forms.index(form), numbers[tail]])
        fresh[label] = [_identity(before), hits]
        if _identity(before) == _identity(after) and max(before.st_mtime_ns, before.st_ctime_ns) + SETTLED_NS < started:
            files[label] = fresh[label]
    if changed:
        _store(path, key, tails, files)
    if late:
        raise subprocess.TimeoutExpired("references", 0)
    found = {**files, **fresh}
    return [(label.encode("utf-8", "surrogateescape"), [(forms[f], tails[t]) for f, t in found[label][1]]) for label in sorted(found, key=os.fsencode) if found[label][1]]


def _store(path: Path, key: Any, tails: list[str], files: dict[str, Any]) -> None:
    """存下仍在用的那些(不在了的文件与没人用的文字不留)。"""
    order: dict[int, int] = {}
    kept = {label: [seen[0], [[f, order.setdefault(t, len(order))] for f, t in seen[1]]] for label, seen in files.items()}
    save(path, key, {"tails": [tails[t] for t in order], "files": kept})
