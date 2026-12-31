"""AIPOS-F351: 交回报告头的读法(唯一实现): 意思明确的写法换算成产品用的形, 看不出的照旧拒。

声明 transitions.schema artifact_ingest.return.reading(键名 / 文案)与 enums.schema return_outcome 的 aliases。只读: 报告原文不改,
换算说明由产物入口记成提醒。边界 / 存在 / 凭据等实质检查不在这里, 仍由 next_resolver.governance_outputs_manifest 与产物入口核。
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

_WHERE = "transitions.schema.json artifact_ingest.return.reading"
_HEX = r"[0-9a-fA-F]{64}"
_QUOTES = " \t`'\"“”‘’"


def declaration() -> dict[str, Any]:
    from tools.aipos_cli.i18n import check_block
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = ((load_schema("transitions", code_repo_schema_root()).get("artifact_ingest") or {}).get("return") or {}).get("reading")
    lists = ("status_fields", "path_keys", "hash_keys", "list_keys", "skip_kinds", "skip_names")
    if not isinstance(decl, dict) or not decl.get("notice_code") or any(not isinstance(decl.get(k), list) or not decl[k] for k in lists):
        raise SchemaLoadError(f"{_WHERE}(notice_code / {' / '.join(lists)} / texts)未声明齐")
    check_block(decl.get("texts"), where=f"{_WHERE}.texts")
    return decl


def text(key: str, /, **values: Any) -> str:
    from tools.aipos_cli.i18n import block_localize

    return block_localize(declaration()["texts"], key, values, where=f"{_WHERE}.texts")


def notice(reason: str) -> str:
    """一条换算说明 → 入门提醒原文(码 + 说明)。"""
    from tools.aipos_cli.gate_policy import gate_text

    return str(gate_text("notice", code=declaration()["notice_code"], reason=reason))


# ---------------------------------------------------------------------------
# outcome
# ---------------------------------------------------------------------------

def _word(raw: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(raw).strip(_QUOTES + ".。!！").casefold())


def outcome_meaning(raw: Any) -> str | None:
    """一个状态词的意思(done / blocked); 整个值就是值域内的词或其同义写法才算, 看不出 = None。"""
    from tools.schema_loader import code_repo_schema_root, load_schema

    if not isinstance(raw, str) or not raw.strip():
        return None
    for entry in ((load_schema("enums", code_repo_schema_root()).get("enums") or {}).get("return_outcome") or {}).get("values") or []:
        if _word(raw) in {_word(entry["value"]), *(_word(a) for a in entry.get("aliases") or [])}:
            return str(entry["value"])
    return None


def read_outcome(frontmatter: dict[str, Any] | None, field: str, default: str) -> dict[str, Any]:
    """{value, declared, problem, notice}: problem = 看不出或含义矛盾(不猜)。没写 outcome 且状态键没明说受阻 = 缺省。"""
    fm = frontmatter if isinstance(frontmatter, dict) else {}
    raw = fm.get(field)
    status = [(k, fm[k]) for k in declaration()["status_fields"] if outcome_meaning(fm.get(k)) == "blocked"]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if not status:
            return {"value": default, "declared": False, "problem": None, "notice": None}
        return {"value": "blocked", "declared": True, "problem": None,
                "notice": text("outcome_from_status", field=field, key=status[0][0], raw=status[0][1], value="blocked")}
    value = outcome_meaning(raw)
    if value is None:
        return {"value": str(raw), "declared": True, "problem": f"{field}={raw!r}", "notice": None}
    if status and value != "blocked":
        return {"value": str(raw), "declared": True, "notice": None,
                "problem": text("outcome_conflict", field=field, raw=raw, key=status[0][0], other=status[0][1])}
    return {"value": value, "declared": True, "problem": None,
            "notice": None if str(raw).strip() == value else text("outcome", field=field, raw=raw, value=value)}


# ---------------------------------------------------------------------------
# outputs
# ---------------------------------------------------------------------------

def _looks_like_path(value: str) -> bool:
    return "/" in value or bool(re.search(r"\.[A-Za-z0-9]{1,8}$", value))


def _split_text(line: str) -> tuple[list[str], str | None]:
    """一行文字 → (候选路径(按优先), 自报哈希 | None)。候选首个 = 原样。"""
    line = re.sub(r"^\s*(?:[-*+]|\d+[.)、])\s+", "", line).strip(_QUOTES)
    if m := re.fullmatch(rf"({_HEX})\s+\*?(.+)", line):
        return [m[2].strip(_QUOTES)], m[1]
    candidates, digest = [line], None
    if m := re.fullmatch(rf"(.+?)[\s(（,，:：=]*(?:sha-?256(?:sum)?)?[\s:：=]*({_HEX})\s*[)）]?", line, re.IGNORECASE):
        candidates, digest = [m[1].strip(_QUOTES)], m[2]
    if m := re.fullmatch(r"\[[^\]]*\]\(([^()\s]+)\)", candidates[0]):
        candidates.append(m[1])
    if m := re.match(r"(\S+?)[`'\"]?(?:\s+[—–\-(（:：#]|[（：])", candidates[0]):
        candidates.append(m[1].strip(_QUOTES))
    return candidates, digest


def _entries(raw: Any) -> list[tuple[list[str], str | None]] | None:
    """outputs 的一个值 → [(候选路径, 自报哈希)]; 认不出 = None。"""
    from tools.aipos_cli.next_resolver import _is_placeholder_value

    decl = declaration()
    if isinstance(raw, str):
        lines = []
        for line in (ln for ln in raw.splitlines() if ln.strip()):
            parts = [p for p in re.split(r"[,，、;；]", line) if p.strip()]
            lines += parts if len(parts) > 1 and all(_looks_like_path(p.strip(_QUOTES)) for p in parts) else [line]
        return [_split_text(ln) for ln in lines] if lines and not any(_is_placeholder_value(ln) for ln in lines) else None
    if isinstance(raw, list):
        parts = [_entries(item) for item in raw]
        return None if not parts or any(p is None for p in parts) else [e for p in parts for e in p]
    if not isinstance(raw, dict) or not raw:
        return None
    keys = {str(k).strip().casefold(): v for k, v in raw.items()}
    named = [keys[k] for k in decl["path_keys"] if isinstance(keys.get(k), str) and keys[k].strip()]
    digest = next((str(keys[k]).strip() for k in decl["hash_keys"] if re.fullmatch(_HEX, str(keys.get(k) or "").strip())), None)
    if named:
        return [([named[0].strip(_QUOTES)], digest)] if len(set(named)) == 1 else None
    nested = [k for k in raw if str(k).strip().casefold() in decl["list_keys"] and isinstance(raw[k], (list, dict, str))]
    if nested and len(nested) == len(raw):
        return _entries([raw[k] for k in nested])
    if all(isinstance(k, str) and _looks_like_path(k.strip()) and not isinstance(v, (list, dict)) for k, v in raw.items()):
        return [([k.strip(_QUOTES)], str(v).strip() if re.fullmatch(_HEX, str(v or "").strip()) else None) for k, v in raw.items()]
    return None


def _locate(gov: Path, slot: Path, candidates: list[str]) -> Path:
    """候选路径里第一个存在的(治理根相对 / 绝对优先, 其次报告落点相对); 都不在 = 首个候选的字面(由清单核对报不存在)。"""
    for candidate in candidates:
        path = Path(candidate).expanduser()
        for full in ([path] if path.is_absolute() else [gov / path, slot / path]):
            if full.is_symlink() or full.exists():
                return full
    first = Path(candidates[0]).expanduser()
    return first if first.is_absolute() else gov / first


def slot_outputs(slot: Path) -> list[Path]:
    """报告落点里算作产出的文件(自动列出 / 目录展开同用): 去掉日志与轮次归档目录、隐藏与临时文件、代码文件(另有落点代码检查)。"""
    from tools.aipos_cli.file_layout import _dirs
    from tools.aipos_cli.governance_guardrails import is_code_file, load_guardrail_declarations
    from tools.aipos_cli.next_resolver import round_boundary_declaration

    decl, code = declaration(), load_guardrail_declarations()
    skip = {names[k] for names in (_dirs("card"), _dirs("card", legacy=True)) for k in decl["skip_kinds"]}
    rounds = str(round_boundary_declaration()["archive_dir"]).format(round="*")

    def ignored(name: str) -> bool:
        return any(fnmatch.fnmatch(name, p) for p in decl["skip_names"])

    out = []
    for path in sorted(slot.rglob("*")):
        rel = path.relative_to(slot)
        if (path.is_dir() and not path.is_symlink()) or any(ignored(p) for p in rel.parts) or is_code_file(path.name, code):
            continue
        if len(rel.parts) == 1 or not (rel.parts[0] in skip or fnmatch.fnmatch(rel.parts[0], rounds)):
            out.append(path)
    return out


def read_outputs(workspace_root: Path, slot: Path, raw: Any) -> dict[str, Any]:
    """产出清单读法(slot = 本卡报告落点)→ {paths: [路径文字], listed: 是否由产品按落点(或目录)列出, hashes: {路径文字: 自报哈希}, notices: [说明]}。
    认不出的条目 = GovernanceOutputsError(INGEST_OUTPUTS_INVALID)。"""
    from tools.aipos_cli.next_resolver import GovernanceOutputsError, _is_placeholder_value

    gov = Path(workspace_root).expanduser().resolve()
    slot = Path(slot).resolve()
    values = raw if isinstance(raw, list) else [raw]
    if raw == {} or all(i is None or (isinstance(i, str) and _is_placeholder_value(i)) for i in values):
        paths = [str(p) for p in slot_outputs(slot)]
        return {"paths": paths, "listed": True, "hashes": {}, "notices": [text("outputs_listed", count=len(paths))]}
    entries = _entries(raw)
    if entries is None:
        bad = next((i for i in raw if _entries(i) is None), raw) if isinstance(raw, list) else raw
        raise GovernanceOutputsError("INGEST_OUTPUTS_INVALID", text("outputs_item", item=repr(bad)[:200]))
    paths, hashes, listed = [], {}, False
    for candidates, digest in entries:
        found = _locate(gov, slot, candidates) if ".." not in Path(candidates[0]).parts else None
        if found is not None and found.is_dir() and not found.is_symlink() and found.resolve().is_relative_to(slot):
            listed = True
            paths += [str(p) for p in slot_outputs(slot) if p.is_relative_to(found)]
            continue
        shown = candidates[0] if found is None or found == gov / candidates[0] or str(found) == candidates[0] else str(found)
        paths.append(shown)
        if digest:
            hashes[shown] = digest.lower()
    plain = [i.strip() for i in ([raw] if isinstance(raw, str) else raw) if isinstance(i, str)] if isinstance(raw, (str, list)) else []
    return {"paths": paths, "listed": listed, "hashes": hashes,
            "notices": [] if plain == paths else [text("outputs_form", count=len(paths))]}


def output_paths(workspace_root: Path, slot: Path, frontmatter: dict[str, Any] | None, *, governance: bool = True) -> list[str]:
    """会随交回绑定的产出文件(凭据 / 程序扫描取用, 与清单核对同一读法); 认不出的清单 = 空(清单核对会拒)。
    governance = 只写治理根的卡(没写 outputs 时产品按落点列出的也算)。"""
    from tools.aipos_cli.next_resolver import GovernanceOutputsError

    try:
        reading = read_outputs(workspace_root, slot, (frontmatter or {}).get("outputs"))
    except GovernanceOutputsError:
        return []
    return list(reading["paths"]) if governance or (frontmatter or {}).get("outputs") else []


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
