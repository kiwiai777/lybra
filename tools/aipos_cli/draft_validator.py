from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tools.aipos_cli.frontmatter import parse_markdown_frontmatter
from tools.aipos_cli.task_loader import QUEUE_STATES
from tools.aipos_cli.task_complexity import complexity_payload, validate_task_complexity
from tools.schema_constants import Verdict

# AIPOS-R0: Schema-based validation
try:
    from tools.schema_loader import (
        is_field_defined,
        get_required_card_fields,
        get_forbidden_draft_fields,
        validate_field_value,
        get_all_defined_fields,
    )
    SCHEMA_AVAILABLE = True
except ImportError:
    SCHEMA_AVAILABLE = False

# AIPOS-R8C: Project-declarable card policy (zero-invasion)
try:
    from tools.card_policy_loader import evaluate_card_policy_rules
    CARD_POLICY_AVAILABLE = True
except ImportError:
    CARD_POLICY_AVAILABLE = False




DRAFTS_DIR = Path("5_tasks/drafts")
# AIPOS-F89 件① M8: 队列目录常量(写死 5_tasks/queue)删除——pending 落点经 task_loader.queue_root_for(project.json paths.queue_root)

DRAFT_REQUIRED_FIELDS = [
    "task_id",
    "title",
    "project",
    "assigned_to",
    "context_bundle",
    "task_mode",
    "priority",
    "status",
    "created_by",
    "needs_owner",
    "output_target",
    "artifact_policy",
]

RECOMMENDED_FIELDS = [
    "agent_instance",
    "model_tier",
    "task_type",
    "polling_mode",
    "claim_policy",
    "report_mode",
    "recurrence",
]

# AIPOS-274: Owner 核验体验 P1 — 可选人话字段(旧卡无字段兼容)
OPTIONAL_OWNER_VERIFY_FIELDS = [
    "owner_verify_checklist",
    "owner_verify_preview",
]

FORBIDDEN_RUNTIME_FIELDS = [
    "claim_id",
    "claimed_by",
    "claimed_at",
    "active_session_id",
    "last_session_id",
    "completed_by",
    "completed_at",
    "blocked_by",
    "blocked_at",
]

TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _is_missing(value: Any) -> bool:
    return value in (None, "")


def _add(items: list[str], message: str) -> None:
    if message not in items:
        items.append(message)


def _path_parts_lower(path: Path) -> tuple[str, ...]:
    return tuple(part.lower() for part in path.parts)


def draft_slug(task_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        raise ValueError("task_id cannot be converted to a safe draft filename")
    return slug


def expected_draft_relative_path(task_id: str) -> str:
    return str(DRAFTS_DIR / f"{draft_slug(task_id)}.md")


def pending_queue_dir(repo_root: Path) -> Path:
    """pending 目录 = 队列根(唯一读取口 task_loader.queue_root_for)/ pending。"""
    from tools.aipos_cli.task_loader import queue_root_for

    return queue_root_for(repo_root) / "pending"


def expected_pending_relative_path(task_id: str, repo_root: Path) -> str:
    from tools.aipos_cli.task_loader import queue_state_ref

    return f"{queue_state_ref(repo_root, 'pending')}{draft_slug(task_id)}.md"


def _is_safe_task_id(task_id: Any) -> bool:
    if not isinstance(task_id, str) or not task_id:
        return False
    if task_id in {".", ".."}:
        return False
    if "/" in task_id or "\\" in task_id:
        return False
    if ".." in task_id:
        return False
    return bool(TASK_ID_PATTERN.fullmatch(task_id))


def _resolved_within(base_dir: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def resolve_draft_path(repo_root: Path, provided_path: str | Path) -> Path:
    raw_path = Path(provided_path)
    path = raw_path.resolve() if raw_path.is_absolute() else (repo_root / raw_path).resolve()
    drafts_root = (repo_root / DRAFTS_DIR).resolve()
    if not _resolved_within(drafts_root, path):
        raise ValueError(f"Draft path is outside 5_tasks/drafts: {provided_path}")
    if path.suffix.lower() != ".md":
        raise ValueError(f"Draft path is not a markdown file: {provided_path}")
    return path


def resolve_pending_target_path(repo_root: Path, task_id: str) -> Path:
    pending_root = pending_queue_dir(repo_root).resolve()
    target_path = (repo_root / expected_pending_relative_path(task_id, repo_root)).resolve()
    if not _resolved_within(pending_root, target_path):
        raise ValueError(f"Pending target resolves outside {pending_root}: {task_id}")
    if target_path.suffix.lower() != ".md":
        raise ValueError(f"Pending target is not a markdown file: {target_path}")
    return target_path


def read_draft_markdown(path: Path) -> tuple[dict[str, Any], str, list[str]]:
    text = path.read_text(encoding="utf-8")
    metadata, body, warnings = parse_markdown_frontmatter(text)
    return metadata, body, warnings


def iter_draft_paths(repo_root: Path) -> list[Path]:
    drafts_root = repo_root / DRAFTS_DIR
    if not drafts_root.exists():
        return []
    return sorted(path for path in drafts_root.rglob("*.md") if path.is_file())


def _iter_collision_candidate_paths(repo_root: Path) -> list[Path]:
    paths = iter_draft_paths(repo_root)
    from tools.aipos_cli.task_loader import queue_root_for

    queue_root = queue_root_for(repo_root)
    for queue_state in QUEUE_STATES:
        state_dir = queue_root / queue_state
        if not state_dir.exists():
            continue
        paths.extend(sorted(path for path in state_dir.iterdir() if path.is_file() and path.suffix.lower() == ".md"))
    return paths


def find_task_id_collisions(repo_root: Path, task_id: str, ignore_path: Path | None = None) -> list[str]:
    normalized = task_id.lower()
    resolved_ignore = ignore_path.resolve() if ignore_path is not None and ignore_path.exists() else None
    matches: list[str] = []
    for path in _iter_collision_candidate_paths(repo_root):
        resolved_path = path.resolve()
        if resolved_ignore is not None and resolved_path == resolved_ignore:
            continue
        try:
            metadata, _body, _warnings = read_draft_markdown(path)
        except Exception:
            continue
        existing_task_id = metadata.get("task_id")
        if isinstance(existing_task_id, str) and existing_task_id.lower() == normalized:
            matches.append(str(path.relative_to(repo_root)))
    return sorted(matches)


def validate_draft_metadata(
    repo_root: Path,
    metadata: dict[str, Any],
    *,
    actual_path: Path | None = None,
    parse_errors: list[str] | None = None,
) -> dict[str, Any]:
    blocking_reasons: list[str] = []
    warnings: list[str] = []
    task_id = metadata.get("task_id")

    for error in parse_errors or []:
        _add(blocking_reasons, f"Frontmatter parse issue: {error}")

    from tools.aipos_cli.target_branch import target_branch_problem
    target_problem = target_branch_problem(repo_root, metadata)
    if target_problem:
        _add(blocking_reasons, target_problem)

    # AIPOS-R0: Schema-based validation (N0 gate)
    # AIPOS-SMOKE-LOOP-1 / R4A F-1 同款修复: schema 单一源在产品仓 (schema/),
    # 绝不能随本函数的 repo_root(发卡时=governance 项目根,无 schema/)去解析 →
    # FileNotFoundError。schema_loader.* 默认 repo_root=None 自动定位产品仓
    # (DESIGN v2 §5/§6 一机制一实现),这里禁传 repo_root 给任何 schema 查询。
    # repo_root 参数仍用于草稿路径/碰撞等 repo-relative 操作,仅 schema 查询剥离它。
    if SCHEMA_AVAILABLE:
        # AIPOS-R8C + AIPOS-C3B 大项C⑥: collect card_policy-declared field names
        # (from both rules AND _suspended_rules) so we don't warn about them as "unknown".
        card_policy_fields: set[str] = set()
        if CARD_POLICY_AVAILABLE:
            from tools.card_policy_loader import get_card_policy_all_declared_fields
            card_policy_fields = get_card_policy_all_declared_fields(governance_root=repo_root, repo_root=None)

        # Check for undefined/misspelled fields
        all_defined_fields = get_all_defined_fields()
        for field_name in metadata.keys():
            if field_name == "body":  # body is special, not in frontmatter schema
                continue
            if field_name in card_policy_fields:
                continue  # AIPOS-R8C: project-declared field, not unknown
            if not is_field_defined(field_name):
                # Check for likely typos (similar field names)
                similar = [f for f in all_defined_fields if f.lower().replace('_', '') == field_name.lower().replace('_', '')]
                if similar:
                    _add(blocking_reasons, f"Unknown field '{field_name}' (did you mean '{similar[0]}'?)")
                else:
                    _add(warnings, f"Unknown field '{field_name}' not defined in card.schema.json")

        # Check required fields from schema
        schema_required = get_required_card_fields()
        for field in schema_required:
            if _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Missing required field: {field}")

        # Check forbidden runtime fields from schema
        schema_forbidden = get_forbidden_draft_fields()
        for field in schema_forbidden:
            if not _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Draft contains forbidden runtime-state field: {field}")

        # Validate field values against schema (enum checks, type checks)
        for field_name, value in metadata.items():
            if field_name == "body" or _is_missing(value):
                continue
            if field_name in card_policy_fields:
                continue  # AIPOS-R8C: card_policy fields validated by policy rules, not schema
            is_valid, error_msg = validate_field_value(field_name, value)
            if not is_valid and error_msg:
                _add(blocking_reasons, error_msg)
        # AIPOS-F162 件①: 运行证据要求声明形(与裁决入口同一解析 artifact_ingest.parse_runtime_evidence_declaration)
        # AIPOS-F165 件①: + 派发前可执行核查, 经声明校验唯一处 check_runtime_evidence_declaration(补审派发同调); 审计实例 = 卡 audit_by
        # (缺省按项目推导, audit_derivation.resolve_audit_instance 同一口径), 推导不出 = 按治理根所在机核
        from tools.aipos_cli.artifact_ingest import (
            RuntimeEvidenceDeclarationError, check_runtime_evidence_declaration, runtime_evidence_declaration,
        )

        evidence_key = str(runtime_evidence_declaration()["card_field"])
        if not _is_missing(metadata.get(evidence_key)):
            from tools.aipos_cli.audit_derivation import resolve_audit_instance

            try:
                audit_instance: str | None = resolve_audit_instance(metadata, repo_root)
            except (ValueError, OSError) as exc:
                audit_instance = None
                _add(warnings, f"运行证据可执行核查: 审计实例推导不出({exc}), 按治理根所在机核")
            try:
                checked = check_runtime_evidence_declaration(metadata.get(evidence_key), governance_root=repo_root,
                                                             audit_instance=audit_instance, card_frontmatter=metadata)  # AIPOS-F233: 词表外花括号按字面保留只提示(别名由起草 / 发卡规范化)
            except RuntimeEvidenceDeclarationError as exc:
                _add(blocking_reasons, f"RUNTIME_EVIDENCE_DECLARATION_INVALID: {exc}")
            else:
                for problem in checked["problems"]:
                    _add(blocking_reasons, problem)
                for note in checked["notes"]:
                    _add(warnings, note)
        # AIPOS-F335: 编号要求的形状(缺编号由起草 / 发卡自动补)
        from tools.aipos_cli.card_requirements import number_requirements, requirement_problems, source_notices

        requirements = number_requirements(metadata.get("requirements"))
        for message in requirement_problems(requirements):
            _add(blocking_reasons, message)
        for message in source_notices(requirements):  # 只提醒
            _add(warnings, message)
        # AIPOS-F167 件①: 顾问须知卡面声明(advisor_notice)形校验 + 改可见面的卡缺须知警告(不拒); 唯一判据 advisor_updates.notice_problems
        from tools.aipos_cli.advisor_updates import notice_problems

        notice_blocking, notice_warnings = notice_problems(metadata, repo_root)
        for message in notice_blocking:
            _add(blocking_reasons, message)
        for message in notice_warnings:
            _add(warnings, message)
        # AIPOS-F179 item 2: exclusive resources (card.schema resources); single shape check loop_run_record.card_resources
        from tools.aipos_cli.loop_run_record import card_resources

        try:
            card_resources(metadata)
        except ValueError as exc:
            _add(blocking_reasons, str(exc))
        # AIPOS-F284: 所需主机能力(card.schema requires_capabilities); 形校验唯一实现 execution_division.card_capabilities
        from tools.aipos_cli.execution_division import card_capabilities

        try:
            card_capabilities(metadata)
        except ValueError as exc:
            _add(blocking_reasons, str(exc))
        from tools.aipos_cli.card_deploy import problems as test_deploy_problems

        for message in test_deploy_problems(metadata, repo_root):  # AIPOS-F352: 合入后的测试环境部署
            _add(blocking_reasons, message)
        # AIPOS-F171 件②: 路线图挂接(milestone / criteria): 引用不存在 = 拒, 未挂 = 游离卡警告(不拒), 项目无路线图 = 不校验;
        # 唯一判据 roadmap.link_problems(queue amend 同调)
        from tools.aipos_cli.roadmap import link_problems

        roadmap_blocking, roadmap_warnings = link_problems(metadata, repo_root)
        for message in roadmap_blocking:
            _add(blocking_reasons, message)
        for message in roadmap_warnings:
            _add(warnings, message)
        # AIPOS-F302 (P2-4, P0-A): single-source risk_tier validation (reject invalid values and downgrades below floor_tier)
        from tools.aipos_cli.risk_tier import risk_tier_problems

        for message in risk_tier_problems(metadata, repo_root):
            _add(blocking_reasons, message)
    else:
        # Fallback to hardcoded validation if schema not available
        for field in DRAFT_REQUIRED_FIELDS:
            if _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Missing required field: {field}")
        
        for field in FORBIDDEN_RUNTIME_FIELDS:
            if not _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Draft contains forbidden runtime-state field: {field}")

    if not _is_missing(task_id) and not _is_safe_task_id(task_id):
        _add(blocking_reasons, "Invalid task_id format or path-unsafe task_id")

    if metadata.get("status") not in (None, "pending"):
        _add(blocking_reasons, "Draft status must be pending")

    if _is_missing(metadata.get("body")):
        pass

    target_path: str | None = None
    if isinstance(task_id, str) and task_id and _is_safe_task_id(task_id):
        expected_rel = expected_draft_relative_path(task_id)
        target_path = expected_rel
        if actual_path is not None:
            actual_rel = str(actual_path.resolve().relative_to(repo_root.resolve()))
            actual_parts = _path_parts_lower(Path(actual_rel))
            external_intake_parts = _path_parts_lower(DRAFTS_DIR / "external_intake")
            is_external_intake_draft = actual_parts[: len(external_intake_parts)] == external_intake_parts
            if not is_external_intake_draft and actual_parts != _path_parts_lower(Path(expected_rel)):
                _add(blocking_reasons, f"Draft path does not match task_id slug: expected {expected_rel}")
        collisions = find_task_id_collisions(repo_root, task_id, ignore_path=actual_path)
        if collisions:
            _add(blocking_reasons, f"Duplicate task_id already exists: {task_id}")
            # AIPOS-F220 件①: 撞号拒因点名出口(本卡未发布草稿 = draft create --replace 修订; 已发布 / 已入队 = queue amend)。
            # 延迟导入: draft_writer 在模块级导入本模块。
            from tools.aipos_cli.draft_writer import duplicate_revision_hint

            hint = duplicate_revision_hint(repo_root, task_id)
            if hint:
                _add(blocking_reasons, hint)
            for collision in collisions:
                _add(warnings, f"task_id collision path: {collision}")

    for field in RECOMMENDED_FIELDS:
        if _is_missing(metadata.get(field)):
            _add(warnings, f"Missing recommended field: {field}")

    # AIPOS-F230 件②: 配置 / 文档卡声明的产出指向代码文件 = 预警(交回入口同判据会拒: artifact_ingest.program_guard_declaration)
    program_warning = program_target_warning(metadata)
    if program_warning:
        _add(warnings, program_warning)

    # AIPOS-R8C: Project-declarable card policy rules (zero-invasion)
    # If the project has a card_policy declaration, evaluate its rules.
    # When no declaration exists, this is a no-op (behavior identical to pre-R8C).
    if CARD_POLICY_AVAILABLE:
        policy_blocking, policy_warnings = evaluate_card_policy_rules(
            metadata,
            governance_root=repo_root,
            repo_root=None,  # schema resolution uses product repo auto-detect
        )
        for message in policy_blocking:
            _add(blocking_reasons, message)
        for message in policy_warnings:
            _add(warnings, message)

    complexity = validate_task_complexity(metadata, enforce_dependency_gate=False)
    for message in complexity["blocking_reasons"]:
        _add(blocking_reasons, message)
    classification_warnings = list(complexity["warnings"])

    verdict = Verdict.BLOCK if blocking_reasons else (Verdict.WARN if warnings else Verdict.PASS)
    return {
        "task_id": task_id,
        "verdict": verdict,
        "blocking_reasons": blocking_reasons,
        "warnings": [*warnings, *classification_warnings],
        "classification_warnings": classification_warnings,
        "frontmatter": metadata,
        "target_path": target_path,
    }


def program_target_warning(metadata: dict[str, Any]) -> str | None:
    """AIPOS-F230 件②: 发卡预警——task_mode ∈ program_guard.task_modes 且 output_target / artifacts[].path_glob 指向代码文件(扩展名判据
    governance_guardrails.is_code_file, 与交回入口同一份 code_files_blacklist)= 预警一句(texts.draft_warning); 否则 None。"""
    from tools.aipos_cli.artifact_ingest import program_guard_declaration
    from tools.aipos_cli.governance_guardrails import is_code_file, load_guardrail_declarations

    decl = program_guard_declaration()
    if decl is None or str(metadata.get("task_mode") or "").strip() not in [str(m) for m in decl["task_modes"]]:
        return None
    targets: list[str] = []
    raw = metadata.get("output_target")
    targets += [str(x) for x in raw] if isinstance(raw, list) else [p.strip() for p in str(raw or "").split(",")]
    artifacts = metadata.get("artifacts")
    targets += [str(a.get("path_glob") or "") for a in artifacts if isinstance(a, dict)] if isinstance(artifacts, list) else []
    code_decls = load_guardrail_declarations()
    hits = [t for t in targets if t and is_code_file(t, code_decls)]
    if not hits:
        return None
    texts = decl["texts"]
    return texts["draft_warning"].format(task_mode=metadata.get("task_mode"), targets=", ".join(hits), max_lines=decl["max_lines"],
                                         exec_rule=texts["exec_rule"] if decl["executable_bit"] else "")


def validate_draft_file(repo_root: Path, provided_path: str | Path) -> dict[str, Any]:
    drafts_root = repo_root / DRAFTS_DIR
    path = resolve_draft_path(repo_root, provided_path)
    if not path.exists():
        return {
            "action": "draft_validate",
            "path": str(Path(provided_path)),
            "task_id": None,
            "verdict": Verdict.BLOCK,
            "blocking_reasons": [f"Draft path does not exist: {provided_path}"],
            "warnings": [],
            "frontmatter": {},
        }

    metadata, _body, parse_errors = read_draft_markdown(path)
    result = validate_draft_metadata(repo_root, metadata, actual_path=path, parse_errors=parse_errors)
    return {
        "action": "draft_validate",
        "path": str(path.resolve().relative_to(repo_root.resolve())) if _resolved_within(repo_root, path) else str(path),  # AIPOS-240 r2: the guard both-resolves; the render must too (macOS /var→/private/var)
        "drafts_dir": str(drafts_root.relative_to(repo_root)),
        "task_id": result["task_id"],
        "verdict": result["verdict"],
        "blocking_reasons": result["blocking_reasons"],
        "warnings": result["warnings"],
        "classification_warnings": result["classification_warnings"],
        "frontmatter": metadata,
    }


def find_case_insensitive_path_collision(directory: Path, candidate_name: str) -> Path | None:
    if not directory.exists():
        return None
    normalized = candidate_name.lower()
    for path in directory.iterdir():
        if path.name.lower() == normalized:
            return path
    return None


def list_drafts(repo_root: Path) -> dict[str, Any]:
    drafts: list[dict[str, Any]] = []
    for path in iter_draft_paths(repo_root):
        validation = validate_draft_file(repo_root, path)
        frontmatter = validation["frontmatter"]
        drafts.append(
            {
                "task_id": frontmatter.get("task_id"),
                "title": frontmatter.get("title"),
                "status": frontmatter.get("status"),
                "assigned_to": frontmatter.get("assigned_to"),
                "project": frontmatter.get("project"),
                "priority": frontmatter.get("priority"),
                "needs_owner": frontmatter.get("needs_owner"),
                **complexity_payload(frontmatter),
                "source_tag": frontmatter.get("source_tag"),
                "client_tag": frontmatter.get("client_tag"),
                "external_ref": frontmatter.get("external_ref"),
                "draft_id": frontmatter.get("draft_id"),
                "path": str(path.relative_to(repo_root)),
                "verdict": validation["verdict"],
            }
        )

    return {
        "action": "draft_list",
        "drafts_dir": str(DRAFTS_DIR),
        "total": len(drafts),
        "drafts": drafts,
    }
# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
