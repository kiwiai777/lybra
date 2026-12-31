"""AIPOS-F355: build and test once; the audit, the merge and the deployment cite the same result.

Fixture = a throw-away governance root + a separate throw-away product repository (cards, branches, real `run-long` supervisors, real pytest /
node, real finalize). No real governance root, station, gate or host. Every build and test run appends one line to a counter file, so "ran
once" is counted, not inferred.

Cases: (1) one card walked from the executor to deployment with one build and one test run; (2) an executor that missed an affected existing
test; (3) everything that must not be cited; (4) partial baselines carried over three cards; (5) a repository with a full test entry runs it
once for executor + audit + merge; (6) `set-test-contract` per repository and per business scope; (7) scopes never stand in for each other.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f118_post_merge_regression import _git, _verdict, _write  # noqa: E402

from tools.aipos_cli import evidence_reuse as er  # noqa: E402
from tools.aipos_cli import post_merge_regression as pmr  # noqa: E402
from tools.aipos_cli import run_long as rl  # noqa: E402
from tools.aipos_cli.finalize import finalize_task  # noqa: E402
from tools.aipos_cli.workspace_config import project_test_contract  # noqa: E402

COUNT = "FIXTURE_COUNT"
BUILD = 'mkdir -p out && cat src/*.py > out/app.pkg && echo build >> "$FIXTURE_COUNT"\n'
CONFTEST = ("import os, sys\nsys.path.insert(0, os.path.dirname(__file__))\n\n\ndef pytest_sessionstart(session):\n"
            "    open(os.environ['FIXTURE_COUNT'], 'a').write('test\\n')\n")
ENTRY = 'cd "$(dirname "$0")/.."\npython3 -m pytest -v -p no:cacheprovider {paths}\n'
PYTEST = "python3 -m pytest -v -p no:cacheprovider"


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch, contract: dict | None = None, files: dict[str, str] | None = None) -> None:
        self.gov, self.repo, self.count = tmp_path / "gov", tmp_path / "svc", tmp_path / "count.txt"
        self.count.write_text("")
        monkeypatch.setenv(COUNT, str(self.count))
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        self.project(contract)
        _write(self.gov / "card_policy.json", json.dumps({"schema_version": "1.0.0", "task_id_pattern": "PRJ-[A-Z0-9]+"}))
        _write(self.gov / "stage_archive" / "2026-12-31_stage.md", "# fixture\n")
        (self.gov / "5_tasks" / "queue" / "claimed").mkdir(parents=True)
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "fixture")
        _git(self.repo, "config", "user.email", "fixture@test.local")
        base = {"build.sh": BUILD, "conftest.py": CONFTEST, ".gitignore": "out/\n__pycache__/\n.worktrees/\n",
                "src/meter.py": "def rate():\n    return 2\n", "src/billing.py": "def price():\n    return 10\n",
                "tests/test_meter.py": "from src.meter import rate\n\n\ndef test_rate():\n    assert rate() == 2\n",
                "tests/test_billing.py": "from src.billing import price\n\n\ndef test_price():\n    assert price() == 10\n"}
        for rel, body in {**base, **(files or {})}.items():
            _write(self.repo / rel, body)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "init")

    def project(self, contract: dict | None, extra: dict | None = None) -> None:
        _write(self.gov / "project.json", json.dumps({
            "project": "fixture", "project_id": "fixture", "code_repo": str(self.repo), "paths": {"scratch_root": str(self.gov.parent / "scratch")},
            "repos": {"default": "svc", "items": {"svc": str(self.repo), **(extra or {})}}, **({"test_contract": contract} if contract is not None else {})}))

    def contract(self) -> dict:
        return project_test_contract(self.gov, self.repo)

    def card(self, task_id: str, files: dict[str, str] | None, *, reviewed: str = "", fm: str = "") -> Path:
        """Card + branch + worktree; an audit card gets a detached checkout of the reviewed branch."""
        kind = f"forensic_subject: {reviewed}\nreviewed_task_id: {reviewed}\ntask_mode: audit\n" if reviewed else "task_mode: code\n"
        _write(self.gov / "5_tasks" / "queue" / "claimed" / f"{task_id.lower()}.md",
               f"---\ntask_id: {task_id}\ntitle: fixture\nstatus: claimed\n{kind}lane:\n  repo: svc\n  paths: [src/, tests/]\n{fm}---\n# fixture\n")
        tree = self.repo / ".worktrees" / task_id
        if reviewed:
            _git(self.repo, "worktree", "add", "-q", "--detach", str(tree), f"card/{reviewed}")
            return tree
        _git(self.repo, "worktree", "add", "-q", "-b", f"card/{task_id}", str(tree), "main")
        self.commit(tree, files or {})
        return tree

    def commit(self, tree: Path, files: dict[str, str]) -> None:
        for rel, body in files.items():
            _write(tree / rel, body)
            _git(tree, "add", rel)
        _git(tree, "commit", "-q", "-m", f"feat({tree.name}): change")

    def run(self, task_id: str, name: str, cwd: Path, command: str, **kw) -> dict:
        rl.start_run(self.gov, task_id, name, str(cwd), [command], **kw)
        view = rl.wait_run(self.gov, task_id, name, 60)
        assert view["state"] == "finished", view
        return view

    def counted(self) -> dict[str, int]:
        lines = self.count.read_text().split()
        self.count.write_text("")
        return {"build": lines.count("build"), "test": lines.count("test")}

    def view(self, task_id: str, tree: Path) -> dict:
        return er.card_view(self.gov, self.repo, self.contract(), tip=_git(tree, "rev-parse", "HEAD"), base="main", task_ids=[task_id], cwd=tree)

    def finalize(self, task_id: str) -> dict:
        _verdict(self.gov, task_id, _git(self.repo, "rev-parse", f"card/{task_id}"))
        res = finalize_task(task_id, "exec.fixture", self.repo, governance_root=self.gov, push=False, deploy=False)
        assert res["verdict"] == "PASS", res["message"]
        from tools.aipos_cli.frontmatter import require_frontmatter

        record = next((self.gov / "5_tasks" / "records" / "finalizations" / task_id).glob("finalization_*.md"))
        return require_frontmatter(record)[0]["post_merge_regression"]

    def baseline(self) -> dict:
        return pmr.audit_baseline(self.gov, _git(self.repo, "rev-parse", "main"), self.repo)


@pytest.fixture
def make(tmp_path, monkeypatch):
    return lambda contract=None, files=None: Rig(tmp_path, monkeypatch, contract, files)


def _registered(view: dict) -> dict:
    assert view["evidence"].get("evidence_id"), view["evidence"]
    return view["evidence"]


FAKE_TOKEN = "ghp_" + "Ab3D7kQ9" * 5  # assembled: the source itself holds no token shape
METER3 = {"src/meter.py": "def rate():\n    return 3\n", "tests/test_meter.py": "from src.meter import rate\n\n\ndef test_rate():\n    assert rate() == 3\n"}


# ---------------------------------------------------------------------------
# 1. one card, one build, one test run
# ---------------------------------------------------------------------------

def test_one_card_builds_and_tests_once_from_executor_to_deployment(make):
    rig = make()
    first = rig.card("PRJ-0", {"src/billing.py": "def price():\n    return 11\n",
                               "tests/test_billing.py": "from src.billing import price\n\n\ndef test_price():\n    assert price() == 11\n"})
    rig.run("PRJ-0", "tests", first, f"{PYTEST} tests")
    rig.finalize("PRJ-0")
    rig.counted()

    tree = rig.card("PRJ-1", METER3)
    built = rig.run("PRJ-1", "build", tree, "bash build.sh", artifacts=["out/app.pkg"])
    tested = rig.run("PRJ-1", "tests", tree, f"{PYTEST} tests")
    assert _registered(built)["outcome"] == _registered(tested)["outcome"] == "PASS"
    assert rig.counted() == {"build": 1, "test": 1}

    # audit: another checkout, same commands, nothing runs again
    audit = rig.card("PRJ-1R", None, reviewed="PRJ-1")
    lines = "\n".join(er.card_lines(rig.gov, "PRJ-1R", "zh")["lines"])
    assert built["evidence"]["evidence_id"] in lines and tested["evidence"]["evidence_id"] in lines
    assert "没跑到" not in lines and "都跑过" in lines and "sha256" in lines
    cited = rl.start_run(rig.gov, "PRJ-1R", "build", str(audit), ["bash build.sh"], artifacts=["out/app.pkg"])
    again = rl.start_run(rig.gov, "PRJ-1R", "tests", str(audit), [f"{PYTEST} tests"])
    assert cited["reused"]["evidence_id"] == built["evidence"]["evidence_id"] and again["reused"]["evidence_id"] == tested["evidence"]["evidence_id"]
    assert rig.counted() == {"build": 0, "test": 0}
    assert rl.evidence_from_record(again["run_dir"])[0] is None, "a citation is not an independent run"
    # the auditor may still run anything; one sentence is kept
    own = rig.run("PRJ-1R", "own", audit, f"{PYTEST} tests/test_meter.py", rerun_reason="the rate change is the risk")
    assert own["run_reason"] == "the rate change is the risk" and rig.counted() == {"build": 0, "test": 1}

    # baseline: left by the previous card's merge, nobody made one
    baseline = rig.baseline()
    assert baseline["status"] == "partial" and baseline["covered"]["tests/test_billing.py"]["task_id"] == "PRJ-0"

    # merge: content identical, results carried on, nothing runs
    merged = rig.finalize("PRJ-1")
    assert merged["status"] == "skipped" and tested["evidence"]["evidence_id"] in merged["baseline_evidence"]
    assert rig.counted() == {"build": 0, "test": 0}

    # deployment: the very file the audit saw
    found = er.records(rig.gov, rig.repo, tree=_git(rig.repo, "rev-parse", "main^{tree}"))
    kept = next(a for r in found for a in r["artifacts"])
    same = {"tree": _git(rig.repo, "rev-parse", "main^{tree}"), "path": "app.pkg", "verdict_at": "2999-01-01T00:00:00Z"}
    assert er.package_check(rig.gov, rig.repo, sha256=kept["sha256"], **same)[0]
    ok, why = er.package_check(rig.gov, rig.repo, sha256="0" * 64, **same)
    assert not ok and kept["sha256"] in why
    ok, why = er.package_check(rig.gov, rig.repo, sha256=kept["sha256"], **{**same, "verdict_at": "2000-01-01T00:00:00Z"})
    assert not ok, why
    assert er.package_check(rig.gov, rig.repo, sha256="0" * 64, **{**same, "tree": "f" * 40})[0], "nothing recorded = as before, with a note"


# ---------------------------------------------------------------------------
# 2. an affected existing test the executor missed
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("node"), reason="node")
def test_missed_existing_test_is_named_and_the_rerun_finds_the_regression(make):
    check = ("const { test } = require('node:test'); const assert = require('node:assert'); const fs = require('node:fs');\n"
             "test('page uses the shared helper', () => { assert.match(fs.readFileSync('web/shared/progress.js', 'utf8'), /percent\\(/); });\n")
    rig = make(files={"web/shared/progress.js": "exports.percent = (a, b) => a / b;\n", "checks/test-reading-page.js": check,
                      "checks/test-progress-new.js": check})
    tree = rig.card("PRJ-1", {"web/shared/progress.js": "exports.ratio = (a, b) => a / b;\n",
                              "checks/test-progress-new.js": check.replace("percent\\(", "ratio")})
    rig.run("PRJ-1", "tests", tree, "node --test checks/test-progress-new.js")
    view = rig.view("PRJ-1", tree)
    assert list(view["missing"]) == ["checks/test-reading-page.js"] and view["covered"] == ["checks/test-progress-new.js"]
    audit = rig.card("PRJ-1R", None, reviewed="PRJ-1")
    text = "\n".join(er.card_lines(rig.gov, "PRJ-1R", "zh")["lines"])
    assert "须补跑" in text and "checks/test-reading-page.js" in text and "progress.js" in text
    ran = rig.run("PRJ-1R", "missing", audit, "node --test checks/test-reading-page.js")
    assert ran["exit_code"] != 0 and _registered(ran)["outcome"] == "FAIL"
    assert list(rig.view("PRJ-1", tree)["missing"]) == ["checks/test-reading-page.js"], "a failed run covers nothing"


def test_two_levels_away_is_only_possible_and_unplaceable_changes_are_said(make):
    rig = make(files={"src/rounding.py": "def up(x):\n    return x + 1\n", "src/invoice.py": "from src.rounding import up\n",
                      "tests/test_invoice.py": "import src.invoice\n\n\ndef test_ok():\n    assert src.invoice\n", "deploy/settings.ini": "a=1\n"})
    tree = rig.card("PRJ-1", {"src/rounding.py": "def up(x):\n    return x + 2\n", "deploy/settings.ini": "a=2\n"})
    view = rig.view("PRJ-1", tree)
    assert list(view["possible"]) == ["tests/test_invoice.py"] and not view["missing"]
    assert view["impact"]["unreferenced"] == ["deploy/settings.ini"]
    text = "\n".join(er.view_lines(view, "en", how=True))
    assert "tests/test_invoice.py" in text and "deploy/settings.ini" in text and not any("\u4e00" <= c <= "\u9fff" for c in text)


# ---------------------------------------------------------------------------
# 3. what must not be cited
# ---------------------------------------------------------------------------

def _hit(rig: Rig, tree: Path, command: str = f"{PYTEST} tests") -> dict:
    return er.before_run(rig.gov, "PRJ-1", tree, command)


@pytest.fixture
def ran(make):
    rig = make()
    tree = rig.card("PRJ-1", METER3)
    view = rig.run("PRJ-1", "tests", tree, f"{PYTEST} tests")
    assert _hit(rig, tree)["hit"]["evidence_id"] == view["evidence"]["evidence_id"], "usable before anything changed"
    return rig, tree, view


def test_changed_source_command_or_environment_is_not_cited(ran, monkeypatch):
    rig, tree, _view = ran
    assert _hit(rig, tree, f"{PYTEST} tests/test_meter.py")["hit"] is None
    monkeypatch.setenv("NODE_ENV", "x")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    changed = _hit(rig, tree)
    assert changed["hit"] is None and "PYTEST_ADDOPTS" in changed["why"]
    monkeypatch.delenv("PYTEST_ADDOPTS")
    monkeypatch.delenv("NODE_ENV")
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("HOSTNAME", "other")
    assert _hit(rig, tree)["hit"], "unrelated environment changes keep the evidence"
    _write(tree / "src/meter.py", "def rate():\n    return 4\n")
    assert _hit(rig, tree)["skip"] == "dirty"
    _git(tree, "commit", "-qam", "more")
    assert _hit(rig, tree)["hit"] is None


def test_changed_dependency_version_is_not_cited(ran, monkeypatch):
    rig, tree, _view = ran
    real = er.environment
    monkeypatch.setattr(er, "environment", lambda *a, **k: {**real(*a, **k), "python:packages": "pytest=0.0.1"})
    got = _hit(rig, tree)
    assert got["hit"] is None and "python:packages" in got["why"]


@pytest.mark.parametrize("what", ["log", "cases", "result"])
def test_altered_files_are_not_cited(ran, what):
    rig, tree, view = ran
    path = Path(view["run_dir"]) / {"log": "output.log", "cases": "cases.json", "result": "result.json"}[what]
    path.write_text(path.read_text().replace("PASSED", "passed ").replace('"passed": 2', '"passed": 3').replace('"exit_code": 0', '"exit_code": 1'))
    assert _hit(rig, tree)["hit"] is None


def test_altered_artifact_is_not_cited(make):
    rig = make()
    tree = rig.card("PRJ-1", METER3)
    rig.run("PRJ-1", "build", tree, "bash build.sh", artifacts=["out/app.pkg"])
    record = _hit(rig, tree, "bash build.sh")["hit"]
    Path(record["artifacts"][0]["path"]).write_text("other")
    got = _hit(rig, tree, "bash build.sh")
    assert got["hit"] is None and "app.pkg" in got["why"]


def test_failed_killed_skipped_and_hand_written_results_are_not_cited(make):
    from tools.aipos_cli.evidence_ledger import record_evidence

    rig = make(files={"tests/test_skip.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_no():\n    pass\n",
                      "tests/test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(60)\n"})
    tree = rig.card("PRJ-1", {**METER3, "src/billing.py": "def price():\n    return 0\n"})
    red = rig.run("PRJ-1", "red", tree, f"{PYTEST} tests/test_billing.py tests/test_meter.py")
    assert _registered(red)["outcome"] == "FAIL"
    assert _hit(rig, tree, f"{PYTEST} tests/test_billing.py tests/test_meter.py")["hit"] is None
    skipped = rig.run("PRJ-1", "skipped", tree, f"{PYTEST} tests/test_skip.py")
    assert _registered(skipped)["outcome"] == "NOT_RUN"
    rl.start_run(rig.gov, "PRJ-1", "slow", str(tree), [f"{PYTEST} tests/test_slow.py"], max_seconds=2)
    slow = rl.wait_run(rig.gov, "PRJ-1", "slow", 60)
    assert slow["evidence"]["outcome"] == "NOT_RUN" and _hit(rig, tree, f"{PYTEST} tests/test_slow.py")["hit"] is None
    hidden = rig.run("PRJ-1", "piped", tree, f"{PYTEST} tests/test_billing.py | cat")
    assert hidden["exit_code"] == 0 and hidden["evidence"]["skip"] == "exit_masked"
    # an executor's own statement, even through `evidence record`, is not product evidence
    log = tree.parent / "note.log"
    log.write_text("tests/test_meter.py::test_rate PASSED\n")
    said = record_evidence(rig.gov, task_id="PRJ-1", repo=str(rig.repo), commit_sha=_git(tree, "rev-parse", "HEAD"), tree_hash=None, env_fingerprint="x",
                           command_signature=f"{PYTEST} tests/test_meter.py", outcome="PASS", log_path=str(log), log_sha256=None, artifacts=[],
                           scope_paths=["."], actor="exec.fixture", dry_run=False)
    assert said["ok"], said
    assert _hit(rig, tree, f"{PYTEST} tests/test_meter.py")["hit"] is None and "tests/test_meter.py" in rig.view("PRJ-1", tree)["missing"]


def test_a_command_the_card_orders_the_auditor_to_run_is_never_cited(make):
    rig = make()
    command = f"{PYTEST} tests"
    rig.run("PRJ-1", "tests", rig.card("PRJ-1", METER3), command)
    audit = rig.card("PRJ-1R", None, reviewed="PRJ-1", fm=f"audit_runtime_evidence:\n  required: true\n  commands:\n    - {command}\n")
    view = rig.run("PRJ-1R", "tests", audit, command)
    assert view["reused"] is None and view["run_reason"] == er.text("why_required") and rl.evidence_from_record(view["run_dir"])[0]


def test_a_later_identical_failure_ends_the_older_pass(make):
    flaky = "import os\n\n\ndef test_flaky():\n    assert not os.path.exists(os.environ['FIXTURE_COUNT'] + '.down')\n"
    rig = make(files={"tests/test_flaky.py": flaky})
    tree, command = rig.card("PRJ-1", METER3), f"{PYTEST} tests/test_flaky.py"
    rig.run("PRJ-1", "first", tree, command)
    Path(f"{rig.count}.down").touch()
    red = rig.run("PRJ-1", "second", tree, command, rerun_reason="looks timing dependent")
    got = _hit(rig, tree, command)
    assert got["hit"] is None and [r["evidence_id"] for r, _bad in rig.view("PRJ-1", tree)["unusable"]][0] == red["evidence"]["evidence_id"]
    assert not rig.view("PRJ-1", tree)["usable"]


def test_killed_supervisor_leaves_no_evidence(make):
    rig = make(files={"tests/test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(8)\n"})
    tree = rig.card("PRJ-1", METER3)
    view = rl.start_run(rig.gov, "PRJ-1", "slow", str(tree), [f"{PYTEST} tests/test_slow.py"])
    os.kill(view["supervisor_pid"], 9)
    assert er.records(rig.gov, rig.repo) == [] and _hit(rig, tree, f"{PYTEST} tests/test_slow.py")["hit"] is None


def test_skipped_case_is_not_coverage(make):
    body = "import pytest\nfrom src.meter import rate\n\n\ndef test_a():\n    assert rate()\n\n\n@pytest.mark.skip\ndef test_b():\n    pass\n"
    rig = make(files={"tests/test_mixed.py": body})
    tree = rig.card("PRJ-1", METER3)
    view = rig.run("PRJ-1", "tests", tree, f"{PYTEST} tests")
    assert _registered(view)["outcome"] == "PASS"
    assert rig.view("PRJ-1", tree)["missing"]["tests/test_mixed.py"]["state"] == "skipped"


@pytest.mark.parametrize("command, path, log, expected", [
    ("mvn test", "src/test/java/demo/MeterTest.java", "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.05 s - in demo.MeterTest\n"
     "[WARNING] Tests run: 2, Failures: 0, Errors: 0, Skipped: 1, Time elapsed: 0.01 s - in demo.BillTest\n"
     "[WARNING] Tests run: 5, Failures: 0, Errors: 0, Skipped: 1\n", "ran"),
    ("mvn test", "src/test/java/demo/BillTest.java", "[WARNING] Tests run: 2, Failures: 0, Errors: 0, Skipped: 1, Time elapsed: 0.01 s -- in demo.BillTest\n", "skipped"),
    ("mvn test", "src/test/java/demo/OtherTest.java", "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.05 s - in demo.MeterTest\n", ""),
    ("gradle test", "src/test/java/demo/MeterTest.java", "MeterTest > adds() PASSED\n", "ran"),
    ("gradle test", "src/test/java/demo/MeterTest.java", "demo.MeterTest > adds() PASSED\ndemo.MeterTest > later() SKIPPED\n", "skipped"),
    ("npx jest", "web/meter.test.js", "PASS web/meter.test.js\nTests:       2 passed, 2 total\n", "ran"),
    ("npx jest", "web/meter.test.js", "PASS web/meter.test.js\nTests:       1 skipped, 1 passed, 2 total\n", "unclear"),
    ("npx vitest run", "web/meter.test.ts", " ✓ web/meter.test.ts (2 tests | 1 skipped) 3ms\n      Tests  1 passed | 1 skipped (2)\n", "unclear"),
    ("go test ./...", "pkg/meter/meter_test.go", "ok  \tdemo.test/svc/pkg/meter\t0.003s\n", "ran"),
    ("go test -v ./...", "pkg/meter/meter_test.go", "--- PASS: TestA (0.00s)\n--- SKIP: TestB (0.00s)\nok  \tdemo.test/svc/pkg/meter\t0.003s\n", "unclear"),
    ("python3 -m pytest -q tests", "tests/test_a.py", "..   [100%]\n2 passed in 0.01s\n", ""),
])
def test_what_each_runners_log_proves_about_one_test_file(command, path, log, expected):
    assert er.test_state(er.read_cases(log), command, path) == expected


def test_masked_log_stays_usable_and_keeps_the_original_hash(make):
    rig = make(files={"tests/test_talk.py": f"def test_talk():\n    print('Authorization: Bearer {FAKE_TOKEN}')\n"})
    tree = rig.card("PRJ-1", METER3)
    view = rig.run("PRJ-1", "tests", tree, f"{PYTEST} -s tests")
    log = Path(view["run_dir"]) / "output.log"
    assert FAKE_TOKEN not in log.read_text()
    hit = _hit(rig, tree, f"{PYTEST} -s tests")["hit"]
    result = json.loads((Path(view["run_dir"]) / "result.json").read_text())
    assert hit and hit["original_log_sha256"] == result["masking"]["original_log_sha256"] == er._sha(Path(result["masking"]["original_log_path"]))
    assert rl.evidence_from_record(view["run_dir"])[0], "the run record matches its masked log"


def test_a_run_goes_ahead_when_the_ledger_cannot_be_read(ran, monkeypatch):
    rig, tree, _view = ran
    monkeypatch.setattr(er, "records", lambda *a, **k: (_ for _ in ()).throw(OSError("ledger gone")))
    view = rig.run("PRJ-1", "again", tree, f"{PYTEST} tests")
    assert view["exit_code"] == 0 and view["reused"] is None and view["evidence"]["skip"] == "error" and "ledger gone" in view["evidence"]["detail"]


# ---------------------------------------------------------------------------
# 4. partial baselines over consecutive cards
# ---------------------------------------------------------------------------

def test_third_card_starts_from_what_the_first_two_merges_left(make):
    rig = make()
    assert rig.baseline()["status"] == "self_run_required" and rig.baseline()["no_entry"]
    a = rig.card("PRJ-1", METER3)
    rig.run("PRJ-1", "tests", a, f"{PYTEST} tests/test_meter.py")
    rig.finalize("PRJ-1")
    b = rig.card("PRJ-2", {"src/billing.py": "def price():\n    return 12\n",
                           "tests/test_billing.py": "from src.billing import price\n\n\ndef test_price():\n    assert price() == 12\n"})
    rig.run("PRJ-2", "tests", b, f"{PYTEST} tests/test_billing.py")
    rig.finalize("PRJ-2")
    got = rig.baseline()
    assert got["status"] == "partial" and {t: c["task_id"] for t, c in got["covered"].items()} == {"tests/test_meter.py": "PRJ-1", "tests/test_billing.py": "PRJ-2"}
    text = pmr.render_audit_baseline(got)
    assert "不是全量" in text and "PRJ-1" in text and "PRJ-2" in text
    # a later change to what a test covers ends the older result; a full entry is never satisfied by a part
    c = rig.card("PRJ-3", {"src/meter.py": "def rate():\n    return 1 + 2\n"})
    assert "tests/test_meter.py" in rig.view("PRJ-3", c)["missing"]
    rig.finalize("PRJ-3")
    assert list(rig.baseline()["covered"]) == ["tests/test_billing.py"] and rig.baseline()["missing"] == ["tests/test_meter.py"]
    rig.project({"runall_path": "tests/all.sh"})
    got = rig.baseline()
    assert got["status"] == "self_run_required" and any("不能当全量" in r for r in got["reasons"])


# ---------------------------------------------------------------------------
# 5. a repository with a full entry
# ---------------------------------------------------------------------------

FULL = {"tests/all.sh": ENTRY.format(paths="tests")}


@pytest.mark.parametrize("execution", ["sync", "async"])
def test_full_entry_runs_once_for_executor_audit_and_merge(make, execution):
    rig = make({"runall_path": "tests/all.sh", "post_merge_regression": {"mode": "warn", "execution": execution}}, FULL)
    tree = rig.card("PRJ-1", METER3)
    view = rig.run("PRJ-1", "full", tree, "bash tests/all.sh")
    audit = rig.card("PRJ-1R", None, reviewed="PRJ-1")
    assert rl.start_run(rig.gov, "PRJ-1R", "full", str(audit), ["bash tests/all.sh"])["reused"]
    merged = rig.finalize("PRJ-1")
    assert merged["status"] == "pass" and merged["reused_evidence"] == [view["evidence"]["evidence_id"]] and merged["merged_complete"]
    assert rig.counted()["test"] == 1
    assert rig.baseline()["status"] == "recorded" and rig.baseline()["failures"] == []

    # merged tree differs from the verified one: run once more, and its record is the next baseline
    late = rig.card("PRJ-2", {"src/billing.py": "def price():\n    return 5 + 5\n"})
    rig.run("PRJ-2", "full", late, "bash tests/all.sh")
    _write(rig.repo / "notes.txt", "x\n")
    _git(rig.repo, "add", "notes.txt")
    _git(rig.repo, "commit", "-qm", "chore: meanwhile on main")
    rig.counted()
    merged = rig.finalize("PRJ-2")
    while pmr.ASYNC_CHILDREN:
        pmr.ASYNC_CHILDREN.pop().wait(timeout=120)
    assert "reused_evidence" not in merged and "baseline_evidence" not in merged
    assert rig.counted()["test"] == 2, "merged tree once; its parent has no recorded baseline, so once more"
    assert rig.baseline()["status"] == "recorded"
    # a second conclusion only with a reason
    head = _git(rig.repo, "rev-parse", "main")
    assert pmr.rerun(rig.gov, head, repo_root=rig.repo, confirm=True, actor="x")["exit_code"] == 2
    again = pmr.rerun(rig.gov, head, repo_root=rig.repo, confirm=True, actor="x", rerun_reason="flaky machine")
    assert again["result"]["rerun_reason"] == "flaky machine" and rig.counted()["test"] == 2, "the parent still has no recorded baseline"


def test_new_entry_does_not_inherit_the_old_entrys_baseline(make):
    rig = make({"runall_path": "tests/all.sh"}, {**FULL, "tests/new.sh": ENTRY.format(paths="tests/test_meter.py")})
    rig.card("PRJ-1", METER3)
    rig.finalize("PRJ-1")
    assert rig.baseline()["status"] == "recorded"
    rig.project({"runall_path": "tests/new.sh"})
    got = rig.baseline()
    assert got["status"] == "self_run_required" and any("tests/all.sh" in r for r in got["reasons"])


# ---------------------------------------------------------------------------
# 6. set-test-contract per repository and scope
# ---------------------------------------------------------------------------

def _cli(rig: Rig, *args: str) -> tuple[int, str]:
    import contextlib
    import io

    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(["--workspace-root", str(rig.gov), "project", "set-test-contract", "--owner-ref", "fixture owner", "--actor", "advisor.fixture", *args])
        except SystemExit as exc:
            rc = int(exc.code or 0)
    return rc, out.getvalue() + err.getvalue()


SCOPES = {"src/meter/m.py": "R = 2\n", "src/billing/b.py": "P = 1\n", "lib/shared.py": "S = 1\n", "docs/a.md": "x\n",
          "tests/meter.sh": ENTRY.format(paths="tests/meter"), "tests/billing.sh": ENTRY.format(paths="tests/billing"),
          "tests/meter/test_m.py": "def test_m():\n    pass\n", "tests/billing/test_b.py": "def test_b():\n    pass\n", **FULL}
DECLARE = ("--repo", "svc", "--scope", "meter=tests/meter.sh:src/meter,lib,tests/meter", "--scope", "billing=tests/billing.sh:src/billing,lib,tests/billing")


def test_set_test_contract_previews_then_every_reader_uses_the_new_entry(make):
    rig = make(None, SCOPES)
    rig.project(None, {"other": str(rig.repo.parent / "other")})
    before = (rig.gov / "project.json").read_text()
    rc, out = _cli(rig, *DECLARE, "--runall-path", "tests/all.sh")
    assert rc == 0 and (rig.gov / "project.json").read_text() == before
    assert "test_contract.repos.svc.runall_path: 未声明 → tests/all.sh" in out and "scopes.meter: 未声明 → tests/meter.sh" in out
    assert "公共目录 lib: 改它要跑 meter, billing" in out and "按全仓处理, 跑 tests/all.sh" in out
    _cli(rig, *DECLARE, "--runall-path", "tests/all.sh", "--confirm")
    saved = json.loads((rig.gov / "project.json").read_text())["test_contract"]
    assert set(saved) == {"repos"} and set(saved["repos"]["svc"]["scopes"]) == {"meter", "billing"}
    assert rig.contract()["runall_path"] == "tests/all.sh" and rig.contract()["scopes"]["meter"]["paths"] == ["src/meter", "lib", "tests/meter"]
    assert pmr.resolve_policy(rig.gov, rig.repo)["runall_path"] == "tests/all.sh"
    assert {s["runall_path"] for s in rig.baseline()["scopes"]} == {"tests/meter.sh", "tests/billing.sh"}
    rc, out = _cli(rig, "--repo", "svc", "--remove-scope", "billing", "--env-key", "FIXTURE_MODE")
    assert "tests/billing.sh: src/billing, lib, tests/billing → 未声明" in out and "FIXTURE_MODE" in out


@pytest.mark.parametrize("args, words", [
    (("--repo", "svc", "--runall-path", "tests/none.sh"), ("tests/none.sh", "main")),
    (("--repo", "nope", "--runall-path", "tests/all.sh"), ("nope", "svc")),
    (("--runall-path", "tests/all.sh"), ("--repo", "other")),
    (("--repo", "svc", "--scope", "meter:tests/meter.sh"), ("<业务名>=<测试入口>:<目录>",)),
    (("--repo", "svc", "--scope", "meter=tests/meter.sh:src/none"), ("src/none", "meter")),
    (("--repo", "svc", "--remove-scope", "x"), ("x",)),
    (("--repo", "svc", "--scope", "meter=tests/all.sh:src/meter", "--runall-path", "tests/all.sh"), ("各不相同",)),
])
def test_set_test_contract_says_how_to_fix_a_wrong_declaration(make, args, words):
    rig = make(None, SCOPES)
    rig.project(None, {"other": str(rig.repo.parent / "other")})
    before = (rig.gov / "project.json").read_text()
    rc, out = _cli(rig, *args, "--confirm")
    assert rc != 0 and "TEST_CONTRACT_INVALID" in out and all(w in out for w in words), out
    assert (rig.gov / "project.json").read_text() == before


# ---------------------------------------------------------------------------
# 7. business scopes
# ---------------------------------------------------------------------------

def _scoped(make, whole: bool = False) -> Rig:
    contract = {"scopes": {"meter": {"runall_path": "tests/meter.sh", "paths": ["src/meter", "lib", "tests/meter"]},
                           "billing": {"runall_path": "tests/billing.sh", "paths": ["src/billing", "lib", "tests/billing"]}}}
    return make({"repos": {"svc": {**contract, **({"runall_path": "tests/all.sh"} if whole else {})}}}, SCOPES)


def test_change_runs_only_its_scope_and_never_borrows_the_other(make):
    rig = _scoped(make)
    tree = rig.card("PRJ-1", {"src/meter/m.py": "R = 3\n"})
    rig.run("PRJ-1", "wrong", tree, "bash tests/billing.sh")
    assert [(e["scope"], e["evidence"]) for e in rig.view("PRJ-1", tree)["entries"]] == [("meter", None)]
    rig.run("PRJ-1", "right", tree, "bash tests/meter.sh")
    rig.counted()
    merged = rig.finalize("PRJ-1")
    assert [s["scope"] for s in merged["scopes"]] == ["meter"] and merged["scopes"][0]["reused_evidence"] and merged["merged_complete"] is False
    assert rig.counted()["test"] == 0
    got = rig.baseline()
    assert got["status"] == "partial" and {s["scope"]: s["failures"] for s in got["scopes"]} == {"meter": [], "billing": None}
    # billing's next change does not disturb meter's baseline, and has none of its own to borrow
    rig.card("PRJ-2", {"src/billing/b.py": "P = 2\n"})
    merged = rig.finalize("PRJ-2")
    assert [s["scope"] for s in merged["scopes"]] == ["billing"] and rig.counted()["test"] == 2, "no result to cite: merged tree and its parent"
    assert {s["scope"]: s["failures"] for s in rig.baseline()["scopes"]} == {"meter": [], "billing": []}


@pytest.mark.parametrize("path, whole, expected", [("lib/shared.py", True, ["meter", "billing"]), ("docs/a.md", True, [None]), ("docs/a.md", False, ["meter", "billing"])])
def test_shared_code_runs_every_scope_and_undeclared_paths_count_as_whole(make, path, whole, expected):
    rig = _scoped(make, whole)
    tree = rig.card("PRJ-1", {path: "changed = 1\n"})
    view = rig.view("PRJ-1", tree)
    assert [e["scope"] for e in view["entries"]] == expected and bool(view["unmatched"]) == path.startswith("docs")
    if path.startswith("docs"):
        assert "docs/a.md" in "\n".join(er.view_lines(view, "zh", how=False))
    merged = rig.finalize("PRJ-1")
    assert merged["status"] == "pass" and len(merged.get("scopes") or [None]) == len(expected)


# ---------------------------------------------------------------------------
# 8. wording: one source, nothing that still orders a second full run
# ---------------------------------------------------------------------------

def test_no_handed_out_text_contradicts_reuse():
    from tools.schema_loader import load_schema

    verbs = load_schema("verbs")["verbs"]
    root = Path(__file__).resolve().parents[1]
    handed_out = {
        "auditor": (root / "agents/roles/auditor/AGENTS.md").read_text(), "executor": (root / "agents/roles/executor/AGENTS.md").read_text(),
        "skills": "\n".join(p.read_text() for p in sorted((root / "agents/skills").rglob("*.md"))),
        "kickoff": json.dumps(verbs["lybra_kickoff"]["texts"], ensure_ascii=False), "tier": json.dumps(verbs["lybra_risk_tier"]["texts"], ensure_ascii=False),
        "baseline": json.dumps(verbs["lybra_regression_baseline"], ensure_ascii=False), "reuse": json.dumps(verbs["lybra_evidence"]["reuse"]["texts"], ensure_ascii=False),
        "code": (root / "tools/aipos_cli/post_merge_regression.py").read_text(), "enums": (root / "schema/enums.schema.json").read_text()}
    for where, body in handed_out.items():
        for phrase in ("自己完整跑一次", "由你自己完整跑", "仍须自跑一次全量", "就自己重跑", "全量独立核验", "完整独立审计", "禁增量", "full independent audit"):
            assert phrase not in body, (where, phrase)


def test_kickoff_lists_the_evidence_and_drops_the_full_run_when_it_is_done(make):
    from tools.aipos_cli.audit_derivation import build_forensic_anchor_section
    from tools.aipos_cli.subagent_kickoff import _evidence_values

    rig = make({"runall_path": "tests/all.sh"}, FULL)
    tree = rig.card("PRJ-1", METER3)

    def kickoff(task_id: str, cwd: Path, role: str) -> tuple[dict, tuple | None]:
        return _evidence_values(rig.gov, task_id, rl._card_frontmatter(rig.gov, task_id), role=role, code_repo=rig.repo, worktree=cwd, base="main",
                                contract=rig.contract(), lang="zh")

    once, instead = kickoff("PRJ-1", tree, "executor")
    assert "run-long" in once["once_line"] and "--artifact" in once["once_line"] and "--rerun-reason" in once["once_line"] and instead is None
    audit = rig.card("PRJ-1R", None, reviewed="PRJ-1")
    lines, instead = kickoff("PRJ-1R", audit, "auditor")
    assert "没有可引用的结果, 要跑" in lines["evidence_lines"] and instead is None, "nothing recorded: the audit runs it"
    view = rig.run("PRJ-1", "full", tree, "bash tests/all.sh")
    lines, instead = kickoff("PRJ-1R", audit, "auditor")
    assert view["evidence"]["evidence_id"] in instead[0] and "不用再跑" in instead[1]
    assert "亲自运行至少一项" in lines["evidence_lines"], "tier not judged = treated as high"
    anchor = build_forensic_anchor_section("PRJ-1", rig.gov, rl._card_frontmatter(rig.gov, "PRJ-1"), audit_task_id="PRJ-1R")
    assert er.query_command(rig.gov, "PRJ-1R") in anchor


def test_reuse_texts_are_complete_in_both_languages():
    texts = er.declaration()["texts"]

    def flat(node: dict, at: str = "") -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in node.items():
            out.update(flat(value, f"{at}{key}.") if isinstance(value, dict) else {f"{at}{key}": value})
        return out

    import re

    zh, en = flat(texts["zh"]), flat(texts["en"])
    assert set(zh) == set(en) and not any("\u4e00" <= c <= "\u9fff" for value in en.values() for c in value)
    assert {k: set(re.findall(r"\{(\w+)\}", v)) for k, v in zh.items()} == {k: set(re.findall(r"\{(\w+)\}", v)) for k, v in en.items()}


def test_projects_without_any_declaration_or_record_behave_as_before(make):
    rig = make()
    rig.card("PRJ-1", METER3)
    merged = rig.finalize("PRJ-1")
    assert merged["status"] == "skipped" and "baseline_evidence" not in merged and rig.counted() == {"build": 0, "test": 0}
    assert er.card_lines(rig.gov, "PRJ-1", "zh")["lines"][0] == er.text("none", "zh")
