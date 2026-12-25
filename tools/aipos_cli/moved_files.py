"""AIPOS-F337 — 归位过的文件: 旧路径现在在哪(只读)。产品按记录里的旧路径读文件、人查旧路径, 都经这里。

唯一登记 = 归位 / 退回的记录 records/file_tidies/<主机>/(写入 file_tidy._MoveRecord), 按时间重放得出对照, 不另存一份。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

RECORD_KIND = "file_tidies"

_MOVED: dict[str, tuple[Any, dict[str, tuple[str, str]]]] = {}


def run_records(governance_root: Path) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """归位 / 退回的全部执行 [(run_id, 意图, 结果)], 按开始时刻。读不出 = FrontmatterReadError。"""
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.record_writer import record_dir

    metas = {p.stem: require_frontmatter(p)[0] for p in sorted(record_dir(governance_root, RECORD_KIND).glob("*/*.md"))}
    runs = [(stem, meta, metas.get(f"{stem}_result") or {}) for stem, meta in metas.items() if not stem.endswith("_result")]
    return sorted(runs, key=lambda r: (str(r[1].get("started_at")), r[0]))


def moved_items(governance_root: Path, intent: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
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
    for run_id, intent, result in run_records(gov):
        for item in moved_items(gov, intent, result):
            table.pop(item["target"], None)
            table[item["path"]] = (item["target"], run_id)
    _MOVED[str(gov)] = (signature, table)
    return table


def current_path(governance_root: str | Path, ref: str | Path) -> tuple[Path, str] | None:
    """一个旧路径(治理根相对或绝对; 可以是被移目录里的文件)现在在哪 = (绝对路径, 执行编号); 没归位过 = None。"""
    gov = Path(governance_root)
    table = moved_paths(gov)
    rel = governance_rel(gov, ref) if table else None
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
    return [{"path": old, "target": governance_rel(Path(governance_root), current_path(governance_root, old)[0]), "run_id": run_id}
            for old, (_new, run_id) in sorted(moved_paths(governance_root).items()) if any(n in old.casefold() for n in needles)] if needles else []


def governance_rel(gov: Path, path: str | Path) -> str | None:
    raw = os.path.normpath(os.path.join(gov, os.path.expanduser(str(path))))
    for base in (f"{gov}/", f"{gov.resolve()}/"):
        if raw.startswith(base):
            return raw[len(base):]
    return None


from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402

check_direct_invocation(__name__)
