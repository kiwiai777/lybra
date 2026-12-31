"""AIPOS-F335: 卡面编号要求(frontmatter requirements)的唯一实现: 编号、形状校验、报告逐条核对。

声明 transitions.schema artifact_ingest.requirement_coverage(编号式样 / 自动编号前缀 / 文案)。卡面没有 requirements = 一律不核。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

CARD_FIELD = "requirements"
_WHERE = "transitions.schema.json artifact_ingest.requirement_coverage"


def coverage_declaration() -> dict[str, Any]:
    from tools.aipos_cli.i18n import check_block
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = (load_schema("transitions", code_repo_schema_root()).get("artifact_ingest") or {}).get("requirement_coverage")
    if not isinstance(decl, dict) or any(not isinstance(decl.get(k), str) or not decl[k] for k in ("id_pattern", "auto_id_prefix", "notice_code")):
        raise SchemaLoadError(f"{_WHERE}(id_pattern / auto_id_prefix / notice_code / texts)未声明齐")
    check_block(decl.get("texts"), where=f"{_WHERE}.texts")
    return decl


def text(key: str, lang: str | None = None, **values: Any) -> str:
    from tools.aipos_cli.i18n import resolve_language, texts

    return str(texts(coverage_declaration()["texts"], lang or resolve_language(), where=f"{_WHERE}.texts")[key]).format(**values)


def requirement_problems(value: Any, *, lang: str | None = None) -> list[str]:
    """卡面 requirements 的形状问题(起草 / 发卡同判; 缺字段 = 无问题)。"""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        return [text("invalid_shape", lang)]
    pattern, problems, seen = re.compile(coverage_declaration()["id_pattern"]), [], set()
    for n, item in enumerate(value, 1):
        rid = str(item.get("id") or "").strip()
        if not str(item.get("text") or "").strip():
            problems.append(text("invalid_text", lang, n=n))
        if rid and not pattern.fullmatch(rid):
            problems.append(text("invalid_id", lang, n=n, id=rid))
        if rid and rid.upper() in seen:
            problems.append(text("duplicate_id", lang, id=rid))
        seen.add(rid.upper())
    return problems


def source_notices(value: Any, *, lang: str | None = None) -> list[str]:
    """没写出处的要求 = 一行提醒(不拦): 每条都要能指回 Owner 原话。"""
    if requirement_problems(value):
        return []
    ids = [str(item.get("id")) for item in value or [] if not str(item.get("source") or "").strip()]
    return [text("source_missing", lang, ids="、".join(ids))] if ids else []


def number_requirements(value: Any) -> Any:
    """给缺编号的条目补 R1、R2…(已用的编号跳过)。字符串条目 = 只有原文。形状不合 = 原样返回, 由 requirement_problems 点名。"""
    if not isinstance(value, list):
        return value
    items = [{"text": item} if isinstance(item, str) else item for item in value]
    if not all(isinstance(item, dict) for item in items):
        return value
    used = {str(item.get("id") or "").strip().upper() for item in items}
    prefix, n, out = coverage_declaration()["auto_id_prefix"], 0, []
    for item in items:
        rid = str(item.get("id") or "").strip()
        while not rid:
            n += 1
            if f"{prefix}{n}".upper() not in used:
                rid = f"{prefix}{n}"
        out.append({"id": rid, **{k: v for k, v in item.items() if k != "id"}})
    return out


def requirement_ids(card_frontmatter: dict[str, Any] | None) -> list[str]:
    """卡面要求的编号(按卡面顺序)。没有 / 形状读不出 = 空(旧卡照常, 不核)。"""
    value = (card_frontmatter or {}).get(CARD_FIELD)
    return [str(item["id"]).strip() for item in value if isinstance(item, dict) and str(item.get("id") or "").strip()] if isinstance(value, list) else []


_MARKERS = re.compile(r"^[\s>#*\-+|`_\[\]()(（【\d.、)）】]*(?:[xX]\]\s*[*`_\[【(（]*)?")
_AFTER_ID = re.compile(r"[*`_\]】)）]*\s*")
_JOIN = re.compile(r"[、,，/&+]\s*[*`_\[【(（]*")
_FILLER = re.compile(r"[\s|:：\-—*`_.。]*")


def unanswered(report_text: str, ids: list[str]) -> list[str]:
    """报告正文没有说明的编号(保持 ids 顺序; 判定见 _read_answers)。"""
    answered, _results = _read_answers(report_text, ids)
    return [i for i in ids if i.upper() not in answered]


def answers(report_text: str, ids: list[str]) -> dict[str, str]:
    """{编号: 报告里写的结果原文(到下一个编号或标题为止; 没说明 = 空串)}。"""
    _answered, results = _read_answers(report_text, ids)
    return {i: " ".join(results.get(i.upper(), [])) for i in ids}


def _read_answers(report_text: str, ids: list[str]) -> tuple[set[str], dict[str, list[str]]]:
    """(说明了的编号, 各编号的结果原文行)。算说明 = 有一行以该编号起头(列表 / 表格 / 标题标记可在前, 可并列「R1、R2」),
    且编号后有内容; 标题行后面跟着正文也算。「R1-R9」这种范围写法不算逐条说明。代码块内的行不算。"""
    pattern = re.compile(rf"(?:{coverage_declaration()['id_pattern']})")
    wanted, answered = {i.upper() for i in ids}, set()
    heading: list[str] = []
    current: list[str] = []
    results: dict[str, list[str]] = {}
    fenced = False
    for line in report_text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line.strip():
            continue
        is_heading = line.lstrip().startswith("#")
        pos, found = _MARKERS.match(line).end(), []
        while (m := pattern.match(line, pos)) and m.group(0).upper() in wanted:
            found.append(m.group(0).upper())
            pos = _AFTER_ID.match(line, m.end()).end()
            if (joint := _JOIN.match(line, pos)) is None:
                break
            pos = joint.end()
        if found and _FILLER.sub("", line[pos:], count=1):
            answered.update(found)
        current = found or ([] if is_heading else current)
        for rid in current:
            results.setdefault(rid, []).append((line[pos:] if found else line).strip())
        if is_heading or found:
            heading = found
        elif heading:
            answered.update(heading)
            heading = []
    return answered, results


def number_card(metadata: dict[str, Any]) -> list[str]:
    """起草 / 发卡: 给卡面要求就地补编号; 返回一行说明(没有要补的 = 空)。"""
    value = metadata.get(CARD_FIELD)
    numbered = number_requirements(value)
    if numbered == value:
        return []
    metadata[CARD_FIELD] = numbered
    return [text("numbered", ids="、".join(requirement_ids(metadata)))]


def reviewed_requirement_ids(governance_root: Path, card_frontmatter: dict[str, Any], *, task_id: str) -> list[str]:
    """本卡报告要逐条说明的编号: 执行卡 = 本卡卡面; 审计卡 = 被审卡卡面。"""
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.task_loader import find_task_card

    if not is_audit_card(task_id, card_frontmatter):
        return requirement_ids(card_frontmatter)
    path, _state = find_task_card(Path(governance_root), audit_card_reviewed_id(task_id, card_frontmatter))
    return requirement_ids(require_frontmatter(path)[0]) if path is not None else []


def report_gap(governance_root: Path, task_id: str, card_frontmatter: dict[str, Any], report_path: Path) -> list[str]:
    """报告没有说明的编号(执行报告与审计报告同一判定; 没有编号要求 = 空)。"""
    ids = reviewed_requirement_ids(governance_root, card_frontmatter, task_id=task_id)
    return unanswered(Path(report_path).read_text(encoding="utf-8"), ids) if ids else []


def gap_notice(governance_root: Path, task_id: str, report_path: Path | str) -> list[str]:
    """入门提醒(码 + 原文); 没有缺漏 = 空。"""
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.gate_policy import gate_text
    from tools.aipos_cli.task_loader import find_task_card

    card, _state = find_task_card(Path(governance_root), task_id)
    missing = report_gap(governance_root, task_id, require_frontmatter(card)[0], Path(report_path)) if card is not None else []
    return [str(gate_text("notice", code=coverage_declaration()["notice_code"], reason=text("notice", ids="、".join(missing))))] if missing else []


def closure_notices(governance_root: Path, task_id: str) -> list[str]:
    """结案前核对: 执行报告与最近一轮审计报告各自没有说明的编号, 按报告点名(进结案记录, 不拦结案)。"""
    from tools.aipos_cli.audit_derivation import audit_round_ids
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.next_resolver import _check_verdict_artifact, card_report_path
    from tools.aipos_cli.task_loader import find_task_card

    gov, out = Path(governance_root), []
    for tid in (task_id, *audit_round_ids(task_id, gov)[-1:]):
        card, _state = find_task_card(gov, tid)
        if card is None:
            continue
        fm = require_frontmatter(card)[0]
        report = Path(_check_verdict_artifact(gov, tid, fm) or card_report_path(gov, tid, fm))
        missing = report_gap(gov, tid, fm, report) if report.is_file() else []
        if missing:
            out.append(text("closure_missing", ids="、".join(missing), report=report.name if tid == task_id else f"{tid}/{report.name}"))
    return out


def skeleton_section(ids: list[str], lang: str | None = None) -> str:
    """报告骨架里逐条待填的一节(编号后留空 = 还没说明; 没有编号要求 = 空串)。"""
    return text("skeleton_title", lang) + "\n" + "".join(f"- {rid}:\n" for rid in ids) if ids else ""


def kickoff_rule(governance_root: Path, task_id: str, card_frontmatter: dict[str, Any], *, role: str, reviewed_card: Path | None = None,
                 lang: str | None = None) -> str | None:
    """开工材料里的一行编号要求; 没有编号要求 = None(该行省略)。"""
    from tools.aipos_cli.frontmatter import require_frontmatter

    source = require_frontmatter(reviewed_card)[0] if role == "auditor" and reviewed_card is not None else card_frontmatter
    ids = requirement_ids(source)
    return text(f"kickoff_{role}", lang, ids="、".join(ids)) if ids else None


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
