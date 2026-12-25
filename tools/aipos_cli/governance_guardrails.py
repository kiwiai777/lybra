"""AIPOS-F79D 件①②: 治理仓提交门四检——单源校验模块(hook 与 governance-commit 共用)。

病根(2026-09-22 chris/lybra 实撞):
  件① `lybra governance-commit --dry-run` PASS 而正式提交 exit 1 —— dry-run 只查 status/清单/台账,
      B①–B④ 四检只在 pre-commit hook 的 bash 里执行, 预演与执行判据不对称。
  件② hook 定位治理工作区根用 os.walk 取仓内第一个含 governance/+5_tasks/ 的目录, 共享仓永远命中
      2_projects/lybra, chris 提交时 B②/B③ 前缀指错。

本模块 = 四检规则的唯一实现:
  B① 代码文件禁止            (声明: config.schema governance_worktree.path_constraints.code_files_blacklist)
  B② 治理文档须带声明 frontmatter (声明: governance_structure.file_declarations.governance_doc.required_frontmatter)
  B③ decision_log/ append-only  (声明: file_declarations.decision_log_entry.append_only + paths.decision_log_dir)
  B④ records/** 新增须携 record_type (声明: file_declarations.record_file.required_frontmatter + paths.tasks_root/records)
     AIPOS-F128 豁免(声明: file_declarations.record_file.required_frontmatter_exemptions; 缺省 = 无豁免):
       产物槽 —— project.json paths.{return_root,verdict_root}/<ID>/** (落点唯一读取口 workspace_config.project_paths);
       冻结卡 —— <records>/<类型>/<ID>/** 且 ID 被存量冻结(唯一判定 legacy_baseline.frozen_tasks, 解冻后恢复要求)。
       只免 B④ 必填字段, B①②③ 照旧; 豁免逐文件记入报告并按依据计数出声(不静默)。
     AIPOS-F147 件②(gap #99): 另查取值(声明: file_declarations.record_file.value_enums = {字段: enums.schema 枚举名}; 缺 = 只查存在)
       —— 新增记录的 record_type 须 ∈ enums.schema record_type(读取 schema_loader.get_enum_values, 与 RecordType 同源); 豁免同上。
  B⑤ 治理仓 HEAD 必须是 main    (AIPOS-F29 大项C, 沿用)

工作区根按文件归属(件②): 每个 staged 文件自其所在目录向上找最近的同时含 <governance 首段>/ 与
<tasks_root 首段>/ 的祖先目录作为它的工作区根; 同一提交可跨工作区, 各按各的根算 B②/B③/B④ 前缀。
找不到根的文件按仓根前缀(现行兜底)并出 warning。禁 os.walk 首命中。

调用方:
  - tools/hooks/governance-pre-commit(bash 壳): 只取 staged 清单(`git diff --cached --name-status --no-renames -z`)
    并 `python3 -m tools.aipos_cli.governance_guardrails --staged-stdin` 调本模块;
  - tools/aipos_cli/governance_commit.py: dry-run 与正式提交前对同一「将提交清单」调 check_entries + format_report。
  两侧拒因文案来自同一 format_report, 逐字相同。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


class GuardrailDeclarationError(RuntimeError):
    """config.schema 声明缺失/不可读 —— fail-closed, 调用方必须拒绝放行。"""


STATUS_ADDED = "A"
STATUS_MODIFIED = "M"
STATUS_DELETED = "D"

# git name-status 码归一: T(类型变更)/C(复制) 视为修改/新增; R 不会出现(读取层 --no-renames)
_STATUS_NORMALIZE = {"A": STATUS_ADDED, "C": STATUS_ADDED, "M": STATUS_MODIFIED, "T": STATUS_MODIFIED, "D": STATUS_DELETED}

MAIN_BRANCH = "main"

CHECK_B1 = "B①"
CHECK_B2 = "B②"
CHECK_B3 = "B③"
CHECK_B4 = "B④"
CHECK_B5 = "B⑤"

EXEMPT_ARTIFACT_SLOT = "artifact_slot"
EXEMPT_LEGACY_FROZEN = "legacy_frozen"


@dataclass(frozen=True)
class GuardrailDeclarations:
    schema_path: Path
    gov_docs_rel: str
    decision_log_rel: str
    tasks_root_rel: str
    records_rel: str
    gov_doc_required_fm: tuple[str, ...]
    record_required_fm: tuple[str, ...]
    code_blacklist_patterns: tuple[str, ...]
    code_extensions: tuple[str, ...]
    decision_log_append_only: bool
    # AIPOS-F128: B④ 豁免声明(config.schema file_declarations.record_file.required_frontmatter_exemptions; 缺省 = 无豁免)
    slot_path_keys: tuple[str, ...] = ()
    slot_label: str = ""
    legacy_frozen_exempt: bool = False
    frozen_label: str = ""
    # AIPOS-F147 件②: B④ 取值检查 {字段: (枚举名, 允许值)}(config.schema file_declarations.record_file.value_enums; 缺 = 不查取值)
    record_value_enums: tuple[tuple[str, str, frozenset[str]], ...] = ()
    # AIPOS-F195: 产物槽内代码文件处置声明(config.schema governance_worktree.path_constraints.artifact_slot_code_files; 缺 = None, 不处置)
    slot_code: "SlotCodeDeclaration | None" = None

    @property
    def gov_segment(self) -> str:
        return self.gov_docs_rel.split("/")[0]

    @property
    def tasks_segment(self) -> str:
        return self.tasks_root_rel.split("/")[0]


@dataclass(frozen=True)
class SlotCodeDeclaration:
    """AIPOS-F195: 产物槽代码文件处置声明(入门拒因码 / N6 清单文件名与种类 / 文案)。"""
    ingest_category: str
    manifest_name: str
    manifest_kind: str
    texts: tuple[tuple[str, str], ...]

    def text(self, key: str, **values: Any) -> str:
        return dict(self.texts)[key].format(**values)


SLOT_CODE_TEXT_KEYS = ("rule", "ingest_reason", "n6_excluded_line", "n6_dry_run_line", "manifest_reason")


@dataclass
class GuardrailReport:
    checked: int
    violations: list[dict[str, str]] = field(default_factory=list)
    ws_prefixes: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    branch: str | None = None
    branch_ok: bool = True
    # AIPOS-F128 件③: B④ 豁免逐文件记录 {file, kind: artifact_slot|legacy_frozen, basis, ...}(不静默)
    exemptions: list[dict[str, str]] = field(default_factory=list)

    def exemption_counts(self) -> dict[str, int]:
        counts = {EXEMPT_ARTIFACT_SLOT: 0, EXEMPT_LEGACY_FROZEN: 0}
        for item in self.exemptions:
            counts[item["kind"]] += 1
        return counts

    @property
    def ok(self) -> bool:
        return self.branch_ok and not self.violations

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked": self.checked,
            "violations": list(self.violations),
            "ws_prefixes": dict(self.ws_prefixes),
            "warnings": list(self.warnings),
            "branch": self.branch,
            "branch_ok": self.branch_ok,
            "rejected_files": sorted({v["file"] for v in self.violations}),
            "b4_exemptions": {**self.exemption_counts(), "files": list(self.exemptions)},
        }


# ---------------------------------------------------------------------------
# 声明读取(单一源: config.schema.json)
# ---------------------------------------------------------------------------

def default_schema_dir() -> Path:
    """与 hook 同序: LYBRA_SCHEMA_DIR → 运行代码所在仓的 schema/。"""
    env = os.environ.get("LYBRA_SCHEMA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    from tools.schema_loader import code_repo_schema_root

    return code_repo_schema_root() / "schema"


def resolve_schema_dir(repo_root: Path | None) -> Path:
    """governance-commit 侧: --workspace-root(产品仓)/schema 存在则用它, 否则同 hook 序。"""
    if repo_root is not None:
        candidate = Path(repo_root) / "schema"
        if (candidate / "config.schema.json").is_file():
            return candidate
    return default_schema_dir()


def _rel(paths: dict[str, Any], key: str, default: str) -> str:
    return str(((paths.get(key) or {}).get("path")) or default).strip("/")


def _pattern_extension(pattern: str) -> str | None:
    """`**/*.py` → `py`; 非扩展名形态的模式不作 B① 扩展名判据(返回 None)。"""
    tail = pattern.rsplit("/", 1)[-1]
    if tail.startswith("*.") and "*" not in tail[2:] and tail[2:]:
        return tail[2:].lower()
    return None


def load_guardrail_declarations(schema_dir: Path | None = None) -> GuardrailDeclarations:
    schema_dir = Path(schema_dir) if schema_dir is not None else default_schema_dir()
    schema_path = schema_dir / "config.schema.json"
    if not schema_path.is_file():
        raise GuardrailDeclarationError(
            f"config.schema not found at {schema_path} (single source unavailable; set LYBRA_SCHEMA_DIR)"
        )
    try:
        declared = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GuardrailDeclarationError(f"config.schema unreadable at {schema_path}: {exc.__class__.__name__}: {exc}") from exc

    gs = declared.get("governance_structure") or {}
    paths = gs.get("paths") or {}
    file_decls = gs.get("file_declarations") or {}
    if not paths or not file_decls:
        raise GuardrailDeclarationError(
            f"config.schema governance_structure.paths / file_declarations missing at {schema_path}"
        )

    gov_docs = _rel(paths, "governance_docs", "governance")
    decision_log = _rel(paths, "decision_log_dir", gov_docs)
    tasks_root = _rel(paths, "tasks_root", "5_tasks")
    records = _rel(paths, "records", "records")
    records_full = f"{tasks_root}/{records}".strip("/")

    gov_doc_fm = tuple(str(x) for x in ((file_decls.get("governance_doc") or {}).get("required_frontmatter") or []))
    record_fm = tuple(str(x) for x in ((file_decls.get("record_file") or {}).get("required_frontmatter") or []))
    decision_append_only = bool((file_decls.get("decision_log_entry") or {}).get("append_only", True))

    path_constraints = ((declared.get("governance_worktree") or {}).get("path_constraints") or {})
    blacklist = tuple(str(x) for x in (path_constraints.get("code_files_blacklist") or []))
    if not blacklist:
        raise GuardrailDeclarationError(
            f"config.schema governance_worktree.path_constraints.code_files_blacklist missing/empty at {schema_path}"
        )
    extensions = tuple(sorted({ext for ext in (_pattern_extension(p) for p in blacklist) if ext}))
    if not extensions:
        raise GuardrailDeclarationError(
            f"config.schema code_files_blacklist declares no `**/*.<ext>` patterns at {schema_path}"
        )

    slot_keys, slot_label, frozen_exempt, frozen_label = _load_b4_exemptions(file_decls, schema_path)
    value_enums = _load_b4_value_enums(file_decls, record_fm, schema_dir, schema_path)
    slot_code = _load_slot_code(path_constraints, extensions, schema_path)

    return GuardrailDeclarations(
        schema_path=schema_path,
        gov_docs_rel=gov_docs,
        decision_log_rel=decision_log,
        tasks_root_rel=tasks_root,
        records_rel=records_full,
        gov_doc_required_fm=gov_doc_fm,
        record_required_fm=record_fm,
        code_blacklist_patterns=blacklist,
        code_extensions=extensions,
        decision_log_append_only=decision_append_only,
        slot_path_keys=slot_keys,
        slot_label=slot_label,
        legacy_frozen_exempt=frozen_exempt,
        frozen_label=frozen_label,
        record_value_enums=value_enums,
        slot_code=slot_code,
    )


def _load_slot_code(path_constraints: dict[str, Any], extensions: tuple[str, ...], schema_path: Path) -> SlotCodeDeclaration | None:
    """AIPOS-F195: 读 path_constraints.artifact_slot_code_files。段缺 = None(两处处置都不生效, 行为不变); 段在而形不合 = fail-closed。
    N6 处置的槽 = record_file.required_frontmatter_exemptions.artifact_slot.project_paths_keys(未声明 = 无槽, N6 不排除, 照旧 B① 拒);
    入门检查只看本卡报告落点目录, 不依赖该声明。"""
    where = f"config.schema governance_worktree.path_constraints.artifact_slot_code_files at {schema_path}"
    decl = path_constraints.get("artifact_slot_code_files")
    if decl is None:
        return None
    texts = decl.get("texts") if isinstance(decl, dict) else None
    scalars = {k: decl.get(k) for k in ("ingest_category", "excluded_manifest_name", "manifest_kind")} if isinstance(decl, dict) else {}
    if (not isinstance(texts, dict) or any(not isinstance(texts.get(k), str) or not texts[k].strip() for k in SLOT_CODE_TEXT_KEYS)
            or any(not isinstance(v, str) or not v.strip() for v in scalars.values()) or not scalars):
        raise GuardrailDeclarationError(f"{where}: 须含 ingest_category / excluded_manifest_name / manifest_kind 与 texts.{list(SLOT_CODE_TEXT_KEYS)}")
    manifest_name = scalars["excluded_manifest_name"].strip()
    if "/" in manifest_name or manifest_name.rsplit(".", 1)[-1].lower() in extensions:
        raise GuardrailDeclarationError(f"{where}: excluded_manifest_name 须为不含 / 的非代码文件名")
    return SlotCodeDeclaration(ingest_category=scalars["ingest_category"].strip(), manifest_name=scalars["excluded_manifest_name"].strip(),
                               manifest_kind=scalars["manifest_kind"].strip(),
                               texts=tuple((k, str(texts[k])) for k in SLOT_CODE_TEXT_KEYS))


def _load_b4_value_enums(file_decls: dict[str, Any], record_fm: tuple[str, ...], schema_dir: Path,
                         schema_path: Path) -> tuple[tuple[str, str, frozenset[str]], ...]:
    """AIPOS-F147 件②: 读 record_file.value_enums {字段: 枚举名} 并取各枚举允许值——与 config.schema 同一 schema 目录(hook 给的
    --schema-dir)下的 enums.schema.json, 结构 enums.<名>.values[].value(与 schema_loader.get_enum_values / schema_constants.RecordType
    同一份文件同一结构; 本模块按 --schema-dir 读, 同 config.schema 读法)。段缺 = 不查取值(行为不变); 段在而形不合 / 字段不在
    required_frontmatter / 枚举文件读不出 / 枚举缺或空 = fail-closed。"""
    where = f"config.schema file_declarations.record_file.value_enums at {schema_path}"
    decl = (file_decls.get("record_file") or {}).get("value_enums")
    if decl is None:
        return ()
    if not isinstance(decl, dict) or not decl:
        raise GuardrailDeclarationError(f"{where} must be a non-empty object {{field: enums.schema enum name}}")
    enums_path = Path(schema_dir) / "enums.schema.json"
    try:
        enums = (json.loads(enums_path.read_text(encoding="utf-8")).get("enums") or {})
    except (OSError, ValueError) as exc:
        raise GuardrailDeclarationError(f"{where}: enums.schema unreadable at {enums_path}: {exc.__class__.__name__}: {exc}") from exc

    out: list[tuple[str, str, frozenset[str]]] = []
    for field_name, enum_name in decl.items():
        if field_name not in record_fm or not isinstance(enum_name, str) or not enum_name.strip():
            raise GuardrailDeclarationError(f"{where}: {field_name!r} must be in required_frontmatter {list(record_fm)} "
                                            f"and map to an enums.schema enum name")
        entries = (enums.get(enum_name.strip()) or {}).get("values") if isinstance(enums.get(enum_name.strip()), dict) else None
        values = frozenset(str(e.get("value")) for e in (entries or []) if isinstance(e, dict) and e.get("value"))
        if not values:
            raise GuardrailDeclarationError(f"{where}: enums.schema enum {enum_name!r} declares no values")
        out.append((str(field_name), enum_name.strip(), values))
    return tuple(out)


def _load_b4_exemptions(file_decls: dict[str, Any], schema_path: Path) -> tuple[tuple[str, ...], str, bool, str]:
    """AIPOS-F128: 读 record_file.required_frontmatter_exemptions。段缺 = 无豁免(行为不变); 段在而形不合 = fail-closed。"""
    where = f"config.schema file_declarations.record_file.required_frontmatter_exemptions at {schema_path}"
    decl = (file_decls.get("record_file") or {}).get("required_frontmatter_exemptions")
    if decl is None:
        return (), "", False, ""
    if not isinstance(decl, dict):
        raise GuardrailDeclarationError(f"{where} must be an object")
    slot_keys: tuple[str, ...] = ()
    slot_label = ""
    slot = decl.get("artifact_slot")
    if slot is not None:
        keys = slot.get("project_paths_keys") if isinstance(slot, dict) else None
        label = slot.get("label") if isinstance(slot, dict) else None
        from tools.aipos_cli.workspace_config import PROJECT_ENUM_KEYS, PROJECT_PATH_KEYS

        path_keys = [k for k in PROJECT_PATH_KEYS if k not in PROJECT_ENUM_KEYS and k != "manual_gate_mode"]
        if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in path_keys for k in keys)
                or not isinstance(label, str) or not label.strip()):
            raise GuardrailDeclarationError(
                f"{where}: artifact_slot needs label + project_paths_keys ⊆ project.json path keys {path_keys}"
            )
        slot_keys, slot_label = tuple(keys), label.strip()
    frozen_exempt = False
    frozen_label = ""
    frozen = decl.get("legacy_frozen")
    if frozen is not None:
        label = frozen.get("label") if isinstance(frozen, dict) else None
        if not isinstance(label, str) or not label.strip():
            raise GuardrailDeclarationError(f"{where}: legacy_frozen needs label")
        frozen_exempt, frozen_label = True, label.strip()
    return slot_keys, slot_label, frozen_exempt, frozen_label


# ---------------------------------------------------------------------------
# 件②: 工作区根按文件归属
# ---------------------------------------------------------------------------

def workspace_prefix_for(repo_root: Path, repo_rel_path: str, decls: GuardrailDeclarations,
                         _cache: dict[str, tuple[str, bool]] | None = None) -> tuple[str, bool]:
    """返回 (ws_prefix, found)。ws_prefix 形如 ``2_projects/chris/``, 仓根即工作区根时为 ``""``。

    自文件所在目录向上(含仓根)找最近的同时含 <gov 首段>/ 与 <tasks 首段>/ 的目录。
    """
    parts = [p for p in repo_rel_path.split("/") if p]
    for depth in range(len(parts) - 1, -1, -1):
        candidate_rel = "/".join(parts[:depth])
        if _cache is not None and candidate_rel in _cache:
            hit = _cache[candidate_rel]
            if hit[1]:
                return hit
            continue
        candidate_dir = repo_root / candidate_rel if candidate_rel else repo_root
        found = (candidate_dir / decls.gov_segment).is_dir() and (candidate_dir / decls.tasks_segment).is_dir()
        if _cache is not None:
            _cache[candidate_rel] = (f"{candidate_rel}/" if candidate_rel else "", found)
        if found:
            return (f"{candidate_rel}/" if candidate_rel else "", True)
    return ("", False)


# ---------------------------------------------------------------------------
# AIPOS-F128: B④ 豁免判据(产物槽 / 冻结卡)。按工作区根懒加载, 只在「records 新增且缺必填字段」时才读项目声明。
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _ExemptionContext:
    slots: tuple[tuple[str, str, str], ...]   # (声明键, 仓根相对槽根 无尾斜杠, 依据文案)
    frozen: dict[str, dict[str, Any]]          # legacy_baseline.frozen_tasks 原样
    gov_root: Path


def _repo_rel(repo_root: Path, path: Path) -> str | None:
    try:
        return Path(path).resolve().relative_to(Path(repo_root).resolve()).as_posix().strip("/")
    except ValueError:
        return None  # 落点在本仓之外: 不可能与本仓 staged 文件重叠


def _exemption_context(repo_root: Path, prefix: str, decls: GuardrailDeclarations) -> _ExemptionContext:
    """读工作区根 <repo_root>/<prefix> 的项目声明。读不出 = GuardrailDeclarationError(fail-closed, 调用方拒绝放行)。"""
    gov_root = repo_root / prefix if prefix else repo_root
    slots: list[tuple[str, str, str]] = []
    frozen: dict[str, dict[str, Any]] = {}
    from tools.schema_loader import SchemaLoadError

    if decls.slot_path_keys:
        for key, slot_root, origin in artifact_slot_roots(gov_root, decls, what="B④ 产物槽豁免"):
            rel = _repo_rel(repo_root, slot_root)
            if not rel:
                continue
            slots.append((key, rel, f"project.json paths.{key} → {rel}/<ID>/ ({origin})"))
    if decls.legacy_frozen_exempt:
        from tools.aipos_cli.legacy_baseline import frozen_tasks

        try:
            frozen = frozen_tasks(gov_root)
        except (SchemaLoadError, ValueError, OSError) as exc:
            raise GuardrailDeclarationError(
                f"B④ 冻结卡豁免读不出 {gov_root} 的存量冻结清单(fail-closed): {exc}"
            ) from exc
    return _ExemptionContext(slots=tuple(slots), frozen=frozen, gov_root=gov_root)


def artifact_slot_roots(gov_root: Path, decls: GuardrailDeclarations, *, what: str = "产物槽") -> list[tuple[str, Path, str]]:
    """产物槽根(唯一解析): [(声明键, 槽根绝对路径, 来源 declared|config.schema default)], 键 = record_file.required_frontmatter_exemptions
    .artifact_slot.project_paths_keys, 值读 project.json paths(唯一读取口 workspace_config.project_paths)。槽 = <槽根>/<ID>/**。
    B④ 豁免(AIPOS-F128)与产物槽代码文件处置(AIPOS-F195)同读。读不出 = GuardrailDeclarationError(fail-closed)。"""
    from tools.aipos_cli.workspace_config import project_paths
    from tools.schema_loader import SchemaLoadError

    try:
        declared = project_paths(Path(gov_root))
    except (SchemaLoadError, ValueError, OSError) as exc:
        raise GuardrailDeclarationError(f"{what}读不出 {gov_root} 的 project.json paths 声明(fail-closed): {exc}") from exc
    slots = [(key, Path(declared[key]), "declared" if declared["declared"].get(key) else "config.schema default")
             for key in decls.slot_path_keys]
    from tools.aipos_cli.file_layout import card_roots  # AIPOS-F334: 采用标准之前的卡目录仍是产物槽

    return slots + [(key, base, "declared") for key, base in card_roots(gov_root, tuple(decls.slot_path_keys))
                    if base not in {slot[1] for slot in slots}]


def is_code_file(path: str, decls: GuardrailDeclarations) -> bool:
    """B① 代码文件判据唯一实现: 文件名扩展名(小写)∈ config.schema code_files_blacklist 的 `**/*.<ext>` 扩展名集。"""
    name = str(path).rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return bool(ext) and ext in decls.code_extensions


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def slot_code_files_in_dir(slot_dir: Path, decls: GuardrailDeclarations) -> list[dict[str, Any]]:
    """AIPOS-F195 件①: 报告落点目录(含各级子目录, 不跟随目录符号链接)下的代码文件 [{path(落点相对 posix), sha256, size}], 按路径排序。
    目录不存在 = 空。判据 = is_code_file(唯一)。"""
    root = Path(slot_dir)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = Path(dirpath) / name
            if not is_code_file(name, decls) or not full.is_file():
                continue
            out.append({"path": full.relative_to(root).as_posix(), "sha256": file_sha256(full), "size": full.stat().st_size})
    return sorted(out, key=lambda item: item["path"])


def slot_code_rule_text(slot: str, decls: GuardrailDeclarations | None = None) -> str | None:
    """AIPOS-F195 件①: 报告落点不得放代码文件的规则句(开工稿 / 执行与审计章程同读, 唯一渲染)。声明缺 = None(不出该句)。"""
    decls = decls if decls is not None else load_guardrail_declarations()
    if decls.slot_code is None:
        return None
    return decls.slot_code.text("rule", slot=slot, extensions=", ".join(f".{e}" for e in decls.code_extensions))


def _b4_exemption(file: str, records_prefix: str, ctx: _ExemptionContext,
                  decls: GuardrailDeclarations) -> dict[str, str] | None:
    """返回豁免条目或 None(不豁免 = 照旧拒)。产物槽先判; 槽根下须至少一级 <ID>/ 子目录。"""
    for key, slot_rel, basis in ctx.slots:
        head = f"{slot_rel}/"
        if file.startswith(head) and len(file[len(head):].split("/")) >= 2:
            return {"file": file, "kind": EXEMPT_ARTIFACT_SLOT, "label": decls.slot_label, "basis": basis,
                    "declared_key": key, "task_id": file[len(head):].split("/")[0]}
    if ctx.frozen:
        parts = file[len(records_prefix):].split("/")
        if len(parts) >= 3:
            task_id = parts[1].strip().upper()
            hit = ctx.frozen.get(task_id)
            if hit is not None:
                entry = _repo_rel(ctx.gov_root, Path(hit["manifest_entry"])) or str(hit["manifest_entry"])
                return {"file": file, "kind": EXEMPT_LEGACY_FROZEN, "label": decls.frozen_label,
                        "basis": f"legacy_baseline 清单 {entry} (batch {hit['batch_id']})",
                        "task_id": task_id, "batch_id": str(hit["batch_id"])}
    return None


# ---------------------------------------------------------------------------
# 四检
# ---------------------------------------------------------------------------

def _frontmatter_block(text: str) -> str | None:
    """与原 hook awk 同义: 第一对 ``---`` 行之间的内容; 无 ``---`` 行 → None。"""
    lines = text.split("\n")
    if not any(line == "---" for line in lines):
        return None
    inside = False
    collected: list[str] = []
    seen_open = False
    for line in lines:
        if line == "---":
            if not seen_open:
                seen_open = True
                inside = True
                continue
            if inside:
                break
        elif inside:
            collected.append(line)
    return "\n".join(collected)


def _has_field(text: str, field_name: str) -> bool:
    prefix = f"{field_name}:"
    return any(line.startswith(prefix) for line in text.split("\n"))


def _field_value(text: str, field_name: str) -> str:
    """AIPOS-F147 件②: 与 _has_field 同一定位(首个以 `<字段>:` 起头的行)取标量值, 去首尾空白与成对引号(YAML 单/双引号标量)。"""
    prefix = f"{field_name}:"
    for line in text.split("\n"):
        if line.startswith(prefix):
            value = line[len(prefix):].split(" #", 1)[0].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            return value
    return ""


def record_b4_problems(text: str, decls: GuardrailDeclarations) -> tuple[list[str], list[tuple[str, str, str]]]:
    """B④ 内容判据唯一实现(check_entries 与 AIPOS-F158 记录类型补齐迁移同读): 返回 (缺的必填字段, [(字段, 枚举名, 非法取值)])。
    必填 = config.schema file_declarations.record_file.required_frontmatter; AIPOS-F147 件②: 字段在而取值不在声明枚举内(value_enums)= 同属 B④。"""
    missing = [f for f in decls.record_required_fm if not _has_field(text, f)]
    bad_values = [(f, enum_name, _field_value(text, f)) for f, enum_name, allowed in decls.record_value_enums
                  if f not in missing and _field_value(text, f) not in allowed]
    return missing, bad_values


def _is_legacy_handoff_or_ack(file: str, text: str) -> bool:
    """AIPOS-F320 件②: F318 历史存量交接/签收文件兼容判定。
    文件名匹配 handoff_*.md 或 ack_*.md 且 frontmatter 含合法 handoff_id(非空字符串)但无 record_type。
    新写入文件(F319+)仍强制带 record_type: handoff / handoff_ack——本函数只放行存量无 record_type 的旧文件。"""
    import os
    basename = os.path.basename(file)
    if not (basename.startswith("handoff_") or basename.startswith("ack_")) or not basename.endswith(".md"):
        return False
    # Must have handoff_id field with non-empty value
    handoff_id_value = _field_value(text, "handoff_id")
    if not handoff_id_value:
        return False
    # Must NOT have record_type (new files always have it; this only matches legacy)
    if _has_field(text, "record_type"):
        return False
    return True


def normalize_entries(entries: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """(status, repo_rel_path) 归一: 状态码取首字母映射到 A/M/D; 未知码整体拒(fail-closed)。"""
    out: list[tuple[str, str]] = []
    for status, path in entries:
        code = str(status or "").strip()[:1].upper()
        if code not in _STATUS_NORMALIZE:
            raise ValueError(f"unknown git status code {status!r} for {path!r}")
        if not path:
            raise ValueError("empty path in staged entries")
        out.append((_STATUS_NORMALIZE[code], path))
    return out


def _moved_unchanged(repo_root: Path, target: Path, entries: Iterable[tuple[str, str]]) -> bool:
    """target 是否由同一批里删除的同名文件原样移来(字节一致)。"""
    for status, file in entries:
        if status == STATUS_DELETED and Path(file).name == target.name:
            shown = subprocess.run(["git", "show", f"HEAD:{file}"], cwd=str(repo_root), capture_output=True, timeout=30)
            if shown.returncode == 0 and shown.stdout == target.read_bytes():
                return True
    return False


def check_entries(
    repo_root: Path,
    entries: Iterable[tuple[str, str]],
    decls: GuardrailDeclarations,
    *,
    current_branch: str | None,
) -> GuardrailReport:
    """对「将提交清单」跑 B①–B⑤。entries = [(status, 仓根相对路径)], 内容检查读工作树文件(与原 hook 同义)。"""
    repo_root = Path(repo_root)
    normalized = normalize_entries(entries)
    report = GuardrailReport(checked=len(normalized))
    cache: dict[str, tuple[str, bool]] = {}
    exemption_cache: dict[str, _ExemptionContext] = {}

    def add(file: str, check: str, reason: str) -> None:
        report.violations.append({"file": file, "check": check, "reason": reason})

    for status, file in normalized:
        prefix, found = workspace_prefix_for(repo_root, file, decls, cache)
        report.ws_prefixes[file] = prefix
        if not found:
            report.warnings.append(
                f"WARNING: no governance workspace root found above {file} "
                f"(no ancestor with {decls.gov_segment}/ + {decls.tasks_segment}/); using repo-root prefix"
            )
        gov_docs_prefix = f"{prefix}{decls.gov_docs_rel}/"
        decision_log_prefix = f"{prefix}{decls.decision_log_rel}/"
        records_prefix = f"{prefix}{decls.records_rel}/"
        abs_path = repo_root / file
        on_disk = abs_path.is_file()

        # B①: 代码文件禁止(新增/修改且在盘上; 删除代码文件不拦, 与原 hook ACM 同义)
        if status in (STATUS_ADDED, STATUS_MODIFIED) and on_disk and is_code_file(file, decls):
            add(file, CHECK_B1, "Code file forbidden in governance repo (B①)")

        # B②: 治理文档 .md 须带声明 frontmatter
        if status in (STATUS_ADDED, STATUS_MODIFIED) and on_disk and file.startswith(gov_docs_prefix) and file.endswith(".md"):
            text = abs_path.read_text(encoding="utf-8", errors="replace")
            fm = _frontmatter_block(text)
            required = "|".join(decls.gov_doc_required_fm)
            if status == STATUS_ADDED and _moved_unchanged(repo_root, abs_path, normalized):
                continue  # AIPOS-F337: 归位的旧文档(同一次提交里从别处原样移来), 不算新写
            if fm is None:
                add(file, CHECK_B2, f"Missing frontmatter (B②, required: {required})")
            else:
                for field_name in decls.gov_doc_required_fm:
                    if not _has_field(fm, field_name):
                        add(
                            file,
                            CHECK_B2,
                            f"Missing '{field_name}' field in frontmatter (B②, declared in config.schema file_declarations.governance_doc)",
                        )

        # B③: decision_log/ append-only(只许新增禁修改)
        if decls.decision_log_append_only and status == STATUS_MODIFIED and file.startswith(decision_log_prefix):
            add(file, CHECK_B3, "decision_log/ is append-only, modifications forbidden (B③)")

        # B④: records/** 新增文件必须携机器出生标记
        if status == STATUS_ADDED and on_disk and file.startswith(records_prefix):
            text = abs_path.read_text(encoding="utf-8", errors="replace")
            missing, bad_values = record_b4_problems(text, decls)
            exemption = None
            # AIPOS-F320 件②: F318 历史存量交接/签收文件兼容——
            # 文件名匹配 handoff_*.md 或 ack_*.md 且 frontmatter 含合法 handoff_id 但无 record_type 的存量文件,
            # 按存量交接记录兼容放行(info 说明, 不 BLOCK)。
            # 任何其他缺失 record_type 或非法 record_type 的记录文件仍严格 fail-closed 拦截。
            # F319+ 新生成的 handoff/ack 文件继续强制携带 record_type: handoff / handoff_ack。
            if missing and _is_legacy_handoff_or_ack(file, text):
                report.warnings.append(
                    f"INFO: Legacy F318 handoff/ack file '{file}' lacks record_type but has valid handoff_id; "
                    f"B④ legacy compatibility bypass (AIPOS-F320)"
                )
                missing = []  # clear missing to prevent B④ violation
                bad_values = []
            # AIPOS-F128: 缺字段(F147: 或取值非法)时才看豁免(产物槽 / 冻结卡); 找不到工作区根 = 无项目声明可读 = 不豁免
            if (missing or bad_values) and found and (decls.slot_path_keys or decls.legacy_frozen_exempt):
                if prefix not in exemption_cache:
                    exemption_cache[prefix] = _exemption_context(repo_root, prefix, decls)
                exemption = _b4_exemption(file, records_prefix, exemption_cache[prefix], decls)
            if exemption is not None:
                report.exemptions.append(exemption)
            else:
                for field_name in missing:
                    add(
                        file,
                        CHECK_B4,
                        f"New record lacks required field '{field_name}' (B④, declared in config.schema file_declarations.record_file)",
                    )
                for field_name, enum_name, value in bad_values:
                    add(
                        file,
                        CHECK_B4,
                        f"New record field '{field_name}' value {value!r} not in enums.schema {enum_name} "
                        f"(B④, declared in config.schema file_declarations.record_file.value_enums)",
                    )

    # B⑤ (AIPOS-F29): 治理仓 HEAD 必须是 main
    report.branch = current_branch
    report.branch_ok = current_branch == MAIN_BRANCH
    return report


def git_current_branch(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo_root), check=True, capture_output=True, text=True, timeout=30,
    )
    return result.stdout.strip()


def git_toplevel(path: Path) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(path), check=True, capture_output=True, text=True, timeout=30,
    )
    return Path(result.stdout.strip())


def read_staged_entries_from_bytes(raw: bytes) -> list[tuple[str, str]]:
    """解析 ``git diff --cached --name-status --no-renames -z`` 输出: status\\0path\\0..."""
    tokens = [t for t in raw.split(b"\0")]
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        raise ValueError(f"malformed name-status -z stream ({len(tokens)} tokens)")
    entries: list[tuple[str, str]] = []
    for i in range(0, len(tokens), 2):
        entries.append((tokens[i].decode("utf-8", errors="surrogateescape"), tokens[i + 1].decode("utf-8", errors="surrogateescape")))
    return entries


def read_staged_entries(repo_root: Path) -> list[tuple[str, str]]:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--cached", "--name-status", "--no-renames", "-z"],
        cwd=str(repo_root), check=True, capture_output=True, timeout=30,
    )
    return read_staged_entries_from_bytes(result.stdout)


def manifest_entries(manifest: dict[str, Any]) -> list[tuple[str, str]]:
    """governance_commit.collect_commit_manifest 清单 → (status, repo_path)。untracked_selected = 新增。"""
    mapping = {"modified": STATUS_MODIFIED, "added": STATUS_ADDED, "deleted": STATUS_DELETED, "untracked_selected": STATUS_ADDED}
    out: list[tuple[str, str]] = []
    for item in manifest.get("files", []):
        status = mapping.get(str(item.get("status")))
        if status is None:
            raise ValueError(f"unknown manifest status {item.get('status')!r} for {item.get('repo_path')!r}")
        out.append((status, str(item["repo_path"])))
    return out


# ---------------------------------------------------------------------------
# 文案(hook 与 governance-commit 同源)
# ---------------------------------------------------------------------------

def format_exemptions(report: GuardrailReport, decls: GuardrailDeclarations) -> list[str]:
    """AIPOS-F128 件③: 「B④ 豁免: 产物槽 N、冻结卡 M」+ 按依据分组计数(hook / 预演 / 正式提交同源文案)。
    豁免声明缺省(无豁免规则)时不出声 —— 行为与文案均不变。"""
    if not (decls.slot_path_keys or decls.legacy_frozen_exempt):
        return []
    counts = report.exemption_counts()
    lines = [
        f"B④ 豁免: {decls.slot_label or EXEMPT_ARTIFACT_SLOT} {counts[EXEMPT_ARTIFACT_SLOT]}、"
        f"{decls.frozen_label or EXEMPT_LEGACY_FROZEN} {counts[EXEMPT_LEGACY_FROZEN]}"
        " (config.schema file_declarations.record_file.required_frontmatter_exemptions; 只免 B④ 必填字段)"
    ]
    grouped: dict[tuple[str, str], int] = {}
    for item in report.exemptions:
        key = (item["label"], item["basis"])
        grouped[key] = grouped.get(key, 0) + 1
    for (label, basis), n in sorted(grouped.items()):
        lines.append(f"  {label} 依据 {basis}: {n} file(s)")
    return lines


def format_report(report: GuardrailReport, decls: GuardrailDeclarations) -> str:
    lines: list[str] = []
    lines.append(f"🔍 AIPOS-R6M/F79D: governance guardrails (declarations: {decls.schema_path}; ws_prefix per file)")
    for file in sorted(report.ws_prefixes):
        lines.append(f"  ws_prefix: {file} → {report.ws_prefixes[file] or '<repo-root>/'}")
    for warning in report.warnings:
        lines.append(f"  {warning}")
    lines.extend(f"  {line}" for line in format_exemptions(report, decls))
    if not report.branch_ok:
        lines.extend([
            "",
            "❌ BLOCKED: Governance repo commit must be on 'main' branch (AIPOS-F29 大项C)",
            "",
            f"Current branch: {report.branch}",
            "",
            "治理仓永远停 main, 卡分支只开在产品仓。",
            "下一步: 切回 main 分支后重试提交",
            "  git checkout main",
        ])
    if report.violations:
        lines.extend([
            "",
            "❌ BLOCKED: Governance repo commit violates AIPOS-R6M + F29 file-level guardrails",
            "",
            "Violations:",
        ])
        for v in report.violations:
            lines.append(f"  - {v['file']}: {v['reason']}")
        lines.extend([
            "",
            "Guardrails (AIPOS-R6M 大项B + AIPOS-A1 声明驱动 + F29 大项C; 单源 tools/aipos_cli/governance_guardrails.py):",
            f"  ① Code files forbidden in governance repo (config.schema code_files_blacklist: {', '.join(decls.code_extensions)})",
            "  ② Governance docs require frontmatter with declared fields:",
            f"     Required fields (from config.schema file_declarations.governance_doc): {'|'.join(decls.gov_doc_required_fm)}",
            "     ---",
            "     status: active",
            "     ---",
            "  ③ decision_log/ is append-only (modifications forbidden)",
            f"  ④ New records require declared fields (from config.schema file_declarations.record_file): {'|'.join(decls.record_required_fm)}",
            *([f"     Field values must be in enums.schema (file_declarations.record_file.value_enums): "
               + ", ".join(f"{f} ∈ {e}" for f, e, _v in decls.record_value_enums)] if decls.record_value_enums else []),
            "  ⑤ Governance repo must be on 'main' branch (F29)",
        ])
    if report.ok:
        lines.append("✅ All governance guardrails passed. Commit allowed.")
    return "\n".join(lines)


def run_guardrails(
    repo_root: Path,
    entries: Iterable[tuple[str, str]],
    *,
    schema_dir: Path | None = None,
    current_branch: str | None = None,
) -> tuple[GuardrailReport, GuardrailDeclarations, str]:
    """一次调用: 读声明 → 四检 → 文案。current_branch 缺省从 repo_root 读。"""
    decls = load_guardrail_declarations(schema_dir)
    branch = current_branch if current_branch is not None else git_current_branch(repo_root)
    report = check_entries(repo_root, entries, decls, current_branch=branch)
    return report, decls, format_report(report, decls)


# ---------------------------------------------------------------------------
# hook 入口: python3 -m tools.aipos_cli.governance_guardrails --repo-root <git root> --staged-stdin
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="tools.aipos_cli.governance_guardrails",
        description="AIPOS-F79D: 治理仓提交门四检(hook 调用面; 规则单源, 与 lybra governance-commit --dry-run 同判据)",
    )
    parser.add_argument("--repo-root", required=True, help="治理仓 git 根(git rev-parse --show-toplevel)")
    parser.add_argument("--schema-dir", default=None, help="config.schema 所在目录(缺省: LYBRA_SCHEMA_DIR / 运行代码仓 schema/)")
    parser.add_argument("--staged-stdin", action="store_true", help="从 stdin 读 `git diff --cached --name-status --no-renames -z` 输出")
    parser.add_argument("--json", action="store_true", help="附加输出 JSON 报告")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    try:
        if args.staged_stdin:
            entries = read_staged_entries_from_bytes(sys.stdin.buffer.read())
        else:
            entries = read_staged_entries(repo_root)
    except (ValueError, subprocess.CalledProcessError) as exc:
        print(f"❌ BLOCKED: cannot read staged entries: {exc}")
        return 1

    if not entries:
        print("✅ No files to check.")
        return 0

    try:
        report, decls, text = run_guardrails(
            repo_root, entries, schema_dir=Path(args.schema_dir) if args.schema_dir else None
        )
    except (GuardrailDeclarationError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"❌ BLOCKED: {exc}")
        return 1
    print(text)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
