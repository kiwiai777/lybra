"""AIPOS-F300 (P2-2, P0-A): Single-source traceable evidence ledger and external evidence admission engine.

Provides:
- `record_evidence(...)`: archives an immutable `evidence_record` under
  `5_tasks/records/evidence_ledger/<task_id>/ev_<timestamp>_<short>.md` after verifying
  Git commit/tree existence, log/artifact file existence and SHA-256 digests, and
  `credential_guard` cleanliness. Defaults to dry-run (zero writes); `--confirm` writes
  atomically and supports `request_id` idempotent replay.
- `query_reusable_evidence(...)`: read-only query by `(repo, commit_sha, tree_hash,
  command_signature, env_fingerprint, changed_paths)`. Only `outcome == "PASS"` entries
  whose log and artifact files still exist and match their recorded SHA-256 digests enter
  `matched`; missing or tampered files enter `stale` and are never marked reusable;
  `FAIL` and `NOT_RUN` never enter `matched`.
- `admit_external_evidence(...)`: controlled admission of an external execution/audit
  evidence package JSON manifest with `autonomy_policy` / Owner authorization check,
  cross-project rejection, Git object verification, self-audit prohibition
  (`executor_identity != auditor_identity`), per-file SHA-256 verification, and
  `credential_guard` scanning.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

EVIDENCE_VERB = "lybra_evidence"

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def evidence_declaration() -> dict[str, Any]:
    """Read and validate `verbs.lybra_evidence` from `schema/verbs.schema.json` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    verbs = load_schema("verbs", code_repo_schema_root()).get("verbs") or {}
    decl = verbs.get(EVIDENCE_VERB)
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"verbs.schema.json missing verbs.{EVIDENCE_VERB}")
    for key in ("record_kind", "record_type", "outcomes", "source_kinds", "error_codes", "exit_codes", "texts"):
        if key not in decl:
            raise SchemaLoadError(f"verbs.schema.json verbs.{EVIDENCE_VERB}.{key} is missing")
    if not isinstance(decl["outcomes"], list) or not decl["outcomes"]:
        raise SchemaLoadError(f"verbs.schema.json verbs.{EVIDENCE_VERB}.outcomes must be a non-empty list")
    if not isinstance(decl["source_kinds"], list) or not decl["source_kinds"]:
        raise SchemaLoadError(f"verbs.schema.json verbs.{EVIDENCE_VERB}.source_kinds must be a non-empty list")
    return decl


def evidence_outcomes() -> tuple[str, ...]:
    """Allowed evidence outcomes projected from `verbs.schema.json`."""
    return tuple(str(v) for v in evidence_declaration()["outcomes"])


def evidence_source_kinds() -> tuple[str, ...]:
    """Allowed evidence source kinds projected from `verbs.schema.json`."""
    return tuple(str(v) for v in evidence_declaration()["source_kinds"])


def evidence_exit_code(exit_key: str) -> int:
    """Exit code for `lybra_evidence` projected from `verbs.schema.json` (fail-closed)."""
    from tools.schema_loader import SchemaLoadError

    exit_codes = evidence_declaration().get("exit_codes") or {}
    entry = exit_codes.get(exit_key)
    if not isinstance(entry, dict) or not isinstance(entry.get("code"), int) or isinstance(entry.get("code"), bool):
        raise SchemaLoadError(f"verbs.schema.json verbs.{EVIDENCE_VERB}.exit_codes.{exit_key}.code invalid")
    return int(entry["code"])


def _evidence_texts(lang: str) -> dict[str, str]:
    """Read bilingual texts block for `lybra_evidence` via single-source `i18n.texts`."""
    from tools.aipos_cli.i18n import texts as i18n_texts

    decl = evidence_declaration()
    return i18n_texts(decl.get("texts"), lang, where=f"verbs.schema.json verbs.{EVIDENCE_VERB}.texts")


def _sanitize_en_detail(detail: Any) -> str:
    """Strip CJK characters from lower-level exception details when rendering English messages."""
    raw = str(detail or "").strip()
    if not raw or not _CJK_RE.search(raw):
        return raw or "(none)"
    cleaned = _CJK_RE.sub("", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :;,.-()")
    return cleaned or "details omitted (see structured fields)"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_out(repo_path: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out or None


def _is_git_repo(path: Path) -> bool:
    if not path.is_dir():
        return False
    return _git_out(path, "rev-parse", "--git-dir") is not None


def _resolve_target_repo(governance_root: Path, repo_ref: str) -> tuple[str | None, Path | None]:
    """Resolve repo reference (declared repo name in project.json or local Git repo path).

    Returns `(canonical_repo_name, resolved_repo_path)` or `(None, None)` if unresolved.
    """
    from tools.aipos_cli.workspace_config import project_paths, project_repos, read_project_json
    from tools.schema_loader import SchemaLoadError

    ref = str(repo_ref or "").strip()
    if not ref:
        return None, None

    proj_data: dict[str, Any] = {}
    if (governance_root / "project.json").is_file():
        try:
            proj_data = read_project_json(governance_root) or {}
        except (OSError, ValueError, SchemaLoadError):
            proj_data = {}

    # 1. Match declared multi-repo entries in project.json repos.items
    declared_map: dict[str, Path] = {}
    try:
        repos_info = project_repos(governance_root, project=proj_data) if proj_data else {}
    except (OSError, ValueError, SchemaLoadError):
        repos_info = {}
    items = repos_info.get("items") if isinstance(repos_info, dict) else None
    if isinstance(items, dict):
        for name, entry in items.items():
            raw_path = entry.get("path") if isinstance(entry, dict) else entry
            if isinstance(raw_path, Path):
                p = raw_path.expanduser()
                declared_map[str(name)] = p.resolve() if p.is_absolute() else (governance_root / p).resolve()
            elif isinstance(raw_path, str) and raw_path.strip():
                p = Path(raw_path).expanduser()
                declared_map[str(name)] = p.resolve() if p.is_absolute() else (governance_root / p).resolve()

    if ref in declared_map:
        candidate = declared_map[ref]
        if _is_git_repo(candidate):
            return ref, candidate
        return None, None

    # 2. Check single-repo code_repo from project.json paths
    code_repo_path: Path | None = None
    try:
        paths_info = project_paths(governance_root, project=proj_data) if proj_data else {}
    except (OSError, ValueError, SchemaLoadError):
        paths_info = {}
    raw_code_repo = paths_info.get("code_repo") if isinstance(paths_info, dict) else None
    if isinstance(raw_code_repo, Path):
        code_repo_path = raw_code_repo.resolve()
    elif isinstance(raw_code_repo, str) and raw_code_repo.strip():
        cp = Path(raw_code_repo).expanduser()
        code_repo_path = cp.resolve() if cp.is_absolute() else (governance_root / cp).resolve()

    if code_repo_path is not None and ref == code_repo_path.name and _is_git_repo(code_repo_path):
        return ref, code_repo_path

    # 3. Direct path resolution (absolute or relative to governance_root)
    p_ref = Path(ref).expanduser()
    resolved_ref = p_ref.resolve() if p_ref.is_absolute() else (governance_root / p_ref).resolve()
    if _is_git_repo(resolved_ref):
        for name, dpath in declared_map.items():
            if dpath == resolved_ref:
                return name, resolved_ref
        return resolved_ref.name, resolved_ref

    return None, None


def _normalize_scope_path(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = re.sub(r"/+", "/", text)
    if text != "/":
        text = text.rstrip("/")
    return text


def _normalize_path_list(values: list[str] | tuple[str, ...] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        norm = _normalize_scope_path(item)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _path_overlaps(a: str, b: str) -> bool:
    na = _normalize_scope_path(a)
    nb = _normalize_scope_path(b)
    if not na or not nb or na in {".", "*", "/"} or nb in {".", "*", "/"}:
        return True
    if na == nb:
        return True
    if nb.startswith(na + "/") or na.startswith(nb + "/"):
        return True
    return False


def _paths_disjoint(scope_paths: list[str], changed_paths: list[str]) -> bool:
    if not scope_paths or not changed_paths:
        return False
    for s in scope_paths:
        for c in changed_paths:
            if _path_overlaps(s, c):
                return False
    return True


def _resolve_evidence_file(raw_path: str, *, base_dirs: list[Path]) -> Path | None:
    """Resolve an evidence file path without following symlinks on the target file."""
    text = str(raw_path or "").strip()
    if not text:
        return None
    p = Path(text).expanduser()
    if p.is_absolute():
        if p.is_symlink() or not p.is_file():
            return None
        return p
    for base in base_dirs:
        cand = base / p
        if cand.is_symlink():
            return None
        if cand.is_file():
            return cand.resolve()
    return None


def _scan_text_for_credentials(text: str, label: str, decl: dict[str, Any] | None) -> tuple[str, list[dict[str, Any]]] | None:
    """Run single-source `credential_guard.credential_hits` on text."""
    from tools.aipos_cli.credential_guard import credential_hits

    if not decl or not text:
        return None
    hits = credential_hits(text, decl)
    if hits:
        return label, hits
    return None


def _scan_file_for_credentials(path: Path, label: str, decl: dict[str, Any] | None) -> tuple[str, list[dict[str, Any]]] | None:
    """Scan a regular file with single-source `credential_guard` (skips binary files)."""
    if not decl:
        return None
    scan_cfg = decl.get("scan") or {}
    sniff_bytes = int(scan_cfg.get("sniff_bytes") or 4096)
    max_scan_bytes = int(scan_cfg.get("max_scan_bytes") or 1048576)
    try:
        with open(path, "rb") as fh:
            head = fh.read(sniff_bytes)
            if b"\x00" in head:
                return None
            rest = fh.read(max(0, max_scan_bytes - len(head)))
        raw_text = (head + rest).decode("utf-8", errors="replace")
    except OSError:
        return None
    return _scan_text_for_credentials(raw_text, label, decl)


def _format_credential_hits(hits: list[dict[str, Any]]) -> str:
    parts = [f"L{h['line']}:{h['kind']}" for h in hits[:5]]
    if len(hits) > 5:
        parts.append(f"+{len(hits) - 5}")
    return ", ".join(parts)


def _verify_external_actor(
    governance_root: Path,
    *,
    actor: str,
    project_name: str,
    task_id: str,
    envelope: str | None,
    now: Any,
    texts: dict[str, str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Verify actor authorization for external evidence admission via `autonomy_policy` or Owner role."""
    from tools.aipos_cli.autonomy_policy import (
        driver_envelope_identities,
        is_authorization,
        policies_dir,
        select_envelope,
    )
    from tools.aipos_cli.custom_roles import resolve_role_to_class
    from tools.aipos_cli.enrollment import session_role
    from tools.aipos_cli.naming_profile import parse_instance_name

    actor_str = str(actor or "").strip()
    if not actor_str:
        return None, str(texts["err_actor_missing"])

    parsed = parse_instance_name(actor_str)
    actor_project = str((parsed or {}).get("project") or "").strip()
    if actor_project and project_name and actor_project != project_name:
        return None, str(texts["err_cross_project"]).format(
            actor=actor_str,
            actor_project=actor_project,
            project=project_name,
        )

    enrolled_role = session_role(governance_root, actor_str)
    enrolled_class = resolve_role_to_class(enrolled_role or "", governance_root) if enrolled_role else None
    if enrolled_class == "owner":
        return {
            "authorization_kind": "owner_role",
            "authorization_ref": actor_str,
            "authorization_path": "",
            "authorization_sha256": "",
        }, None

    if enrolled_class in {"advisor", "owner"}:
        identities = driver_envelope_identities(actor_str, enrolled_role, enrolled_class)
    else:
        identities = [(actor_str, actor_str, None)]

    task_obj: dict[str, Any] | None = None
    if task_id and task_id != "EXTERNAL":
        from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
        from tools.aipos_cli.next_resolver import _find_task_in_queue
        from tools.aipos_cli.task_loader import AmbiguousTaskCard

        try:
            card_path, _qstate = _find_task_in_queue(governance_root, task_id)
        except AmbiguousTaskCard:
            card_path = None
        if card_path is not None:
            try:
                card_fm, _ = require_frontmatter(card_path)
            except (FrontmatterReadError, OSError):
                card_fm = {}
            task_obj = {
                "task_id": task_id,
                "task_mode": str(card_fm.get("task_mode") or ""),
                "project": project_name,
                "reviewed_task_id": str(card_fm.get("reviewed_task_id") or ""),
                "lane": card_fm.get("lane") if isinstance(card_fm.get("lane"), dict) else {},
            }

    policy, _reasons = select_envelope(
        governance_root,
        identities=identities,
        task=task_obj,
        policy_id=str(envelope).strip() if envelope else None,
        now=now,
    )
    if policy is None:
        return None, str(texts["err_unauthorized"]).format(
            actor=actor_str,
            project=project_name or "(unknown)",
            task_id=task_id,
        )

    policy_proj = str(policy.get("project") or policy.get("task_selector_project") or "").strip()
    if policy_proj and project_name and policy_proj != project_name:
        return None, str(texts["err_unauthorized"]).format(
            actor=actor_str,
            project=project_name,
            task_id=task_id,
        )

    gov_resolved = governance_root.resolve()
    if is_authorization(policy):
        auth_kind = "project_authorization"
        auth_ref = str(policy["authorization_id"])
        rel = str(policy.get("revision_path") or "").strip()
        auth_file = (governance_root / rel) if rel else Path("")
    else:
        auth_kind = "owner_autonomy_policy"
        auth_ref = str(policy["policy_id"])
        auth_file = policies_dir(governance_root) / f"{auth_ref}.md"

    try:
        auth_resolved = auth_file.resolve()
        rel_posix = auth_resolved.relative_to(gov_resolved).as_posix()
    except (OSError, ValueError):
        return None, str(texts["err_unauthorized"]).format(
            actor=actor_str,
            project=project_name or "(unknown)",
            task_id=task_id,
        )
    if auth_file.is_symlink() or not auth_file.is_file():
        return None, str(texts["err_unauthorized"]).format(
            actor=actor_str,
            project=project_name or "(unknown)",
            task_id=task_id,
        )

    return {
        "authorization_kind": auth_kind,
        "authorization_ref": auth_ref,
        "authorization_path": rel_posix,
        "authorization_sha256": _sha256_file(auth_resolved),
    }, None


def _find_existing_request_record(
    task_dir: Path,
    record_kind: str,
    request_id: str,
) -> tuple[dict[str, Any], Path] | None:
    """Find an existing evidence_record in `task_dir` matching `request_id`."""
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.record_writer import gate_record_files

    if not request_id or not task_dir.is_dir():
        return None
    for path in gate_record_files(task_dir, record_kind):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            fm, _body = require_frontmatter(path)
        except (FrontmatterReadError, OSError):
            continue
        if str(fm.get("request_id") or "").strip() == request_id:
            return fm, path
    return None


def _payload_matches_existing(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Check whether an existing record with the same request_id matches key fingerprint fields."""
    keys = (
        "task_id",
        "repo",
        "commit_sha",
        "tree_hash",
        "env_fingerprint",
        "command_signature",
        "outcome",
        "source_kind",
        "log_sha256",
    )
    for k in keys:
        if str(existing.get(k) or "") != str(candidate.get(k) or ""):
            return False
    return True


def _write_immutable_evidence_record(
    target_dir: Path,
    *,
    prefix: str,
    ts_slug: str,
    initial_short: str,
    base_frontmatter: dict[str, Any],
    body: str,
) -> tuple[Path, str]:
    """Atomically append an immutable evidence_record without overwriting any existing file."""
    from tools.aipos_cli.record_writer import render_markdown

    target_dir.mkdir(parents=True, exist_ok=True)
    short = initial_short
    for attempt in range(8):
        ev_id = f"{prefix}_{ts_slug}_{short}"
        fm = {**base_frontmatter, "evidence_id": ev_id}
        content = render_markdown(fm, body).encode("utf-8")
        target = target_dir / f"{ev_id}.md"
        tmp = target_dir / f".{ev_id}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(str(tmp), str(target))
            return target, ev_id
        except FileExistsError:
            short = secrets.token_hex(4)
            if attempt == 7:
                raise
        finally:
            if tmp.exists():
                tmp.unlink()
    raise OSError(f"Failed to allocate unique evidence_record in {target_dir}")


def _archive_evidence_core(
    workspace_root: Path | str,
    *,
    task_id: str,
    repo: str,
    commit_sha: str,
    tree_hash: str | None,
    env_fingerprint: str,
    command_signature: str,
    outcome: str,
    log_path: str,
    log_sha256: str | None,
    artifacts: list[dict[str, Any]] | None,
    scope_paths: list[str] | None,
    source_kind: str,
    actor: str,
    executor_identity: str,
    auditor_identity: str,
    provenance_ref: str,
    request_id: str | None,
    dry_run: bool,
    lang: str | None,
    now: Any,
    base_dirs: list[Path],
    require_explicit_tree_hash: bool,
    require_explicit_hashes: bool,
    require_audit_identities: bool,
    extra_frontmatter: dict[str, Any] | None = None,
    extra_text_scans: list[tuple[str, str]] | None = None,
    action_label: str = "record",
) -> dict[str, Any]:
    """Single-source validation and immutable archiving core shared by `record_evidence` and `admit_external_evidence`."""
    from tools.aipos_cli.clock import file_slug, iso_z, judged_now, utc_now
    from tools.aipos_cli.credential_guard import credential_guard_declaration
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix, validate_safe_task_id
    from tools.aipos_cli.workspace_config import exclusive_flock, read_project_json
    from tools.schema_constants import RecordType

    decl = evidence_declaration()
    record_kind = str(decl["record_kind"])
    allowed_outcomes = evidence_outcomes()
    allowed_sources = evidence_source_kinds()
    effective_lang = resolve_language(lang)
    texts = _evidence_texts(effective_lang)
    root = Path(workspace_root)
    eval_now = now or judged_now(utc_now)

    task_id_str = str(task_id or "").strip()
    actor_str = str(actor or "").strip()
    req_id_str = str(request_id or "").strip()
    exec_id_str = str(executor_identity or "").strip()
    audit_id_str = str(auditor_identity or "").strip()
    env_fp_str = str(env_fingerprint or "").strip()
    cmd_sig_str = str(command_signature or "").strip()
    prov_ref_str = str(provenance_ref or "").strip()

    def refuse(code: str, reason: str, *, exit_key: str = "rejected") -> dict[str, Any]:
        return {
            "ok": False,
            "action": action_label,
            "verdict": "BLOCK",
            "task_id": task_id_str,
            "source_kind": source_kind,
            "dry_run": bool(dry_run),
            "wrote": False,
            "idempotent_replay": False,
            "error_code": code,
            "reason": reason,
            "reasons": [reason],
            "evidence_id": None,
            "record_path": None,
            "record": None,
            "exit_key": exit_key,
            "exit_code": evidence_exit_code(exit_key),
        }

    # 1. Validate basic required fields
    if not task_id_str:
        return refuse("EVIDENCE_INVALID_INPUT", str(texts["err_invalid_input"]).format(detail="missing task_id"), exit_key="usage")
    try:
        validate_safe_task_id(task_id_str)
    except ValueError as exc:
        detail = _sanitize_en_detail(exc) if effective_lang == "en" else str(exc)
        return refuse("EVIDENCE_INVALID_INPUT", str(texts["err_invalid_input"]).format(detail=detail), exit_key="usage")

    if source_kind not in allowed_sources:
        return refuse(
            "EVIDENCE_INVALID_SOURCE_KIND",
            str(texts["err_invalid_source_kind"]).format(source_kind=source_kind, allowed=", ".join(allowed_sources)),
            exit_key="usage",
        )
    if str(outcome or "") not in allowed_outcomes:
        return refuse(
            "EVIDENCE_INVALID_OUTCOME",
            str(texts["err_invalid_outcome"]).format(outcome=outcome, allowed=", ".join(allowed_outcomes)),
            exit_key="usage",
        )
    if not env_fp_str:
        return refuse("EVIDENCE_INVALID_INPUT", str(texts["err_invalid_input"]).format(detail="missing env_fingerprint"), exit_key="usage")
    if not cmd_sig_str:
        return refuse("EVIDENCE_INVALID_INPUT", str(texts["err_invalid_input"]).format(detail="missing command_signature"), exit_key="usage")

    # 2. Self-audit redline check
    if require_audit_identities:
        if not exec_id_str or not audit_id_str or exec_id_str.casefold() == audit_id_str.casefold():
            return refuse(
                "EVIDENCE_SELF_AUDIT_FORBIDDEN",
                str(texts["err_self_audit"]).format(executor=exec_id_str, auditor=audit_id_str),
            )
    elif exec_id_str and audit_id_str and exec_id_str.casefold() == audit_id_str.casefold():
        return refuse(
            "EVIDENCE_SELF_AUDIT_FORBIDDEN",
            str(texts["err_self_audit"]).format(executor=exec_id_str, auditor=audit_id_str),
        )

    # 3. Resolve target Git repository & verify commit_sha / tree_hash
    repo_name, repo_path = _resolve_target_repo(root, repo)
    if repo_name is None or repo_path is None:
        return refuse(
            "EVIDENCE_REPO_UNRESOLVED",
            str(texts["err_repo_unresolved"]).format(repo=repo),
        )

    commit_norm = str(commit_sha or "").strip().lower()
    if not _HEX40_RE.fullmatch(commit_norm):
        return refuse(
            "EVIDENCE_GIT_OBJECT_MISMATCH",
            str(texts["err_git_commit_invalid"]).format(commit_sha=commit_sha),
        )
    resolved_commit = _git_out(repo_path, "rev-parse", "--verify", f"{commit_norm}^{{commit}}")
    if resolved_commit is None or resolved_commit.lower() != commit_norm:
        return refuse(
            "EVIDENCE_GIT_OBJECT_MISMATCH",
            str(texts["err_git_commit_missing"]).format(commit_sha=commit_norm, repo=repo_name),
        )
    actual_tree = _git_out(repo_path, "rev-parse", "--verify", f"{commit_norm}^{{tree}}")
    if actual_tree is None or not _HEX40_RE.fullmatch(actual_tree.lower()):
        return refuse(
            "EVIDENCE_GIT_OBJECT_MISMATCH",
            str(texts["err_git_commit_missing"]).format(commit_sha=commit_norm, repo=repo_name),
        )
    actual_tree_norm = actual_tree.lower()

    if tree_hash is not None and str(tree_hash).strip():
        tree_norm = str(tree_hash).strip().lower()
        if not _HEX40_RE.fullmatch(tree_norm):
            return refuse(
                "EVIDENCE_GIT_OBJECT_MISMATCH",
                str(texts["err_git_tree_invalid"]).format(tree_hash=tree_hash),
            )
        if tree_norm != actual_tree_norm:
            return refuse(
                "EVIDENCE_GIT_OBJECT_MISMATCH",
                str(texts["err_git_tree_mismatch"]).format(
                    commit_sha=commit_norm,
                    repo=repo_name,
                    actual_tree=actual_tree_norm,
                    expected_tree=tree_norm,
                ),
            )
    elif require_explicit_tree_hash:
        return refuse(
            "EVIDENCE_GIT_OBJECT_MISMATCH",
            str(texts["err_git_tree_invalid"]).format(tree_hash=tree_hash or ""),
        )
    else:
        tree_norm = actual_tree_norm

    # 4. Verify log file existence and SHA-256
    resolved_log = _resolve_evidence_file(log_path, base_dirs=base_dirs)
    if resolved_log is None:
        return refuse(
            "EVIDENCE_FILE_MISSING",
            str(texts["err_file_missing"]).format(path=log_path),
        )
    actual_log_sha = _sha256_file(resolved_log)
    if log_sha256 is not None and str(log_sha256).strip():
        expected_log_sha = str(log_sha256).strip().lower()
        if not _HEX64_RE.fullmatch(expected_log_sha):
            return refuse(
                "EVIDENCE_HASH_MISMATCH",
                str(texts["err_hash_invalid"]).format(label="log_sha256", sha=log_sha256),
            )
        if expected_log_sha != actual_log_sha:
            return refuse(
                "EVIDENCE_HASH_MISMATCH",
                str(texts["err_hash_mismatch"]).format(
                    path=str(resolved_log),
                    actual=actual_log_sha,
                    expected=expected_log_sha,
                ),
            )
    elif require_explicit_hashes:
        return refuse(
            "EVIDENCE_HASH_MISMATCH",
            str(texts["err_hash_invalid"]).format(label="log_sha256", sha=""),
        )

    # 5. Verify all declared artifacts
    verified_artifacts: list[dict[str, str]] = []
    for idx, entry in enumerate(artifacts or []):
        if not isinstance(entry, dict) or not str(entry.get("path") or "").strip():
            return refuse(
                "EVIDENCE_INVALID_INPUT",
                str(texts["err_invalid_input"]).format(detail=f"artifacts[{idx}].path missing"),
            )
        art_raw_path = str(entry["path"]).strip()
        resolved_art = _resolve_evidence_file(art_raw_path, base_dirs=base_dirs)
        if resolved_art is None:
            return refuse(
                "EVIDENCE_FILE_MISSING",
                str(texts["err_file_missing"]).format(path=art_raw_path),
            )
        actual_art_sha = _sha256_file(resolved_art)
        declared_art_sha = entry.get("sha256")
        if declared_art_sha is not None and str(declared_art_sha).strip():
            expected_art_sha = str(declared_art_sha).strip().lower()
            if not _HEX64_RE.fullmatch(expected_art_sha):
                return refuse(
                    "EVIDENCE_HASH_MISMATCH",
                    str(texts["err_hash_invalid"]).format(label=f"artifacts[{idx}].sha256", sha=declared_art_sha),
                )
            if expected_art_sha != actual_art_sha:
                return refuse(
                    "EVIDENCE_HASH_MISMATCH",
                    str(texts["err_hash_mismatch"]).format(
                        path=str(resolved_art),
                        actual=actual_art_sha,
                        expected=expected_art_sha,
                    ),
                )
        elif require_explicit_hashes:
            return refuse(
                "EVIDENCE_HASH_MISMATCH",
                str(texts["err_hash_invalid"]).format(label=f"artifacts[{idx}].sha256", sha=""),
            )
        verified_artifacts.append({"path": str(resolved_art), "sha256": actual_art_sha})

    # 6. Scan log, artifacts, and text metadata via single-source credential_guard
    cg_decl = credential_guard_declaration()
    if cg_decl is not None:
        text_checks: list[tuple[str, str]] = [
            ("command_signature", cmd_sig_str),
            ("env_fingerprint", env_fp_str),
            ("provenance_ref", prov_ref_str),
            *(extra_text_scans or []),
        ]
        for label, text_val in text_checks:
            hit_pair = _scan_text_for_credentials(text_val, label, cg_decl)
            if hit_pair is not None:
                hit_label, hits = hit_pair
                return refuse(
                    "EVIDENCE_CREDENTIAL_DETECTED",
                    str(texts["err_credential_detected"]).format(
                        label=hit_label,
                        count=len(hits),
                        summary=_format_credential_hits(hits),
                    ),
                )
        log_hit = _scan_file_for_credentials(resolved_log, str(resolved_log), cg_decl)
        if log_hit is not None:
            hit_label, hits = log_hit
            return refuse(
                "EVIDENCE_CREDENTIAL_DETECTED",
                str(texts["err_credential_detected"]).format(
                    label=hit_label,
                    count=len(hits),
                    summary=_format_credential_hits(hits),
                ),
            )
        for art in verified_artifacts:
            art_hit = _scan_file_for_credentials(Path(art["path"]), art["path"], cg_decl)
            if art_hit is not None:
                hit_label, hits = art_hit
                return refuse(
                    "EVIDENCE_CREDENTIAL_DETECTED",
                    str(texts["err_credential_detected"]).format(
                        label=hit_label,
                        count=len(hits),
                        summary=_format_credential_hits(hits),
                    ),
                )

    proj_data = read_project_json(root) if (root / "project.json").is_file() else {}
    project_name = str((proj_data or {}).get("project") or "").strip()
    norm_scope = _normalize_path_list(scope_paths)
    recorded_at = iso_z(eval_now)

    target_dir = record_dir(root, record_kind, task_id_str)
    prefix = record_file_prefix(record_kind)
    ts_slug = file_slug("compact", eval_now)
    seed = f"{task_id_str}|{repo_name}|{commit_norm}|{tree_norm}|{cmd_sig_str}|{actual_log_sha}|{req_id_str}"
    short = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    planned_id = f"{prefix}_{ts_slug}_{short}"

    base_fm: dict[str, Any] = {
        "evidence_id": planned_id,
        "record_type": RecordType.EVIDENCE_RECORD,
        "project": project_name,
        "task_id": task_id_str,
        "repo": repo_name,
        "commit_sha": commit_norm,
        "tree_hash": tree_norm,
        "env_fingerprint": env_fp_str,
        "command_signature": cmd_sig_str,
        "outcome": str(outcome),
        "scope_paths": norm_scope,
        "source_kind": source_kind,
        "actor": actor_str,
        "executor_identity": exec_id_str,
        "auditor_identity": audit_id_str,
        "log_path": str(resolved_log),
        "log_sha256": actual_log_sha,
        "artifacts": verified_artifacts,
        "provenance_ref": prov_ref_str,
        "request_id": req_id_str,
        "recorded_at": recorded_at,
        **(extra_frontmatter or {}),
    }

    lock_cm = contextlib.ExitStack()
    with lock_cm:
        proj_json_path = root / "project.json"
        if not dry_run and proj_json_path.is_file():
            lock_fh = lock_cm.enter_context(open(proj_json_path, "r", encoding="utf-8"))
            lock_cm.enter_context(exclusive_flock(lock_fh))

        if req_id_str:
            existing = _find_existing_request_record(target_dir, record_kind, req_id_str)
            if existing is not None:
                existing_fm, existing_path = existing
                if _payload_matches_existing(existing_fm, base_fm):
                    return {
                        "ok": True,
                        "action": action_label,
                        "verdict": "PASS",
                        "task_id": task_id_str,
                        "source_kind": source_kind,
                        "dry_run": bool(dry_run),
                        "wrote": False,
                        "idempotent_replay": True,
                        "error_code": None,
                        "reason": None,
                        "reasons": [],
                        "evidence_id": str(existing_fm.get("evidence_id") or existing_path.stem),
                        "record_path": str(existing_path),
                        "record": existing_fm,
                        "exit_key": "ok",
                        "exit_code": evidence_exit_code("ok"),
                    }
                return refuse(
                    "EVIDENCE_REQUEST_CONFLICT",
                    str(texts["err_request_conflict"]).format(
                        request_id=req_id_str,
                        evidence_id=str(existing_fm.get("evidence_id") or existing_path.stem),
                    ),
                )

        planned_path = target_dir / f"{planned_id}.md"
        if dry_run:
            return {
                "ok": True,
                "action": action_label,
                "verdict": "PASS",
                "task_id": task_id_str,
                "source_kind": source_kind,
                "dry_run": True,
                "wrote": False,
                "idempotent_replay": False,
                "error_code": None,
                "reason": None,
                "reasons": [],
                "evidence_id": planned_id,
                "record_path": str(planned_path),
                "record": base_fm,
                "exit_key": "ok",
                "exit_code": evidence_exit_code("ok"),
            }

        body_lines = [
            f"# Evidence Record: {planned_id}",
            "",
            f"- task_id: `{task_id_str}`",
            f"- repo: `{repo_name}`",
            f"- commit_sha: `{commit_norm}`",
            f"- tree_hash: `{tree_norm}`",
            f"- env_fingerprint: `{env_fp_str}`",
            f"- command_signature: `{cmd_sig_str}`",
            f"- outcome: `{outcome}`",
            f"- source_kind: `{source_kind}`",
            f"- log_path: `{resolved_log}`",
            f"- log_sha256: `{actual_log_sha}`",
            f"- recorded_at: `{recorded_at}`",
        ]
        written_path, actual_id = _write_immutable_evidence_record(
            target_dir,
            prefix=prefix,
            ts_slug=ts_slug,
            initial_short=short,
            base_frontmatter=base_fm,
            body="\n".join(body_lines) + "\n",
        )
        final_fm = {**base_fm, "evidence_id": actual_id}
        return {
            "ok": True,
            "action": action_label,
            "verdict": "PASS",
            "task_id": task_id_str,
            "source_kind": source_kind,
            "dry_run": False,
            "wrote": True,
            "idempotent_replay": False,
            "error_code": None,
            "reason": None,
            "reasons": [],
            "evidence_id": actual_id,
            "record_path": str(written_path),
            "record": final_fm,
            "exit_key": "ok",
            "exit_code": evidence_exit_code("ok"),
        }


def record_evidence(
    workspace_root: Path | str,
    *,
    task_id: str,
    repo: str,
    commit_sha: str,
    tree_hash: str | None = None,
    env_fingerprint: str,
    command_signature: str,
    outcome: str,
    log_path: str,
    log_sha256: str | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    scope_paths: list[str] | None = None,
    actor: str = "",
    executor_identity: str = "",
    auditor_identity: str = "",
    provenance_ref: str = "",
    request_id: str | None = None,
    dry_run: bool = True,
    lang: str | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Archive an immutable internal run `evidence_record` (default dry-run, zero writes)."""
    root = Path(workspace_root)
    return _archive_evidence_core(
        root,
        task_id=task_id,
        repo=repo,
        commit_sha=commit_sha,
        tree_hash=tree_hash,
        env_fingerprint=env_fingerprint,
        command_signature=command_signature,
        outcome=outcome,
        log_path=log_path,
        log_sha256=log_sha256,
        artifacts=artifacts,
        scope_paths=scope_paths,
        source_kind="internal_run",
        actor=actor,
        executor_identity=executor_identity,
        auditor_identity=auditor_identity,
        provenance_ref=provenance_ref,
        request_id=request_id,
        dry_run=dry_run,
        lang=lang,
        now=now,
        base_dirs=[root],
        require_explicit_tree_hash=False,
        require_explicit_hashes=False,
        require_audit_identities=False,
        action_label="record",
    )


def archive_product_run(gov: Path, *, task_id: str, repo: str, commit_sha: str, tree_hash: str, env_fingerprint: str, command_signature: str,
                        outcome: str, log_path: str, log_sha256: str, artifacts: list[dict[str, Any]], scope_paths: list[str], run_dir: str,
                        extra: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F355: archive a run the product itself started and watched (`source_kind = reuse.source_kind`). Only evidence_reuse calls this;
    no command line leads here, so a hand-made record can never pass for one. One record per run directory (request_id)."""
    return _archive_evidence_core(
        gov, task_id=task_id, repo=repo, commit_sha=commit_sha, tree_hash=tree_hash, env_fingerprint=env_fingerprint,
        command_signature=command_signature, outcome=outcome, log_path=log_path, log_sha256=log_sha256, artifacts=artifacts,
        scope_paths=scope_paths, source_kind=str(evidence_declaration()["reuse"]["source_kind"]), actor="", executor_identity="",
        auditor_identity="", provenance_ref=run_dir, request_id=run_dir, dry_run=False, lang=None, now=None, base_dirs=[Path(gov)],
        require_explicit_tree_hash=True, require_explicit_hashes=True, require_audit_identities=False, extra_frontmatter=extra)


def query_reusable_evidence(
    workspace_root: Path | str,
    *,
    repo: str | None = None,
    commit_sha: str | None = None,
    tree_hash: str | None = None,
    command_signature: str | None = None,
    env_fingerprint: str | None = None,
    changed_paths: list[str] | None = None,
    task_id: str | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """Read-only query of `evidence_ledger` for reusable PASS evidence.

    Only `outcome == "PASS"` records whose log and artifact files still exist and match
    their recorded SHA-256 digests enter `matched`. Records with missing or tampered files
    enter `stale` and are never marked reusable. `FAIL` and `NOT_RUN` never enter `matched`.
    """
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.record_writer import gate_record_files, record_dir, record_root
    from tools.schema_constants import RecordType

    decl = evidence_declaration()
    record_kind = str(decl["record_kind"])
    effective_lang = resolve_language(lang)
    _ = _evidence_texts(effective_lang)
    root = Path(workspace_root)

    repo_filter_raw = str(repo or "").strip()
    repo_filter_names: set[str] = set()
    if repo_filter_raw:
        repo_filter_names.add(repo_filter_raw)
        canon_name, canon_path = _resolve_target_repo(root, repo_filter_raw)
        if canon_name:
            repo_filter_names.add(canon_name)
        if canon_path:
            repo_filter_names.add(canon_path.name)
            repo_filter_names.add(str(canon_path))

    commit_filter = str(commit_sha or "").strip().lower() or None
    tree_filter = str(tree_hash or "").strip().lower() or None
    cmd_filter = str(command_signature or "").strip() or None
    env_filter = str(env_fingerprint or "").strip() or None
    norm_changed = _normalize_path_list(changed_paths)

    task_dirs: list[Path] = []
    if task_id and str(task_id).strip():
        tdir = record_dir(root, record_kind, str(task_id).strip())
        if tdir.is_dir():
            task_dirs.append(tdir)
    else:
        ledger_root = root / record_root(record_kind)
        if ledger_root.is_dir():
            task_dirs = sorted(p for p in ledger_root.iterdir() if p.is_dir() and not p.is_symlink())

    matched: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    scanned_count = 0

    for tdir in task_dirs:
        for rec_path in gate_record_files(tdir, record_kind):
            if rec_path.is_symlink() or not rec_path.is_file():
                continue
            try:
                fm, _body = require_frontmatter(rec_path)
            except (FrontmatterReadError, OSError):
                continue
            if str(fm.get("record_type") or "") != RecordType.EVIDENCE_RECORD:
                continue
            scanned_count += 1

            rec_repo = str(fm.get("repo") or "").strip()
            rec_commit = str(fm.get("commit_sha") or "").strip().lower()
            rec_tree = str(fm.get("tree_hash") or "").strip().lower()
            rec_cmd = str(fm.get("command_signature") or "").strip()
            rec_env = str(fm.get("env_fingerprint") or "").strip()
            rec_outcome = str(fm.get("outcome") or "").strip()
            rec_scope = _normalize_path_list(fm.get("scope_paths") if isinstance(fm.get("scope_paths"), list) else [])

            if repo_filter_names and rec_repo not in repo_filter_names:
                continue
            if cmd_filter is not None and rec_cmd != cmd_filter:
                continue
            if env_filter is not None and rec_env != env_filter:
                continue

            exact_commit_ok = (commit_filter is None or rec_commit == commit_filter) and (
                tree_filter is None or rec_tree == tree_filter
            )
            disjoint_ok = bool(norm_changed and rec_scope and _paths_disjoint(rec_scope, norm_changed))

            if exact_commit_ok:
                match_kind = "exact"
            elif norm_changed and disjoint_ok:
                match_kind = "scope_disjoint"
            else:
                continue

            # FAIL and NOT_RUN are never reusable
            if rec_outcome != "PASS":
                continue

            # Live integrity check of log and artifacts
            stale_reasons: list[str] = []
            rec_log_path_str = str(fm.get("log_path") or "").strip()
            rec_log_sha = str(fm.get("log_sha256") or "").strip().lower()
            log_file = Path(rec_log_path_str) if rec_log_path_str else None
            if log_file is None or log_file.is_symlink() or not log_file.is_file():
                stale_reasons.append(f"log_missing:{rec_log_path_str}")
            elif not _HEX64_RE.fullmatch(rec_log_sha) or _sha256_file(log_file) != rec_log_sha:
                stale_reasons.append(f"log_sha256_mismatch:{rec_log_path_str}")

            raw_arts = fm.get("artifacts") if isinstance(fm.get("artifacts"), list) else []
            for idx, art in enumerate(raw_arts):
                if not isinstance(art, dict):
                    stale_reasons.append(f"artifact_invalid:{idx}")
                    continue
                ap_str = str(art.get("path") or "").strip()
                asha = str(art.get("sha256") or "").strip().lower()
                ap = Path(ap_str) if ap_str else None
                if ap is None or ap.is_symlink() or not ap.is_file():
                    stale_reasons.append(f"artifact_missing:{ap_str}")
                elif not _HEX64_RE.fullmatch(asha) or _sha256_file(ap) != asha:
                    stale_reasons.append(f"artifact_sha256_mismatch:{ap_str}")

            item = {
                "evidence_id": str(fm.get("evidence_id") or rec_path.stem),
                "record_path": str(rec_path),
                "task_id": str(fm.get("task_id") or ""),
                "project": str(fm.get("project") or ""),
                "repo": rec_repo,
                "commit_sha": rec_commit,
                "tree_hash": rec_tree,
                "env_fingerprint": rec_env,
                "command_signature": rec_cmd,
                "outcome": rec_outcome,
                "scope_paths": rec_scope,
                "source_kind": str(fm.get("source_kind") or ""),
                "actor": str(fm.get("actor") or ""),
                "executor_identity": str(fm.get("executor_identity") or ""),
                "auditor_identity": str(fm.get("auditor_identity") or ""),
                "log_path": rec_log_path_str,
                "log_sha256": rec_log_sha,
                "artifacts": raw_arts,
                "provenance_ref": str(fm.get("provenance_ref") or ""),
                "request_id": str(fm.get("request_id") or ""),
                "recorded_at": str(fm.get("recorded_at") or ""),
                "match_kind": match_kind,
                "scope_disjoint_reusable": bool(disjoint_ok),
            }
            if stale_reasons:
                item["stale_reasons"] = stale_reasons
                stale.append(item)
            else:
                matched.append(item)

    matched.sort(key=lambda r: (r["recorded_at"], r["evidence_id"]), reverse=True)
    stale.sort(key=lambda r: (r["recorded_at"], r["evidence_id"]), reverse=True)

    return {
        "ok": True,
        "action": "query",
        "reusable": bool(matched),
        "matched": matched,
        "stale": stale,
        "scanned_count": scanned_count,
        "query": {
            "repo": repo_filter_raw or None,
            "commit_sha": commit_filter,
            "tree_hash": tree_filter,
            "command_signature": cmd_filter,
            "env_fingerprint": env_filter,
            "changed_paths": norm_changed,
            "task_id": str(task_id).strip() if task_id else None,
        },
        "exit_key": "ok",
        "exit_code": evidence_exit_code("ok"),
    }


def admit_external_evidence(
    workspace_root: Path | str,
    *,
    manifest_path: Path | str,
    actor: str,
    envelope: str | None = None,
    request_id: str | None = None,
    dry_run: bool = True,
    lang: str | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Controlled admission of an external execution/audit evidence package JSON manifest."""
    from tools.aipos_cli.clock import judged_now, utc_now
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.workspace_config import read_project_json

    effective_lang = resolve_language(lang)
    texts = _evidence_texts(effective_lang)
    root = Path(workspace_root)
    eval_now = now or judged_now(utc_now)
    actor_str = str(actor or "").strip()

    def refuse(code: str, reason: str, *, task_id_val: str = "", exit_key: str = "rejected") -> dict[str, Any]:
        return {
            "ok": False,
            "action": "admit",
            "verdict": "BLOCK",
            "task_id": task_id_val,
            "source_kind": "external_admitted",
            "dry_run": bool(dry_run),
            "wrote": False,
            "idempotent_replay": False,
            "error_code": code,
            "reason": reason,
            "reasons": [reason],
            "evidence_id": None,
            "record_path": None,
            "record": None,
            "exit_key": exit_key,
            "exit_code": evidence_exit_code(exit_key),
        }

    if not actor_str:
        return refuse("EVIDENCE_UNAUTHORIZED", str(texts["err_actor_missing"]), exit_key="usage")

    mpath = Path(manifest_path).expanduser()
    if not mpath.is_absolute():
        mpath = root / mpath
    if mpath.is_symlink() or not mpath.is_file():
        return refuse(
            "EVIDENCE_MANIFEST_INVALID",
            str(texts["err_manifest_missing"]).format(path=str(manifest_path)),
        )

    try:
        raw_manifest_text = mpath.read_text(encoding="utf-8")
        manifest_sha256 = hashlib.sha256(raw_manifest_text.encode("utf-8")).hexdigest()
        manifest = json.loads(raw_manifest_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        detail = _sanitize_en_detail(exc) if effective_lang == "en" else str(exc)
        return refuse(
            "EVIDENCE_MANIFEST_INVALID",
            str(texts["err_manifest_invalid"]).format(detail=detail),
        )

    if not isinstance(manifest, dict):
        return refuse(
            "EVIDENCE_MANIFEST_INVALID",
            str(texts["err_manifest_invalid"]).format(detail="manifest root must be a JSON object"),
        )

    task_id_str = str(manifest.get("task_id") or "").strip()
    proj_data = read_project_json(root) if (root / "project.json").is_file() else {}
    project_name = str((proj_data or {}).get("project") or "").strip()

    manifest_project = str(manifest.get("project") or "").strip()
    if manifest_project and project_name and manifest_project != project_name:
        return refuse(
            "EVIDENCE_UNAUTHORIZED",
            str(texts["err_manifest_project_mismatch"]).format(
                manifest_project=manifest_project,
                project=project_name,
            ),
            task_id_val=task_id_str,
            exit_key="unauthorized",
        )

    auth_info, auth_err = _verify_external_actor(
        root,
        actor=actor_str,
        project_name=project_name,
        task_id=task_id_str or "EXTERNAL",
        envelope=envelope,
        now=eval_now,
        texts=texts,
    )
    if auth_info is None:
        return refuse(
            "EVIDENCE_UNAUTHORIZED",
            str(auth_err),
            task_id_val=task_id_str,
            exit_key="unauthorized",
        )

    manifest_req_id = str(manifest.get("request_id") or "").strip()
    cli_req_id = str(request_id or "").strip()
    if manifest_req_id and cli_req_id and manifest_req_id != cli_req_id:
        return refuse(
            "EVIDENCE_INVALID_INPUT",
            str(texts["err_invalid_input"]).format(detail="request_id mismatch between CLI and manifest"),
            task_id_val=task_id_str,
            exit_key="usage",
        )
    effective_req_id = cli_req_id or manifest_req_id or None

    raw_artifacts = manifest.get("artifacts")
    if raw_artifacts is None:
        raw_artifacts = []
    if not isinstance(raw_artifacts, list):
        return refuse(
            "EVIDENCE_MANIFEST_INVALID",
            str(texts["err_manifest_invalid"]).format(detail="artifacts must be a list"),
            task_id_val=task_id_str,
        )

    raw_scope = manifest.get("scope_paths")
    if raw_scope is None:
        raw_scope = []
    if not isinstance(raw_scope, list) or not all(isinstance(p, str) for p in raw_scope):
        return refuse(
            "EVIDENCE_MANIFEST_INVALID",
            str(texts["err_manifest_invalid"]).format(detail="scope_paths must be a list of strings"),
            task_id_val=task_id_str,
        )

    audit_kinds = {str(v).strip().lower() for v in (evidence_declaration().get("audit_evidence_kinds") or [])}
    evidence_kind = str(manifest.get("evidence_kind") or manifest.get("role") or "").strip().lower()
    is_audit_evidence = evidence_kind in audit_kinds or bool(str(manifest.get("auditor_identity") or "").strip())

    extra_fm = {
        "authorization_kind": auth_info["authorization_kind"],
        "authorization_ref": auth_info["authorization_ref"],
        "authorization_path": auth_info["authorization_path"],
        "authorization_sha256": auth_info["authorization_sha256"],
        "manifest_path": str(mpath.resolve()),
        "manifest_sha256": manifest_sha256,
    }

    return _archive_evidence_core(
        root,
        task_id=task_id_str,
        repo=str(manifest.get("repo") or ""),
        commit_sha=str(manifest.get("commit_sha") or ""),
        tree_hash=str(manifest.get("tree_hash") or ""),
        env_fingerprint=str(manifest.get("env_fingerprint") or ""),
        command_signature=str(manifest.get("command_signature") or ""),
        outcome=str(manifest.get("outcome") or ""),
        log_path=str(manifest.get("log_path") or ""),
        log_sha256=str(manifest.get("log_sha256") or ""),
        artifacts=raw_artifacts,
        scope_paths=raw_scope,
        source_kind="external_admitted",
        actor=actor_str,
        executor_identity=str(manifest.get("executor_identity") or ""),
        auditor_identity=str(manifest.get("auditor_identity") or ""),
        provenance_ref=str(manifest.get("provenance_ref") or ""),
        request_id=effective_req_id,
        dry_run=dry_run,
        lang=effective_lang,
        now=eval_now,
        base_dirs=[mpath.resolve().parent, root],
        require_explicit_tree_hash=True,
        require_explicit_hashes=True,
        require_audit_identities=is_audit_evidence,
        extra_frontmatter=extra_fm,
        extra_text_scans=[(str(mpath.resolve()), raw_manifest_text)],
        action_label="admit",
    )


def render_evidence_archive(result: dict[str, Any], lang: str | None = None) -> str:
    """Render human-readable output for `evidence record` and `evidence admit`."""
    from tools.aipos_cli.i18n import resolve_language

    effective_lang = resolve_language(lang)
    texts = _evidence_texts(effective_lang)
    phase = str(texts["phase_dry_run"] if result.get("dry_run") else texts["phase_confirm"])
    action = str(result.get("action") or "record")
    header_key = "header_admit" if action == "admit" else "header_record"
    rec = result.get("record") or {}
    if result.get("ok"):
        if result.get("idempotent_replay"):
            status = str(texts["status_replayed"]).format(evidence_id=result.get("evidence_id") or "")
        elif result.get("wrote"):
            status = str(texts["status_written"]).format(
                source_kind=result.get("source_kind") or "",
                outcome=rec.get("outcome") or "",
            )
        else:
            status = str(texts["status_preview"]).format(
                source_kind=result.get("source_kind") or "",
                outcome=rec.get("outcome") or "",
            )
    else:
        status = str(texts["status_rejected"]).format(code=result.get("error_code") or "REJECTED")

    lines = [
        str(texts[header_key]).format(
            phase=phase,
            task_id=result.get("task_id") or "(none)",
            status=status,
        )
    ]
    if result.get("ok"):
        if result.get("record_path"):
            lines.append(str(texts["line_record"]).format(record_path=result["record_path"]))
        if rec:
            lines.append(
                str(texts["line_subject"]).format(
                    repo=rec.get("repo") or "",
                    commit_sha=str(rec.get("commit_sha") or "")[:12],
                    tree_hash=str(rec.get("tree_hash") or "")[:12],
                )
            )
            lines.append(
                str(texts["line_command"]).format(
                    command_signature=rec.get("command_signature") or "",
                    env_fingerprint=rec.get("env_fingerprint") or "",
                )
            )
    else:
        for reason in result.get("reasons") or []:
            lines.append(f"  - {reason}")
    return "\n".join(lines)


def render_evidence_query(result: dict[str, Any], lang: str | None = None) -> str:
    """Render human-readable output for `evidence query`."""
    from tools.aipos_cli.i18n import resolve_language

    effective_lang = resolve_language(lang)
    texts = _evidence_texts(effective_lang)
    matched = result.get("matched") or []
    stale = result.get("stale") or []
    status = str(texts["status_reusable"] if result.get("reusable") else texts["status_not_reusable"])
    lines = [
        str(texts["header_query"]).format(
            status=status,
            matched=len(matched),
            stale=len(stale),
        )
    ]
    for item in matched:
        lines.append(
            str(texts["line_match"]).format(
                evidence_id=item.get("evidence_id") or "",
                source_kind=item.get("source_kind") or "",
                match_kind=item.get("match_kind") or "",
                disjoint=str(bool(item.get("scope_disjoint_reusable"))).lower(),
                task_id=item.get("task_id") or "",
                commit_sha=str(item.get("commit_sha") or "")[:12],
            )
        )
    for item in stale:
        lines.append(
            str(texts["line_stale"]).format(
                evidence_id=item.get("evidence_id") or "",
                task_id=item.get("task_id") or "",
                reasons=", ".join(item.get("stale_reasons") or []),
            )
        )
    return "\n".join(lines)


def _parse_artifact_specs(specs: list[str] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in specs or []:
        text = str(raw or "").strip()
        if not text:
            continue
        if "=" in text:
            path_part, sha_part = text.rsplit("=", 1)
            out.append({"path": path_part.strip(), "sha256": sha_part.strip()})
        else:
            out.append({"path": text})
    return out


def _resolve_cli_governance_root(args: Any, *, lang: str, action: str, dry_run: bool) -> tuple[Path | None, int | None]:
    from tools.aipos_cli.aipos_cli import _find_repo_root_for_args

    texts = _evidence_texts(lang)
    try:
        return Path(_find_repo_root_for_args(args)), None
    except FileNotFoundError as exc:
        detail = _sanitize_en_detail(exc) if lang == "en" else str(exc)
        reason = str(texts["err_governance_unresolved"]).format(detail=detail)
        exit_nf = evidence_exit_code("not_found")
        payload = {
            "ok": False,
            "action": action,
            "verdict": "BLOCK",
            "task_id": getattr(args, "task_id", "") or "",
            "dry_run": dry_run,
            "wrote": False,
            "idempotent_replay": False,
            "error_code": "EVIDENCE_GOVERNANCE_UNRESOLVED",
            "reason": reason,
            "reasons": [reason],
            "exit_key": "not_found",
            "exit_code": exit_nf,
        }
        if bool(getattr(args, "json", False)):
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(render_evidence_archive(payload, lang=lang), file=sys.stderr)
        return None, exit_nf


def run_evidence_record_cli(args: Any) -> int:
    """CLI entrypoint for `lybra evidence record`."""
    from tools.aipos_cli.aipos_cli import _cli_language

    lang = _cli_language(args, "lybra evidence record")
    if lang is None:
        return evidence_exit_code("usage")
    dry_run = not bool(getattr(args, "confirm", False))
    gov_root, err_code = _resolve_cli_governance_root(args, lang=lang, action="record", dry_run=dry_run)
    if gov_root is None:
        return int(err_code or evidence_exit_code("not_found"))

    result = record_evidence(
        gov_root,
        task_id=args.task_id,
        repo=args.repo,
        commit_sha=args.commit_sha,
        tree_hash=getattr(args, "tree_hash", None),
        env_fingerprint=args.env_fingerprint,
        command_signature=args.command_signature,
        outcome=args.outcome,
        log_path=args.log_path,
        log_sha256=getattr(args, "log_sha256", None),
        artifacts=_parse_artifact_specs(getattr(args, "artifact", None)),
        scope_paths=getattr(args, "scope_path", None),
        actor=getattr(args, "actor", "") or "",
        executor_identity=getattr(args, "executor_identity", "") or "",
        auditor_identity=getattr(args, "auditor_identity", "") or "",
        provenance_ref=getattr(args, "provenance_ref", "") or "",
        request_id=getattr(args, "request_id", None),
        dry_run=dry_run,
        lang=lang,
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(render_evidence_archive(result, lang=lang), file=sys.stdout if result["ok"] else sys.stderr)
    return int(result["exit_code"])


def run_evidence_query_cli(args: Any) -> int:
    """CLI entrypoint for `lybra evidence query`."""
    from tools.aipos_cli.aipos_cli import _cli_language

    lang = _cli_language(args, "lybra evidence query")
    if lang is None:
        return evidence_exit_code("usage")
    gov_root, err_code = _resolve_cli_governance_root(args, lang=lang, action="query", dry_run=True)
    if gov_root is None:
        return int(err_code or evidence_exit_code("not_found"))

    if getattr(args, "card", None):  # AIPOS-F355: the same judgement and sentences as the auditor kickoff
        from tools.aipos_cli.evidence_reuse import card_lines
        from tools.aipos_cli.run_long import RunLongError

        try:
            found = card_lines(gov_root, str(args.card), lang)
        except (RunLongError, ValueError, OSError, subprocess.SubprocessError) as exc:
            print(str(exc), file=sys.stderr)
            return evidence_exit_code("rejected")
        print(json.dumps(found["view"], indent=2, ensure_ascii=False) if getattr(args, "json", False) else "\n".join(found["lines"]))
        return evidence_exit_code("ok")
    result = query_reusable_evidence(
        gov_root,
        repo=getattr(args, "repo", None),
        commit_sha=getattr(args, "commit_sha", None),
        tree_hash=getattr(args, "tree_hash", None),
        command_signature=getattr(args, "command_signature", None),
        env_fingerprint=getattr(args, "env_fingerprint", None),
        changed_paths=getattr(args, "changed_path", None),
        task_id=getattr(args, "task_id", None),
        lang=lang,
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(render_evidence_query(result, lang=lang))
    return int(result["exit_code"])


def run_evidence_admit_cli(args: Any) -> int:
    """CLI entrypoint for `lybra evidence admit`."""
    from tools.aipos_cli.aipos_cli import _cli_language

    lang = _cli_language(args, "lybra evidence admit")
    if lang is None:
        return evidence_exit_code("usage")
    dry_run = not bool(getattr(args, "confirm", False))
    gov_root, err_code = _resolve_cli_governance_root(args, lang=lang, action="admit", dry_run=dry_run)
    if gov_root is None:
        return int(err_code or evidence_exit_code("not_found"))

    result = admit_external_evidence(
        gov_root,
        manifest_path=args.manifest,
        actor=getattr(args, "actor", "") or "",
        envelope=getattr(args, "envelope", None),
        request_id=getattr(args, "request_id", None),
        dry_run=dry_run,
        lang=lang,
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(render_evidence_archive(result, lang=lang), file=sys.stdout if result["ok"] else sys.stderr)
    return int(result["exit_code"])


def run_evidence_cli(args: Any) -> int:
    """Top-level CLI dispatcher for `lybra evidence {record|query|admit}`."""
    subcmd = getattr(args, "evidence_command", None)
    if subcmd == "record":
        return run_evidence_record_cli(args)
    if subcmd == "query":
        return run_evidence_query_cli(args)
    if subcmd == "admit":
        return run_evidence_admit_cli(args)
    print(
        "usage: lybra evidence {record|query|admit} [--workspace-root <ROOT>] [--lang zh|en] [--json]",
        file=sys.stderr,
    )
    return evidence_exit_code("usage")


from tools.aipos_cli._cli_entry_guard import check_direct_invocation

check_direct_invocation(__name__)
