"""AIPOS-F335: 规则登记的唯一读取口(声明 roles.schema rule_registry)。

每条硬规则写明: 防的是哪次事故、由哪段代码执行、哪个测试会因此失败。角色章程的「红线」节只由本登记渲染,
说明文字里不再写出处。事故或执行位置写不出的规则 = 退役候选, 仍照常渲染, 去留由 Owner 定。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

ACTIVE, RETIRE_CANDIDATE = "active", "retire_candidate"
_WHERE = "roles.schema.json rule_registry"


def rule_registry() -> dict[str, Any]:
    """登记全文(形不合 = SchemaLoadError)。"""
    from tools.aipos_cli.i18n import check_block
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = load_schema("roles", code_repo_schema_root()).get("rule_registry")
    rules = decl.get("rules") if isinstance(decl, dict) else None
    if not isinstance(rules, list) or not rules or not isinstance(decl.get("required_categories"), list):
        raise SchemaLoadError(f"{_WHERE}(rules / required_categories / texts)未声明齐(AIPOS-F335)")
    texts = check_block(decl.get("texts"), where=f"{_WHERE}.texts")
    ids = [str(r.get("id") or "") for r in rules]
    problems = [f"重复 id {i}" for i in {i for i in ids if ids.count(i) > 1}]
    problems += [f"texts 缺 {i}" for i in ids for table in texts.values() if i not in table]
    for rule in rules:
        if not isinstance(rule.get("charter_roles"), list) or not (str(rule.get("incident") or "") + str(rule.get("basis") or "")).strip():
            problems.append(f"{rule.get('id')} 缺 charter_roles / incident 或 basis")
        if not isinstance(rule.get("enforced_by"), list) or not isinstance(rule.get("tests"), list):
            problems.append(f"{rule.get('id')} 缺 enforced_by / tests")
    if problems:
        raise SchemaLoadError(f"{_WHERE}: " + "; ".join(sorted(set(problems))))
    return decl


def rule_status(rule: dict[str, Any]) -> str:
    """Owner 裁定的红线类恒为 active; 其余要同时写得出事故和执行代码, 否则 = retire_candidate(由登记推出, 不另写)。"""
    return ACTIVE if rule.get("category") or (rule["enforced_by"] and rule["incident"]) else RETIRE_CANDIDATE


def charter_rules(role_class: str) -> list[dict[str, Any]]:
    """本角色类章程要写出的规则(按登记顺序)。"""
    return [r for r in rule_registry()["rules"] if role_class in r["charter_roles"]]


def render_red_lines(role_class: str, lang: str | None = None) -> str:
    """章程「红线」节正文(母本占位 {{red_lines}}): 编号一行一条。必备类缺任一 = SchemaLoadError, 不出缺红线的章程。"""
    from tools.aipos_cli.i18n import texts
    from tools.schema_loader import SchemaLoadError

    decl = rule_registry()
    rules = charter_rules(role_class)
    missing = sorted(set(decl["required_categories"]) - {str(r.get("category") or "") for r in rules})
    if missing:
        raise SchemaLoadError(f"{_WHERE}: 角色类 {role_class} 的章程缺必备红线 {missing}")
    table = texts(decl["texts"], lang, where=f"{_WHERE}.texts")
    return "\n".join(f"{n}. {table[r['id']]}" for n, r in enumerate(rules, 1))


def enforcement_problems(repo_root: Path) -> list[str]:
    """登记所指的代码与测试是否真在(`文件:名字` / `文件::测试名`)。"""
    problems: list[str] = []
    for rule in rule_registry()["rules"]:
        for ref in [*rule["enforced_by"], *rule["tests"]]:
            path, _sep, name = str(ref).replace("::", ":").partition(":")
            file = Path(repo_root) / path
            if not name or not file.is_file() or name not in file.read_text(encoding="utf-8"):
                problems.append(f"{rule['id']}: {ref}")
        if rule["enforced_by"] and not rule["tests"]:
            problems.append(f"{rule['id']}: 有执行代码而无测试")
    return problems


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
