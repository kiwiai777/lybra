"""AIPOS-F352 夹具: 里程碑靶场(F90 靶场 + 真 finalize + 路线图)与它的单卡子进程。

推进进程经 milestone_loop.spawn_card 起真实子进程; 子进程跑的是同一条产品命令 `lybra loop --task-id …`(aipos_cli.main), 只换两处传输:
门请求进程内处理(f90.InProcessGate), 派生 lybra 子命令进程内执行。执行体与审计体由哨兵替身扮演, 行为读 <靶场>/plan.json。
不连门、不连远程、不起任何模型。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f95_harness_launch as f95  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402

DRIVER, EXEC, AUDITOR = f90.DRIVER, f90.EXEC, f90.AUDITOR
PI = "exec.lybra.pi"  # 非代码卡的执行工位
MILESTONE = "M1"
CODE_POLICY, DOCS_POLICY = "pol_f352_code", "pol_f352_docs"
_write, _fm, _git = f78._write, f78._fm, f78._git


# ---------------------------------------------------------------------------
# 靶场
# ---------------------------------------------------------------------------

def build(tmp_path: Path, monkeypatch, *, parallel: int = 2) -> SimpleNamespace:
    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AIPOS_WORKSPACE_ROOT", str(gov))
    _write(gov / ".lybra" / "connection.json", json.dumps({
        "mcp": {"rpc_url": "http://127.0.0.1:1/mcp"},
        "tokens": [{"role": "advisor", "role_class": "advisor", "agent_instance": DRIVER, "token": "fixture-not-a-secret", "scopes": []}]}))
    project = json.loads((gov / "project.json").read_text(encoding="utf-8"))
    repo = Path(project["code_repo"])
    project["execution"] = {"default_mode": "subagent", "subagent_executor": EXEC, "auditor": AUDITOR, "pi_executor": PI,
                            "pi_allowed_task_modes": ["docs"], "milestone_parallel": parallel}
    _write(gov / "project.json", json.dumps(project))
    for name, mode in ((CODE_POLICY, "code"), (DOCS_POLICY, "docs")):
        policy(gov, name, mode)
    from tools.aipos_cli.enrollment import _append_enrollment_trail, subagent_land_detail

    f95._land(gov, PI, "executor", home / "workstations" / "pi")
    f95._land(gov, AUDITOR, "auditor", home / "workstations" / "audit")
    _append_enrollment_trail(gov, action="land", code_id="enroll_fixture_sub", role="executor", instance=EXEC, by="(agent-enroll)",
                             reason=subagent_land_detail(host="advhost", harness="claude-code", mode="subagent", files=["connection.json"]))
    for rel in "abcdef":
        _write(repo / rel / "service.py", "VALUE = 0\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    bare = tmp_path / "product.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        _git(repo, "config", key, value)
    _write(gov / "stage_archive" / "S1.md", "# S1\n")
    _write(gov / "card_policy.json", json.dumps({"schema_version": "1.0.0", "task_id_pattern": "PROBE-[A-Z][0-9]*"}))
    rig = SimpleNamespace(gov=gov, code_repo=repo, home=home, tmp=tmp_path)
    set_plan(rig, {})
    return rig


def policy(gov: Path, name: str, mode: str, *, expires_at: str = "2999-01-01T00:00:00Z", max_tasks: int = 20, harnesses: list[str] | None = None) -> None:
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    _write(gov / "5_tasks" / "policies" / f"{name}.md", build_autonomy_policy_markdown(
        policy_id=name, agent_or_role="advisor", active_from="2026-01-01T00:00:00Z", expires_at=expires_at, max_tasks=max_tasks,
        owner_approval_ref="fixture-envelope", task_selector_task_mode=mode, launch_harnesses=harnesses or []))


def code_card(rig, task_id: str, folder: str, *, depends_on: list[str] | None = None, criteria: str | None = "C1", **extra) -> Path:
    hooked = {"milestone": MILESTONE, "criteria": [criteria]} if criteria else {}
    fields = {"harness": "claude-code", "output_target": f"{folder}/", **hooked,
              "lane": {"repo": str(rig.code_repo), "paths": [f"{folder}/"], "roles": ["executor"]}, **extra}
    if depends_on:
        fields["depends_on"] = depends_on
    return f78._card(rig.gov, task_id, "pending", extra=fields)


def docs_card(rig, task_id: str, *, depends_on: list[str] | None = None, criteria: str = "C2", **extra) -> Path:
    fields = {"harness": "pi", "audit": "", "audit_by": "", "output_target": f"task_cards/{task_id}/artifacts/",
              "milestone": MILESTONE, "criteria": [criteria], "authorization_zones": [],
              "artifacts": [{"criterion": criteria, "path_glob": "guide.md", "kind": "report"}],
              "requirements": [{"id": "R1", "text": "写好说明", "source": "夹具"}],
              "lane": {"repo": "governance_root", "paths": [f"task_cards/{task_id}/artifacts/"], "roles": ["executor"]}, **extra}
    if depends_on:
        fields["depends_on"] = depends_on
    return f78._card(rig.gov, task_id, "pending", assigned=PI, task_mode="docs", extra=fields)


def roadmap(rig, *, criteria: tuple[tuple[str, ...], ...] = (("C1", "代码可用"), ("C2", "说明齐全", "artifact")), status: str = "active") -> None:
    lines = ["milestones:", f"  - id: {MILESTONE}", "    lane: core", "    title: 第一阶段", f"    status: {status}", "    criteria:"]
    for cid, statement, *verify in criteria:
        lines += [f"      - id: {cid}", f"        statement: {statement}", f"        verify: {verify[0] if verify else 'auto'}"]
    _write(rig.gov / "governance" / "roadmap.yaml", "\n".join(lines) + "\n")


def five_cards(rig) -> None:
    """A(代码)、B(说明)无依赖; C 依赖 A; D 依赖 B; E(说明)依赖 C 与 D。"""
    code_card(rig, "PROBE-A", "a")
    docs_card(rig, "PROBE-B")
    code_card(rig, "PROBE-C", "c", depends_on=["PROBE-A"])
    code_card(rig, "PROBE-D", "d", depends_on=["PROBE-B"])
    docs_card(rig, "PROBE-E", depends_on=["PROBE-C", "PROBE-D"])
    roadmap(rig)
    init_governance_repo(rig.gov)


def set_plan(rig, plan: dict) -> None:
    """单卡子进程里替身的行为: {"verdict": {"<卡>": ["BLOCK", "PASS"]}, "die_after": "claim|return|finalize|close|switch|deploy",
    "die_card": "<卡>", "driver_only": 只杀推进进程, "slow": 执行体先等几秒, "hold": ["<一直不交回的卡>"],
    "build": {"<卡>": "<交回前登记的产物>"}, "agent": 假命令行工具的行为}。"""
    _write(rig.tmp / "plan.json", json.dumps(plan))


def spawn(rig):
    """milestone_loop.spawn_card 的替身: 真实子进程, 跑本文件的 main。"""
    def start(args: list[str], log: Path, code_root) -> subprocess.Popen:
        with open(log, "ab") as sink:
            return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "card", str(rig.tmp), *args], cwd=str(REPO_ROOT),
                                    env={**os.environ, "F352_DRIVER_PID": str(os.getpid())}, stdin=subprocess.DEVNULL, stdout=sink,
                                    stderr=subprocess.STDOUT, start_new_session=True)
    return start


def drive(rig, monkeypatch, **kwargs):
    """在本进程推进里程碑(单卡仍是真实子进程)。返回 (Outcome, 输出行)。"""
    from tools.aipos_cli import milestone_loop

    monkeypatch.setattr(milestone_loop, "spawn_card", spawn(rig))
    lines: list[str] = []

    def out(line: str) -> None:
        print(line, flush=True)
        lines.append(line)

    kwargs.setdefault("interval", 0.05)
    kwargs.setdefault("max_wait", 60)
    result = milestone_loop.run_milestone(rig.gov, MILESTONE, actor=DRIVER, out=out, **kwargs)
    return result, lines


def start_process(rig) -> subprocess.Popen:
    """另起一个推进进程(验证被杀、收信号与重跑)。"""
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "milestone", str(rig.tmp), "loop", "--milestone", MILESTONE,
                             "--workspace-root", str(rig.gov), "--actor", DRIVER, "--interval", "0.05", "--max-wait", "60"],
                            cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def advisor_cli(rig, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), "card", str(rig.tmp), "--workspace-root", str(rig.gov), *argv],
                          cwd=str(REPO_ROOT), env={**os.environ, "F352_DRIVER_PID": "0"}, capture_output=True, text=True, timeout=60)


def drive_process(rig) -> subprocess.CompletedProcess:
    proc = start_process(rig)
    out, err = proc.communicate(timeout=110)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def rig_at(tmp: Path) -> SimpleNamespace:
    gov = tmp / "gov-lybra"
    return SimpleNamespace(gov=gov, code_repo=Path(json.loads((gov / "project.json").read_text(encoding="utf-8"))["code_repo"]),
                           home=tmp / "home", tmp=tmp)


def records(rig, kind: str, card: str) -> list[Path]:
    return f90._records(rig.gov, kind, card)


# ---------------------------------------------------------------------------
# 执行体 / 审计体替身
# ---------------------------------------------------------------------------

def executor_work(rig, task_id: str, *, value: int = 1) -> None:
    folder = task_id.rsplit("-", 1)[1].lower()[0]
    _repo, tree = nr.card_worktree_location(rig.gov, task_id)
    _write(tree / folder / "service.py", f"VALUE = {value}\n")
    _git(tree, "add", folder)
    _git(tree, "commit", "-q", "-m", f"{task_id}: work {value}")
    sha, tree_hash = _git(tree, "rev-parse", "HEAD"), _git(tree, "rev-parse", "HEAD^{tree}")
    _write(rig.gov / "task_cards" / task_id / "RETURN.md",
           _fm({"commit_sha": sha, "tree_hash": tree_hash, "branch": f"card/{task_id}", "model": f90.SELF_EXEC_MODEL},
               f"# RETURN — {task_id}\n\n## 一句话结论\n完成。\n"))


def docs_work(rig, task_id: str) -> None:
    slot = rig.gov / "task_cards" / task_id
    _write(slot / "artifacts" / "guide.md", f"# {task_id}\n\n说明。\n")
    _write(slot / "RETURN.md", _fm({"outcome": "completed", "outputs": ["artifacts/guide.md"]},
                                   f"# RETURN — {task_id}\n\n## 一句话结论\n写好了。\n\n## 逐条结果\n- R1: 已写好并核对\n"))


def auditor_work(rig, audit_id: str, task_id: str, verdict: str) -> None:
    _write(rig.gov / "task_cards" / audit_id / "audit_report.md",
           _fm({"task_id": audit_id, "reviewed_task_id": task_id, "verdict": verdict, "commit_sha": _git(rig.code_repo, "rev-parse", f"card/{task_id}"),
                "model": "m"}, f"# 审计报告\n\n## 一句话结论\n结论 {verdict}。\n\n## 发现\n- service.py 的取值不对\n"))


def _worker(rig):
    """哨兵替身: 等谁的产物就扮演谁。"""
    from tools.aipos_cli.agent_watch_fs import run_fs_watch as real_watch
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.task_loader import find_task_card

    def watch(args, expect_ready=None, **_kwargs):
        wanted = " ".join(args.expect)
        plan = json.loads((rig.tmp / "plan.json").read_text(encoding="utf-8"))
        cards = sorted((p.name for p in (rig.gov / "task_cards").iterdir() if f"/{p.name}/" in wanted or wanted.startswith(f"task_cards/{p.name}/")),
                       key=len, reverse=True)
        task_id = cards[0]
        path, _state = find_task_card(rig.gov, task_id)
        fm = nr._read_frontmatter(path)
        if is_audit_card(task_id, fm):
            reviewed = audit_card_reviewed_id(task_id, fm)
            rounds = len(records(rig, "audit_verdicts", reviewed))
            verdicts = plan.get("verdict", {}).get(reviewed, ["PASS"])
            auditor_work(rig, task_id, reviewed, verdicts[min(rounds, len(verdicts) - 1)])
        elif task_id in plan.get("hold", []):  # 一直等, 直到收到信号
            _write(rig.tmp / "holding", str(os.getpid()))
            time.sleep(60)
            return 3
        elif plan.get("agent") and fm.get("task_mode") == "code":  # 执行体由假命令行工具扮演: 用真哨兵等它
            return real_watch(args, expect_ready=expect_ready, **_kwargs)
        elif fm.get("task_mode") == "docs":
            docs_work(rig, task_id)
        else:
            time.sleep(plan.get("slow", 0))
            executor_work(rig, task_id, value=1 + len(records(rig, "audit_verdicts", task_id)))
            if task_id in plan.get("build", {}):
                register_build(rig, task_id, plan["build"][task_id])
        return 0 if expect_ready is None or expect_ready([]) else 3

    return watch


def _die(rig, verb: str, card: str) -> None:
    """计划要求在这一步之后被杀 = 推进进程与本进程一起 SIGKILL(只一次)。"""
    plan = json.loads((rig.tmp / "plan.json").read_text(encoding="utf-8"))
    if plan.get("die_after") != verb or plan.get("die_card") != card:
        return
    set_plan(rig, {k: v for k, v in plan.items() if k != "die_after"})
    if plan.get("driver_only"):
        os.kill(int(os.environ["F352_DRIVER_PID"]), signal.SIGKILL)
        return
    os.kill(int(os.environ["F352_DRIVER_PID"]), signal.SIGKILL)
    os.kill(os.getpid(), signal.SIGKILL)


def fake_tool(rig, monkeypatch, name: str = "claude") -> None:
    """PATH 里的假命令行工具(不是模型): 行为读 plan.json 的 agent ∈ work / quota / hang。"""
    folder = rig.tmp / "bin"
    _write(folder / name, f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" agent "{rig.tmp}" {name} "$@"\n')
    (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def agent(rig, argv: list[str]) -> int:
    from tools.aipos_cli import next_resolver

    with open(rig.tmp / "agent.log", "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(), "nested": "CLAUDECODE" in os.environ}) + "\n")
    how = json.loads((rig.tmp / "plan.json").read_text(encoding="utf-8")).get("agent")
    if how == "quota":
        print(json.dumps({"type": "result", "is_error": True, "result": "usage limit reached, resets 3pm"}))
        return 1
    if how == "hang":
        time.sleep(100)
    task_id = next(p.name for p in (rig.gov / "task_cards").iterdir()
                   if next_resolver.card_worktree_location(rig.gov, p.name)[1].resolve() == Path.cwd().resolve())
    executor_work(rig, task_id)
    return 0


def _watch_deploy(rig, argv: list[str]) -> None:
    """部署步在本进程内执行: 主机切换之后(switch, 记录未落)/ 部署记录落盘之后(deploy)两处可被杀。"""
    from tools.aipos_cli import release_target, service_release

    card = argv[argv.index("--task-id") + 1] if "--task-id" in argv else ""
    real_op, real_apply = service_release.host_op, release_target.apply_release

    def host_op(gov, entry, op, request, **kwargs):
        out = real_op(gov, entry, op, request, **kwargs)
        if op == "svc_apply":
            _die(rig, "switch", card)
        return out

    def apply(*args, **kwargs):
        out = real_apply(*args, **kwargs)
        _die(rig, "deploy", card)
        return out

    service_release.host_op, release_target.apply_release = host_op, apply


def register_build(rig, task_id: str, package: str) -> None:
    """执行体登记这份代码的构建产物(同 `lybra run-long start --artifact` 落的记录)。"""
    import hashlib

    from tools.aipos_cli.evidence_ledger import archive_product_run

    _repo, tree = nr.card_worktree_location(rig.gov, task_id)
    log = rig.tmp / f"{task_id}-build.log"
    _write(log, "built\n")
    sha = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in (package, str(log))}
    done = archive_product_run(rig.gov, task_id=task_id, repo=str(rig.code_repo), commit_sha=_git(tree, "rev-parse", "HEAD"),
                               tree_hash=_git(tree, "rev-parse", "HEAD^{tree}"), env_fingerprint="env1:x", command_signature="bash build.sh",
                               outcome="PASS", log_path=str(log), log_sha256=sha[str(log)], artifacts=[{"path": package, "sha256": sha[package]}],
                               scope_paths=[], run_dir=str(rig.tmp / "run"), extra={})
    assert done["ok"], done


def child(mode: str, tmp: Path, argv: list[str]) -> int:
    from tools.aipos_cli import agent_watch_fs, milestone_loop, two_phase_shell_factory
    from tools.aipos_cli.aipos_cli import main
    from tools.aipos_cli.workstation_wiring import LYBRA_CLI_MODULE

    rig = rig_at(tmp)
    if mode == "agent":
        return agent(rig, argv)
    if mode == "milestone":
        milestone_loop.spawn_card = spawn(rig)
        return main(argv)
    two_phase_shell_factory.GateClient = f90.InProcessGate
    agent_watch_fs.run_fs_watch = _worker(rig)
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and cmd[0] == sys.executable and list(cmd[1:3]) == ["-m", LYBRA_CLI_MODULE]:
            cmd = ["lybra", *cmd[3:]]
        if not (isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "lybra"):
            return real_run(cmd, *args, **kwargs)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = main(list(cmd[1:]))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        with open(rig.tmp / "calls.log", "a", encoding="utf-8") as handle:
            handle.write(json.dumps([int(rc or 0), *cmd]) + "\n")
        card = cmd[list(cmd).index("--task-id") + 1] if "--task-id" in cmd else ""
        done = cmd[2] if cmd[1] in ("queue", "audit") else cmd[1]
        if not rc:
            _die(rig, done, card)
        return subprocess.CompletedProcess(cmd, int(rc or 0), out.getvalue(), err.getvalue())

    subprocess.run = run
    _watch_deploy(rig, argv)
    return main(argv)


if __name__ == "__main__":
    sys.exit(child(sys.argv[1], Path(sys.argv[2]), sys.argv[3:]))
