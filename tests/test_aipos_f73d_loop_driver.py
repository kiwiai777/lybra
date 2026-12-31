"""AIPOS-F73D — `lybra loop` 顾问侧驱动器夹具(靶场分根: tmp 治理根, schema 从产品根读)。

覆盖(对应卡面验收 ①–⑦ + 前置一/二/三):
①  靶场全生命周期: claimed 卡 → 夹具在 loop 等待时落 RETURN.md → return → 派审 → (夹具落审计报告含 verdict)
   → 裁决 → finalize → close → exit 0, 记录链完整(门侧效果由夹具 gate double 落记录; 推导核/哨兵/解析夹具全真)
②  门拒 exit 2 透传拒因原文
③  等待超时 exit 3(输出等的是哪份产物); --max-steps 用尽 exit 3
④  无信封 exit 5 带 `lybra envelope mint` 申领出口; 不可推导 exit 4 带 missing_records; 派生命令解析失败 exit 4 禁执行
⑤  退出码/参数默认/允许动词集合声明在 verbs.schema lybra_loop 一处, 代码只读
⑥  grep: 无 sleep 自旋 / 无第二推导核 / 无 board_adapter 直调 / token 零出现
前置一① finalize merge+push 成功即落 finalization 记录(deploy_status=deploy_failed), 声明在 transitions N5.record.deploy_status
前置一② 推导核派生 finalize 命令带 --actor, --workspace-root=产品仓根, --governance-root=治理根; 模板 argparse 夹具
前置二  `queue claim --confirm` 经 CLI 入口真正走到该分支: 无 ImportError; AIPOS-F78 前置零① 起 token=驱动方(roles.schema driver), actor=卡实例
前置三  worktree 落点 = 产品仓根/.worktrees/<ID>(config.schema 声明), 不在治理根下
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli import loop_driver  # noqa: E402
from tools.aipos_cli.loop_driver import (  # noqa: E402
    check_command_parses,
    exit_code_for,
    load_loop_contract,
    run_loop,
)
from tools.aipos_cli.next_resolver import (  # noqa: E402
    _build_finalize_command,
    _ensure_worktree,
    derive_next_step,
)
from tools.aipos_cli.record_writer import CLOSURE_ID_PREFIX, build_return_skeleton_markdown  # noqa: E402

TASK = "AIPOS-F73DT"
AUDIT = f"{TASK}R"
EXEC = "exec.lybra.test"
AUDITOR = "audit.lybra.test"
DRIVER = "advisor.lybra.test"
POLICY = "pol_lybra_loop_t"


# ---------------------------------------------------------------------------
# 靶场
# ---------------------------------------------------------------------------

def _ts() -> str:
    return time.strftime("%Y%m%d_%H%M%S", time.gmtime())


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _fm(meta: dict, body: str = "") -> str:
    lines = ["---"]
    for k, v in meta.items():
        if isinstance(v, list):
            lines.append(f"{k}: {json.dumps(v)}")
        elif isinstance(v, bool):
            lines.append(f"{k}: {'true' if v else 'false'}")
        else:
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


@pytest.fixture
def gov(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """tmp 治理根(队列/记录/task_cards/policies), 产品仓根声明在 project.json(前置一②/三)。"""
    monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
    monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
    root = tmp_path / "gov"
    for sub in ("pending", "claimed", "completed", "blocked"):
        (root / "5_tasks" / "queue" / sub).mkdir(parents=True)
    for sub in ("claims", "returns", "audit_dispatches", "audit_verdicts", "finalizations", "closures", "events"):
        (root / "5_tasks" / "records" / sub).mkdir(parents=True)
    (root / "5_tasks" / "policies").mkdir()
    (root / "task_cards").mkdir()
    code_repo = tmp_path / "product"
    code_repo.mkdir()
    # AIPOS-F178 item 3: the loop now verifies (and auto-repairs) a claimed card's worktree before waiting,
    # so the declared product repo must be a real git repo with a main branch (previously a bare placeholder dir)
    for argv in (["init", "-q", "-b", "main"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", *argv], cwd=code_repo, check=True, capture_output=True)
    _write(root / "project.json", json.dumps({"project": "lybra", "code_repo": str(code_repo), "config_version": 1}))
    # AIPOS-F78 前置零②: 驱动方身份读工位声明(.lybra/role instance), 禁回退占位 advisor
    _write(root / ".lybra" / "role", json.dumps({"role": "advisor", "instance": DRIVER}))
    return root


def _card(gov: Path, task_id: str, queue: str, *, assigned: str, task_mode: str = "code", extra: dict | None = None) -> Path:
    meta = {"task_id": task_id, "title": f"{task_id} test", "project": "lybra", "task_mode": task_mode,
            "assigned_to": assigned, "agent_instance": assigned, "status": queue, "audit": "required",
            "audit_by": AUDITOR}
    meta.update(extra or {})
    path = gov / "5_tasks" / "queue" / queue / f"{task_id.lower()}.md"
    _write(path, _fm(meta, f"# {task_id}\n"))
    return path


def _claim_record(gov: Path, task_id: str, agent: str) -> None:
    _write(gov / "5_tasks" / "records" / "claims" / task_id / f"claim_{task_id}_{_ts()}_{agent}.md",
           _fm({"record_type": "claim_record", "event_type": "claim", "claim_id": f"claim_{task_id}_x", "task_id": task_id,
                "agent_instance": agent, "actor": agent, "owner_policy_ref": POLICY, "claimed_at": "2026-09-16T00:00:00Z"}))


def _policy(gov: Path, *, agent_or_role: str = DRIVER, expires: str = "2999-01-01T00:00:00Z", task_mode: str = "code") -> None:
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    _write(gov / "5_tasks" / "policies" / f"{POLICY}.md", build_autonomy_policy_markdown(
        policy_id=POLICY, agent_or_role=agent_or_role, active_from="2026-01-01T00:00:00Z", expires_at=expires,
        max_tasks=20, owner_approval_ref="test-envelope", task_selector_task_mode=task_mode))


def _substantive_return(task_id: str) -> str:
    # AIPOS-F78 件③: Return 必填 frontmatter(commit_sha/tree_hash/branch/model, 声明 transitions artifact_ingest.return);
    # 靶场 GateDouble 替代执行体, 不做 tip 核对(核对在 artifact_ingest 夹具 F78 中覆盖)
    fm = f"---\ncommit_sha: {'a' * 40}\ntree_hash: {'b' * 40}\nbranch: card/{task_id}\nmodel: fixture-model\n---\n"
    return fm + f"# RETURN — {task_id}\n\n## 一句话结论\n完成。\n\n## 改动清单\n- x\n"


def init_governance_repo(repo: Path, *, remote: Path | None = None) -> Path:
    """AIPOS-F94: 靶场治理仓——repo = 仓根(git init -b main), 临时远端裸仓为 origin, 盘上现有文件作基线提交并推送。
    返回裸仓路径。结案后 loop 先 N6 落账(已提交且已推送才 exit 0), 走到结案的 loop 夹具共用本函数(F73D/F73E/F78B/F78C/F90/F94)。"""
    def _git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=str(cwd), check=True,
                              capture_output=True, text=True).stdout.strip()

    remote = remote or repo.parent / f"{repo.name}-remote.git"
    remote.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main"], cwd=str(remote), check=True)
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", str(remote))
    if not any(p for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts):
        (repo / "README.md").write_text("# governance repo (fixture)\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@lybra.local", "commit", "-q", "-m", "fixture baseline")
    _git(repo, "push", "-q", "-u", "origin", "main")
    return remote


class GateDouble:
    """门侧效果替身: 只按推导核派生的动作落记录(与 transitions 声明同形), 不含任何推导/判断。"""

    def __init__(self, gov: Path, *, reject: dict | None = None):
        self.gov = gov
        self.calls: list[tuple[str, str]] = []
        self.reject = reject or {}

    def __call__(self, derivation: dict, workspace_root: Path, connection_json=None) -> dict:
        from tools.aipos_cli.next_resolver import _action_type_for_command

        cmd = derivation["command"]  # AIPOS-F90 件②: return/verdict 步为产物入口命令(--kind 映射动作)
        action = _action_type_for_command(cmd)
        card = derivation["task_id"]
        self.calls.append((action, card))
        if action in self.reject:
            return {"ok": False, "action_type": action, "message": f"{action} 失败: 1", "command": cmd, "exit_code": 1,
                    "output": self.reject[action]}
        rec = self.gov / "5_tasks" / "records"
        q = self.gov / "5_tasks" / "queue"
        if action == "return":
            _write(rec / "returns" / card / f"return_{card}_{_ts()}_{EXEC}.md",
                   _fm({"record_type": "return", "event_type": "return", "return_id": f"return_{card}_x", "task_id": card,
                        "agent_instance": EXEC, "returned_at": "2026-09-16T01:00:00Z", "return_status": "returned"}))
        elif action == "dispatch":
            audit = f"{card}R"
            _write(rec / "audit_dispatches" / audit / f"dispatch_{audit}_{_ts()}_owner-dispatch.md",
                   _fm({"record_type": "audit_dispatch", "dispatch_id": f"dispatch_{audit}_x", "reviewed_task_id": card,
                        "audit_task_id": audit, "dispatched_at": "2026-09-16T02:00:00Z"}))
            _card(self.gov, audit, "pending", assigned=AUDITOR, task_mode="audit", extra={"reviewed_task_id": card})
        elif action == "claim":
            src = q / "pending" / f"{card.lower()}.md"
            dst = q / "claimed" / f"{card.lower()}.md"
            dst.write_text(src.read_text(encoding="utf-8").replace("status: pending", "status: claimed"), encoding="utf-8")
            src.unlink()
            _claim_record(self.gov, card, AUDITOR)
            _write(self.gov / "task_cards" / card / "RETURN.md", build_return_skeleton_markdown(card))  # N1 骨架
        elif action == "verdict":
            reviewed = card[:-1]
            _write(rec / "audit_verdicts" / reviewed / f"verdict_{reviewed}_{_ts()}_{AUDITOR}.md",
                   _fm({"record_type": "audit_verdict_record", "verdict_id": f"verdict_{reviewed}_x", "verdict": "PASS",
                        "reviewed_task_id": reviewed, "auditor_instance": AUDITOR, "verdict_at": "2026-09-16T03:00:00Z"}))
            src = q / "claimed" / f"{card.lower()}.md"
            (q / "completed" / f"{card.lower()}.md").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            src.unlink()
        elif action == "finalize":
            _write(rec / "finalizations" / card / f"finalization_{_ts()}.md",
                   _fm({"record_type": "finalization_record", "task_id": card, "commit": "a" * 40, "commit_hash": "a" * 40,
                        "finalized_at": "2026-09-16T04:00:00Z", "deploy_status": "deployed"}))
        elif action == "close":
            # AIPOS-F73E: 文件名前缀与真门同源(record_writer.CLOSURE_ID_PREFIX = close_*), actor=认领实例, submitted_by=驱动方
            _write(rec / "closures" / card / f"{CLOSURE_ID_PREFIX}_{card}_{_ts()}_exec.md",
                   _fm({"record_type": "closure", "task_id": card, "actor": EXEC, "submitted_by": DRIVER, "closed_at": "2026-09-16T05:00:00Z"}))
            src = q / "claimed" / f"{card.lower()}.md"
            (q / "completed" / f"{card.lower()}.md").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            src.unlink()
        elif action == "governance_commit":
            # AIPOS-F94 件①: N6 落账步不是门动作——交产品执行体(真 governance-commit, 本进程 CLI 入口)落到靶场治理仓
            from tools.aipos_cli.next_resolver import execute_derived_action

            return execute_derived_action(derivation, workspace_root, connection_json)
        else:
            raise AssertionError(f"unexpected action {action}: {cmd}")
        return {"ok": True, "action_type": action, "message": f"{action} 成功", "command": cmd, "exit_code": 0, "output": "ok"}


# ---------------------------------------------------------------------------
# ⑤ 声明一处
# ---------------------------------------------------------------------------

def test_f73d_item2_exit_codes_declared_in_verbs_schema_single_place():
    verbs = json.loads((REPO_ROOT / "schema" / "verbs.schema.json").read_text(encoding="utf-8"))["verbs"]
    loop = verbs["lybra_loop"]
    assert loop["cli_command"] == "lybra loop"
    codes = {k: v["code"] for k, v in loop["exit_codes"].items()}
    assert codes == {"completed": 0, "gate_rejected": 2, "wait_timeout": 3, "not_derivable": 4, "no_envelope": 5,
                     "deploy_changed": 6, "already_running": 7, "stop_requested": 8,
                     "milestone_stopped": 9}  # AIPOS-F352: 里程碑停下; AIPOS-F152 件①: 部署已更新; AIPOS-F171B 件①: 同卡已有 loop 在跑; AIPOS-F231 件②: 停线收口(只追加)
    props = loop["parameters"]["properties"]
    assert props["max_steps"]["default"] == 20
    assert props["max_wait"]["default"] == 1800
    # AIPOS-F94: N6 落账步独立授权; AIPOS-F252 件②: block = 交回 outcome=blocked 的 block 转移
    assert set(loop["envelope"]["allowed_verbs"]) == {"claim", "return", "dispatch", "verdict", "finalize", "close", "governance_commit", "block",
                                                     "auto_check", "spot_check",  # AIPOS-F336: 低档改动的自动检查与合入后抽签
                                                     "conclude",  # AIPOS-F351: 低风险非代码卡自动结案
                                                     "deploy"}  # AIPOS-F352: 卡面声明的测试环境部署
    contract = load_loop_contract()
    assert {k: exit_code_for(contract, k) for k in codes} == codes
    # 代码里不写死退出码: loop_driver 只经 exit_code_for 取码
    src = (REPO_ROOT / "tools" / "aipos_cli" / "loop_driver.py").read_text(encoding="utf-8")
    assert re.search(r"exit_code\s*=\s*[2345]\b", src) is None
    assert 'sys.exit(' not in src


def test_f73d_item2_cli_loop_parses_and_defaults_come_from_schema():
    from tools.aipos_cli.aipos_cli import build_parser

    args = build_parser().parse_args(["loop", "--task-id", TASK])
    assert args.command == "loop" and args.task_id == TASK
    assert args.max_steps is None and args.max_wait is None and args.interval is None  # 缺省读声明, argparse 不写死


# ---------------------------------------------------------------------------
# ⑥ grep 红线
# ---------------------------------------------------------------------------

def test_f73d_item6_grep_no_sleep_spin_no_second_core_no_token():
    src = (REPO_ROOT / "tools" / "aipos_cli" / "loop_driver.py").read_text(encoding="utf-8")
    assert "time.sleep" not in src and "sleep(" not in src, "等待一律经 agent watch, 禁 sleep 自旋"
    assert "import time" not in src
    assert "def derive_next_step" not in src and "def scan_project" not in src, "禁第二推导核"
    assert "from tools.aipos_cli.next_resolver import" in src
    assert "run_fs_watch" in src and "def snapshot" not in src and "def check_expect_patterns" not in src, "禁第二哨兵"
    assert "tools.aipos_cli.board_adapter" not in src and "tools.aipos_cli.queue_mutation" not in src, "禁直调 board_adapter/queue_mutation"
    assert "load_owner_token" not in src and "get_token_for_role" not in src and "Bearer" not in src, "token 零出现"
    assert "except Exception" not in src


# ---------------------------------------------------------------------------
# ④ 无信封 exit 5
# ---------------------------------------------------------------------------

def test_f73d_item3_no_envelope_exit5_with_mint_hint(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    out = io.StringIO()
    res = run_loop(TASK, gov, actor=DRIVER, out=out, execute=GateDouble(gov), interval=0.01, max_wait=0.05)
    assert res.exit_code == 5 and res.outcome == "no_envelope"
    assert "lybra envelope mint" in res.suggested_action
    assert f"--agent-or-role {DRIVER}" in res.suggested_action and "--task-mode code" in res.suggested_action
    assert "5_tasks/policies/ 下没有任何信封" in res.message
    assert "exit 5" in out.getvalue()


def test_f73d_item3_expired_envelope_exit5_names_reason(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    _policy(gov, expires="2026-01-02T00:00:00Z")
    res = run_loop(TASK, gov, actor=DRIVER, out=io.StringIO(), execute=GateDouble(gov), interval=0.01, max_wait=0.05)
    assert res.exit_code == 5
    assert f"{POLICY}: policy has expired" in res.message


def test_f73d_item3_cli_entry_returns_declared_exit5(gov: Path, capsys):
    from tools.aipos_cli.aipos_cli import main

    _card(gov, TASK, "claimed", assigned=EXEC)
    rc = main(["loop", "--task-id", TASK, "--workspace-root", str(gov), "--actor", DRIVER, "--json"])
    assert rc == 5
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "no_envelope" and payload["exit_code"] == 5
    assert "lybra envelope mint" in payload["suggested_action"]


# ---------------------------------------------------------------------------
# ① 靶场全生命周期 exit 0
# ---------------------------------------------------------------------------

def test_f73d_item1_full_lifecycle_claimed_to_completed(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    _policy(gov)
    # N1 骨架: claim 时门建的 RETURN.md 不算交回(推导核判 await)
    _write(gov / "task_cards" / TASK / "RETURN.md", build_return_skeleton_markdown(TASK))
    init_governance_repo(gov)  # AIPOS-F94: 结案后 N6 落账须有治理仓与上游
    gate = GateDouble(gov)
    out = io.StringIO()

    def agents() -> None:
        # 执行体: loop 等待期间落实质 RETURN.md
        time.sleep(0.15)
        _write(gov / "task_cards" / TASK / "RETURN.md", _substantive_return(TASK))
        # 审计体: 等审计卡被 loop 认领(骨架出现)后落 audit_report.md(N4 候选②, RETURN.md 仍是骨架)
        deadline = time.time() + 5
        while time.time() < deadline and not (gov / "task_cards" / AUDIT / "RETURN.md").exists():
            time.sleep(0.02)
        time.sleep(0.15)
        _write(gov / "task_cards" / AUDIT / "audit_report.md",
               _fm({"task_id": AUDIT, "reviewed_task_id": TASK, "verdict": "PASS", "commit_sha": "a" * 40,  # AIPOS-F89 件③c 完成判据
                    "actor": AUDITOR, "agent_instance": AUDITOR},
                   "# audit\n\n## 一句话结论\nPASS\n"))

    t = threading.Thread(target=agents, daemon=True)
    t.start()
    res = run_loop(TASK, gov, actor=DRIVER, out=out, execute=gate, interval=0.03, max_wait=8, max_steps=20)
    t.join(timeout=10)
    text = out.getvalue()
    assert res.exit_code == 0, text
    assert res.outcome == "completed" and res.envelope == POLICY
    # 步序: 等执行体 → return → dispatch → claim 审计卡 → 等审计体 → verdict → finalize → close → N6 落账(AIPOS-F94) → done
    assert [c[0] for c in gate.calls] == ["return", "dispatch", "claim", "verdict", "finalize", "close", "governance_commit"], gate.calls
    kinds = [(s.kind, s.action_type or s.card) for s in res.steps]
    assert kinds[0] == ("wait", TASK) and kinds[-1] == ("done", "done") or kinds[-1][0] == "done"
    assert [s.kind for s in res.steps].count("wait") == 2
    # 记录链完整
    rec = gov / "5_tasks" / "records"
    for sub, card in (("returns", TASK), ("audit_dispatches", AUDIT), ("audit_verdicts", TASK), ("finalizations", TASK), ("closures", TASK)):
        assert list((rec / sub / card).glob("*.md")), f"missing record {sub}/{card}"
    assert (gov / "5_tasks" / "queue" / "completed" / f"{TASK.lower()}.md").is_file()
    assert (gov / "5_tasks" / "queue" / "completed" / f"{AUDIT.lower()}.md").is_file()
    # 派生命令原文: finalize 带 --actor 与两根; token 零出现
    fin = [s for s in res.steps if s.action_type == "finalize"][0]
    assert f"--actor {EXEC}" in fin.command  # AIPOS-F73E 件①(改写 F78 前置零②): actor=该卡 claim 记录的执行实例, token 归驱动方
    assert f"--workspace-root {json.loads((gov / 'project.json').read_text())['code_repo']}" in fin.command
    assert f"--governance-root {gov}" in fin.command
    assert "token" not in text.lower().replace("token 永不上屏", "")
    # 治理根下没有被建成工作树
    assert not (gov / "card").exists() and not (gov / ".worktrees").exists()


# ---------------------------------------------------------------------------
# ② 门拒 exit 2
# ---------------------------------------------------------------------------

def test_f73d_item2_gate_rejection_exit2_passes_reason_through(gov: Path, monkeypatch):
    from tools.aipos_cli import artifact_ingest

    # AIPOS-F333: 本例的拒因是信封(门侧), 与产物无关 = 产物入口须判合格(夹具无真分支, 原样会判 INGEST_BRANCH_MISSING 而走同会话补齐)
    monkeypatch.setattr(artifact_ingest, "validate_task_artifact", lambda *a, **k: {"ok": True, "kind": "return", "category": "OK"})
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    _policy(gov)
    _write(gov / "task_cards" / TASK / "RETURN.md", _substantive_return(TASK))
    reason = "ENVELOPE_SELECTOR_TASK_ID_MISMATCH: 任务 ID 不在信封的 task_selector.task_ids 列表中"
    gate = GateDouble(gov, reject={"return": reason})
    out = io.StringIO()
    res = run_loop(TASK, gov, actor=DRIVER, out=out, execute=gate, interval=0.01, max_wait=0.5, max_steps=5)
    assert res.exit_code == 2 and res.outcome == "gate_rejected"
    assert reason in res.message and reason in out.getvalue()
    assert gate.calls == [("return", TASK)], "门拒不重试"


# ---------------------------------------------------------------------------
# ③ 等待超时 exit 3
# ---------------------------------------------------------------------------

def test_f73d_item2_wait_timeout_exit3_names_artifact(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    _policy(gov)
    _write(gov / "task_cards" / TASK / "RETURN.md", build_return_skeleton_markdown(TASK))  # 骨架 ≠ 产物
    out = io.StringIO()
    t0 = time.monotonic()
    res = run_loop(TASK, gov, actor=DRIVER, out=out, execute=GateDouble(gov), interval=0.02, max_wait=0.2, max_steps=5)
    assert res.exit_code == 3 and res.outcome == "wait_timeout"
    assert f"task_cards/{TASK}/RETURN.md" in res.message
    assert time.monotonic() - t0 < 5
    assert res.steps[-1].kind == "wait" and res.steps[-1].ok is False


def test_f73d_item2_max_steps_exhausted_exit3(gov: Path, monkeypatch: pytest.MonkeyPatch):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    _policy(gov)
    _write(gov / "task_cards" / TASK / "RETURN.md", _substantive_return(TASK))

    def noop_execute(derivation, workspace_root, connection_json=None):  # 门"成功"但记录不落 → 推导原地踏步
        return {"ok": True, "action_type": "return", "message": "ok", "command": derivation["command"], "exit_code": 0, "output": ""}

    res = run_loop(TASK, gov, actor=DRIVER, out=io.StringIO(), execute=noop_execute, interval=0.01, max_wait=0.1, max_steps=3)
    assert res.exit_code == 3 and "--max-steps 3 用尽" in res.message
    assert len(res.steps) == 3


# ---------------------------------------------------------------------------
# ④ 不可推导 / 解析失败 exit 4
# ---------------------------------------------------------------------------

def test_f73d_item2_not_derivable_exit4_with_missing_records(gov: Path):
    _card(gov, TASK, "blocked", assigned=EXEC)
    _policy(gov)
    res = run_loop(TASK, gov, actor=DRIVER, out=io.StringIO(), execute=GateDouble(gov), interval=0.01, max_wait=0.1)
    assert res.exit_code == 4 and res.outcome == "not_derivable"
    assert res.missing_records and "blocked" in res.message


def test_f73d_pre1_item3_unparseable_derived_command_exit4_never_executed(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _policy(gov)
    executed: list[str] = []

    def bad_derive(task_id: str, root: Path) -> dict:
        return {"task_id": task_id, "derivable": True, "current_node": "audit_verdict", "current_state": "claimed",
                "triggered_by": "advisor", "command": f"lybra finalize --task-id {task_id} --push --deploy",  # 缺 --actor
                "verb": "lybra_finalize", "missing_records": [], "suggested_action": "", "notes": ""}

    def spy(derivation, root, conn=None):
        executed.append(derivation["command"])
        return {"ok": True}

    res = run_loop(TASK, gov, actor=DRIVER, out=io.StringIO(), derive=bad_derive, execute=spy, interval=0.01, max_wait=0.1)
    assert res.exit_code == 4 and "解析失败" in res.message and "--actor" in res.message
    assert executed == []


def test_f73d_pre1_item3_check_command_parses_uses_aipos_cli_argparse():
    ok, err = check_command_parses("lybra queue close --task-id X --actor a --closure-evidence '{\"verdict_ref\": \"v\"}'")
    assert ok and err == ""
    # AIPOS-F78B 件③ 起 `queue close` 声明了 --confirm(经门一阶段); 未声明参数改用 --no-such-flag 当夹具
    ok, err = check_command_parses("lybra queue close --task-id X --actor a --closure-evidence '{}' --no-such-flag")
    assert not ok and "unrecognized arguments: --no-such-flag" in err
    ok, err = check_command_parses("git push")
    assert not ok and "lybra" in err


# ---------------------------------------------------------------------------
# 前置一② finalize 模板 + parser 夹具
# ---------------------------------------------------------------------------

def test_f73d_pre1_item2_finalize_template_parses_with_actor_and_two_roots(tmp_path: Path):
    # AIPOS-F310 件②: --push / --deploy 只按单源发布授权 finalize_publish_policy 派生; 目录不存在(读不出远端 / 无部署机制)= fail-closed 不带旗标
    cmd = _build_finalize_command(task_id=TASK, actor=DRIVER, code_repo_root=tmp_path / "product", governance_root=tmp_path / "gov")
    ok, err = check_command_parses(cmd)
    assert ok, err
    from tools.aipos_cli.aipos_cli import build_parser
    import shlex

    args = build_parser().parse_args(shlex.split(cmd)[1:])
    assert args.actor == DRIVER and not args.push and not args.deploy, cmd
    assert args.workspace_root == str(tmp_path / "product") and args.governance_root == str(tmp_path / "gov")
    # 已授权仓(有 origin 远端 + 有部署机制)= 派生 --push --deploy(命令仍可解析)
    product, origin = tmp_path / "product", tmp_path / "origin.git"
    product.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    for argv in (["init", "-q", "-b", "main"], ["config", "user.name", "range"], ["config", "user.email", "range@range.local"]):
        subprocess.run(["git", *argv], cwd=product, check=True, capture_output=True)
    (product / "tools").mkdir()
    (product / "tools" / "lybra-deploy").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (product / "tools" / "lybra-deploy").chmod(0o755)
    for argv in (["add", "-A"], ["commit", "-q", "-m", "init"], ["remote", "add", "origin", str(origin)], ["push", "-q", "-u", "origin", "main"]):
        subprocess.run(["git", *argv], cwd=product, check=True, capture_output=True)
    (tmp_path / "gov").mkdir()
    cmd_auth = _build_finalize_command(task_id=TASK, actor=DRIVER, code_repo_root=product, governance_root=tmp_path / "gov")
    args_auth = build_parser().parse_args(shlex.split(cmd_auth)[1:])
    assert args_auth.push and args_auth.deploy and args_auth.actor == DRIVER, cmd_auth


def test_f73d_pre1_item2_derived_finalize_uses_project_json_code_repo(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    rec = gov / "5_tasks" / "records"
    _write(rec / "returns" / TASK / f"return_{TASK}_x_{EXEC}.md", _fm({"record_type": "return", "task_id": TASK, "return_id": "r"}))
    _write(rec / "audit_dispatches" / AUDIT / "dispatch_x.md", _fm({"record_type": "audit_dispatch", "dispatch_id": "d", "reviewed_task_id": TASK}))
    _write(rec / "audit_verdicts" / TASK / "verdict_x.md", _fm({"record_type": "audit_verdict_record", "verdict_id": "verdict_x", "verdict": "PASS", "verdict_at": "2026-09-16T03:00:00Z"}))
    d = derive_next_step(TASK, gov)
    assert d["derivable"] and d["verb"] == "lybra_finalize"
    code_repo = json.loads((gov / "project.json").read_text())["code_repo"]
    assert f"--workspace-root {code_repo}" in d["command"] and f"--governance-root {gov}" in d["command"]
    assert f"--actor {EXEC}" in d["command"] and f"--actor {DRIVER}" not in d["command"]  # AIPOS-F73E 件①: actor=claim 记录实例, 驱动方只持 token
    assert str(gov) not in d["command"].split("--workspace-root")[1].split()[0], "治理根不得当产品仓"


# ---------------------------------------------------------------------------
# 前置一① finalization 记录: merge+push 成功即落, 部署失败带 deploy_status
# ---------------------------------------------------------------------------

def test_f73d_pre1_item1_finalization_record_written_when_deploy_fails_after_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import MagicMock

    from tools.aipos_cli import finalize as fz

    gov = tmp_path / "gov"
    product = tmp_path / "product"
    gov.mkdir()
    (gov / "5_tasks" / "queue" / "pending").mkdir(parents=True)  # AIPOS-F109 件④: 夹具自建治理根队列(原缺队列 → 工作区解析退到真实 ~/.lybra 的真实治理根读卡; run-all 隔离 HOME 下即暴露)
    product.mkdir()
    # AIPOS-F92 件③: 部署只对有部署机制的产品仓适用(deploy_gate.deploy_mechanism_present); 本用例测部署失败路径, 故给产品仓部署脚本位
    (product / "tools").mkdir()
    (product / "tools" / "lybra-deploy").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    sha = "b" * 40
    monkeypatch.setattr(fz, "_report_frontmatter_verdict_for_display", lambda *a, **k: {"report_path": None, "report_verdict": None})
    monkeypatch.setattr(fz, "_load_branch_integration", lambda: {"branch_pattern": "card/{task_id}", "base_branch": "main"})
    monkeypatch.setattr(fz, "_git_rev_parse_head", lambda root: sha)
    monkeypatch.setattr(fz, "_git_branch_exists", lambda root, b: False)
    monkeypatch.setattr(fz, "check_task_can_finalize", lambda *a, **k: {"can_finalize": True, "reason": "ok", "verdict_id": "verdict_x", "verdict": "PASS"})
    monkeypatch.setattr(fz, "check_stage_archive_gate", lambda *a, **k: {"passed": True, "message": "ok"})
    monkeypatch.setattr(fz, "_check_deployment_integrity", lambda *a, **k: {"integrity_ok": True, "message": "ok"})
    monkeypatch.setattr(fz, "_ensure_on_main_branch", lambda *a, **k: None)
    monkeypatch.setattr(fz, "_acquire_repo_merge_lock", lambda *a, **k: None)  # AIPOS-F135 件①: 仓级合入锁(本用例 git 全替身, 锁另有夹具)
    monkeypatch.setattr("tools.aipos_cli.deploy_gate.check_deployment_branch", lambda *a, **k: {"on_required_branch": True, "message": "main"})
    monkeypatch.setattr(fz, "_integrate_card_branch", lambda **k: {"blocked": False, "action": "merged", "message": "merged"})
    monkeypatch.setattr(fz, "_git_status_clean", lambda root: True)
    monkeypatch.setattr(fz, "_git_local_origin_synced", lambda root: False)  # 有待 push
    monkeypatch.setattr(fz, "_read_deploy_current", lambda root: {"current_commit": None, "provenance": None, "authorization_ref": None})
    pushed = []

    def fake_run(cmd, **kw):
        # AIPOS-F310 件②: 发布授权 finalize_publish_policy 以真实 `git remote` 判推送是否授权(本用例 git 全替身, 这里如实回答「有 origin」)
        if list(cmd[:2]) == ["git", "remote"]:
            return MagicMock(returncode=0, stdout="origin\n", stderr="")
        pushed.append(cmd)
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(fz.subprocess, "run", fake_run)
    monkeypatch.setattr("tools.aipos_cli.deploy_gate.invoke_lybra_deploy",
                        lambda *a, **k: {"success": False, "stdout": "", "stderr": "F70 coverage check refused", "returncode": 1})

    result = fz.finalize_task(TASK, DRIVER, product, governance_root=gov, push=True, deploy=True)
    assert result["verdict"] == "FAIL" and result["pushed"] is True and result["deployed"] is False
    assert ["git", "push"] in pushed
    records = list((gov / "5_tasks" / "records" / "finalizations" / TASK).glob("finalization_*.md"))
    assert len(records) == 1, result["operations"]
    text = records[0].read_text(encoding="utf-8")
    assert "record_type: finalization_record" in text and "deploy_status: deploy_failed" in text and f"commit: {sha}" in text
    # 推导核 N5→N6: finalization 记录存在 → close(链不断)
    assert any("deploy_status=deploy_failed" in op for op in result["operations"])


def test_f73d_pre1_item1_deploy_status_declared_once_in_transitions():
    t = json.loads((REPO_ROOT / "schema" / "transitions.schema.json").read_text(encoding="utf-8"))
    decl = t["nodes"]["N5"]["record"]["deploy_status"]
    # AIPOS-F135 件③: 值域只追加(not_applicable = 项目声明本仓不部署)
    assert decl["values"] == ["deployed", "deploy_failed", "skipped", "not_attempted", "not_applicable"]
    src = (REPO_ROOT / "tools" / "aipos_cli" / "finalize.py").read_text(encoding="utf-8")
    # AIPOS-F310 件②: 原 7 = 含 FND-9「漂移即隐式自动部署」失败出口(未带 --deploy 也部署); 隐式自动部署退役后该出口删除,
    # 每条「push/merge 成功 + 显式 --deploy 后部署失败」的出口仍落记录 = 6(Case 1 / Case 3 / 显式 deploy 路径各 2)。
    assert src.count('deploy_status="deploy_failed"') == 6, "每条 push/merge 成功后的部署失败出口都落记录"


# ---------------------------------------------------------------------------
# 前置二 CLI claim 路径经 bin 入口(先红后绿: main 上同命令 ImportError)
# ---------------------------------------------------------------------------

def _claim_via_cli(gov: Path, task_id: str, conn: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT")}
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli.aipos_cli", "--workspace-root", str(gov), "queue", "claim",
         "--task-id", task_id, "--actor", EXEC, "--agent-instance", EXEC, "--confirm", "--connection-json", str(conn)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60,
    )


def _fake_connection(tmp_path: Path, roles: list[str]) -> Path:
    conn = tmp_path / "connection.json"
    conn.write_text(json.dumps({
        "mcp": {"rpc_url": "http://127.0.0.1:1/mcp"},
        "tokens": [{"role": r, "role_class": r, "token": f"fixture-not-a-secret-{r}", "scopes": []} for r in roles],
    }), encoding="utf-8")
    return conn


def test_f73d_pre2_cli_claim_confirm_reaches_branch_and_derives_class_from_registry(gov: Path, tmp_path: Path):
    # AIPOS-F78 前置零①: 账务动词一律驱动方 token(roles.schema driver.role_class=advisor), actor=卡实例。
    # 连接文件只有 auditor/executor(已无账务 scope) → 报错点名驱动方角色类, 不再按卡 assigned_to 选 token
    _card(gov, "AIPOS-TESTR", "pending", assigned=EXEC)
    conn = _fake_connection(tmp_path, ["auditor", "executor"])
    proc = _claim_via_cli(gov, "AIPOS-TESTR", conn)
    assert "ImportError" not in proc.stderr and "load_task_by_id" not in proc.stderr, proc.stderr
    assert proc.returncode == 1
    assert "No role with class 'advisor'" in proc.stderr and "驱动方" in proc.stderr, proc.stderr
    # 连接文件有驱动方 token → 过角色解析, 走到门连接(靶场无门 → 连接失败出声); actor 仍是卡实例
    _card(gov, "AIPOS-TESTX", "pending", assigned=AUDITOR)
    proc2 = _claim_via_cli(gov, "AIPOS-TESTX", _fake_connection(tmp_path, ["advisor"]))
    assert "ImportError" not in proc2.stderr
    assert "No role with class" not in proc2.stderr, proc2.stderr
    assert "gate client init failed" in proc2.stderr or "cannot load" in proc2.stderr, proc2.stderr
    assert "fixture-not-a-secret" not in proc2.stdout + proc2.stderr, "token 永不上屏"


# ---------------------------------------------------------------------------
# 前置三 worktree 落点
# ---------------------------------------------------------------------------

def test_f73d_pre3_worktree_lands_under_declared_code_repo_worktrees(gov: Path, tmp_path: Path):
    code_repo = Path(json.loads((gov / "project.json").read_text())["code_repo"])
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=code_repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], cwd=code_repo, check=True)
    res = _ensure_worktree(gov, TASK)
    assert res["ok"], res["message"]
    cfg = json.loads((REPO_ROOT / "schema" / "config.schema.json").read_text(encoding="utf-8"))
    template = cfg["configuration_sources"]["workspace_config"]["schema"]["worktree_root"]["default"]
    expected = Path(template.replace("{code_repo}", str(code_repo))) / TASK
    assert Path(res["worktree_path"]) == expected
    assert expected.is_dir() and not (gov / "card").exists()
    branches = subprocess.run(["git", "branch", "--list", f"card/{TASK}"], cwd=code_repo, capture_output=True, text=True).stdout
    assert f"card/{TASK}" in branches
    assert ".worktrees/" in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    res2 = _ensure_worktree(gov, TASK)
    assert res2["ok"] and "already exists" in res2["message"]


def test_f73d_pre3_worktree_fail_closed_without_code_repo(tmp_path: Path):
    gov = tmp_path / "gov2"
    (gov / "5_tasks" / "queue" / "pending").mkdir(parents=True)
    res = _ensure_worktree(gov, TASK)
    assert res["ok"] is False and "code_repo" in res["message"]


# ---------------------------------------------------------------------------
# 推导核就绪判据(骨架不算 / 审计报告候选读 N4 声明)
# ---------------------------------------------------------------------------

def test_f73d_return_skeleton_is_not_a_return_artifact(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _claim_record(gov, TASK, EXEC)
    _write(gov / "task_cards" / TASK / "RETURN.md", build_return_skeleton_markdown(TASK))
    d = derive_next_step(TASK, gov)
    assert d["derivable"] is False and "RETURN.md 工作产物" in d["missing_records"]
    _write(gov / "task_cards" / TASK / "RETURN.md", _substantive_return(TASK))
    d = derive_next_step(TASK, gov)
    # AIPOS-F90 件②: 驱动方见产物入口命令(--kind return); 入口内部执行的薄壳命令在 shell_command
    assert d["derivable"] and "lybra artifact ingest" in d["command"] and "--kind return" in d["command"], d["command"]
    assert "queue return" in d["shell_command"] and '--result-summary "完成"' in d["shell_command"]


def test_f73d_audit_report_candidates_from_n4_declaration(gov: Path):
    _card(gov, TASK, "claimed", assigned=EXEC)
    _card(gov, AUDIT, "claimed", assigned=AUDITOR, task_mode="audit", extra={"reviewed_task_id": TASK})
    _claim_record(gov, AUDIT, AUDITOR)
    _write(gov / "task_cards" / AUDIT / "RETURN.md", build_return_skeleton_markdown(AUDIT))
    assert derive_next_step(AUDIT, gov)["derivable"] is False
    # AIPOS-F89 件③c: 完成判据 = 声明必填(verdict/commit_sha)全填且非占位; 只填 verdict = 已交未完成 → artifact_invalid 硬停点名
    _write(gov / "task_cards" / AUDIT / "audit_report.md", _fm({"reviewed_task_id": TASK, "verdict": "PASS_WITH_NOTES", "actor": AUDITOR}, "# a\n"))
    partial = derive_next_step(AUDIT, gov)
    assert partial["derivable"] is False and partial["action"]["type"] == "artifact_invalid" and "commit_sha" in partial["missing_records"][0]
    _write(gov / "task_cards" / AUDIT / "audit_report.md",
           _fm({"reviewed_task_id": TASK, "verdict": "PASS_WITH_NOTES", "commit_sha": "c" * 40, "actor": AUDITOR}, "# a\n"))
    d = derive_next_step(AUDIT, gov)
    # AIPOS-F90 件②: 驱动方见产物入口命令(--kind verdict); 入口内部执行的薄壳命令在 shell_command
    assert d["derivable"] and "lybra artifact ingest" in d["command"] and "--kind verdict" in d["command"], d["command"]
    assert "lybra audit-verdict" in d["shell_command"] and "--verdict PASS_WITH_NOTES" in d["shell_command"]
    assert check_command_parses(d["command"])[0] and check_command_parses(d["shell_command"])[0]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
