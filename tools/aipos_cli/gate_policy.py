"""AIPOS-F333: 入门拒收码归类与审计判定口径的唯一实现(声明 transitions.schema artifact_ingest.refusal_classes / verdict.fail_basis)。

宽松档(gate_profile 缺省)下只有红线与「技术上无法继续」拦; 产品能补正的先补正, 其余记提醒并继续。strict 档一律照旧拒收。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

REDLINE, AUTO_FIX, NOTICE, CANNOT_CONTINUE = "redline", "auto_fix", "notice", "cannot_continue"
_CLASSES = (REDLINE, AUTO_FIX, NOTICE, CANNOT_CONTINUE)
_CODE_PREFIX = re.compile(r"^(?:AIPOS-[A-Za-z0-9-]+: )?([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+): ")


def refusal_declaration() -> dict[str, Any]:
    """transitions.schema artifact_ingest.refusal_classes(唯一读取口)。形不合 / 同一码出现在两处 = SchemaLoadError。"""
    from tools.aipos_cli.next_resolver import _artifact_ingest_declaration
    from tools.schema_loader import SchemaLoadError

    decl = _artifact_ingest_declaration().get("refusal_classes")
    classes = decl.get("classes") if isinstance(decl, dict) else None
    if not isinstance(classes, dict) or tuple(classes) != _CLASSES or not isinstance(decl.get("texts"), dict):
        raise SchemaLoadError(f"transitions.schema.json artifact_ingest.refusal_classes(classes {list(_CLASSES)} / texts)未声明齐(AIPOS-F333)")
    seen: set[str] = set()
    for name, entry in classes.items():
        for code in _codes_of(entry):
            if code in seen:
                raise SchemaLoadError(f"transitions.schema.json artifact_ingest.refusal_classes: {code} 归了两类(AIPOS-F333)")
            seen.add(code)
    return decl


def _codes_of(entry: dict[str, Any]) -> list[str]:
    codes = entry.get("codes")
    return [c for group in codes.values() for c in group] if isinstance(codes, dict) else list(codes or [])


def refusal_classes() -> dict[str, str]:
    """{拒收码: 类}。"""
    return {code: name for name, entry in refusal_declaration()["classes"].items() for code in _codes_of(entry)}


def refusal_fixer(code: str) -> str | None:
    """cannot_continue 类的码由谁补齐(executor / auditor / advisor / product); 其余 = None。"""
    groups = refusal_declaration()["classes"][CANNOT_CONTINUE]["codes"]
    return next((who for who, codes in groups.items() if code in codes), None)


def gate_is_lean(workspace_root: Path | str) -> bool:
    """项目门档位是否宽松(唯一读取口 workspace_config.project_gate_profile)。档位读不出 = False(照旧拦)。"""
    from tools.aipos_cli.workspace_config import project_gate_profile

    try:
        return project_gate_profile(workspace_root)["mode"] == "lean"
    except (OSError, ValueError):
        return False


def passes_with_notice(workspace_root: Path | str, code: str) -> bool:
    """该拒收码在本项目是否只记录、不拦。未归类 = False(照旧拦)。"""
    return refusal_classes().get(str(code)) == NOTICE and gate_is_lean(workspace_root)


def gate_text(key: str, **values: Any) -> str:
    from tools.aipos_cli.i18n import block_localize

    return block_localize(refusal_declaration()["texts"], key, values, where="transitions.schema.json artifact_ingest.refusal_classes.texts")


def note_or_refuse(out: dict[str, Any], workspace_root: Path | str, category: str, reasons: list[Any], *, fixed: bool = False) -> bool:
    """入门校验的唯一处置口: 要拦 = 写 category / reasons 返回 True; 只提醒 = 追加 gate_warnings 返回 False(调用方继续往下核)。
    fixed = 调用方确知产品后续会自动处理(auto_fix 类才认)。"""
    handled = fixed and refusal_classes().get(category) == AUTO_FIX and gate_is_lean(workspace_root)
    if not handled and not passes_with_notice(workspace_root, category):
        out["category"], out["reasons"] = category, list(reasons)
        return True
    key = "auto_fix" if handled else "notice"
    out.setdefault("gate_warnings", []).extend(str(gate_text(key, code=category, reason=str(r))) for r in reasons)
    return False


def split_gate_reasons(workspace_root: Path | str, reasons: list[str]) -> tuple[list[str], list[str]]:
    """门侧拒因(`<码>: 原文`)按同一归类分成 (仍拦, 提醒)。无码 / 未归类 = 仍拦。"""
    blocking: list[str] = []
    notices: list[str] = []
    for reason in reasons:
        found = _CODE_PREFIX.match(str(reason))
        (notices if found and passes_with_notice(workspace_root, found.group(1)) else blocking).append(reason)
    return blocking, notices


# ---------------------------------------------------------------------------
# 审计判定只看项目
# ---------------------------------------------------------------------------

def fail_basis_declaration() -> dict[str, Any]:
    from tools.aipos_cli.next_resolver import _artifact_ingest_declaration
    from tools.schema_loader import SchemaLoadError

    decl = (_artifact_ingest_declaration().get("verdict") or {}).get("fail_basis")
    keys = ("report_key", "applies_to", "converts_to", "retry_value", "retry_verdict", "candidate_scope_value", "texts")
    if not isinstance(decl, dict) or any(not decl.get(k) for k in keys):
        raise SchemaLoadError(f"transitions.schema.json artifact_ingest.verdict.fail_basis{list(keys)} 未声明齐(AIPOS-F333)")
    return decl


def _basis_values() -> dict[str, dict[str, Any]]:
    from tools.schema_loader import SchemaLoadError, load_schema

    entry = (load_schema("enums").get("enums") or {}).get("audit_fail_basis")
    if not isinstance(entry, dict) or not entry.get("values"):
        raise SchemaLoadError("enums.schema.json enums.audit_fail_basis 未声明(AIPOS-F333)")
    return {str(v["value"]): v for v in entry["values"]}


def _basis_text(key: str, **values: Any) -> str:
    from tools.aipos_cli.i18n import block_localize

    return block_localize(fail_basis_declaration()["texts"], key, values, where="transitions.schema.json artifact_ingest.verdict.fail_basis.texts")


def audit_basis_rule() -> str:
    """审计判定口径唯一渲染: 审计章程 / 审计卡正文 / 审计开工稿同读, 与裁决入口 effective_audit_verdict 同一声明。"""
    from tools.aipos_cli.i18n import Localized, default_language, join

    def listed(project: bool) -> str:
        parts = [_basis_text("value", value=value, meaning=Localized({"zh": entry["description"], "en": entry["description_en"]}, default_language()))
                 for value, entry in _basis_values().items() if bool(entry.get("project")) is project]
        return join(" / ", parts)

    return _basis_text("rule", project=listed(True), other=listed(False))


def report_fail_basis(report_fm: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """报告头 fail_basis → (已声明的值, 未声明的值)。未写 = ([], [])。"""
    raw = (report_fm or {}).get(str(fail_basis_declaration()["report_key"]))
    items = raw if isinstance(raw, list) else re.split(r"[,\s]+", str(raw or ""))
    values = [str(v).strip() for v in items if str(v or "").strip()]
    known = _basis_values()
    return [v for v in values if v in known], [v for v in values if v not in known]


def environment_only(report_fm: dict[str, Any] | None) -> bool:
    """依据里有「环境暂时不可用」且没有任何项目问题。"""
    basis, unknown = report_fail_basis(report_fm)
    known = _basis_values()
    return fail_basis_declaration()["retry_value"] in basis and not unknown and not any(known[b].get("project") for b in basis)


def effective_audit_verdict(workspace_root: Path | str, verdict: str, report_fm: dict[str, Any] | None,
                            reviewed_fm: dict[str, Any] | None) -> dict[str, Any]:
    """门记录的裁决值(唯一判定)= {verdict, auditor_verdict, converted, notices}。

    FAIL / BLOCK 的依据全部不是项目问题 = 改记 converts_to; 未写依据时只认固定候选卡的 fail_scope=deliverable(候选无缺陷)。
    含项目依据、未声明的值、strict 档 = 原值不动; 环境暂时不可用 = retry_verdict(产品自动重试)。"""
    from tools.aipos_cli.next_resolver import candidate_fail_declaration, task_mode_subject_is_candidate

    value = str(verdict or "").strip().upper()
    out: dict[str, Any] = {"verdict": value, "auditor_verdict": value, "converted": False, "notices": []}
    decl = fail_basis_declaration()
    if value not in decl["applies_to"] or not isinstance(report_fm, dict) or not gate_is_lean(workspace_root):
        return out
    basis, unknown = report_fail_basis(report_fm)
    if unknown:
        out["notices"].append(str(_basis_text("unknown", report_key=decl["report_key"], values=", ".join(unknown))))
        return out
    known, target = _basis_values(), str(decl["converts_to"])
    if basis:
        if any(known[b].get("project") for b in basis):
            return out
        if decl["retry_value"] in basis:
            target = str(decl["retry_verdict"])
            if value == target:
                return out
        text = _basis_text("environment", verdict=value, to=target) if decl["retry_value"] in basis else _basis_text("converted_basis", verdict=value, basis=", ".join(basis), to=target)
    else:
        scope = str(report_fm.get(candidate_fail_declaration()["fail_scope"]["report_key"]) or "").strip()
        if scope != decl["candidate_scope_value"] or not task_mode_subject_is_candidate(str((reviewed_fm or {}).get("task_mode") or "")):
            return out
        text = _basis_text("converted_scope", verdict=value, scope=scope, to=target)
    out.update({"verdict": target, "converted": True})
    out["notices"].append(str(text))
    return out


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
