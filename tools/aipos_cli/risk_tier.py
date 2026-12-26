"""AIPOS-F302 (P2-4, P0-A): Single-source risk-tiered audit classifier and defect triage engine.

Provides:
- `classify_task_risk(governance_root, card_or_task_id, *, changed_paths=None)`:
  Deterministically derives `floor_tier` (`L1_LOW` / `L2_STANDARD` / `L3_HIGH`) from
  card metadata, `next_resolver.card_independent_audit`, and schema-declared high-risk
  path patterns. Allows explicit `risk_tier` upgrades; fail-closed rejects invalid values
  (`RISK_TIER_INVALID`) and downgrades below `floor_tier` (`RISK_TIER_DOWNGRADE_FORBIDDEN`).
  Legacy cards omitting `risk_tier` default to `floor_tier` (100% backward compatible).
- `triage_defect(defect_code, *, detail=None)`:
  Classifies a defect code against schema-declared `defect_triage` tables into
  `non_blocking_parallel` (formal metadata/header correction) or `blocking_substantive`
  (real failures, safety redlines, boundary violations). Any unregistered/unknown defect
  code is fail-closed classified as `blocking_substantive`.
- `risk_tier_problems(metadata, repo_root=None)`:
  Single-source validator hook for `draft_validator.py`.
- `render_risk_tier_anchor_line(governance_root, source_metadata, *, lang="zh")`:
  Single-source forensic anchor guidance line for `audit_derivation.py`.
- `run_audit_classify_cli(args)` / `run_audit_triage_defect_cli(args)`:
  Thin CLI entrypoints for `lybra audit classify` and `lybra audit triage-defect`.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

RISK_TIER_VERB = "lybra_risk_tier"
RISK_TIER_ENUM = "audit_risk_tier"
DISPOSITION_ENUM = "form_correction_disposition"

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


class RiskTierError(ValueError):
    """Fail-closed error raised on invalid/downgraded risk_tier or missing task card."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        self.code = str(code)
        self.detail = str(message)
        self.details = dict(details or {})
        super().__init__(f"{self.code}: {self.detail}")


def risk_tier_declaration() -> dict[str, Any]:
    """Read and validate `verbs.lybra_risk_tier` from `schema/verbs.schema.json` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    verbs = load_schema("verbs", code_repo_schema_root()).get("verbs") or {}
    decl = verbs.get(RISK_TIER_VERB)
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"verbs.schema.json missing verbs.{RISK_TIER_VERB}")
    for key in ("high_risk_path_patterns", "defect_triage", "error_codes", "exit_codes", "texts"):
        if key not in decl:
            raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.{key} is missing")
    patterns = decl.get("high_risk_path_patterns")
    if not isinstance(patterns, list) or not patterns or not all(isinstance(p, str) and p.strip() for p in patterns):
        raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.high_risk_path_patterns must be a non-empty list of strings")
    triage = decl.get("defect_triage")
    if not isinstance(triage, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.defect_triage must be an object")
    for sub in ("default_unknown_disposition", "non_blocking_parallel", "blocking_substantive"):
        if sub not in triage:
            raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.defect_triage.{sub} is missing")
    return decl


def risk_tier_ranks() -> dict[str, int]:
    """Read ordered tier->rank map from `schema/enums.schema.json` `audit_risk_tier` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    enums = load_schema("enums", code_repo_schema_root()).get("enums") or {}
    entry = enums.get(RISK_TIER_ENUM)
    values = entry.get("values") if isinstance(entry, dict) else None
    if not isinstance(values, list) or len(values) != 3:
        raise SchemaLoadError(f"enums.schema.json enums.{RISK_TIER_ENUM}.values must declare 3 ordered tiers")
    ranks: dict[str, int] = {}
    for idx, item in enumerate(values, start=1):
        if not isinstance(item, dict) or not isinstance(item.get("value"), str) or not item["value"].strip():
            raise SchemaLoadError(f"enums.schema.json enums.{RISK_TIER_ENUM}.values[{idx - 1}] missing string value")
        rank = item.get("rank", idx)
        if not isinstance(rank, int) or isinstance(rank, bool):
            raise SchemaLoadError(f"enums.schema.json enums.{RISK_TIER_ENUM}.values[{idx - 1}].rank must be int")
        ranks[item["value"].strip()] = rank
    if len(set(ranks.values())) != 3:
        raise SchemaLoadError(f"enums.schema.json enums.{RISK_TIER_ENUM} ranks must be strictly distinct")
    return ranks


def risk_tier_order() -> tuple[str, str, str]:
    """Return `(low_tier, standard_tier, high_tier)` ordered by schema rank."""
    ranks = risk_tier_ranks()
    ordered = tuple(k for k, _ in sorted(ranks.items(), key=lambda kv: kv[1]))
    return ordered[0], ordered[1], ordered[2]


def form_correction_dispositions() -> tuple[str, ...]:
    """Read `form_correction_disposition` enum values from `schema/enums.schema.json`."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    enums = load_schema("enums", code_repo_schema_root()).get("enums") or {}
    entry = enums.get(DISPOSITION_ENUM)
    values = entry.get("values") if isinstance(entry, dict) else None
    if not isinstance(values, list) or len(values) < 2:
        raise SchemaLoadError(f"enums.schema.json enums.{DISPOSITION_ENUM}.values invalid")
    out = tuple(str(item["value"]).strip() for item in values if isinstance(item, dict) and isinstance(item.get("value"), str))
    if len(out) < 2:
        raise SchemaLoadError(f"enums.schema.json enums.{DISPOSITION_ENUM}.values invalid")
    return out


def risk_tier_exit_code(exit_key: str) -> int:
    """Exit code for `lybra_risk_tier` projected from `schema/verbs.schema.json` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError

    exit_codes = risk_tier_declaration().get("exit_codes") or {}
    entry = exit_codes.get(exit_key)
    if not isinstance(entry, dict) or not isinstance(entry.get("code"), int) or isinstance(entry.get("code"), bool):
        raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.exit_codes.{exit_key}.code invalid")
    return int(entry["code"])


def _risk_tier_texts(lang: str) -> dict[str, str]:
    """Read bilingual texts block for `lybra_risk_tier` via single-source `i18n.texts`."""
    from tools.aipos_cli.i18n import texts as i18n_texts

    decl = risk_tier_declaration()
    return i18n_texts(decl.get("texts"), lang, where=f"verbs.schema.json verbs.{RISK_TIER_VERB}.texts")


def _sanitize_en_detail(detail: Any) -> str:
    """Strip CJK characters from lower-level details when rendering English messages."""
    raw = str(detail or "").strip()
    if not raw or not _CJK_RE.search(raw):
        return raw or "(none)"
    cleaned = _CJK_RE.sub("", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :;,.-()")
    return cleaned or "details omitted (see structured fields)"


def _collect_card_paths(card: dict[str, Any], changed_paths: list[str] | tuple[str, ...] | None) -> list[str]:
    """Collect declared `lane.paths` and explicit `changed_paths` for high-risk path matching."""
    collected: list[str] = []
    lane = card.get("lane")
    if isinstance(lane, dict):
        lane_paths = lane.get("paths")
        if isinstance(lane_paths, list):
            for item in lane_paths:
                s = str(item or "").strip()
                if s:
                    collected.append(s)
        elif isinstance(lane_paths, str) and lane_paths.strip():
            collected.append(lane_paths.strip())
    if changed_paths:
        for item in changed_paths:
            s = str(item or "").strip()
            if s:
                collected.append(s)
    return collected


def _load_card_metadata(governance_root: Path | str | None, card_or_task_id: dict[str, Any] | str, *, lang: str = "en") -> tuple[str, dict[str, Any]]:
    """Resolve card metadata dict from either an in-memory dict or a task_id in queue."""
    texts = _risk_tier_texts(lang)
    if isinstance(card_or_task_id, dict):
        task_id = str(card_or_task_id.get("task_id") or "").strip()
        return task_id, card_or_task_id

    task_id = str(card_or_task_id or "").strip()
    if not task_id or governance_root is None:
        raise RiskTierError(
            "TASK_NOT_FOUND",
            str(texts["err_task_not_found"]).format(task_id=task_id or "(empty)"),
            details={"task_id": task_id},
        )
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter
    from tools.aipos_cli.task_loader import AmbiguousTaskCard, find_task_card

    try:
        card_path, _state = find_task_card(Path(governance_root), task_id)
    except AmbiguousTaskCard as exc:
        detail = _sanitize_en_detail(exc) if lang == "en" else str(exc)
        raise RiskTierError("TASK_NOT_FOUND", detail, details={"task_id": task_id}) from exc
    if card_path is None:
        raise RiskTierError(
            "TASK_NOT_FOUND",
            str(texts["err_task_not_found"]).format(task_id=task_id),
            details={"task_id": task_id},
        )
    metadata, _body, _warnings = parse_markdown_frontmatter(card_path.read_text(encoding="utf-8"))
    resolved_id = str(metadata.get("task_id") or task_id).strip()
    return resolved_id, metadata


def classify_task_risk(
    governance_root: Path | str | None,
    card_or_task_id: dict[str, Any] | str,
    *,
    changed_paths: list[str] | tuple[str, ...] | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Deterministically classify a card's risk tier (`L1_LOW`, `L2_STANDARD`, `L3_HIGH`).

    Upgrade is allowed when `risk_tier` is explicitly declared higher than `floor_tier`;
    downgrade below `floor_tier` is fail-closed rejected with `RISK_TIER_DOWNGRADE_FORBIDDEN`;
    unknown `risk_tier` values are fail-closed rejected with `RISK_TIER_INVALID`.
    """
    from tools.aipos_cli.next_resolver import card_independent_audit

    decl = risk_tier_declaration()
    ranks = risk_tier_ranks()
    low_tier, standard_tier, high_tier = risk_tier_order()
    texts = _risk_tier_texts(lang)

    task_id, card = _load_card_metadata(governance_root, card_or_task_id, lang=lang)

    high_triggers: list[str] = []
    owner_verify = card.get("owner_verify")
    if owner_verify is True or (isinstance(owner_verify, str) and owner_verify.strip().lower() == "required"):
        high_triggers.append("owner_verify=required")

    if card.get("needs_owner") is True:
        high_triggers.append("needs_owner=true")

    task_class = str(card.get("task_class") or "").strip().lower()
    if task_class == "complex":
        high_triggers.append("task_class=complex")

    req_caps = card.get("requires_capabilities")
    if (isinstance(req_caps, list) and len(req_caps) > 0) or (isinstance(req_caps, str) and req_caps.strip()):
        high_triggers.append("requires_capabilities_non_empty")

    patterns = [str(p).strip() for p in decl["high_risk_path_patterns"]]
    candidate_paths = _collect_card_paths(card, changed_paths)
    matched_patterns: list[str] = []
    for raw_path in candidate_paths:
        norm_path = raw_path.replace("\\", "/").lower()
        for pat in patterns:
            if pat.lower() in norm_path:
                marker = f"high_risk_path:{pat}"
                if marker not in matched_patterns:
                    matched_patterns.append(marker)
    high_triggers.extend(matched_patterns)

    reasons: list[str] = []
    if high_triggers:
        floor_tier = high_tier
        reasons.extend(high_triggers)
    else:
        ind_audit = card_independent_audit(card)
        if ind_audit or task_class == "standard":
            floor_tier = standard_tier
            if ind_audit:
                reasons.append("independent_audit=true")
            if task_class == "standard":
                reasons.append("task_class=standard")
        else:
            floor_tier = low_tier
            reasons.append("low_risk_default")

    raw_declared = card.get("risk_tier")
    if raw_declared in (None, ""):
        declared_tier: str | None = None
        effective_tier = floor_tier
    else:
        if not isinstance(raw_declared, str) or raw_declared.strip() not in ranks:
            allowed_str = ", ".join(risk_tier_order())
            raise RiskTierError(
                "RISK_TIER_INVALID",
                str(texts["err_risk_tier_invalid"]).format(declared=raw_declared, allowed=allowed_str),
                details={"task_id": task_id, "declared_tier": raw_declared, "allowed": list(risk_tier_order())},
            )
        declared_tier = raw_declared.strip()
        if ranks[declared_tier] < ranks[floor_tier]:
            raise RiskTierError(
                "RISK_TIER_DOWNGRADE_FORBIDDEN",
                str(texts["err_risk_tier_downgrade"]).format(
                    declared=declared_tier,
                    floor=floor_tier,
                    reasons=", ".join(reasons),
                ),
                details={
                    "task_id": task_id,
                    "declared_tier": declared_tier,
                    "floor_tier": floor_tier,
                    "reasons": list(reasons),
                },
            )
        effective_tier = declared_tier
        if ranks[declared_tier] > ranks[floor_tier]:
            reasons.append(f"upgraded_by_declaration:{floor_tier}->{declared_tier}")

    effective_rank = ranks[effective_tier]
    independent_audit_required = effective_rank >= ranks[standard_tier]
    incremental_evidence_reuse = effective_tier == standard_tier
    full_audit_required = effective_tier == high_tier

    return {
        "task_id": task_id,
        "floor_tier": floor_tier,
        "declared_tier": declared_tier,
        "effective_tier": effective_tier,
        "reasons": reasons,
        "independent_audit_required": independent_audit_required,
        "incremental_evidence_reuse": incremental_evidence_reuse,
        "full_audit_required": full_audit_required,
    }


# ---------------------------------------------------------------------------
# AIPOS-F336: tier of the actual change (declared patterns: verbs.lybra_risk_tier.change_tier)
# ---------------------------------------------------------------------------

_GIT_TIMEOUT = 120
_SCRIPT_FILES = ("*.js", "*.mjs", "*.ts", "*.jsx", "*.tsx", "*.vue")
_ASSET_VERSION_RE = re.compile(r"(\.(?:js|css|png|svg))(?:\?[\w.=&-]*|\(v='[^']*'\))")
_COMMENT_RE = re.compile(r"<!--.*?-->|/\*.*?\*/|(?:^|(?<=\s))//.*$")
_NON_ASCII_TEXT_RE = re.compile(r"[^\x00-\x7f]+(?:[ \w,.:%-]*[^\x00-\x7f]+)*")
_QUOTED_RE = re.compile(r"""(["'`])((?:(?!\1)[^\\]|\\.)+)\1""")
_PLAIN_WORDS_RE = re.compile(r"[A-Za-z][A-Za-z0-9,.!?:' -]* [A-Za-z0-9,.!?:' -]*")
_TAG_TEXT_RE = re.compile(r">[^<>{}$]*[A-Za-z][^<>{}$]*<")
_MAX_LINE = 5000
_LOW_KINDS = ("tests", "docs", "images", "graphics", "styles", "wording", "page_markup", "page_script")  # first match wins


def change_tier_declaration(governance_root: Path | str | None = None) -> dict[str, Any]:
    """Compiled `change_tier` patterns, plus the project's own high-risk additions (project.json `audit_risk`, raise only)."""
    from tools.aipos_cli.low_tier import compile_rules
    from tools.schema_loader import SchemaLoadError

    decl = risk_tier_declaration().get("change_tier")
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.change_tier is missing")
    lists = ("high_paths", "high_paths_any_kind", *_LOW_KINDS, "never_low")
    single = ("test_weakening", "device_file")
    try:
        out: dict[str, Any] = {k: [re.compile(p, re.I) for p in decl[k]] for k in lists}
        out.update({k: re.compile(decl[k], re.I) for k in single})
        out["high_content"] = {name: re.compile(p, re.I) for name, p in decl["high_content"].items()}
        out["always_audited_repo_files"] = [str(p) for p in decl["always_audited_repo_files"]]
        out["max_diff_bytes"] = int(decl["max_diff_bytes"])
        out["project_field"] = str(decl["project_field"])
        out["harmless"] = compile_rules(decl["harmless"])
    except (KeyError, TypeError, AttributeError, re.error) as exc:
        raise SchemaLoadError(f"verbs.schema.json verbs.{RISK_TIER_VERB}.change_tier invalid: {type(exc).__name__}: {exc}") from exc
    extra = project_audit_risk(governance_root, field=out["project_field"]) if governance_root is not None else {}
    out["high_paths_any_kind"] = out["high_paths_any_kind"] + [re.compile(p, re.I) for p in extra.get("high_paths") or []]
    out["project_high_content"] = [re.compile(p, re.I) for p in extra.get("high_content") or []]
    return out


def project_audit_risk(governance_root: Path | str, *, field: str = "audit_risk", project: dict[str, Any] | None = None) -> dict[str, Any]:
    """The project's own high-risk patterns `{high_paths, high_content}` (single reader; absent = {}; bad shape = ValueError)."""
    from tools.aipos_cli.workspace_config import read_project_json

    raw = (project if project is not None else read_project_json(governance_root)).get(field)
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - {"high_paths", "high_content", "owner_ref"}:
        raise ValueError(f"project.json {field}: only high_paths / high_content / owner_ref are allowed")
    for key in ("high_paths", "high_content"):
        values = raw.get(key) or []
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"project.json {field}.{key}: must be a list of non-empty patterns")
        for value in values:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"project.json {field}.{key}: {value!r} is not a valid pattern ({exc})") from exc
    return dict(raw)


def set_project_audit_risk(project_root: Path | str, *, high_paths: list[str], high_content: list[str], owner_ref: str,
                           dry_run: bool = True) -> dict[str, Any]:
    """`lybra project set-audit-risk`: replace the project's own high-risk patterns (they only raise a tier); ValueError = nothing written."""
    from tools.aipos_cli.workspace_config import project_json_path, update_project_json

    if not owner_ref.strip() or "\n" in owner_ref:
        raise ValueError("--owner-ref must be a non-empty single line")
    value = {"high_paths": list(high_paths), "high_content": list(high_content), "owner_ref": owner_ref.strip()}
    field = str(risk_tier_declaration()["change_tier"]["project_field"])
    outcome = update_project_json(project_root, lambda data: data.__setitem__(field, value), dry_run=dry_run,
                                  verify=lambda root, *, project=None: project_audit_risk(root, field=field, project=project))
    return {**outcome, "project_json": str(project_json_path(project_root)), field: value}


def _git_run(repo: Path, *argv: str, ok: tuple[int, ...] = (0,)) -> Any:
    import subprocess

    done = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, timeout=_GIT_TIMEOUT)
    if done.returncode not in ok:
        raise RuntimeError(f"git {argv[0]}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return done


def _git_bytes(repo: Path, *argv: str) -> bytes:
    return _git_run(repo, *argv).stdout


def _changed_files(repo: Path, base: str, commit: str, max_bytes: int) -> list[dict[str, Any]]:
    """[{path, status, mode_changed, binary, hunks: [(removed, added)]}] of `base..commit` (no rename folding, no filters)."""
    common = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color")
    raw = _git_bytes(repo, *common, "--raw", "-z", "--no-abbrev", base, commit).decode("utf-8", "surrogateescape").split("\0")
    files: list[dict[str, Any]] = []
    for meta, path in zip(raw[0::2], raw[1::2]):
        old_mode, new_mode, _old, _new, status = meta.lstrip(":").split(" ")
        plain = {"100644", "100755"} if status == "A" else {old_mode, "000000"}
        files.append({"path": path, "status": status, "hunks": [], "binary": False,
                      "mode_changed": new_mode not in plain or old_mode in ("120000", "160000")})
    patch = _git_bytes(repo, *common, "-U0", base, commit)
    if len(patch) > max_bytes:
        raise RuntimeError(f"diff larger than {max_bytes} bytes")
    index, in_hunk = -1, False
    for line in patch.decode("utf-8", "replace").split("\n"):
        if line.startswith("diff --git "):  # same order as --raw; hunk lines never start with "d"
            index, in_hunk = index + 1, False
        elif line.startswith("@@"):
            files[index]["hunks"].append(([], []))
            in_hunk = True
        elif not in_hunk:
            files[index]["binary"] = files[index]["binary"] or line.startswith(("Binary files ", "GIT binary patch"))
        elif line.startswith(("-", "+")):
            files[index]["hunks"][-1][line[0] == "+"].append(line[1:])
    if index + 1 != len(files):
        raise RuntimeError(f"diff lists {index + 1} files, expected {len(files)}")
    return files


def _skeleton(line: str, *, markup: bool, risky: Any) -> str:
    """The line without what a reader sees: wording, comments and asset version suffixes are blanked, code stays."""
    if len(line) > _MAX_LINE:  # kept whole, so matching stays fast
        return line.strip()
    line = _ASSET_VERSION_RE.sub(r"\1", _COMMENT_RE.sub("", line))
    line = _NON_ASCII_TEXT_RE.sub("~", line)
    line = _QUOTED_RE.sub(lambda m: f"{m.group(1)}~{m.group(1)}"
                          if m.group(2) == "~" or (_PLAIN_WORDS_RE.fullmatch(m.group(2)) and not risky(m.group(2))) else m.group(0), line)
    if markup:
        line = _TAG_TEXT_RE.sub(lambda m: m.group(0) if risky(m.group(0)) else ">~<", line)
    return line.strip()


def _file_kind(path: str, decl: dict[str, Any]) -> str:
    if any(p.search(path) for p in decl["never_low"]):
        return "code"
    return next((kind for kind in _LOW_KINDS if any(p.search(path) for p in decl[kind])), "code")


def _file_reasons(item: dict[str, Any], kind: str, decl: dict[str, Any], harmless: bool) -> tuple[list[str], list[str]]:
    """(high reasons, not-low reasons) of one changed file. `harmless` = low_tier recognised the whole change; nothing else is low."""
    path = item["path"]
    high = ["high_path"] if any(p.search(path) for p in decl["high_paths_any_kind"]) else []
    mid: list[str] = []
    removed = [ln for r, _a in item["hunks"] for ln in r]
    added = [ln for _r, a in item["hunks"] for ln in a]
    if any(p.search(ln) for p in decl["project_high_content"] for ln in removed + added):
        high.append("project_high_content")
    if item["mode_changed"]:
        mid.append("file_mode")

    def risky(text: str) -> bool:
        return any(p.search(text) for p in decl["high_content"].values())

    if kind == "tests":
        if item["status"] == "D":
            mid.append("test_removed")
        elif not harmless:
            mid.append("test_rewritten" if removed else "test_unconfirmed")
        if any(decl["test_weakening"].search(ln) for ln in added):
            mid.append("test_weakened")
        return high, mid
    if kind == "docs":
        return high, mid if harmless else mid + ["doc_unconfirmed"]
    if any(p.search(path) for p in decl["high_paths"]):
        high.append("high_path")
    if kind == "code":
        high += [f"high_content:{name}" for name, p in decl["high_content"].items() if any(p.search(ln) for ln in removed + added)]
        return high, mid + ["code"]
    if harmless:
        return high, mid
    if item["binary"]:
        return high, mid + ["binary"]
    markup = kind == "page_markup"
    hunks = [([s for s in (_skeleton(ln, markup=markup, risky=risky) for ln in r) if s],
              [s for s in (_skeleton(ln, markup=markup, risky=risky) for ln in a) if s]) for r, a in item["hunks"]]
    logic = [ln for r, a in hunks if r != a for ln in (*r, *a)]
    high += [f"high_content:{name}" for name, p in decl["high_content"].items() if any(p.search(ln) for ln in logic)]
    return high, mid + ["page_behaviour"]


def _is_harmless(repo: Path, base: str, commit: str, item: dict[str, Any], kind: str, decl: dict[str, Any]) -> bool:
    """Read both sides of one changed file and ask low_tier; a file that cannot be read as text is not harmless."""
    from tools.aipos_cli.low_tier import harmless

    def used_by_scripts(names: Any) -> bool:
        argv = ["grep", "-q", "-w", "-F", *(part for name in names for part in ("-e", name)), commit, "--", *_SCRIPT_FILES]
        return _git_run(repo, *argv, ok=(0, 1)).returncode == 0

    if kind == "code" or item["mode_changed"] or (item["binary"] and kind not in ("docs", "images")):
        return False
    sides: list[str | None] = [None, None]
    if kind not in ("docs", "images", "wording", "page_script"):  # those are judged by path or by changed lines
        try:
            sides = [None if item["status"] == gone else _git_bytes(repo, "cat-file", "blob", f"{sha}:{item['path']}").decode("utf-8")
                     for sha, gone in ((base, "A"), (commit, "D"))]
        except UnicodeDecodeError:
            return False
    elif kind == "page_script" and item["status"] != "M":
        return False
    return harmless(kind, item["path"], *sides, item["hunks"], decl["harmless"], used_by_scripts=used_by_scripts)


def classify_change(repo: Path | str, base: str, commit: str, *, declared: Any = None,
                    governance_root: Path | str | None = None) -> dict[str, Any]:
    """AIPOS-F336: tier of what `base..commit` really changes (single implementation; read-only git).

    Card labels are not consulted; `declared` (card `risk_tier`) can only raise. Anything that cannot be judged is the
    standard tier (independent audit). Returns {tier, reasons: [{path, why}], files, undetermined}."""
    ranks, (low, standard, high) = risk_tier_ranks(), risk_tier_order()
    undetermined = {"tier": standard, "files": 0}
    try:
        decl = change_tier_declaration(governance_root)
        repo = Path(repo)
        changed = _changed_files(repo, base, commit, decl["max_diff_bytes"])
        if not changed:
            return {**undetermined, "reasons": [{"path": "", "why": "no_change"}], "undetermined": "no_change"}

        highs: list[dict[str, str]] = []
        mids: list[dict[str, str]] = []
        for item in changed:
            kind = _file_kind(item["path"], decl)
            why_high, why_mid = _file_reasons(item, kind, decl, _is_harmless(repo, base, commit, item, kind, decl))
            highs += [{"path": item["path"], "why": w} for w in dict.fromkeys(why_high)]
            mids += [{"path": item["path"], "why": w} for w in dict.fromkeys(why_mid)]
        for item in [] if highs else changed:  # code that talks to a device: any line of that file may change what it does to it
            path = item["path"]
            if _file_kind(path, decl) == "code" and not item["binary"] and not item["mode_changed"]:
                whole = _git_bytes(repo, "cat-file", "blob", f"{base if item['status'] == 'D' else commit}:{path}")
                if decl["device_file"].search(whole.decode("utf-8", "replace")):
                    highs.append({"path": path, "why": "high_content:device"})
        tree = _git_bytes(repo, "ls-tree", "--name-only", commit, "--", *decl["always_audited_repo_files"])
        if tree.strip():
            mids.append({"path": tree.decode("utf-8", "replace").split("\n")[0], "why": "always_audited_repo"})
    except Exception as exc:  # any failure to judge = independent audit, never a direct merge
        detail = f"{type(exc).__name__}: {exc}"[:300]
        return {**undetermined, "reasons": [{"path": "", "why": "undetermined"}], "undetermined": detail}
    tier, reasons = (high, highs) if highs else (standard, mids) if mids else (low, [])
    if declared not in (None, ""):
        value = str(declared).strip()
        if value not in ranks:
            tier, reasons = max(tier, standard, key=ranks.__getitem__), [*reasons, {"path": "", "why": "declared"}]
        elif ranks[value] > ranks[tier]:
            tier, reasons = value, [*reasons, {"path": "", "why": "declared"}]
    return {"tier": tier, "files": len(changed), "reasons": reasons, "undetermined": ""}


def tier_text(key: str, /, lang: str | None = None, **values: Any) -> str:
    """One bilingual sentence of `verbs.lybra_risk_tier.texts` (lang omitted = the user's language)."""
    from tools.aipos_cli.i18n import resolve_language

    return str(_risk_tier_texts(lang or resolve_language())[key]).format(**values)


def describe_reasons(reasons: list[dict[str, str]], lang: str | None = None) -> str:
    """Readable one-liner of classify_change reasons: what was hit and in which files (at most three named)."""
    from tools.aipos_cli.i18n import resolve_language

    labels = _risk_tier_texts(lang or resolve_language())["labels"]
    hits: dict[str, list[str]] = {}
    for item in reasons:
        hits.setdefault(str(item["why"]).split(":")[-1], []).append(str(item["path"]).rsplit("/", 1)[-1])
    parts = []
    for why, names in hits.items():
        shown = [n for n in dict.fromkeys(names) if n]
        more = [labels["more"].format(count=len(names))] if len(shown) > 3 else []
        parts.append(labels[why] + (f" ({', '.join(shown[:3] + more)})" if shown else ""))
    return "; ".join(parts)


def triage_defect(defect_code: str, *, detail: str | None = None, lang: str = "en") -> dict[str, Any]:
    """Classify a defect code into `non_blocking_parallel` or `blocking_substantive`.

    Any unregistered/unknown defect code is fail-closed classified as `blocking_substantive`.
    """
    decl = risk_tier_declaration()
    dispositions = form_correction_dispositions()
    non_blocking_disp = dispositions[0]
    blocking_disp = dispositions[1]
    triage_cfg = decl["defect_triage"]
    texts = _risk_tier_texts(lang)

    raw_code = str(defect_code or "").strip()
    if not raw_code:
        raise RiskTierError("DEFECT_CODE_REQUIRED", str(texts["err_defect_code_required"]))

    non_blocking_map: dict[str, Any] = triage_cfg.get("non_blocking_parallel") or {}
    blocking_map: dict[str, Any] = triage_cfg.get("blocking_substantive") or {}
    default_unknown = str(triage_cfg.get("default_unknown_disposition") or blocking_disp)
    if default_unknown not in dispositions:
        default_unknown = blocking_disp

    normalized = raw_code if (raw_code in non_blocking_map or raw_code in blocking_map) else raw_code.upper()
    clean_detail = str(detail or "").strip()
    desc_key = "description_en" if lang == "en" else "description_zh"

    if normalized in non_blocking_map:
        entry = non_blocking_map[normalized] or {}
        description = str(entry.get(desc_key) or entry.get("description_en") or "")
        return {
            "defect_code": normalized,
            "disposition": non_blocking_disp,
            "blocking": False,
            "parallel_fix_allowed": True,
            "known": True,
            "suggested_command": str(entry.get("suggested_command") or ""),
            "description": description,
            "detail": clean_detail,
        }

    if normalized in blocking_map:
        entry = blocking_map[normalized] or {}
        description = str(entry.get(desc_key) or entry.get("description_en") or "")
        return {
            "defect_code": normalized,
            "disposition": blocking_disp,
            "blocking": True,
            "parallel_fix_allowed": False,
            "known": True,
            "suggested_command": "",
            "description": description,
            "detail": clean_detail,
        }

    unknown_desc = str(texts["unknown_defect_desc"]).format(defect_code=normalized)
    return {
        "defect_code": normalized,
        "disposition": default_unknown,
        "blocking": True,
        "parallel_fix_allowed": False,
        "known": False,
        "suggested_command": "",
        "description": unknown_desc,
        "detail": clean_detail,
    }


def risk_tier_problems(metadata: dict[str, Any], repo_root: Path | None = None) -> list[str]:
    """Single-source validator hook for `draft_validator.validate_draft_metadata`."""
    if not isinstance(metadata, dict):
        return []
    try:
        classify_task_risk(repo_root, metadata)
    except RiskTierError as exc:
        return [str(exc)]
    return []


def render_risk_tier_anchor_line(
    governance_root: Path | None,
    source_metadata: dict[str, Any] | None,
    *,
    lang: str = "zh",
) -> str:
    """Render the risk-tier and evidence-reuse guidance line for `audit_derivation.build_forensic_anchor_section`."""
    texts = _risk_tier_texts(lang)
    low_tier, standard_tier, _high_tier = risk_tier_order()
    try:
        result = classify_task_risk(governance_root, source_metadata or {}, lang=lang)
    except RiskTierError as exc:
        detail = _sanitize_en_detail(exc.detail) if lang == "en" else exc.detail
        return str(texts["anchor_error"]).format(code=exc.code, detail=detail) + "\n"

    effective_tier = result["effective_tier"]
    floor_tier = result["floor_tier"]
    if effective_tier == low_tier:
        key = "anchor_l1"
    elif effective_tier == standard_tier:
        key = "anchor_l2"
    else:
        key = "anchor_l3"
    return str(texts[key]).format(effective_tier=effective_tier, floor_tier=floor_tier) + "\n"


def _render_classify_text(payload: dict[str, Any], *, lang: str) -> str:
    texts = _risk_tier_texts(lang)
    if not payload.get("ok", True):
        return f"Error [{payload.get('error_code', 'ERROR')}]: {payload.get('reason', '')}"
    declared = payload.get("declared_tier") or "default"
    lines = [
        str(texts["header_classify"]).format(
            task_id=payload.get("task_id", ""),
            effective_tier=payload.get("effective_tier", ""),
            floor_tier=payload.get("floor_tier", ""),
            declared_tier=declared,
        ),
        str(texts["line_flags"]).format(
            independent_audit_required=payload.get("independent_audit_required"),
            incremental_evidence_reuse=payload.get("incremental_evidence_reuse"),
            full_audit_required=payload.get("full_audit_required"),
        ),
        str(texts["line_reasons"]).format(reasons=", ".join(payload.get("reasons") or [])),
    ]
    return "\n".join(lines)


def _render_triage_text(payload: dict[str, Any], *, lang: str) -> str:
    texts = _risk_tier_texts(lang)
    if not payload.get("ok", True):
        return f"Error [{payload.get('error_code', 'ERROR')}]: {payload.get('reason', '')}"
    lines = [
        str(texts["header_triage"]).format(
            defect_code=payload.get("defect_code", ""),
            disposition=payload.get("disposition", ""),
            blocking=payload.get("blocking"),
            parallel_fix_allowed=payload.get("parallel_fix_allowed"),
        ),
        str(texts["line_triage_desc"]).format(description=payload.get("description", "")),
    ]
    if payload.get("suggested_command"):
        lines.append(str(texts["line_triage_cmd"]).format(suggested_command=payload["suggested_command"]))
    if payload.get("detail"):
        detail_val = _sanitize_en_detail(payload["detail"]) if lang == "en" else payload["detail"]
        lines.append(str(texts["line_triage_detail"]).format(detail=detail_val))
    return "\n".join(lines)


def run_audit_classify_cli(args: Any) -> int:
    """CLI entrypoint for `lybra audit classify`."""
    from tools.aipos_cli.aipos_cli import _cli_language, _find_repo_root_for_args

    lang = _cli_language(args, "lybra audit classify")
    if lang is None:
        return risk_tier_exit_code("usage")

    texts = _risk_tier_texts(lang)
    as_json = bool(getattr(args, "json", False))
    try:
        gov_root = Path(_find_repo_root_for_args(args))
    except FileNotFoundError as exc:
        detail = _sanitize_en_detail(exc) if lang == "en" else str(exc)
        reason = str(texts["err_governance_unresolved"]).format(detail=detail)
        exit_nf = risk_tier_exit_code("not_found")
        payload = {
            "ok": False,
            "action": "audit_classify",
            "task_id": str(getattr(args, "task_id", "") or ""),
            "error_code": "RISK_TIER_GOVERNANCE_UNRESOLVED",
            "reason": reason,
            "exit_code": exit_nf,
        }
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(_render_classify_text(payload, lang=lang), file=sys.stderr)
        return exit_nf

    try:
        result = classify_task_risk(
            gov_root,
            str(getattr(args, "task_id", "") or ""),
            changed_paths=getattr(args, "changed_path", None),
            lang=lang,
        )
    except RiskTierError as exc:
        exit_key = "not_found" if exc.code == "TASK_NOT_FOUND" else "rejected"
        exit_code = risk_tier_exit_code(exit_key)
        reason = _sanitize_en_detail(exc.detail) if lang == "en" else exc.detail
        payload = {
            "ok": False,
            "action": "audit_classify",
            "task_id": str(getattr(args, "task_id", "") or ""),
            "error_code": exc.code,
            "reason": reason,
            "details": exc.details,
            "exit_code": exit_code,
        }
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(_render_classify_text(payload, lang=lang), file=sys.stderr)
        return exit_code

    ok_code = risk_tier_exit_code("ok")
    payload = {"ok": True, "action": "audit_classify", **result, "exit_code": ok_code}
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(_render_classify_text(payload, lang=lang))
    return ok_code


def run_audit_triage_defect_cli(args: Any) -> int:
    """CLI entrypoint for `lybra audit triage-defect`."""
    from tools.aipos_cli.aipos_cli import _cli_language

    lang = _cli_language(args, "lybra audit triage-defect")
    if lang is None:
        return risk_tier_exit_code("usage")

    as_json = bool(getattr(args, "json", False))
    try:
        result = triage_defect(
            str(getattr(args, "defect_code", "") or ""),
            detail=getattr(args, "detail", None),
            lang=lang,
        )
    except RiskTierError as exc:
        exit_code = risk_tier_exit_code("usage")
        reason = _sanitize_en_detail(exc.detail) if lang == "en" else exc.detail
        payload = {
            "ok": False,
            "action": "audit_triage_defect",
            "error_code": exc.code,
            "reason": reason,
            "exit_code": exit_code,
        }
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(_render_triage_text(payload, lang=lang), file=sys.stderr)
        return exit_code

    ok_code = risk_tier_exit_code("ok")
    payload = {"ok": True, "action": "audit_triage_defect", **result, "exit_code": ok_code}
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(_render_triage_text(payload, lang=lang))
    return ok_code


from tools.aipos_cli._cli_entry_guard import check_direct_invocation

check_direct_invocation(__name__)
