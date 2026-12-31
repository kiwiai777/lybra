"""AIPOS-F355: build and test once; the audit, the merge and the deployment cite the same result.

The one judgement behind every surface that says "run it" or "cite it": `lybra run-long` (looks up before it runs, records after), the
executor and auditor kickoff, the audit card, `lybra evidence query --card`, the post-merge regression and its baseline query, and the
deployment package check. Declaration and wording: verbs.schema `lybra_evidence.reuse`; storage: the evidence ledger
(`evidence_ledger.archive_product_run`), no second register.

What counts: only runs the product started and recorded itself (`source_kind = product_run`). A record is usable when the source tree is
the same, command / dependencies / environment are the same, it ended normally with exit code 0, and its log, case list and artifacts still
hash to what was recorded. Whatever is unclear is redone, and the reason is said. Nothing here ever stops a rerun.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

PASS, FAIL, NOT_RUN = "PASS", "FAIL", "NOT_RUN"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class NotRecordable(Exception):
    """This run cannot become citable evidence. `code` is a key of texts.not_registered."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.detail = code, detail


def declaration() -> dict[str, Any]:
    """verbs.schema lybra_evidence.reuse (missing keys = SchemaLoadError)."""
    from tools.aipos_cli.evidence_ledger import EVIDENCE_VERB, evidence_declaration
    from tools.schema_loader import SchemaLoadError

    whole = evidence_declaration()
    decl = whole.get("reuse")
    needed = ("source_kind", "retained_dir", "credential_mask", "command_noise", "outside_allowed", "external_effects", "environment",
              "case_formats", "references", "history_commits", "texts")
    if not isinstance(decl, dict) or any(k not in decl for k in needed) or decl["source_kind"] not in whole["source_kinds"]:
        raise SchemaLoadError(f"verbs.schema.json verbs.{EVIDENCE_VERB}.reuse must declare {list(needed)}")
    return decl


def text(key: str, /, lang: str | None = None, **values: Any) -> str:
    """One sentence of reuse.texts (dotted key) in the reader's language."""
    from tools.aipos_cli.i18n import resolve_language, texts

    found: Any = texts(declaration()["texts"], lang or resolve_language(), where="verbs.schema.json verbs.lybra_evidence.reuse.texts")
    for part in key.split("."):
        found = found[part]
    return str(found).format(**values)


def _listed(items: list[str], lang: str | None, limit: int | None = None) -> str:
    limit = limit or int(declaration()["references"]["max_listed"])
    return ", ".join(items[:limit]) + (" " + text("more", lang, n=len(items)) if len(items) > limit else "")


def _sha(path: Path) -> str:
    from tools.aipos_cli.evidence_ledger import _sha256_file

    return _sha256_file(path)


def _git(repo: Path, *args: str) -> str:
    """git output (stripped); failure = ValueError with git's own words."""
    done = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=off", *args], capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise ValueError(f"git {args[0]}: {(done.stderr or done.stdout).strip()[:300]}")
    return done.stdout.strip("\n")


def tree_of(repo: Path, commit: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{commit}^{{tree}}")


# ---------------------------------------------------------------------------
# Command and environment
# ---------------------------------------------------------------------------

def command_signature(command: str, cwd: Path, top: Path) -> str:
    """The command without what only moves the log or a cache, with paths relative to the repository: the same work gets the same signature
    from any checkout."""
    out = " " + command.strip()
    for pattern in declaration()["command_noise"]["patterns"]:
        out = re.sub(pattern, "", out)
    for root in sorted({str(cwd), str(cwd.resolve()), str(top), str(top.resolve())}, key=len, reverse=True):
        out = re.sub(re.escape(root) + r"(?=[/\s'\";&|)]|$)", "." if Path(root).resolve() == cwd.resolve() else "<top>", out)
    out = re.sub(r"^\s*cd\s+[\"']?\.[\"']?/?\s*&&\s*", "", out)
    out = re.sub(r"(?<=\s)\./(?=[\w.])", "", " " + " ".join(out.split()))
    rel = os.path.relpath(cwd.resolve(), top.resolve())
    return out.strip() if rel == "." else f"cd {rel} && {out.strip()}"


def entry_signature(runall_path: str) -> str:
    return f"bash {runall_path}"


def _command_problem(command: str, signature: str) -> NotRecordable | None:
    """Why this command's result could not be trusted or repeated from the source tree alone."""
    decl = declaration()
    noise = decl["command_noise"]
    piped = re.search(noise["piped"], command)
    if piped and not re.search(noise["exit_kept_by"], command):
        return NotRecordable("exit_masked", piped.group(0).strip())
    try:
        lexer = shlex.shlex(re.sub(r"\d?>&\d", "", signature), posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        return NotRecordable("exit_masked", str(exc))
    guarded = bool(re.search(r"\bset\s+-\w*e", signature))
    kept = guarded and "pipefail" in signature
    for token in tokens:
        bare = token.strip("()")
        if not bare or set(bare) - set(";&|\n") or bare == "&&":
            continue
        if (bare in (";", "\n") and guarded) or (bare == "|" and kept):
            continue
        return NotRecordable("exit_masked", bare.replace("\n", "\\n"))
    effect = re.search(decl["external_effects"]["pattern"], signature)
    if effect:
        return NotRecordable("external_effect", effect.group(0).strip(" \t;&|("))
    for token in tokens:
        value = token.split("=", 1)[-1]
        if (value.startswith(("/", "~", "$")) or "../" in value) and not value.startswith(tuple(decl["outside_allowed"])):
            return NotRecordable("outside_inputs", token)
    return None


_PY_PROBE = """
import importlib.metadata as m, json, re, sys
norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
have = {norm(d.metadata["Name"]): d for d in m.distributions() if d.metadata and d.metadata["Name"]}
todo = [norm(n) for n in sys.argv[1:]] or list(have)
todo += [n for n, d in have.items() if n == "pytest" or any(e.group == "pytest11" for e in d.entry_points)]
seen = {}
while todo:
    n = todo.pop()
    if n in seen: continue
    d = have.get(n); seen[n] = d.version if d else "absent"
    for r in (d.requires or [] if d else []):
        if "extra ==" not in r: todo.append(norm(re.match(r"[A-Za-z0-9._-]+", r).group(0)))
print(json.dumps([sys.implementation.name + " " + sys.version.split()[0], sorted(seen.items())]))
"""


def _declared_python_packages(top: Path) -> list[str]:
    names: set[str] = set()
    for path in top.glob("*requirements*.txt"):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if found := re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line):
                names.add(found.group(1))
    pyproject = top / "pyproject.toml"
    if pyproject.is_file():
        import tomllib

        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            return []
        project = data.get("project") or {}
        groups = [project.get("dependencies") or [], *(project.get("optional-dependencies") or {}).values(),
                  *(data.get("dependency-groups") or {}).values()]
        names.update(found.group(1) for group in groups for item in group if isinstance(item, str)
                     and (found := re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", item)))
        poetry = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
        names.update(n for n in poetry if n != "python")
        names.add("pytest")  # a readable declaration with no dependencies: only the test runner matters
    return sorted(names)


def _probe(argv: list[str], cwd: Path, seconds: float) -> str:
    """Output of a version probe; "absent" = the tool is not installed; "" = it is there but could not be read."""
    if not shutil.which(argv[0]) and not Path(argv[0]).is_file():
        return "absent"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        done = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=seconds, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout.strip() or done.stderr.strip()) if done.returncode == 0 else ""


def environment(cwd: Path, env_keys: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """{component: value} that decides whether a result still holds. "" = could not be read (never treated as equal)."""
    import platform

    decl = declaration()["environment"]
    seconds = float(decl["timeout_seconds"])
    top = Path(_git(cwd, "rev-parse", "--show-toplevel"))
    names = {line.rsplit("/", 1)[-1] for line in _git(top, "ls-files").splitlines()}
    out = {"system": f"{platform.system()} {platform.machine()}"}
    for tool, spec in decl["toolchains"].items():
        if not any(fnmatch.filter(names, marker) for marker in spec["markers"]):
            continue
        if spec.get("probe") == "python":
            for label, python in (("python", "python3"), ("venv", str(top / ".venv" / "bin" / "python"))):
                if label == "venv" and not Path(python).is_file():
                    continue
                raw = _probe([python, "-c", _PY_PROBE, *_declared_python_packages(top)], cwd, seconds)
                version, packages = (raw, raw) if raw in ("", "absent") else json.loads(raw)
                out[label] = version
                out[f"{label}:packages"] = packages if isinstance(packages, str) else " ".join(f"{n}={v}" for n, v in packages)
            continue
        out[tool] = _probe(list(spec["version"]), cwd, seconds).split("\n")[0]
        lock = cwd / str(spec.get("lock") or "")
        if spec.get("lock") and lock.is_file():
            out[f"{tool}:modules"] = _sha(lock)[:16]
    own = str(Path(__file__).resolve().parents[2])
    for name in dict.fromkeys([*decl["variables"], *env_keys]):
        value = os.environ.get(name, "")
        if name == "PYTHONPATH":  # the product adds its own package root when it spawns a run; that is not the caller's environment
            parts = [p for p in value.split(os.pathsep) if p and p != own]
            value = os.pathsep.join("." + p[len(str(top)):] if p == str(top) or p.startswith(f"{top}/") else p for p in parts)
        if value:
            out[f"var:{name}"] = hashlib.sha256(value.encode()).hexdigest()[:16]
    return out


def environment_fingerprint(components: dict[str, str]) -> str:
    return "env1:" + hashlib.sha256(json.dumps(components, sort_keys=True).encode()).hexdigest()


def environment_changes(recorded: dict[str, Any], current: dict[str, str]) -> tuple[list[str], list[str]]:
    """(changed components, unreadable components). Installed node modules and an in-tree virtual environment are compared only when both sides
    have them: another checkout of the same commit usually has neither, and the lock file in the tree already pins them."""
    changed, unknown = [], []
    for name in sorted({*recorded, *current}):
        before, now = recorded.get(name), current.get(name)
        if (name.endswith(":modules") or name.startswith("venv")) and (before is None or now is None):
            continue
        if before == "" or now == "":
            unknown.append(name)
        elif before != now:
            changed.append(f"{name} {before or '-'} -> {now or '-'}" if len(str(before)) + len(str(now)) < 60 and not name.startswith("var:") else name)
    return changed, unknown


# ---------------------------------------------------------------------------
# Test cases in a log
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _case_rules() -> tuple[list[tuple[Any, Any, bool]], dict[str, str]]:
    decl = declaration()["case_formats"]
    rules = [(re.compile(r["pattern"]), re.compile(r["item"]) if r.get("item") else None, bool(r.get("verdict"))) for r in decl["lines"]]
    return rules, {word: status for status, words in decl["marks"].items() for word in words}


def read_cases(log: str) -> dict[str, Any]:
    """{"files": {name: {passed, failed, skipped, ok?}}, "totals": {...}} of the test cases a log shows; no result recognised = {}."""
    rules, marks = _case_rules()
    lines: dict[str, dict[str, int]] = {}
    summary: dict[str, dict[str, int]] = {}
    verdict: dict[str, bool] = {}
    totals: dict[str, int] = {}
    section: str | None = None

    def add(bucket: dict[str, int], status: str, n: int = 1) -> None:
        bucket[status] = bucket.get(status, 0) + n

    for raw in log.splitlines():
        line = _ANSI_RE.sub("", raw).rstrip()
        for pattern, item, is_verdict in rules:
            found = pattern.search(line)
            if not found:
                continue
            got = {k: v for k, v in found.groupdict().items() if v is not None}
            name = got.get("file")
            if "section" in got:
                section = got["section"]
            elif is_verdict:
                verdict[name] = marks[got["mark"]] == "passed"
                section = None
            elif "dots" in got:
                for mark in got["dots"]:
                    add(lines.setdefault(name, {}), marks[mark])
            elif name and "mark" in got:
                add(lines.setdefault(name, {}), marks[got["mark"]])
            else:
                target = summary.setdefault(name or section, {}) if name or section else totals
                if item is not None:
                    for part in item.finditer(got["items"]):
                        add(target, marks[part["mark"]], int(part["n"]))
                elif "mark" in got:
                    add(target, marks[got["mark"]], int(got.get("n", 1)))
                else:
                    bad, skipped = int(got.get("failed", 0)) + int(got.get("errors", 0)), int(got.get("skipped", 0))
                    add(target, "failed", bad)
                    add(target, "skipped", skipped)
                    add(target, "passed", int(got["total"]) - bad - skipped)
            break
    files: dict[str, dict[str, Any]] = {}
    for name in sorted({*lines, *summary, *verdict}):
        counts = summary.get(name) or lines.get(name) or {}
        files[name] = {s: counts.get(s, 0) for s in ("passed", "failed", "skipped")}
        if name in verdict:
            files[name]["ok"] = verdict[name]
    if not totals:
        for counts in files.values():
            for status in ("passed", "failed", "skipped"):
                add(totals, status, counts[status] or int(status == "passed" and counts.get("ok") is True and not any(
                    counts[s] for s in ("passed", "failed", "skipped"))))
    if not files and not any(totals.values()):
        return {}
    return {"files": files, "totals": {s: totals.get(s, 0) for s in ("passed", "failed", "skipped")}}


def _names_test(case: str, path: str) -> bool:
    """Does a name printed by a test runner (path, class name, go package) mean this file?"""
    if case == path or path.endswith("/" + case) or case.endswith("/" + path):
        return True
    dotted = path.rsplit(".", 1)[0].replace("/", ".")
    if "/" not in case and (dotted == case or dotted.endswith("." + case)):
        return True
    return path.endswith("_test.go") and "/" in path and case.endswith("/" + path.rsplit("/", 1)[0])


def test_state(cases: dict[str, Any], command: str, path: str) -> str:
    """How a passing run treated one test file: ran | skipped (some or all cases skipped) | unclear (the log also shows skips it does not
    attribute, and says no more about this file than that it passed or that the command named it) | "" (not run)."""
    files = cases.get("files") or {}
    hits = [counts for name, counts in files.items() if _names_test(name, path)]
    loose = int((cases.get("totals") or {}).get("skipped", 0)) > sum(c["skipped"] for c in files.values())
    if hits:
        if any(c.get("ok") is False or (c["failed"] and c.get("ok") is not True) for c in hits):
            return ""
        if any(c["skipped"] for c in hits):
            return "skipped"
        return "unclear" if loose and not any(c["passed"] for c in hits) else "ran"
    if re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w./-])", _from_top(command)):
        totals = cases.get("totals") or {}
        return "ran" if totals.get("passed") and not totals.get("skipped") else "unclear"
    return ""


def _from_top(signature: str) -> str:
    """The signature with the paths of a `cd <dir> && …` command written from the repository root."""
    found = re.match(r"cd (\S+) && (.*)$", signature, re.S)
    if not found:
        return signature
    base, rest = found.groups()
    return " ".join(os.path.normpath(f"{base}/{word}") if "/" in word or "." in word else word for word in rest.split())


# ---------------------------------------------------------------------------
# Recording a product run
# ---------------------------------------------------------------------------

def _card_repo(gov: Path, task_id: str) -> tuple[Path, dict[str, Any]]:
    from tools.aipos_cli.next_resolver import _card_repo_root
    from tools.aipos_cli.workspace_config import project_test_contract

    repo = _card_repo_root(gov, task_id, allow_governance_root=False)
    return Path(repo), project_test_contract(gov, repo)


def snapshot(gov: Path, task_id: str, cwd: Path, command: str) -> dict[str, Any]:
    """What a run is about to be run on: {repo, commit, tree, top, command, environment, entry}. NotRecordable = why it cannot be cited."""
    from tools.aipos_cli.workspace_config import CardRepoUnresolved
    from tools.schema_loader import SchemaLoadError

    try:
        repo, contract = _card_repo(gov, task_id)
        top = Path(_git(cwd, "rev-parse", "--show-toplevel"))
        commit = _git(top, "rev-parse", "--verify", "HEAD")
        tree = tree_of(repo, commit)  # the commit has to be in the product repository, wherever it was checked out
    except (CardRepoUnresolved, SchemaLoadError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise NotRecordable("no_source", str(exc).split("\n")[0][:200]) from exc
    signature = command_signature(command, cwd, top)
    problem = _command_problem(command, signature)
    if problem:
        raise problem
    dirty = _git(top, "status", "--porcelain")
    if dirty:
        raise NotRecordable("dirty", _listed([line[3:] for line in dirty.splitlines()], None, 5))
    from tools.aipos_cli.workspace_config import test_entries

    entry = next((e for e in test_entries(contract) if signature == entry_signature(e["runall_path"])), None)
    return {"repo": str(repo), "commit": commit, "tree": tree, "top": str(top), "command": signature,
            "environment": environment(cwd, contract["env_keys"]), "entry": entry}


def before_run(gov: Path, task_id: str, cwd: Path, command: str, *, rerun_reason: str | None = None) -> dict[str, Any]:
    """Look before running. {"subject", "why", "hit"} — hit = the usable record to cite instead of running; {"skip", "detail"} = the run is
    not citable (it runs all the same). Never raises: evidence trouble must not stop a run."""
    try:
        subject = snapshot(gov, task_id, cwd, command)
        same = [r for r in records(gov, subject["repo"]) if r["command_signature"] == subject["command"]]
        judged = judge(same, subject["tree"], subject["environment"])
        hit = next((r for r, bad in judged if not bad), None)
        required = _required_on_audit(gov, task_id, command)
        given = str(rerun_reason or "").strip()
        latest = judged[0] if judged else None
        why = given or (text("why_required") if required else text("why_changed", evidence_id=latest[0]["evidence_id"], reasons=describe(latest[1]))
                        if latest and latest[1] else text("why_first"))
        return {"subject": subject, "why": why, "hit": None if given or required else hit}
    except NotRecordable as exc:
        return {"skip": exc.code, "detail": exc.detail}
    except Exception as exc:  # said in the run view; the run itself goes ahead
        return {"skip": "error", "detail": f"{type(exc).__name__}: {exc}"[:300]}


def _required_on_audit(gov: Path, task_id: str, command: str) -> bool:
    """The card says the auditor must run this command itself (audit_runtime_evidence): never answered from the ledger."""
    from tools.aipos_cli.artifact_ingest import RuntimeEvidenceDeclarationError, runtime_evidence_requirement
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.run_long import _card_frontmatter

    fm = _card_frontmatter(gov, task_id)
    if not is_audit_card(task_id, fm):
        return False
    reviewed = audit_card_reviewed_id(task_id, fm)
    try:
        need = runtime_evidence_requirement(fm, _card_frontmatter(gov, reviewed) if reviewed else None)
    except RuntimeEvidenceDeclarationError:
        return True
    return bool(need) and any(c in command or command in c for c in need["commands"])


def _retained_dir(gov: Path, task_id: str) -> Path:
    """Where the raw log and the build output of a card stay (the draft clean-up keeps this directory)."""
    from tools.aipos_cli.scratch_lifecycle import content_declaration
    from tools.aipos_cli.subagent_kickoff import card_scratch_dir

    return card_scratch_dir(gov, task_id) / content_declaration()["evidence_dir"]


def _mask_log(log: Path, keep: Path) -> dict[str, Any]:
    """Mask credentials in a finished log in place; the raw file moves to the draft evidence directory and both hashes are kept."""
    from tools.aipos_cli.credential_guard import credential_guard_declaration, credential_hits, credential_redact

    guard = credential_guard_declaration()
    body = log.read_bytes().decode("utf-8", errors="replace")
    hits = credential_hits(body, guard) if guard else []
    if not hits:
        return {}
    original = _sha(log)
    keep.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(log, keep)
    keep.chmod(0o600)
    log.write_text(credential_redact(body, guard, str(declaration()["credential_mask"])), encoding="utf-8")
    return {"original_log_sha256": original, "original_log_path": str(keep), "masked": [{"line": h["line"], "kind": h["kind"]} for h in hits]}


def _keep_artifacts(cwd: Path, wanted: list[str], keep: Path) -> tuple[list[dict[str, str]], str]:
    """Copy the build output aside: ([{path, sha256, source}], first pattern that produced nothing)."""
    kept: list[dict[str, str]] = []
    for pattern in wanted:
        found = [p for p in sorted(cwd.glob(pattern)) if p.is_file() and not p.is_symlink()]
        if not found:
            return kept, pattern
        for path in found:
            rel = path.relative_to(cwd)
            target = keep / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            kept.append({"path": str(target), "sha256": _sha(target), "source": str(rel)})
    return kept, ""


def after_run(meta: dict[str, Any], result: dict[str, Any], files: dict[str, Path]) -> dict[str, Any]:
    """Record a finished run: {"evidence_id", "outcome", "note", …} or {"skip", "detail"}. May mask the log (then `log_sha256` changes).
    Called by the run's supervisor before it says the run is over; never raises."""
    planned = meta.get("evidence") or {}
    subject = planned.get("subject")
    if not subject:
        return {k: planned[k] for k in ("skip", "detail") if k in planned}
    try:
        return _record(Path(meta["governance_root"]), meta, planned, subject, result, files)
    except NotRecordable as exc:
        return {"skip": exc.code, "detail": exc.detail}
    except Exception as exc:  # the run and its result stand; the view says why nothing was recorded
        return {"skip": "error", "detail": f"{type(exc).__name__}: {exc}"[:300]}


def _record(gov: Path, meta: dict[str, Any], planned: dict[str, Any], subject: dict[str, Any], result: dict[str, Any],
            files: dict[str, Path]) -> dict[str, Any]:
    from tools.aipos_cli.evidence_ledger import archive_product_run

    top, cwd = Path(subject["top"]), Path(meta["cwd"])
    if _git(top, "rev-parse", "HEAD") != subject["commit"]:
        raise NotRecordable("changed_during_run", "HEAD")
    touched = _git(top, "status", "--porcelain", "--untracked-files=no")
    if touched:
        raise NotRecordable("changed_during_run", _listed([line[3:] for line in touched.splitlines()], None, 5))
    cases = read_cases(files["log"].read_bytes().decode("utf-8", errors="replace"))
    wanted = list(meta.get("artifacts") or [])
    if not (subject["entry"] or wanted or cases or result.get("timed_out") or result.get("signal")):
        raise NotRecordable("nothing_to_register")
    totals = cases.get("totals") or {}
    failed_quietly = [n for n, c in (cases.get("files") or {}).items() if c["failed"] and c.get("ok") is not True]
    if not cases.get("files") and totals.get("failed"):
        failed_quietly = ["-"] * totals["failed"]
    kept, missing = ([], "")
    code = int(result["exit_code"])
    if result.get("timed_out"):
        outcome, note = NOT_RUN, text("outcome_notes.timeout")
    elif result.get("signal"):
        outcome, note = NOT_RUN, text("outcome_notes.signal")
    elif code != 0:
        outcome, note = FAIL, text("outcome_notes.exit", exit_code=code)
    elif failed_quietly:
        outcome, note = FAIL, text("outcome_notes.cases_failed", n=len(failed_quietly))
    elif totals and not totals["passed"] and not wanted:
        outcome, note = NOT_RUN, text("outcome_notes.all_skipped")
    else:
        outcome, note = PASS, ""
        kept, missing = _keep_artifacts(cwd, wanted, _retained_dir(gov, meta["task_id"]) / str(declaration()["retained_dir"]) / meta["name"])
        if missing:
            outcome, note = NOT_RUN, text("outcome_notes.artifact_missing", path=missing)
    masked = _mask_log(files["log"], _retained_dir(gov, meta["task_id"]) / f"{meta['name']}-{files['log'].name}.original")
    if masked:
        result["log_sha256"] = _sha(files["log"])
        result["masking"] = masked
    if cases:
        files["cases"].write_text(json.dumps(cases, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    entry = subject["entry"]
    extra = {"exit_code": code, "started_at": meta["started_at"], "finished_at": result["finished_at"], "duration_seconds": result["duration_seconds"],
             "environment": subject["environment"], "entry": entry, "cases": totals or None, "cases_path": str(files["cases"]) if cases else "",
             "cases_sha256": _sha(files["cases"]) if cases else "", "run_reason": planned["why"], "outcome_note": note,
             "original_log_sha256": masked.get("original_log_sha256", ""), "masked_lines": len(masked.get("masked", []))}
    done = archive_product_run(
        gov, task_id=meta["task_id"], repo=subject["repo"], commit_sha=subject["commit"], tree_hash=subject["tree"],
        env_fingerprint=environment_fingerprint(subject["environment"]), command_signature=subject["command"], outcome=outcome,
        log_path=str(files["log"]), log_sha256=result["log_sha256"], artifacts=kept,
        scope_paths=["."] if entry and entry["scope"] is None else list(entry["paths"]) if entry else [],
        run_dir=meta["run_dir"], extra=extra)
    if not done["ok"]:
        raise NotRecordable("refused", f"{done['error_code']}: {done['reason']}")
    return {"evidence_id": done["evidence_id"], "record_path": done["record_path"], "outcome": outcome, "note": note, "cases": totals or None}


# ---------------------------------------------------------------------------
# Reading the ledger
# ---------------------------------------------------------------------------

def records(gov: Path, repo: Path | str, *, tree: str | None = None, task_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """Product-run records of one repository, newest first; unreadable files are skipped (they are no evidence)."""
    from tools.aipos_cli.evidence_ledger import _resolve_target_repo, evidence_declaration
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.record_writer import gate_record_files, record_dir

    kind, wanted = str(evidence_declaration()["record_kind"]), str(declaration()["source_kind"])
    root = record_dir(Path(gov), kind)
    if not root.is_dir():
        return []
    name = _resolve_target_repo(Path(gov), str(repo))[0]
    folders = [root / t for t in task_ids] if task_ids is not None else [p for p in root.iterdir() if p.is_dir()]
    out = []
    for path in (p for folder in folders for p in gate_record_files(folder, kind)):
        try:
            raw = path.read_text(encoding="utf-8")
            if wanted not in raw or (tree and tree not in raw):
                continue
            fm, _body = require_frontmatter(path, raw)
        except (OSError, UnicodeDecodeError, FrontmatterReadError):
            continue
        if fm.get("source_kind") == wanted and fm.get("repo") == name and (tree is None or fm.get("tree_hash") == tree):
            out.append({**fm, "record_path": str(path)})
    return sorted(out, key=lambda r: (str(r.get("recorded_at")), str(r.get("evidence_id"))), reverse=True)


def problems(record: dict[str, Any], *, tree: str | None, environment_now: dict[str, str] | None) -> list[tuple[str, dict[str, Any]]]:
    """Why a record cannot be cited now, as (reason key, values); [] = usable. Files are hashed again on every call."""
    out: list[tuple[str, dict[str, Any]]] = []
    if tree is not None and record.get("tree_hash") != tree:
        out.append(("source", {"commit": str(record.get("commit_sha"))[:12]}))
    if environment_now is not None:
        changed, unknown = environment_changes(record.get("environment") or {}, environment_now)
        if changed:
            out.append(("environment", {"names": ", ".join(changed)}))
        if unknown:
            out.append(("environment_unknown", {"names": ", ".join(unknown)}))
    if record.get("outcome") != PASS or record.get("exit_code") != 0:
        out.append(("outcome", {"outcome": record.get("outcome"), "exit_code": record.get("exit_code")}))
        return out
    if not _still(record.get("log_path"), record.get("log_sha256")):
        out.append(("log", {}))
    if record.get("cases_path") and not _still(record["cases_path"], record.get("cases_sha256")):
        out.append(("cases", {}))
    out += [("artifact", {"path": a.get("path")}) for a in record.get("artifacts") or [] if not _still(a.get("path"), a.get("sha256"))]
    run = Path(str(record.get("provenance_ref") or ""))
    try:
        from tools.aipos_cli.run_long import _files, _read_json

        ended = _read_json(_files(run)["result"])
        same = ended.get("exit_code") == 0 and ended.get("log_sha256") == record.get("log_sha256") and not ended.get("timed_out")
    except (OSError, ValueError):
        same = False
    if not same:
        out.append(("run_record", {"path": str(run)}))
    return out


def judge(found: list[dict[str, Any]], tree: str, environment_now: dict[str, str]) -> list[tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]]:
    """(record, problems) of records given newest first. A pass is no longer citable once a later identical run on the same tree failed."""
    out, failed = [], {}
    for record in found:
        bad = problems(record, tree=tree, environment_now=environment_now)
        command = record["command_signature"]
        if not bad and command in failed:
            bad = [("superseded", {"evidence_id": failed[command]})]
        if record.get("outcome") == FAIL and record.get("tree_hash") == tree:
            failed.setdefault(command, record["evidence_id"])
        out.append((record, bad))
    return out


def _still(path: Any, sha: Any) -> bool:
    file = Path(str(path or ""))
    return bool(sha) and file.is_file() and not file.is_symlink() and _sha(file) == sha


def describe(found: list[tuple[str, dict[str, Any]]], lang: str | None = None) -> str:
    return "; ".join(text(f"reasons.{key}", lang, **values) for key, values in found)


def cases_of(record: dict[str, Any]) -> dict[str, Any]:
    return json.loads(Path(record["cases_path"]).read_text(encoding="utf-8")) if record.get("cases_path") else {}


def counts_text(record: dict[str, Any], lang: str | None = None) -> str:
    return text("counts", lang, **record["cases"]) if record.get("cases") else text("counts_unknown", lang)


# ---------------------------------------------------------------------------
# What a change affects
# ---------------------------------------------------------------------------

def changed_paths(repo: Path, base: str, tip: str) -> list[str]:
    """Paths the change touches, both names of a rename included."""
    return sorted(set(_git(repo, "diff", "--no-renames", "--name-only", _git(repo, "merge-base", base, tip), tip).splitlines()))


def _test_rule(contract: dict[str, Any]) -> Any:
    from tools.aipos_cli.risk_tier import change_tier_declaration
    from tools.aipos_cli.workspace_config import is_test_file

    named = [re.compile(p) for p in change_tier_declaration()["tests"]]
    return lambda path: is_test_file(path, contract) or any(p.search("/" + path.rsplit("/", 1)[-1]) for p in named)


def _terms(path: str) -> list[str]:
    decl = declaration()["references"]
    name = path.rsplit("/", 1)[-1]
    if name in decl["package_files"]:
        return [path.rsplit("/", 2)[-2]] if "/" in path else []
    stem = re.match(r"[^.]*", name).group(0)
    plain = len(stem) >= int(decl["min_chars"]) and stem.lower() not in decl["common_names"]
    return [name, stem] if plain and stem != name else [name]


def _references(repo: Path, tip: str, paths: list[str]) -> dict[str, set[str]]:
    """{file: the given paths it mentions by name} in the tree of `tip`."""
    owners: dict[str, set[str]] = {}
    for path in paths:
        for term in _terms(path):
            owners.setdefault(term, set()).add(path)
    if not owners:
        return {}
    done = subprocess.run(["git", "-C", str(repo), "grep", "-I", "-o", "-w", "-F", "--null", "--no-color",
                           *(x for term in sorted(owners) for x in ("-e", term)), tip, "--"], capture_output=True, timeout=120)
    if done.returncode not in (0, 1):
        raise ValueError(f"git grep: {done.stderr.decode('utf-8', 'replace').strip()[:200]}")
    out: dict[str, set[str]] = {}
    for line in done.stdout.decode("utf-8", "replace").splitlines():
        where, _sep, term = line.partition("\0")
        path = where.split(":", 1)[-1]
        out.setdefault(path, set()).update(owners.get(term, set()) - {path})
    return {path: hit for path, hit in out.items() if hit}


def affected_tests(repo: Path, changed: list[str], tip: str, contract: dict[str, Any]) -> dict[str, Any]:
    """{"direct": {test: [changed paths]}, "possible": {test: [files in between]}, "unreferenced": [changed paths no test mentions]}.
    A file-name search two levels deep, not a proof: what it cannot place is said, never assumed covered."""
    is_test = _test_rule(contract)
    if len(changed) > int(declaration()["references"]["max_files"]):
        raise ValueError(f"{len(changed)} changed files")
    present = set(_git(repo, "ls-tree", "-r", "--name-only", tip).splitlines())
    direct: dict[str, list[str]] = {path: [] for path in changed if is_test(path) and path in present}
    sources = [path for path in changed if not is_test(path)]
    first = _references(repo, tip, sources)
    reached: set[str] = set()
    between: dict[str, set[str]] = {}
    for path, hit in first.items():
        if is_test(path):
            direct.setdefault(path, []).extend(sorted(hit - set(direct.get(path, []))))
            reached |= hit
        elif path not in changed:
            between[path] = hit
    possible: dict[str, list[str]] = {}
    for path in sources:  # a shared fixture affects the tests beside and below it
        if path.rsplit("/", 1)[-1] == "conftest.py":
            below = path[: -len("conftest.py")]
            for test in present:
                if is_test(test) and test.startswith(below) and test not in direct:
                    possible.setdefault(test, []).append(path)
                    reached.add(path)
    if between and len(between) <= int(declaration()["references"]["max_files"]):
        for path, hit in _references(repo, tip, sorted(between)).items():
            if is_test(path) and path not in direct:
                possible.setdefault(path, []).extend(sorted(hit))
                reached |= {source for mid in hit for source in between[mid]}
    return {"direct": direct, "possible": possible, "unreferenced": [p for p in sources if p not in reached], "truncated": len(between) > int(
        declaration()["references"]["max_files"])}


def required_entries(contract: dict[str, Any], changed: list[str]) -> dict[str, Any]:
    """The test entries a change needs: {"entries": [{scope, runall_path, paths}], "unmatched": [paths no scope claims]}.
    No scopes declared = the repository entry as before. A path no scope claims = whole repository (its own entry, or every scope)."""
    from tools.aipos_cli.workspace_config import test_entries

    entries = test_entries(contract)
    whole = [e for e in entries if e["scope"] is None]
    scopes = [e for e in entries if e["scope"] is not None]
    if not scopes:
        return {"entries": whole, "unmatched": []}

    def claims(entry: dict[str, Any], path: str) -> bool:
        return path == entry["runall_path"] or any(path == p or path.startswith(p.rstrip("/") + "/") for p in entry["paths"])

    unmatched = [path for path in changed if not any(claims(e, path) for e in scopes)]
    if unmatched:
        return {"entries": whole or scopes, "unmatched": unmatched}
    return {"entries": [e for e in scopes if any(claims(e, path) for path in changed)], "unmatched": []}


# ---------------------------------------------------------------------------
# One card: what is there, what is missing
# ---------------------------------------------------------------------------

def card_view(gov: Path, repo: Path, contract: dict[str, Any], *, tip: str, base: str, task_ids: list[str], cwd: Path | None = None,
              impact: bool = True) -> dict[str, Any]:
    """Everything the kickoff, the audit card, `evidence query --card` and the merge ask about one change."""
    tree = tree_of(repo, tip)
    changed = changed_paths(repo, base, tip)
    need = required_entries(contract, changed)
    seen: dict[str, dict[str, Any]] = {r["evidence_id"]: r for r in [*records(gov, repo, tree=tree), *records(gov, repo, task_ids=task_ids)]}
    now = environment(cwd or repo, contract["env_keys"]) if seen else {}
    usable, unusable = [], []
    for record, bad in judge(sorted(seen.values(), key=lambda r: (str(r.get("recorded_at")), str(r["evidence_id"])), reverse=True), tree, now):
        if bad:
            unusable.append((record, bad))
        elif not any(r["command_signature"] == record["command_signature"] for r in usable):
            usable.append(record)
    done = {r["command_signature"]: r for r in usable}
    unusable = [(r, bad) for r, bad in unusable if r["command_signature"] not in done]
    entries = [{**e, "evidence": done.get(entry_signature(e["runall_path"]))} for e in need["entries"]]
    view = {"tree": tree, "changed": changed, "usable": usable, "unusable": unusable, "entries": entries, "unmatched": need["unmatched"],
            "impact": None, "impact_error": "", "missing": {}, "possible": {}, "covered": []}
    if not impact:
        return view
    try:
        reach = affected_tests(repo, changed, tip, contract)
    except (ValueError, subprocess.SubprocessError) as exc:
        view["impact_error"] = str(exc)
        return view
    read = [(cases_of(r), r["command_signature"]) for r in usable]
    for group, into in (("direct", "missing"), ("possible", "possible")):
        for test, because in sorted(reach[group].items()):
            states = {test_state(cases, command, test) for cases, command in read}
            if "ran" in states:
                view["covered"].append(test)
            else:
                view[into][test] = {"because": because, "state": "skipped" if "skipped" in states else "unclear" if "unclear" in states else ""}
    view["impact"] = reach
    return view


def view_lines(view: dict[str, Any], lang: str | None = None, *, how: bool, high: bool = False, command: str = "") -> list[str]:
    """The block both the auditor kickoff and `evidence query --card` print."""
    out = [text("title" if view["usable"] or view["unusable"] else "none", lang)]
    for r in view["usable"]:
        extra = text("extra_cases", lang, path=r["cases_path"]) if r.get("cases_path") else ""
        extra += "".join(text("extra_artifact", lang, path=a["path"], sha=a["sha256"]) for a in r.get("artifacts") or [])
        skipped = [name for name, c in (cases_of(r).get("files") or {}).items() if c["skipped"]]
        extra += text("extra_skipped", lang, items=_listed(skipped, lang)) if skipped else ""
        extra += text("extra_masked", lang, sha=r["original_log_sha256"]) if r.get("original_log_sha256") else ""
        out.append(text("usable", lang, evidence_id=r["evidence_id"], task_id=r["task_id"], command=r["command_signature"], counts=counts_text(r, lang),
                        seconds=r.get("duration_seconds"), log_path=r["log_path"], log_sha=r["log_sha256"], extra=extra))
    out += [text("unusable", lang, evidence_id=r["evidence_id"], task_id=r["task_id"], command=r["command_signature"], reasons=describe(bad, lang))
            for r, bad in view["unusable"][:int(declaration()["references"]["max_listed"])]]
    if view["unmatched"]:
        out.append(text("unmatched", lang, paths=_listed(view["unmatched"], lang)))
    if view["entries"]:
        out.append(text("entries", lang, items="; ".join(
            text("entry_done" if e["evidence"] else "entry_todo", lang, scope=e["scope"] or text("scope_repo", lang), runall=e["runall_path"],
                 evidence_id=(e["evidence"] or {}).get("evidence_id")) for e in view["entries"])))
    notes = {"skipped": text("note_skipped", lang), "unclear": text("note_unclear", lang), "": ""}

    def item(test: str, found: dict[str, Any]) -> str:
        because = found["because"]
        key = "missing_item" if because else "missing_changed"
        return text(key, lang, test=test, names=_listed([b.rsplit("/", 1)[-1] for b in because], lang, 3), note=notes[found["state"]])

    if view["impact_error"]:
        out.append(text("impact_unreadable", lang, detail=view["impact_error"]))
    for key in ("missing", "possible"):
        if view[key]:
            out.append(text(key, lang, n=len(view[key]), items=_listed([item(t, f) for t, f in view[key].items()], lang)))
    if view["covered"] and not view["missing"] and not view["possible"]:
        out.append(text("covered", lang, n=len(view["covered"])))
    if (view["impact"] or {}).get("unreferenced"):
        out.append(text("unreferenced", lang, items=_listed([f"`{p}`" for p in view["impact"]["unreferenced"]], lang)))
    if how:
        out += [text("how", lang)] + ([text("how_high", lang)] if high else [])
        if command:
            out.append(text("refresh", lang, command=command))
    return out


def scoped_entries_text(entries: list[dict[str, Any]], lang: str | None = None) -> tuple[str, str]:
    """The test entries of a repository that declares business scopes: (per scope, everything else)."""
    whole = next((e["runall_path"] for e in entries if e["scope"] is None), "")
    items = "; ".join(text("scoped_item", lang, scope=e["scope"], runall=e["runall_path"], paths=", ".join(e["paths"])) for e in entries if e["scope"] is not None)
    return text("scoped_runall", lang, items=items), text("scoped_whole", lang, runall=f" `bash {whole}`" if whole else text("scoped_whole_all", lang))


def query_command(gov: Path, task_id: str) -> str:
    from tools.aipos_cli.workspace_config import lybra_command_prefix

    return f"{lybra_command_prefix(gov)} evidence query --card {shlex.quote(task_id)}"


def card_lines(gov: Path, task_id: str, lang: str | None = None) -> dict[str, Any]:
    """`lybra evidence query --card`: the current change of an execution card, or of the card an audit card reviews. {"lines", "view"}."""
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.next_resolver import card_base_branch, card_branch_name
    from tools.aipos_cli.run_long import _card_frontmatter

    fm = _card_frontmatter(gov, task_id)
    source = audit_card_reviewed_id(task_id, fm) if is_audit_card(task_id, fm) else ""
    repo, contract = _card_repo(gov, task_id)
    branch = card_branch_name(source or task_id)
    view = card_view(gov, repo, contract, tip=_git(repo, "rev-parse", "--verify", branch), base=card_base_branch(), task_ids=list(
        dict.fromkeys([source or task_id, task_id])))
    return {"view": view, "lines": view_lines(view, lang, how=bool(source))}


# ---------------------------------------------------------------------------
# After the merge, and the baseline for later cards
# ---------------------------------------------------------------------------

def merge_plan(gov: Path, repo: Path, contract: dict[str, Any], *, tip: str, base: str, merges: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """What the check after the merge needs, all judged from the tree of `tip` (valid only while the merged tree equals `tree`): the test
    entries this change needs, which already have a usable result, the baseline of each business scope, and the results a later card can
    start from. `merges` = (record, post-merge result) pairs, newest first."""
    view = card_view(gov, repo, contract, tip=tip, base=base, task_ids=[], impact=False)
    entries = [{"scope": e["scope"], "runall_path": e["runall_path"], "evidence_id": (e["evidence"] or {}).get("evidence_id"),
                "baseline": scope_baseline(repo, contract, e, _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}"), merges)}
               for e in view["entries"]]
    return {"tree": view["tree"], "entries": entries, "evidence": [r["evidence_id"] for r in view["usable"] if r.get("cases")]}


def scope_baseline(repo: Path, contract: dict[str, Any], entry: dict[str, Any], commit: str, merges: list[tuple[str, dict[str, Any]]]) -> dict[str, Any] | None:
    """{"failures", "ref"} of the latest complete result of one business scope that still holds at `commit`: walking back, it ends at the
    first merge that needed this scope and left no such result. The whole-repository entry has its own lookup (= None here)."""
    left: dict[str, dict[str, Any]] = {}
    for ref, merged in reversed(merges):
        for item in merged.get("scopes") or []:
            if entry["scope"] is not None and (item.get("scope"), item.get("runall_path"), item.get("merged_complete")) == (entry["scope"], entry["runall_path"], True):
                left[str(merged.get("merge_commit"))] = {"failures": list(item["merged_failures"]), "ref": ref}
    if not left:
        return None
    for step in _git(repo, "rev-list", "--first-parent", f"--max-count={int(declaration()['history_commits'])}", commit).splitlines():
        if step in left:
            return left[step]
        try:
            need = required_entries(contract, _git(repo, "diff", "--no-renames", "--name-only", f"{step}^1", step).splitlines())
        except ValueError:  # the first commit has no parent
            return None
        if need["unmatched"] or any(e["scope"] == entry["scope"] for e in need["entries"]):
            return None
    return None


def full_evidence(gov: Path, repo: Path, contract: dict[str, Any], commit: str) -> dict[str, Any] | None:
    """A usable run of the whole-repository entry on exactly this commit's tree."""
    if not contract.get("runall_path"):
        return None
    tree, wanted = tree_of(repo, commit), entry_signature(contract["runall_path"])
    found = [r for r in records(gov, repo, tree=tree) if r["command_signature"] == wanted]
    now = environment(repo, contract["env_keys"]) if found else {}
    return next((r for r, bad in judge(found, tree, now) if not bad), None)


def inherited(gov: Path, repo: Path, contract: dict[str, Any], commit: str, merges: list[dict[str, Any]]) -> dict[str, Any]:
    """Partial results earlier merges left for this commit: {"covered": {test: {evidence_id, task_id, commit}}, "missing": [tests]}.
    `merges` = post-merge records carrying `baseline_evidence`. A test's result is carried forward only while nothing merged since affects it."""
    is_test = _test_rule(contract)
    tests = [p for p in _git(repo, "ls-tree", "-r", "--name-only", commit).splitlines() if is_test(p)]
    line = _git(repo, "rev-list", "--first-parent", f"--max-count={int(declaration()['history_commits'])}", commit).splitlines()
    left = {str(m.get("merge_commit")): m for m in reversed(merges) if m.get("baseline_evidence")}
    covered: dict[str, dict[str, str]] = {}
    known: dict[str, dict[str, Any]] = {}
    now: dict[str, str] | None = None
    for merged in (c for c in line if c in left):
        if not known:
            known = {r["evidence_id"]: r for r in records(gov, repo)}
            now = environment(repo, contract["env_keys"])
        try:
            impact = affected_tests(repo, changed_paths(repo, merged, commit), commit, contract) if merged != commit else {"direct": {}, "possible": {}}
        except ValueError:  # too much changed since to tell what is still valid: nothing is carried from there
            continue
        tree = tree_of(repo, merged)
        for evidence_id in left[merged]["baseline_evidence"]:
            record = known.get(evidence_id)
            if record is None or problems(record, tree=tree, environment_now=now):
                continue
            cases = cases_of(record)
            for test in tests:
                if test not in covered and test not in impact["direct"] and test not in impact["possible"] \
                        and test_state(cases, record["command_signature"], test) == "ran":
                    covered[test] = {"evidence_id": evidence_id, "task_id": str(record["task_id"]), "commit": merged}
    return {"covered": covered, "missing": [t for t in tests if t not in covered]}


# ---------------------------------------------------------------------------
# Deployment
# ---------------------------------------------------------------------------

def package_check(gov: Path, repo: Path, *, tree: str, verdict_at: str | None, path: str, sha256: str) -> tuple[bool, str]:
    """Is this package the artifact the audit checked? (ok, sentence). Nothing recorded for the commit = ok, and said."""
    recorded = [(a, r) for r in records(gov, repo, tree=tree) if r.get("outcome") == PASS for a in r.get("artifacts") or []]
    if not recorded:
        return True, text("deploy.unregistered")
    same = [r for a, r in recorded if a.get("sha256") == sha256]
    if not same:
        return False, text("deploy.mismatch", path=path, actual=sha256, registered="; ".join(f"{a['path']} sha256 {a['sha256']}" for a, _r in recorded))
    oldest = min(same, key=lambda r: str(r["recorded_at"]))
    if verdict_at and str(oldest["recorded_at"]) > verdict_at:
        return False, text("deploy.after_verdict", evidence_id=oldest["evidence_id"])
    return True, text("deploy.matched", evidence_id=oldest["evidence_id"])
