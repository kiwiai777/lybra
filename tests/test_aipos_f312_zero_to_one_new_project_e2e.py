"""AIPOS-F312 — 阶段 5-1: 全新项目 0→1「首单完整闭环」黑盒回归门。

件① 自动化黑盒回归: 全新用户从空目录经官方 `lybra` CLI 把一个新项目从 0 拉起并跑完首张卡的完整闭环, 全程只在 pytest tmp_path 内
    (临时 HOME / 临时 home 根 / 临时产品仓 / 自起临时门 `lybra serve`), 绝不触碰真实治理根与真实产品仓; tests/run-all.sh 自动发现。
    场景 A 纯本地无远端: home git-init → project new → governance-commit → set-repos → 自起门 → grant sign(持续 / observe)
    → 工位接入(advisor claude-code / 审计 pi 工位 / pi 执行工位 / 子 agent 执行者)→ set-execution → 再签(自动带 pi, AIPOS-F309)
    → sync → 卡号形状 → 发卡(F308 裸角色名拒 → 具体实例放行)→ 认领(F311 认领身份 = 指派实例)→ kickoff → 改码 commit → 交回 ingest
    → 审计派生卡(取证树 = 执行 commit, F311)→ 独立审计 → 裁决 ingest → finalize(F310: 无远端 --push / 无部署机制 --deploy 预演拒;
    本地合入 main)→ 正式结案 → 再 next 幂等 → overview 可见 → serve stop 无残留。
    场景 B 带远端(本地裸仓作 origin): 治理 home 根与产品仓各配裸仓 origin, finalize --push 推到 origin, 治理落账推到 origin。
件② 演练实撞的产品断层已随卡修补(tools/ 内, 见 RETURN.md): 可选依赖 TUI 包入 finalize 预载闭包致 core-only 机器 BLOCK 等。

黑盒纪律: 每条命令 = 子进程真 CLI(REPO_ROOT 的 tools.aipos_cli.main, 与 bin/lybra 启动器同一入口), 输出原文入日志(失败时整段打印);
token 永不上屏(只断言指纹 / 记录); 注册码只在 enroll-deliver 进程内传递(输出按 F92 同式样打码)。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli.tests import fixture_procs  # noqa: E402  AIPOS-F265: 门 = 夹具进程, 整组回收

CODE_RE = re.compile(r"LYBRAENROLL1[./A-Za-z0-9_-]{8,}")
PROJECT = "alpha-local"
HOST, HOST_PI = "testhost", "testhost-pi"
ADVISOR = f"advisor.{PROJECT}.{HOST}"
AUDITOR = f"audit.{PROJECT}.{HOST}"
EXEC_PI = f"exec.{PROJECT}.{HOST_PI}"
EXEC_SUB = f"exec.{PROJECT}.{HOST}"
CARD = f"{PROJECT.upper()}-001"
AUDIT_CARD = f"{CARD}R"
TASK_ID_PATTERN = r"ALPHA-LOCAL-\d{3}"
SIGN = ["project", "grant", "sign", PROJECT, "--project", PROJECT, "--grant-lane", PROJECT, "--task-mode", "code", "--task-mode", "docs",
        "--task-mode", "governance", "--task-mode", "config", "--task-mode", "validation", "--driver", ADVISOR, "--host", HOST,
        "--host", HOST_PI, "--quota-mode", "observe", "--decision-summary", f"Onboarding {PROJECT}: project standing grant"]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *argv: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, text=True, timeout=120).stdout.strip()


def _json_blob(text: str) -> dict:
    """`--json` 输出前带一行散文(治理根来源)时取首 { 到末 }。"""
    return json.loads(text[text.index("{"):text.rindex("}") + 1])  # type: ignore[return-value]


class Range:
    """隔离靶场: 临时 HOME / 临时 home 根(= 治理仓, 由 `lybra home git-init` 建)/ 临时产品仓 / 真 CLI 入口包装。"""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.home = tmp / "home"
        self.hroot = self.home / "lybra-projects"
        self.gov = self.hroot / PROJECT
        self.src = tmp / "alpha-src"
        self.workstations = self.home / "lybra-workstations" / PROJECT
        self.session = tmp / "session"
        self.bin = tmp / "bin"
        self.conn = self.gov / ".lybra" / "connection.json"
        self.log: list[str] = []
        self.gate: subprocess.Popen | None = None
        self.mcp_port = _free_port()
        for d in (self.home, self.session, self.bin):
            d.mkdir(parents=True)
        _write(self.bin / "lybra", f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(REPO_ROOT)!r})\n"
                                   "from tools.aipos_cli.aipos_cli import main\nsys.exit(main())\n")
        (self.bin / "lybra").chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("LYBRA_", "AIPOS_"))}
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(tmp / "xdg"), LANG="C.UTF-8", LYBRA_HOME_ROOT=str(self.hroot),
                        PYTHONPATH=str(REPO_ROOT), PATH=f"{self.bin}:/usr/local/bin:/usr/bin:/bin",
                        GIT_AUTHOR_NAME="f312-fixture", GIT_AUTHOR_EMAIL="f312@lybra.local",
                        GIT_COMMITTER_NAME="f312-fixture", GIT_COMMITTER_EMAIL="f312@lybra.local")

    # 驱动方 = 顾问: `next` 派生命令子进程按 loop 同式样带 LYBRA_DRIVER_INSTANCE(F134)
    def driver_env(self) -> dict[str, str]:
        return {**self.env, "LYBRA_DRIVER_INSTANCE": ADVISOR}

    def sh(self, cmd: str, *, env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,), cwd: Path | None = None) -> tuple[int, str]:
        p = subprocess.run(["bash", "-c", cmd], cwd=str(cwd or self.session), env=env or self.env, capture_output=True, text=True, timeout=300)
        out = "\n".join(l for l in (p.stdout + p.stderr).splitlines() if not l.startswith("[ENVELOPE_TRACE]"))
        out = CODE_RE.sub("LYBRAENROLL1.<redacted>", out).rstrip()
        self.log.append(f"$ {cmd}\n{out}\n[exit {p.returncode}]")
        assert p.returncode in ok, f"rc={p.returncode} (期望 {ok})\n$ {cmd}\n{out[-3000:]}"
        return p.returncode, out

    def dump(self) -> str:
        return "\n\n".join(self.log)


@pytest.fixture
def rng(tmp_path: Path):
    r = Range(tmp_path)
    yield r
    if r.gate is not None:
        fixture_procs.reap(r.gate, grace=20)
    _write(tmp_path / "flow.log", r.dump())


# ---------------------------------------------------------------------------
# 靶场装配: 空目录 → 治理仓 + 产品仓(可选裸仓 origin)
# ---------------------------------------------------------------------------

def _init_repos(r: Range, *, remote: bool) -> Path:
    remotes = r.tmp / "remotes"
    # ① home 根(治理仓)从空目录起: 官方一次性命令(本地 git init -b main + 首提交; 不配远端不推送)
    assert not r.hroot.exists()
    rc, out = r.sh(f"lybra home git-init --home-root {r.hroot}")
    assert (r.hroot / ".git").is_dir() and (r.hroot / ".gitignore").is_file(), out
    assert _git(r.hroot, "symbolic-ref", "HEAD") == "refs/heads/main" and _git(r.hroot, "log", "--format=%s", "-n", "1")
    # ② 纯本地产品仓: 普通 git(用户自己的仓), 无部署机制
    _write(r.src / "README.md", f"# {PROJECT}\n\n(empty)\n")
    _git(r.src, "init", "-q", "-b", "main")
    _git(r.src, "add", "README.md")
    _git(r.src, "commit", "-q", "-m", "init")
    if remote:  # 场景 B: 本地裸仓作 origin(治理 home 根 + 产品仓各一)
        remotes.mkdir()
        for name in ("governance.git", "alpha-src.git"):
            _git(r.tmp, "init", "-q", "--bare", str(remotes / name))
        _git(r.hroot, "remote", "add", "origin", str(remotes / "governance.git"))
        _git(r.hroot, "push", "-q", "-u", "origin", "main")
        _git(r.src, "remote", "add", "origin", str(remotes / "alpha-src.git"))
        _git(r.src, "push", "-q", "-u", "origin", "main")
    return remotes


def _start_gate(r: Range) -> None:
    r.gate = fixture_procs.spawn(["lybra", "serve", "--workspace-root", str(r.gov), "start", "--mcp-port", str(r.mcp_port)],
                                 cwd=str(r.tmp), env=r.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    r.sh(f"lybra agent watch --workspace-root {r.gov} --expect .lybra/service_state.json --timeout 30 --interval 0.5")
    deadline = time.time() + 15  # MCP 端口可连(门子进程 bind 晚于 service_state 落盘)
    while True:
        try:
            socket.create_connection(("127.0.0.1", r.mcp_port), timeout=0.5).close()
            break
        except OSError:
            assert time.time() < deadline, "临时门 MCP 端口 15s 内不可连"
            time.sleep(0.2)
    rc, out = r.sh(f"lybra serve --workspace-root {r.gov} status")
    assert f"MCP:   http://127.0.0.1:{r.mcp_port}/mcp" in out and "supervisor pid" in out, out  # 已记录在跑


def _enroll(r: Range, args: list[str]) -> None:
    """工位接入(预演 → 确认; 注册码只在进程内传递, 输出按 F92 同式样打码, 断言输出里没有码)。"""
    base = [f"lybra roles --workspace-root {r.gov} --connection-json {r.conn} enroll-deliver --governance-root {r.gov}",
            f"--gate-url http://127.0.0.1:{r.mcp_port} --ttl 86400 --project {PROJECT} --owner-authorization-ref auth_{PROJECT} --reason 'Onboarding {PROJECT}'"]
    rc, out = r.sh(" ".join([*base, *args, "--dry-run"]))
    assert "预览(未执行; 加 --confirm 执行)" in out, out
    rc, out = r.sh(" ".join([*base, *args, "--confirm"]))
    assert "已执行" in out and not CODE_RE.search(out), out


def _next(r: Range, task: str) -> dict:
    _, out = r.sh(f"lybra --workspace-root {r.gov} next --task-id {task} --json")
    return _json_blob(out)


def _run_derived(r: Range, task: str) -> tuple[dict, int, str]:
    """按 `next` 给出的派生命令原样执行(loop 同式样: cwd = 治理根, 驱动方 = 顾问 F134), 返回 (步骤, rc, 输出)。"""
    step = _next(r, task)
    argv = shlex.split(step["command"])
    assert argv[0] == "lybra", step
    rc, out = r.sh(" ".join(shlex.quote(a) for a in argv), env=r.driver_env(), cwd=r.gov)  # 原样执行(含 lybra 入口)
    return step, rc, out


def _fm(front: dict[str, str], body: str) -> str:
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in front.items()) + "---\n" + body


# ---------------------------------------------------------------------------
# 接入(两场景同链)
# ---------------------------------------------------------------------------

def _onboard(r: Range, *, remote: bool) -> None:
    hr = f"--home-root {r.hroot}"
    # 项目建在 home 根下(双标记 5_tasks/queue + project.json); 首份阶段快照「项目创建」
    rc, out = r.sh(f"lybra project new {PROJECT} {hr} --actor {ADVISOR}")
    assert "Created project root" in out and (r.gov / "project.json").is_file() and (r.gov / "5_tasks" / "queue").is_dir(), out
    # 向导第 2 步落账(治理根须在治理仓内)
    rc, out = r.sh(f"lybra governance-commit --governance-root {r.gov} --actor {ADVISOR} --paths project.json --paths governance/decision_log.md --paths stage_archive")
    assert "Verdict: PASS" in out and "✓ Commit: " in out, out
    # 纯本地治理仓(lybra home git-init 不配远端)= push 不适用, 本地提交即记录; 带远端 = 已推 origin
    assert ("✓ Pushed to remote" in out) if remote else ("PUSH NOT APPLICABLE: no remote 'origin'" in out), out
    # 产品仓声明(预演 → 确认)
    repos = f"lybra project set-repos {PROJECT} {hr} --repo {PROJECT}={r.src}"
    r.sh(f"{repos} --dry-run")
    r.sh(f"{repos} --actor {ADVISOR} --confirm")
    pj = json.loads((r.gov / "project.json").read_text(encoding="utf-8"))
    assert pj["code_repo"] == str(r.src) and pj["repos"]["items"][PROJECT] == str(r.src) and pj["repos"]["default"] == PROJECT
    _start_gate(r)
    assert r.conn.is_file()  # 门的中央凭据库(Owner); 内容永不入日志
    # 持续项目授权(不传 --launch-harness / --expires-at; observe 只观测不阻断): 预演 PASS → 门生落盘
    rc, out = r.sh(shlex.join(["lybra", *SIGN, "--home-root", str(r.hroot), "--connection-json", str(r.conn), "--dry-run"]))
    assert "verdict=PASS" in out, out
    rc, out = r.sh(shlex.join(["lybra", *SIGN, "--connection-json", str(r.conn), "--confirm"]))
    assert f"signed auth_{PROJECT}" in out, out
    auth_dir = r.gov / "5_tasks" / "authorizations" / f"auth_{PROJECT}"
    assert (auth_dir / "r0001.md").is_file()
    # 工位接入(顾问 claude-code 会话持 Owner 凭据签码就地兑换; 审计 / pi 执行 = workstation 工位; 子 agent 执行者)
    _enroll(r, ["--role advisor --instance", ADVISOR, "--workspace", str(r.gov), "--harness claude-code --harness-dir", str(r.gov), "--token-role owner"])
    _enroll(r, ["--role auditor --instance", AUDITOR, "--workspace", str(r.workstations / "auditor"), "--executor-mode workstation --actor", ADVISOR])
    _enroll(r, ["--role executor --instance", EXEC_PI, "--workspace", str(r.workstations / "executor"), "--executor-mode workstation --actor", ADVISOR])
    _enroll(r, ["--role executor --instance", EXEC_SUB, "--workspace", str(r.gov), "--executor-mode subagent --harness claude-code --actor", ADVISOR])
    rc, out = r.sh(f"lybra roles --workspace-root {r.gov} list")
    for inst in (ADVISOR, AUDITOR, EXEC_PI, EXEC_SUB):
        assert inst in out, f"{inst} 未接入\n{out}"
    # 执行分工(第 9 步): 此刻项目授权 r1 尚无 pi 拉起授权(向导先签后声明)→ 输出必须给出精确补授出口(件② 实撞修补)
    sexec = (f"lybra project set-execution --workspace-root {r.gov} --subagent-executor {EXEC_SUB} --pi-executor {EXEC_PI} --auditor {AUDITOR}")
    rc, out = r.sh(f"{sexec} --dry-run")
    assert "project grant sign" in out and "launch_harnesses" in out, out
    rc, out = r.sh(f"{sexec} --actor {ADVISOR} --confirm")
    assert "project grant sign" in out and "launch_harnesses" in out, out
    execution = json.loads((r.gov / "project.json").read_text(encoding="utf-8"))["execution"]
    assert (execution["subagent_executor"], execution["pi_executor"], execution["auditor"]) == (EXEC_SUB, EXEC_PI, AUDITOR)
    # 再签(不传 --launch-harness): 自动推导 launch_harnesses = [pi](F309), observe, 不设到期
    rc, out = r.sh(shlex.join(["lybra", *SIGN, "--connection-json", str(r.conn), "--dry-run"]))
    assert "launch_harnesses 自动推导" in out and "pi" in out, out
    rc, out = r.sh(shlex.join(["lybra", *SIGN, "--connection-json", str(r.conn), "--confirm"]))
    assert (auth_dir / "r0002.md").is_file(), out
    rc, out = r.sh(f"lybra project grant show {PROJECT} --home-root {r.hroot}")
    assert "模式=observe" in out and "持续有效" in out and "拉起 pi" in out and "只手工" not in out, out
    # 工位件同步(第 10 步) + 顾问件
    for ws in (r.workstations / "executor", r.workstations / "auditor", r.gov):
        r.sh(f"lybra sync --harness-root {ws} --workspace-root {r.gov} --dry-run")
        r.sh(f"lybra sync --harness-root {ws} --workspace-root {r.gov}")
        rc, out = r.sh(f"lybra sync --harness-root {ws} --workspace-root {r.gov} --dry-run")
        assert "up-to-date" in out, out
    assert (r.workstations / "executor" / ".pi" / "extensions" / "go.ts").is_symlink()
    # 卡号形状(首卡前声明)
    rc, out = r.sh(f"lybra --workspace-root {r.gov} project card-policy set-task-id-pattern --pattern '{TASK_ID_PATTERN}' --actor {ADVISOR} --confirm")
    assert TASK_ID_PATTERN in out or "set-task-id-pattern" in out, out


def _first_card_to_verdict(r: Range) -> tuple[str, str]:
    """发卡 → 认领 → kickoff → 改码 commit → 交回 → 审计派生卡取证 → 裁决 PASS。返回 (执行 commit sha, tree)。"""
    ws = f"--workspace-root {r.gov}"
    body = f"# {CARD}\n\n## 目标\n\n首单: 产品仓 README.md 写一句话项目说明。\n\n## 验收\n\n- main 上 README.md 含说明。\n"

    def draft(assigned: str) -> Path:
        p = r.tmp / f"draft-{assigned.replace('.', '_')}.json"
        _write(p, json.dumps({"frontmatter": {
            "task_id": CARD, "title": "首单: README 一句话说明", "project": PROJECT, "task_mode": "code", "task_class": "standard",
            "priority": "high", "created_by": ADVISOR, "needs_owner": False, "artifact_policy": "formal_write", "output_target": "README.md",
            "harness": "pi", "audit": "required", "assigned_to": assigned, "context_bundle": EXEC_PI,
            "lane": {"repo": PROJECT, "paths": ["README.md"], "roles": ["executor"]}}, "body": body}, ensure_ascii=False))
        return p

    dp = f"5_tasks/drafts/{CARD.lower()}.md"
    r.sh(f"lybra {ws} draft create --from-json {draft('executor')} --actor {ADVISOR}")  # F308: 裸角色名不是实例
    rc, out = r.sh(f"lybra {ws} draft publish --path {dp} --actor {ADVISOR} --dry-run", ok=(0, 1))
    assert rc == 1 and "executor" in out and "实例" in out, out  # 拒: 须写具体实例
    r.sh(f"lybra {ws} draft create --from-json {draft(EXEC_PI)} --actor {ADVISOR} --replace")
    r.sh(f"lybra {ws} draft publish --path {dp} --actor {ADVISOR} --dry-run")
    r.sh(f"lybra {ws} draft publish --path {dp} --actor {ADVISOR}")
    assert (r.gov / "5_tasks" / "queue" / "pending" / f"{CARD.lower()}.md").is_file()
    # 认领: `next` 派生命令(驱动方提交, 认领身份 = 指派实例 exec pi, F311)
    step, rc, out = _run_derived(r, CARD)
    assert "claim" in step["command"] and "queue claim completed" in out, (step, out)
    claims = list((r.gov / "5_tasks" / "records" / "claims" / CARD).glob("claim_*.md"))
    assert len(claims) == 1 and f"canonical_agent_instance: {EXEC_PI}" in claims[0].read_text(encoding="utf-8")  # 认领身份 = 指派实例
    assert (r.gov / "5_tasks" / "queue" / "claimed" / f"{CARD.lower()}.md").is_file()
    # 开工: 工作树 + 卡分支 + 报告落点
    rc, out = r.sh(f"lybra {ws} kickoff --task-id {CARD} --json")
    ko = _json_blob(out)["values"]
    wt = r.src / ".worktrees" / CARD
    assert Path(ko["worktree_path"]) == wt and Path(ko["report_path"]) == r.gov / "task_cards" / CARD / "RETURN.md", ko
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == f"card/{CARD}"
    # 执行者改码 + 精确 pathspec commit(commit-before-return)
    _write(wt / "README.md", f"# {PROJECT}\n\n首单: 一句话项目说明。\n")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-q", "-m", f"{CARD}: README 一句话说明")
    sha, tree = _git(wt, "rev-parse", "HEAD"), _git(wt, "rev-parse", "HEAD^{tree}")
    _write(Path(ko["report_path"]), _fm({"commit_sha": f"'{sha}'", "tree_hash": f"'{tree}'", "branch": f"'card/{CARD}'",
                                         "model": "'fixture-model(provider: 测试)'"},
                                        f"# RETURN — {CARD}\n\n## 一句话结论\nREADME.md 已写。\n\n## 实际模型与 token 自报\n\n- 模型: 测试模型\n"))
    # 交回: 门 artifact ingest(F242 凭据闸 / FND-5 commit 检查)
    rc, out = r.sh(f"lybra artifact ingest --task-id {CARD} --kind return --connection-json {r.conn} {ws}", env=r.driver_env())
    assert "artifact ingest ALPHA-LOCAL-001 [return]: ok" in out and "queue return completed" in out, out
    # 交回后: 卡仍在 claimed, 审计派生卡(同号 + R)进 pending 待独立审计工位认领
    assert (r.gov / "5_tasks" / "queue" / "claimed" / f"{CARD.lower()}.md").is_file()
    assert (r.gov / "5_tasks" / "queue" / "pending" / f"{AUDIT_CARD.lower()}.md").is_file()
    # 审计派生卡: 取证树 = 执行 commit(F311); 独立审计工位认领 + kickoff + 报告 + 裁决 ingest
    step, rc, out = _run_derived(r, AUDIT_CARD)
    assert "claim" in step["command"] and "queue claim completed" in out, (step, out)
    aclaim = (r.gov / "5_tasks" / "records" / "claims" / AUDIT_CARD).glob("claim_*.md")
    assert f"canonical_agent_instance: {AUDITOR}" in next(aclaim).read_text(encoding="utf-8")  # 审计认领身份 = 审计工位实例
    rc, out = r.sh(f"lybra {ws} kickoff --task-id {AUDIT_CARD} --json")
    ako = _json_blob(out)["values"]
    assert _git(Path(ako["worktree_path"]), "rev-parse", "HEAD") == sha, ako
    assert Path(ako["report_path"]) == r.gov / "task_cards" / AUDIT_CARD / "RETURN.md"
    _write(Path(ako["report_path"]), _fm({"verdict": "PASS", "commit_sha": f"'{sha}'", "reviewed_task_id": CARD,
                                          "reviewed_executor_instance": EXEC_PI, "auditor_instance": AUDITOR,
                                          "model": "'fixture-model(provider: 测试)'"},
                                         f"# 审计报告 — {AUDIT_CARD}\n\n## 一句话结论\nPASS\n"))
    rc, out = r.sh(f"lybra artifact ingest --task-id {AUDIT_CARD} --kind verdict --connection-json {r.conn} {ws}", env=r.driver_env())
    assert "audit verdict completed" in out, out
    step = _next(r, CARD)
    assert step["command"].startswith(f"lybra finalize --task-id {CARD}") and "需 finalize" in step["notes"], step  # N4→N5
    # 派生命令按仓形: 纯本地 = 不含 --push / --deploy, 建议语不含「并部署」; 带远端 = --push 推送而非部署(无部署机制仍不带 --deploy)
    assert "--deploy" not in step["command"] and "并部署" not in step["suggested_action"], step
    assert ("--push" in step["command"]) == bool(_git(r.src, "remote")), step
    if _git(r.src, "remote"):
        assert "推送" in step["suggested_action"] and "部署" not in step["suggested_action"].replace("并部署", ""), step
    return sha, tree


def _finalize_close_overview(r: Range, *, remote: bool, sha: str) -> None:
    fin = f"lybra finalize --task-id {CARD} --actor {EXEC_PI} --workspace-root {r.src} --governance-root {r.gov}"
    rc, out = r.sh(f"{fin} --dry-run --json")
    assert rc == 0 and '"dry_run": true' in out and "Finalization record would be written (dry-run)" in out, out
    assert not list((r.gov / "5_tasks" / "records" / "finalizations" / CARD).glob("*.md")), "预演零写入(finalization 记录不得落盘)"
    rc, out = r.sh(f"{fin} --deploy --dry-run --json", ok=(1,))  # F310: 无部署机制 → --deploy 拒(预演零写入)
    assert "部署" in out or "deploy" in out.lower(), out
    if not remote:  # F310: 纯本地仓无远端 → --push 拒
        rc, out = r.sh(f"{fin} --push --dry-run --json", ok=(1,))
        assert "remote" in out.lower() or "远端" in out, out
        rc, out = r.sh(f"{fin} --json")
    else:
        rc, out = r.sh(f"{fin} --push --json")
    assert rc == 0 and '"dry_run": false' in out, out
    # 本地合入 main(no-ff 合并提交, 第二父 = 卡分支 tip; 分支保留不删除), README 内容已在 main 工作树; finalization 记录落盘
    assert _git(r.src, "rev-parse", "main^2") == sha and _git(r.src, "log", "--format=%s", "-n", "1", "main").startswith(f"Merge card/{CARD}: ")
    assert "一句话项目说明" in (r.src / "README.md").read_text(encoding="utf-8")
    rec = next((r.gov / "5_tasks" / "records" / "finalizations" / CARD).glob("finalization_*.md")).read_text(encoding="utf-8")
    assert len(list((r.gov / "5_tasks" / "records" / "finalizations" / CARD).glob("finalization_*.md"))) == 1, "真跑只写一份 finalization 记录"
    assert f"commit: {_git(r.src, 'rev-parse', 'main')}" in rec, rec  # 记录证据 = 合并后 main HEAD(非合并前的旧 HEAD)
    if remote:  # 带远端: no-ff 合并提交已推到 origin/main
        assert '"push_status": "pushed"' in out, out
        assert _git(r.tmp / "remotes" / "alpha-src.git", "rev-parse", "main") == _git(r.src, "rev-parse", "main")
    else:  # 纯本地: 零推送(F310 push 不适用, 不因「没推」降级)
        assert '"push_status": "not_applicable"' in out, out
    assert '"deploy_status": "not_applicable"' in out, out  # 无部署机制: 零隐式部署
    # 正式结案(`next` 派生命令): 先 dry-run(零写入: 卡仍在 claimed, 无 closure 记录)再 confirm → closure 记录存在 → 卡入 completed;
    # 再 close = ALREADY_CLOSED 幂等; 再 next = 幂等
    step = _next(r, CARD)
    assert step["command"].startswith(f"lybra queue close --task-id {CARD}") and "需 close" in step["notes"], step
    close_cmd = step["command"]  # 派生即 confirm 形(--confirm 经门两阶段, 不看 --dry-run); 预演 = 去 --confirm 走本地 writer --dry-run
    assert " --confirm " in close_cmd, close_cmd
    rc, out = r.sh(close_cmd.replace(" --confirm ", " --dry-run "), cwd=r.gov, env=r.driver_env())
    assert rc == 0 and "dry" in out.lower(), out
    assert (r.gov / "5_tasks" / "queue" / "claimed" / f"{CARD.lower()}.md").is_file()
    assert not list((r.gov / "5_tasks" / "records" / "closures" / CARD).glob("close_*.md")), "close 预演零写入"
    rc, out = r.sh(close_cmd, cwd=r.gov, env=r.driver_env())
    assert rc == 0 and "queue close completed" in out, out
    # 再 close = 幂等 ALREADY_CLOSED(门 handler 类别; 对外 errors[].category 受 adapter_response 封闭集归一, 黑盒按消息钉):
    # BLOCK「already has a closure record」+ safety_notice「not repeatable」, confirm 形与本地预演形同答, closure 记录不追加
    for form in (close_cmd + " --json", close_cmd.replace(" --confirm ", " --dry-run ") + " --json"):
        rc, out = r.sh(form, cwd=r.gov, env=r.driver_env(), ok=(0, 1))
        assert rc != 0 and '"verdict": "BLOCK"' in out and "already has a closure record" in out, out
        assert "queue_close is not repeatable; task already closed" in out, out
    assert len(list((r.gov / "5_tasks" / "records" / "closures" / CARD).glob("close_*.md"))) == 1
    assert list((r.gov / "5_tasks" / "records" / "closures" / CARD).glob("close_*.md")), "closure 记录缺失"
    assert (r.gov / "5_tasks" / "queue" / "completed" / f"{CARD.lower()}.md").is_file()
    for d in ("pending", "claimed", "blocked"):  # 首卡与其审计卡都已结案(队列只有 blocked/claimed/completed/pending 四态)
        assert not list((r.gov / "5_tasks" / "queue" / d).glob("*.md")), d
    assert (r.gov / "5_tasks" / "queue" / "completed" / f"{AUDIT_CARD.lower()}.md").is_file()
    # 再 next = N6 落账(已结案但治理未落账 → 治理仓 task 范围精确提交; 纯本地 = 本地提交即记录, 带远端 = 推 origin)→ 再 next = 已落账无待办(幂等)
    step, rc, out = _run_derived(r, CARD)
    assert step["verb"] == "lybra_governance_commit" and step["current_state"] == "completed" and "N6 落账" in step["notes"], step
    assert "Verdict: PASS" in out and "Committed: " in out and "✓ task_cards/ALPHA-LOCAL-001/" in out, out
    if remote:
        assert "✓ Pushed to remote" in out and "N6 收账完成,治理记录已同步" in out, out
    else:
        assert "PUSH NOT APPLICABLE: no remote 'origin'" in out and "N6 收账完成(本地治理仓未配 origin: push 不适用, 本地提交即记录)" in out, out
    step = _next(r, CARD)
    assert step["notes"] == "N6: 任务已结案" and step["suggested_action"] == "无(任务已结束)" and step["command"].startswith("#"), step
    # 结案落账: 治理仓队列 / 记录 / 卡目录干净(门侧 N6 收账); 带远端 = 已推 origin
    assert _git(r.hroot, "status", "--porcelain", "-uall", "--", f"{PROJECT}/5_tasks") == ""
    assert _git(r.hroot, "log", "--format=%s", "-n", "1") == f"chore(governance): N6 收账 {CARD}"
    # F308 旧稿留档(--replace 修订产生)属本卡范围 → 随 N6 入库(件② 实撞: 原不在 task scope, 结案后永远未跟踪)
    hist = _git(r.hroot, "ls-files", "--", f"{PROJECT}/5_tasks/draft_history/{CARD.lower()}")
    assert hist.endswith(".md"), hist
    if remote:
        assert _git(r.hroot, "rev-parse", "HEAD") == _git(r.tmp / "remotes" / "governance.git", "rev-parse", "main")
    # overview: 项目可见 + 工位入口可见
    rc, out = r.sh(f"lybra --workspace-root {r.gov} overview --view projects --json")
    assert PROJECT in out, out
    rc, out = r.sh(f"lybra --workspace-root {r.gov} overview --view agent-entry --json")
    entry = _json_blob(out)
    assert entry["ok"] is True and entry["data"]["role"] == "lybra-advisor" and entry["data"]["skill_exists"] is True, entry
    # 官方停门 → 无残留
    rc, out = r.sh(f"lybra serve --workspace-root {r.gov} stop")
    time.sleep(0.5)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", r.mcp_port), timeout=0.5)
    rc, out = r.sh(f"lybra serve --workspace-root {r.gov} status")
    assert "supervisor pid" not in out, out  # 门进程已不在
    fixture_procs.reap(r.gate, grace=20)
    r.gate = None


def test_scenario_a_pure_local_new_project_first_card_full_loop(rng: Range):
    _init_repos(rng, remote=False)
    assert _git(rng.src, "remote") == ""  # 纯本地: 无远端
    _onboard(rng, remote=False)
    sha, _tree = _first_card_to_verdict(rng)
    _finalize_close_overview(rng, remote=False, sha=sha)


def test_scenario_b_with_bare_remote_origin_new_project_first_card_full_loop(rng: Range):
    _init_repos(rng, remote=True)
    assert _git(rng.src, "remote") == "origin"
    _onboard(rng, remote=True)
    sha, _tree = _first_card_to_verdict(rng)
    _finalize_close_overview(rng, remote=True, sha=sha)
