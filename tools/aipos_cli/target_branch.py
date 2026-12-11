"""Task integration targets. Source/fix bases never override this binding."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any


_TARGET_BINDING_ID_RE = re.compile(r"^bind_\d{8}_\d{6}_[0-9a-f]{8}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _valid_iso_timestamp(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def is_gate_born_claim_metadata(
    metadata: dict[str, Any] | None,
    *,
    expected_task_id: str | None = None,
    expected_claim_id: str | None = None,
) -> bool:
    """AIPOS-F299: Gate-born claim record authenticity check (transitions.schema record_authenticity.gate_markers.claim)."""
    from tools.aipos_cli.record_writer import record_file_prefix
    from tools.schema_constants import RecordType

    if not isinstance(metadata, dict):
        return False
    rtype = str(metadata.get("record_type") or "").strip()
    if rtype not in {RecordType.CLAIM, RecordType.CLAIM_LOG, RecordType.CLAIM_RECORD}:
        return False
    cid = str(metadata.get("claim_id") or "").strip()
    prefix = f"{record_file_prefix('claims')}_"
    if not cid or not cid.startswith(prefix):
        return False
    if expected_claim_id and cid != expected_claim_id:
        return False
    if expected_task_id and str(metadata.get("task_id") or "").strip() != expected_task_id:
        return False
    claimed_at = metadata.get("claimed_at") or metadata.get("timestamp")
    return _valid_iso_timestamp(claimed_at)


def is_gate_born_return_metadata(
    metadata: dict[str, Any] | None,
    *,
    expected_task_id: str | None = None,
    expected_return_id: str | None = None,
) -> bool:
    """AIPOS-F299: Gate-born return record authenticity check (transitions.schema record_authenticity.gate_markers.return)."""
    from tools.aipos_cli.record_writer import record_file_prefix
    from tools.schema_constants import RecordType

    if not isinstance(metadata, dict):
        return False
    rtype = str(metadata.get("record_type") or "").strip()
    if rtype not in {RecordType.RETURN, RecordType.RETURN_RECORD}:
        return False
    rid = str(metadata.get("return_id") or "").strip()
    prefix = f"{record_file_prefix('returns')}_"
    if not rid or not rid.startswith(prefix):
        return False
    if expected_return_id and rid != expected_return_id:
        return False
    if expected_task_id and str(metadata.get("task_id") or "").strip() != expected_task_id:
        return False
    returned_at = metadata.get("returned_at") or metadata.get("timestamp")
    return _valid_iso_timestamp(returned_at)


def compute_target_binding_seal(fields: dict[str, Any]) -> str:
    """AIPOS-F299: Deterministic SHA-256 chain seal across bound evidence references and file digests."""
    payload = {
        "task_id": str(fields.get("task_id") or ""),
        "target_branch": str(fields.get("target_branch") or ""),
        "repository": str(fields.get("repository") or ""),
        "commit_sha": str(fields.get("commit_sha") or ""),
        "tree_hash": str(fields.get("tree_hash") or ""),
        "claim_record_ref": str(fields.get("claim_record_ref") or ""),
        "claim_record_sha256": str(fields.get("claim_record_sha256") or ""),
        "return_record_ref": str(fields.get("return_record_ref") or ""),
        "return_record_sha256": str(fields.get("return_record_sha256") or ""),
        "verdict_record_ref": str(fields.get("verdict_record_ref") or ""),
        "verdict_record_sha256": str(fields.get("verdict_record_sha256") or ""),
        "authorization_kind": str(fields.get("authorization_kind") or ""),
        "authorization_ref": str(fields.get("authorization_ref") or ""),
        "authorization_path": str(fields.get("authorization_path") or ""),
        "authorization_sha256": str(fields.get("authorization_sha256") or ""),
    }
    canonical = "lybra.target_binding.v1|" + json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _verify_single_target_binding_file(
    governance_root: Path,
    task_id: str,
    binding_file: Path,
) -> tuple[dict[str, Any] | None, str | None]:
    """Verify authenticity and full evidence fingerprints of a single target_binding file."""
    from tools.aipos_cli.audit_helpers import is_gate_born_verdict_metadata
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.next_resolver import _find_task_in_queue, _read_frontmatter
    from tools.aipos_cli.record_writer import (
        ensure_safe_record_path,
        expected_claim_log_path,
        record_dir,
        record_file_prefix,
    )
    from tools.schema_constants import RecordType, Verdict
    from tools.schema_loader import SchemaLoadError

    prefix = f"{record_file_prefix('target_bindings')}_"
    if binding_file.is_symlink() or not binding_file.is_file() or not binding_file.name.startswith(prefix):
        return None, f"{binding_file.name}: missing gate-born target_binding filename prefix"
    try:
        meta, _body = require_frontmatter(binding_file)
    except (FrontmatterReadError, OSError, ValueError) as exc:
        return None, f"{binding_file.name}: unreadable target_binding frontmatter ({exc})"

    binding_id = str(meta.get("binding_id") or "").strip()
    if (
        str(meta.get("record_type") or "").strip() != RecordType.TARGET_BINDING
        or binding_id != binding_file.stem
        or not _TARGET_BINDING_ID_RE.fullmatch(binding_id)
        or str(meta.get("event_type") or "").strip() != "cli_artifact_bind_target"
        or str(meta.get("surface") or "").strip() != "cli"
        or str(meta.get("operation") or "").strip() != "artifact_bind_target"
        or not _valid_iso_timestamp(meta.get("bound_at"))
        or not str(meta.get("actor") or "").strip()
        or str(meta.get("task_id") or "").strip() != task_id
    ):
        return None, f"{binding_file.name}: missing gate-born target_binding authenticity markers"

    try:
        bound_target = validate_branch_name(meta.get("target_branch"))
    except SchemaLoadError as exc:
        return None, f"{binding_file.name}: invalid target_branch ({exc})"

    commit_sha = str(meta.get("commit_sha") or "").strip()
    tree_hash = str(meta.get("tree_hash") or "").strip()
    if not _SHA1_RE.fullmatch(commit_sha) or not _SHA1_RE.fullmatch(tree_hash):
        return None, f"{binding_file.name}: invalid commit_sha or tree_hash"

    for sha_key in ("claim_record_sha256", "return_record_sha256", "verdict_record_sha256", "authorization_sha256", "evidence_chain_seal"):
        if not _SHA256_RE.fullmatch(str(meta.get(sha_key) or "").strip()):
            return None, f"{binding_file.name}: missing or malformed {sha_key}"

    if compute_target_binding_seal(meta) != str(meta.get("evidence_chain_seal") or "").strip():
        return None, f"{binding_file.name}: evidence_chain_seal mismatch (forged or tampered target_binding)"

    # Verify authorization artifact fingerprint & authenticity
    auth_kind = str(meta.get("authorization_kind") or "").strip()
    auth_ref = str(meta.get("authorization_ref") or "").strip()
    auth_rel = str(meta.get("authorization_path") or "").strip()
    gov_resolved = governance_root.resolve()
    if auth_kind in {"project_authorization", "owner_autonomy_policy"}:
        from tools.aipos_cli.autonomy_policy import authorizations_dir, policies_dir

        if not auth_rel or ".." in Path(auth_rel).parts:
            return None, f"{binding_file.name}: missing authorization_path"
        auth_file = (governance_root / auth_rel)
        expected_base = (
            authorizations_dir(governance_root).resolve()
            if auth_kind == "project_authorization"
            else policies_dir(governance_root).resolve()
        )
        try:
            auth_resolved = auth_file.resolve()
            auth_resolved.relative_to(gov_resolved)
            auth_resolved.relative_to(expected_base)
        except (OSError, ValueError):
            return None, f"{binding_file.name}: authorization_path escapes declared authorizations/policies root"
        if auth_file.is_symlink() or not auth_file.is_file():
            return None, f"{binding_file.name}: referenced authorization file {auth_rel} missing"
        if _sha256_file(auth_resolved) != str(meta["authorization_sha256"]):
            return None, f"{binding_file.name}: authorization file sha256 mismatch"
        try:
            auth_fm, _ab = require_frontmatter(auth_resolved)
        except (FrontmatterReadError, OSError, ValueError) as exc:
            return None, f"{binding_file.name}: authorization file unreadable ({exc})"
        id_key = "authorization_id" if auth_kind == "project_authorization" else "policy_id"
        if str(auth_fm.get("record_type") or "").strip() != auth_kind or str(auth_fm.get(id_key) or "").strip() != auth_ref:
            return None, f"{binding_file.name}: authorization file {id_key}/record_type mismatch"
    else:
        return None, f"{binding_file.name}: unsupported authorization_kind {auth_kind!r}"

    # Cross-verify card in queue
    card_path, _q = _find_task_in_queue(governance_root, task_id)
    if not card_path:
        return None, f"{binding_file.name}: task card {task_id} not found in queue"
    try:
        card_fm = _read_frontmatter(card_path)
        if card_target_branch(card_fm) != bound_target:
            return None, f"{binding_file.name}: card target_branch does not match bound target {bound_target}"
    except (FrontmatterReadError, SchemaLoadError, OSError, ValueError) as exc:
        return None, f"{binding_file.name}: card target verification failed ({exc})"

    # Cross-verify claim_record authenticity & sha256 fingerprint
    claim_ref = str(meta.get("claim_record_ref") or "").strip()
    try:
        claim_path = ensure_safe_record_path(
            governance_root,
            expected_claim_log_path(governance_root, task_id, claim_ref),
            RecordType.CLAIM_LOG,
            task_id,
        )
    except ValueError as exc:
        return None, f"{binding_file.name}: invalid claim_record_ref ({exc})"
    if claim_path.is_symlink() or not claim_path.is_file():
        return None, f"{binding_file.name}: referenced claim_record {claim_ref} missing"
    if _sha256_file(claim_path) != str(meta["claim_record_sha256"]):
        return None, f"{binding_file.name}: claim_record sha256 fingerprint mismatch"
    try:
        claim_fm = _read_frontmatter(claim_path)
    except (FrontmatterReadError, OSError, ValueError) as exc:
        return None, f"{binding_file.name}: claim_record unreadable ({exc})"
    if not is_gate_born_claim_metadata(claim_fm, expected_task_id=task_id, expected_claim_id=claim_ref):
        return None, f"{binding_file.name}: claim_record lacks gate-born authenticity"
    if claim_fm.get("target_branch") != bound_target:
        return None, f"{binding_file.name}: claim_record target_branch does not match {bound_target}"

    # Cross-verify return_record authenticity, lack of original target_branch, & sha256 fingerprint
    return_ref = str(meta.get("return_record_ref") or "").strip()
    return_path = record_dir(governance_root, "returns", task_id) / f"{return_ref}.md"
    if return_path.is_symlink() or not return_path.is_file():
        return None, f"{binding_file.name}: referenced return_record {return_ref} missing"
    if _sha256_file(return_path) != str(meta["return_record_sha256"]):
        return None, f"{binding_file.name}: return_record sha256 fingerprint mismatch"
    try:
        return_fm = _read_frontmatter(return_path)
    except (FrontmatterReadError, OSError, ValueError) as exc:
        return None, f"{binding_file.name}: return_record unreadable ({exc})"
    if not is_gate_born_return_metadata(return_fm, expected_task_id=task_id, expected_return_id=return_ref):
        return None, f"{binding_file.name}: return_record lacks gate-born authenticity"
    raw_subject = return_fm.get("artifact_subject")
    if not isinstance(raw_subject, dict):
        return None, f"{binding_file.name}: return_record lacks artifact_subject"
    if str(raw_subject.get("target_branch") or "").strip():
        return None, f"{binding_file.name}: original return_record already carries target_branch"
    if str(raw_subject.get("commit_sha") or "").strip() != commit_sha or str(raw_subject.get("tree_hash") or "").strip() != tree_hash:
        return None, f"{binding_file.name}: return_record commit_sha/tree_hash mismatch"

    # Cross-verify verdict_record authenticity, PASS/PASS_WITH_NOTES, return ref, & sha256 fingerprint
    verdict_ref = str(meta.get("verdict_record_ref") or "").strip()
    verdict_path = record_dir(governance_root, "audit_verdicts", task_id) / f"{verdict_ref}.md"
    if verdict_path.is_symlink() or not verdict_path.is_file():
        return None, f"{binding_file.name}: referenced verdict_record {verdict_ref} missing"
    if _sha256_file(verdict_path) != str(meta["verdict_record_sha256"]):
        return None, f"{binding_file.name}: verdict_record sha256 fingerprint mismatch"
    try:
        verdict_fm = _read_frontmatter(verdict_path)
    except (FrontmatterReadError, OSError, ValueError) as exc:
        return None, f"{binding_file.name}: verdict_record unreadable ({exc})"
    if not is_gate_born_verdict_metadata(verdict_fm) or str(verdict_fm.get("verdict_id") or "").strip() != verdict_ref:
        return None, f"{binding_file.name}: verdict_record lacks gate-born authenticity"
    if str(verdict_fm.get("verdict") or "").strip().upper() not in {Verdict.PASS, Verdict.PASS_WITH_NOTES}:
        return None, f"{binding_file.name}: verdict_record is not PASS/PASS_WITH_NOTES"
    if str(verdict_fm.get("reviewed_return_record_ref") or "").strip() != return_ref:
        return None, f"{binding_file.name}: verdict_record reviewed_return_record_ref mismatch"
    v_subj = verdict_fm.get("artifact_subject") if isinstance(verdict_fm.get("artifact_subject"), dict) else {}
    if str(v_subj.get("commit_sha") or "").strip().lower() != commit_sha.lower():
        return None, f"{binding_file.name}: verdict_record commit_sha mismatch"

    return {**meta, "_path": str(binding_file)}, None


def inspect_target_bindings(
    governance_root: Path,
    task_id: str,
    return_id: str | None = None,
) -> dict[str, Any]:
    """AIPOS-F299: Inspect and verify all target_binding records for task_id.

    Fail-closed: ANY forged, non-gate-born, unreadable, fingerprint-mismatched, or conflicting
    file inside 5_tasks/records/target_bindings/<task_id>/ sets ok=False with problem reason.
    """
    from tools.aipos_cli.record_writer import record_dir, validate_safe_task_id

    try:
        validate_safe_task_id(task_id)
        bindings_dir = record_dir(governance_root, "target_bindings", task_id)
    except ValueError as exc:
        return {"ok": False, "records": [], "matched": None, "problem": f"TARGET_BRANCH_VERDICT_MISMATCH: {exc}"}

    if not bindings_dir.exists():
        return {"ok": True, "records": [], "matched": None, "problem": None}
    if bindings_dir.is_symlink() or not bindings_dir.is_dir():
        return {
            "ok": False,
            "records": [],
            "matched": None,
            "problem": "TARGET_BRANCH_VERDICT_MISMATCH: target_bindings directory is invalid",
        }

    entries = sorted(p for p in bindings_dir.iterdir() if p.name != ".gitkeep")
    if not entries:
        return {"ok": True, "records": [], "matched": None, "problem": None}

    verified: list[dict[str, Any]] = []
    for entry in entries:
        if entry.is_dir() or entry.suffix.lower() != ".md":
            return {
                "ok": False,
                "records": [],
                "matched": None,
                "problem": f"TARGET_BRANCH_VERDICT_MISMATCH: unexpected entry in target_bindings ({entry.name})",
            }
        rec, err = _verify_single_target_binding_file(governance_root, task_id, entry)
        if err is not None or rec is None:
            return {
                "ok": False,
                "records": [],
                "matched": None,
                "problem": f"TARGET_BRANCH_VERDICT_MISMATCH: invalid or forged target_binding ({err})",
            }
        verified.append(rec)

    # Check cross-record consistency (no conflicting targets or return bindings)
    targets = {(str(r["return_record_ref"]), str(r["target_branch"]), str(r["commit_sha"])) for r in verified}
    if len({t[1] for t in targets}) > 1 or len(targets) > 1:
        return {
            "ok": False,
            "records": [],
            "matched": None,
            "problem": "TARGET_BRANCH_VERDICT_MISMATCH: conflicting target_binding records for task",
        }

    matched = None
    if return_id:
        for rec in verified:
            if str(rec.get("return_record_ref") or "") == return_id:
                matched = rec
                break
    elif verified:
        matched = verified[-1]

    return {"ok": True, "records": verified, "matched": matched, "problem": None}


def verified_target_binding(
    governance_root: Path,
    task_id: str,
    return_id: str,
) -> dict[str, Any] | None:
    """AIPOS-F299: Single-source verified target_binding lookup for (task_id, return_id)."""
    clean_return = str(return_id or "").strip()
    if not clean_return:
        return None
    inspected = inspect_target_bindings(Path(governance_root), task_id, clean_return)
    if not inspected["ok"]:
        return None
    return inspected["matched"]


def validate_branch_name(name: Any) -> str:
    from tools.schema_loader import SchemaLoadError, get_branch_integration

    prefix = str(get_branch_integration()["branch_pattern"]).split("{task_id}")[0]
    if (not isinstance(name, str) or not name or name != name.strip()
            or name.startswith(("-", "refs/")) or name in {
                "HEAD", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                "REVERT_HEAD", "BISECT_HEAD", "AUTO_MERGE"}
            or (len(name) == 40 and all(c in "0123456789abcdefABCDEF" for c in name))
            or (prefix and name.startswith(prefix))
            or subprocess.run(["git", "check-ref-format", "refs/heads/" + name], capture_output=True).returncode):
        raise SchemaLoadError("TARGET_BRANCH_INVALID: expected a local integration branch name")
    return name


def card_target_branch(metadata: dict[str, Any] | None = None,
                       branch_integration: dict[str, Any] | None = None) -> str:
    from tools.aipos_cli.next_resolver import card_base_branch
    from tools.schema_loader import SchemaLoadError

    fm = metadata or {}
    target = validate_branch_name(fm["target_branch"]) if "target_branch" in fm else card_base_branch(branch_integration)
    if "claimed_target_branch" in fm and fm["claimed_target_branch"] != target:
        raise SchemaLoadError("TARGET_BRANCH_CHANGED_AFTER_CLAIM: create a new card instead of changing its integration target")
    return target


def _source_target_problem(governance_root: Path, fm: dict[str, Any], target: str, repo: Path,
                           chain: frozenset[str]) -> str | None:
    from tools.aipos_cli.next_resolver import _find_task_in_queue, _read_frontmatter, _card_repo_root, forensic_subject

    carried = fm.get("carried_from") or {}
    if not isinstance(carried, dict):
        return "TARGET_BRANCH_SOURCE_INVALID: carried_from must be an object"
    sources = (forensic_subject(fm), fm.get("reviewed_task_id"), fm.get("derived_from_audit_task_id"),
               fm.get("supplementary_of"), carried.get("task_id"))
    for source in dict.fromkeys(str(value) for value in sources if value):
        if source in chain:
            return f"TARGET_BRANCH_SOURCE_CYCLE: {source}"
        path, _ = _find_task_in_queue(governance_root, source)
        if path is None:
            return f"TARGET_BRANCH_SOURCE_MISSING: {source}"
        source_fm = _read_frontmatter(path)
        source_repo = _card_repo_root(governance_root, source, source_fm)
        if card_target_branch(source_fm) != target or source_repo.resolve() != repo.resolve():
            return f"TARGET_BRANCH_SOURCE_MISMATCH: {source}"
        problem = _source_target_problem(governance_root, source_fm, target, repo, chain | {source})
        if problem:
            return problem
    return None


def target_branch_problem(governance_root: Path, metadata: dict[str, Any] | None, *,
                          require_binding: bool = False) -> str | None:
    from tools.aipos_cli.workspace_config import CardRepoUnresolved
    from tools.schema_loader import SchemaLoadError
    from tools.aipos_cli.next_resolver import _card_repo_root, _read_frontmatter

    fm = metadata or {}
    if "target_branch" not in fm and "claimed_target_branch" not in fm:
        return None  # Historical cards retain the original default policy.
    try:
        target = card_target_branch(fm)
        repo = _card_repo_root(governance_root, str(fm.get("task_id") or "<card>"), fm)
        result = subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "--hash", "refs/heads/" + target],
                                capture_output=True, text=True, timeout=10)
        if result.returncode:
            return f"TARGET_BRANCH_NOT_LOCAL: {target} in {repo}"
        resolved = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", target + "^{commit}"],
                                  capture_output=True, text=True, timeout=10)
        if resolved.returncode or resolved.stdout.strip() != result.stdout.strip():
            return f"TARGET_BRANCH_AMBIGUOUS: {target} does not resolve uniquely to its local branch commit"
        problem = _source_target_problem(governance_root, fm, target, repo,
                                         frozenset({str(fm.get("task_id") or "<card>")}))
        if problem:
            return problem
        if require_binding and fm.get("claim_id"):
            from tools.aipos_cli.record_writer import ensure_safe_record_path, expected_claim_log_path
            from tools.schema_constants import RecordType

            tid_str = str(fm.get("task_id") or "")
            claim_path = ensure_safe_record_path(
                governance_root,
                expected_claim_log_path(governance_root, tid_str, str(fm["claim_id"])),
                RecordType.CLAIM_LOG,
                tid_str,
            )
            if not claim_path.is_file() or _read_frontmatter(claim_path).get("target_branch") != target:
                return "TARGET_BRANCH_CLAIM_BINDING_MISMATCH: claim record does not bind this target"
    except (SchemaLoadError, CardRepoUnresolved, ValueError, OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return None


def verdict_target_problem(governance_root: Path, task_id: str, verdict: dict[str, Any]) -> str | None:
    from tools.aipos_cli.next_resolver import _find_task_in_queue, _read_frontmatter, return_record_subject

    path, _ = _find_task_in_queue(governance_root, task_id)
    if not path:
        return None
    fm = _read_frontmatter(path)
    if "target_branch" not in fm and "claimed_target_branch" not in fm:
        return None
    problem = target_branch_problem(governance_root, fm, require_binding=True)
    if problem:
        return problem
    return_ref = str(verdict.get("reviewed_return_record_ref") or "")
    inspected = inspect_target_bindings(governance_root, task_id, return_ref)
    if not inspected["ok"]:
        return str(inspected["problem"])
    subject = return_record_subject(governance_root, task_id, return_ref)
    if not subject or subject.get("target_branch") != card_target_branch(fm):
        return "TARGET_BRANCH_VERDICT_MISMATCH: verdict must reference a return bound to this integration target"
    artifact = verdict.get("artifact_subject") or {}
    if subject.get("commit_sha") != artifact.get("commit_sha"):
        return "TARGET_BRANCH_VERDICT_MISMATCH: return and verdict must bind the same candidate"
    return None
