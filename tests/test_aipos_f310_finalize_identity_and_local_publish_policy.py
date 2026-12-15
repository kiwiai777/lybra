"""AIPOS-F310 — finalize 身份校验接入有效认领身份(F308 补齐) + next/loop 与 finalize 共用单源发布授权(仅本地仓禁推禁部署)。

背景(SKI-001 真实独审 PASS 后 finalize 实撞; 通用产品缺陷, 零项目名特判):
  ① finalize._actor_is_claimer 只读卡面 claimed_by, 漏接 F308 claim_identity.effective_claim_identity → 已正式补正认领身份的卡在 finalize 报 ACTOR_MISMATCH;
  ② next_resolver._build_finalize_command 无条件拼 --push(目标为基线分支时无条件拼 --deploy), 且 finalize 有不依赖 --deploy 的隐式自动部署分支 →
     无 remote / repos.no_push / no_deploy / 无部署机制的仓被越权推送 / 部署。

并入点(唯一实现, 禁第二实现): 件① finalize._actor_is_claimer → claim_identity.effective_claim_identity;
件② finalize.finalize_publish_policy(单源) ← next_resolver._build_finalize_command + finalize._finalize_task_impl(副作用前执法);
repos.no_push 只经 workspace_config.project_repos 读 / set_project_repos 写; 部署适用性仍只由 deploy_gate.deploy_mechanism_present 判。

靶场 = 临时治理根(F308 夹具: project.json / 授权 / 接入日志 / 卡与 claim 记录) + 临时隔离 git 仓(F130 夹具: 部署桩只在临时产品仓);
全经真实 CLI(tools.aipos_cli.aipos_cli.main)回归; 绝不碰真实治理根 / 真实产品仓 / 真实 .deploy。
"""
from __future__ import annotations

import ast
import io
import json
import re
import shutil
import subprocess
import sys
import time
from contextlib import redirect_stderr
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f120_finalize_resumable import DEPLOY_STUB  # noqa: E402  — 靶场部署桩唯一来源
from test_aipos_f130_finalize_unlock import _card_branch, _fake_deploy, _git, _gov, _product, _verdict, _write  # noqa: E402  — 靶场唯一来源
from test_aipos_f308_claim_identity_correction import (  # noqa: E402  — F308 夹具唯一来源(tenv 与 F308 env 同构)
    AUDIT_INST, BARE, EXEC_INST, EXEC_INST_2, OWNER, PROJECT, REPO_NAME, _case, _fix, _land, _run_cli, _write_card, _write_gate_claim,
    _write_project_grant,
)
from tools.aipos_cli import aipos_cli  # noqa: E402
from tools.aipos_cli import finalize as fz  # noqa: E402
from tools.aipos_cli.claim_identity import effective_claim_identity  # noqa: E402
from tools.aipos_cli.finalization_record import existing_finalization_records  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.next_resolver import _build_finalize_command  # noqa: E402
from tools.aipos_cli.workspace_config import CardRepoUnresolved, project_repos, set_project_repos  # noqa: E402

CJK_RE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
RANGE_EXEC = "exec.range"  # F130 靶场执行者(无卡场景)


def _show(msg: str) -> None:
    print(msg)


@pytest.fixture()
def tenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """F308 env 同构靶场, 唯一差别: 治理根落在 <HOME>/<项目名>(set_project_repos 经 home_root/<name> 解析项目根, F135 夹具同形),
    让 repos 声明只经唯一写口 set_project_repos 落盘; 仓 = 临时隔离 git 仓(无 remote, 无部署机制)。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key in ("LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_LANG", "LYBRA_ACTIVE_PROJECT", "LYBRA_CONNECTION_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = tmp_path / REPO_NAME
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _write(repo / "src" / "app.py", "VALUE = 1\n")
    _git(repo, "add", "--", "src/app.py")
    _git(repo, "commit", "-qm", "init")
    # 部署裁决覆盖判据按产品仓读 Lybra 自身 schema(F130 _product 同形: 复制 schema/ 进仓并提交; 夹具仓无 schema 则覆盖校验 SchemaLoadError)
    shutil.copytree(REPO_ROOT / "schema", repo / "schema", ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
    _git(repo, "add", "--", "schema")
    _git(repo, "commit", "-qm", "fixture: schema")
    gov = home / PROJECT
    for qstate in ("pending", "claimed", "blocked", "completed"):
        (gov / "5_tasks" / "queue" / qstate).mkdir(parents=True, exist_ok=True)
    for sub in ("records/loop_runs", "authorizations", "policies"):
        (gov / "5_tasks" / sub).mkdir(parents=True, exist_ok=True)
    (gov / "task_cards").mkdir(parents=True, exist_ok=True)
    (gov / "project.json").write_text(json.dumps({
        "project": PROJECT, "schema_version": "1.0", "code_repo": str(repo),
        "repos": {"default": REPO_NAME, "items": {REPO_NAME: str(repo)}, "no_deploy": [REPO_NAME]},
        "paths": {"queue_root": "5_tasks/queue", "records_root": "5_tasks/records", "task_cards_root": "task_cards",
                  "return_root": "task_cards", "verdict_root": "task_cards", "loop_runs_root": "5_tasks/records/loop_runs",
                  "authorizations_root": "5_tasks/authorizations", "policies_root": "5_tasks/policies"},
        "execution": {"default_mode": "subagent", "subagent_executor": EXEC_INST, "pi_executor": EXEC_INST, "auditor": AUDIT_INST},
    }, indent=2) + "\n", encoding="utf-8")
    (gov / ".lybra").mkdir(parents=True, exist_ok=True)
    (gov / ".lybra" / "connection.json").write_text(json.dumps({"tokens": [
        {"role": role, "agent_instance": inst, "token_ref": ref, "token": "fixture-placeholder", "fingerprint": "sha256:fixture"}
        for role, inst, ref in (("owner", OWNER, "svc-owner"), ("executor", EXEC_INST, "svc-exec"), ("executor", EXEC_INST_2, "svc-exec-other"))
    ]}), encoding="utf-8")
    _write_project_grant(gov)
    for inst, role in ((EXEC_INST, "executor"), (EXEC_INST_2, "executor"), (AUDIT_INST, "auditor"), (OWNER, "owner")):
        _land(gov, inst, role)
    _write(gov / "card_policy.json", json.dumps({"schema_version": "1.0.0", "task_id_pattern": "aipos-f310-[a-z0-9]+"}))  # 部署裁决覆盖判据(F130 夹具同形)
    return {"gov": gov, "repo": repo, "home": home}


def _cli_finalize(task: str, actor: str, repo: Path, gov: Path, *flags: str) -> tuple[int, str, str]:
    argv = ["finalize", "--task-id", task, "--actor", actor, "--workspace-root", str(repo), "--governance-root", str(gov), *flags]
    rc, out, err = _run_cli(argv)
    _show(f"[lybra {' '.join(argv[1:])}] rc={rc}\n  stdout: {out.strip()[:600]}\n  stderr: {err.strip()[:400]}")
    return rc, out, err


def _record_text(gov: Path, task: str) -> str:
    records = existing_finalization_records(gov, task)
    assert len(records) == 1, records
    return records[0].read_text(encoding="utf-8")


def _last_record_text(gov: Path, task: str) -> str:
    records = existing_finalization_records(gov, task)
    assert records, records
    return max(records, key=lambda r: r.name).read_text(encoding="utf-8")  # 只追加: 最新一笔 = 文件名时间戳最大者


def _prepare(tenv: dict, task: str, *, origin: Path | None = None, deploy_stub: bool = False,
             no_deploy: tuple[str, ...] = (), no_push: tuple[str, ...] = (), claimed_by: str = EXEC_INST) -> tuple[Path, Path, str]:
    """F308 靶场仓整备成可 finalize 形: 已认领卡(卡面 claimed_by = 门生 claim 记录 canonical; 件① 用例另以 claimed_by=BARE 起步再补正) + 门生 claim
    记录; 可选 bare 远端 / 部署桩(提交在 main, 工作树保持干净); 卡分支 + 绑定 tip 的 PASS 裁决 + 阶段快照; repos 声明只经唯一写口
    set_project_repos。返回 (gov, repo, 卡分支 tip)。"""
    gov, repo = tenv["gov"], tenv["repo"]
    card = _write_card(gov, task, claimed_by=claimed_by)
    claim = _write_gate_claim(gov, task, canonical=claimed_by)
    if origin is not None:
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        _git(repo, "remote", "add", "origin", str(origin))
        _git(repo, "push", "-q", "-u", "origin", "main")
    _write(repo / ".gitignore", ".deploy/\n__pycache__/\n")
    if deploy_stub:
        (repo / "tools").mkdir(exist_ok=True)
        _write(repo / "tools" / "lybra-deploy", DEPLOY_STUB)
        (repo / "tools" / "lybra-deploy").chmod(0o755)
    _git(repo, "add", "-A")
    if _git(repo, "status", "--porcelain").strip():  # 同仓第二次整备(桩已在 main) = 无新内容, 不空提交
        _git(repo, "commit", "-qm", "fixture: gitignore + deploy stub")
    tip = _card_branch(repo, task)
    _verdict(gov, task, tip)
    (gov / "stage_archive").mkdir(exist_ok=True)
    _write(gov / "stage_archive" / "S1.md", "# S1\n")
    set_project_repos(gov.parent, PROJECT, {REPO_NAME: repo}, default=REPO_NAME, no_deploy=list(no_deploy), no_push=list(no_push))
    assert card.is_file() and claim.is_file()  # 卡与 claim 记录由 F308 夹具写就; 本函数绝不改写它们
    return gov, repo, tip


def _main_head(repo: Path) -> str:
    return _git(repo, "rev-parse", "main")


def _merged(repo: Path, task: str, tip: str) -> bool:
    """main 第一父链上是否存在第二父 = 卡分支 tip 的合并提交(零合入断言用)。"""
    out = subprocess.run(["git", "-C", str(repo), "log", "--first-parent", "--format=%H %P", "main"], capture_output=True, text=True, check=True).stdout
    return any(len(line.split()) == 3 and line.split()[2] == tip for line in out.splitlines())


def _release_names(repo: Path) -> set[str]:
    """产品仓 .deploy/releases/ 版本目录名集合: 部署桩(F120 DEPLOY_STUB)只在被调用时新增 r-<HEAD 全 sha>; 假部署(F130 _fake_deploy)写 r-<sha8>。"""
    rels = repo / ".deploy" / "releases"
    return {p.name for p in rels.iterdir()} if rels.exists() else set()


def _stub_invoked(repo: Path) -> bool:
    """仓从无任何部署起算: 零调用 = 无版本目录(无假部署的用例用)。"""
    return bool(_release_names(repo))


# ---------------------------------------------------------------------------
# 件① finalize 身份校验 = 有效认领身份(本轮补正 > 本轮 claim 记录; 无补正 = 行为不变)
# ---------------------------------------------------------------------------

def test_item1_no_correction_byte_identical_behaviour(tenv: dict) -> None:
    """无补正记录 = 与既有版本完全一致: 只比卡面 claimed_by; 返回 dict 不多键、文案不改。"""
    gov = tenv["gov"]
    task = "aipos-f310-n1"
    _case(tenv, task)  # 卡面 claimed_by=executor(裸角色名), claim 记录 canonical=executor
    ok = fz._actor_is_claimer(gov, task, BARE)
    bad = fz._actor_is_claimer(gov, task, EXEC_INST_2)
    _show(f"[件①·无补正] ok={ok}\n  bad={bad}")
    assert ok == {"ok": True, "reason": "actor == claimer"}
    assert bad == {"ok": False, "reason": f"finalize actor {EXEC_INST_2!r} is not the claimer {BARE!r} of {task} "
                  "(actor must equal the claim instance, same rule as close/return/verdict)"}
    # 无补正时也不改口径去读本轮 claim 记录(F308 推导里 claim 记录 > 卡面, 但 finalize 历史行为只比卡面): 卡面改成具体实例 → 只认该实例
    _write_card(gov, task, claimed_by=EXEC_INST)
    assert effective_claim_identity(gov, task, require_frontmatter(gov / "5_tasks" / "queue" / "claimed" / f"{task}.md")[0])["basis"] == "claim_record"
    assert fz._actor_is_claimer(gov, task, EXEC_INST) == {"ok": True, "reason": "actor == claimer"}
    assert fz._actor_is_claimer(gov, task, BARE)["ok"] is False


def test_item1_correction_strict_match_and_records_untouched(tenv: dict) -> None:
    """有本轮有效补正记录 = 按补正后 target_instance 严格比对: 补正后实例放行(带补正记录号), 原身份(裸角色名 executor / 原实例)拒;
    绝不改写原 claim 记录与原卡面(字节未变)。"""
    gov = tenv["gov"]
    task = "aipos-f310-c1"
    card, claim = _case(tenv, task)
    before = (card.read_bytes(), claim.read_bytes())
    assert fz._actor_is_claimer(gov, task, BARE)["ok"] is True, "补正前历史口径: 裸角色名 == 卡面 claimed_by 放行(行为不变)"
    fixed = _fix(gov, task, dry_run=False, request_id="req-f310-c1")
    assert fixed["verdict"] == "PASS"
    granted = fz._actor_is_claimer(gov, task, EXEC_INST)
    refused = fz._actor_is_claimer(gov, task, BARE)
    _show(f"[件①·补正后] granted={granted}\n  refused={refused}")
    assert granted["ok"] is True and granted["reason"].startswith("actor == claimer; ")
    assert fixed["correction_id"] in granted["identity_note"] and EXEC_INST in granted["identity_note"] and BARE in granted["identity_note"]
    assert refused["ok"] is False and "is not the claimer" in refused["reason"] and f"{BARE!r}" in refused["reason"] and fixed["correction_id"] in refused["reason"]
    assert (card.read_bytes(), claim.read_bytes()) == before, "原卡面与原 claim 记录字节未改"
    assert require_frontmatter(card)[0]["claimed_by"] == BARE, "卡面 claimed_by 不被改写(只留档)"
    # 补正 → 再补正到另一实例: 原实例 EXEC_INST 同样拒(严格 = 只认最新有效补正)
    second = _fix(gov, task, target_instance=EXEC_INST_2, dry_run=False, request_id="req-f310-c1b", reason="second correction")
    assert second["verdict"] == "PASS"
    assert fz._actor_is_claimer(gov, task, EXEC_INST_2)["ok"] is True
    old = fz._actor_is_claimer(gov, task, EXEC_INST)
    assert old["ok"] is False and EXEC_INST_2 in old["reason"] and second["correction_id"] in old["reason"]


def test_item1_unreadable_identity_falls_back_to_card_face(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """推导读不出(ValueError / OSError / SchemaLoadError)= 回落卡面 claimed_by 并出声(与 queue_mutation block/complete 同一回落口径), 不放宽。"""
    gov = tenv["gov"]
    task = "aipos-f310-f1"
    _case(tenv, task)

    def boom(*_a, **_k):
        raise ValueError("schema unavailable")

    import tools.aipos_cli.claim_identity as ci
    monkeypatch.setattr(ci, "effective_claim_identity", boom)
    err = io.StringIO()
    with redirect_stderr(err):
        ok = fz._actor_is_claimer(gov, task, BARE)
        bad = fz._actor_is_claimer(gov, task, EXEC_INST_2)
    _show(f"[件①·回落] stderr={err.getvalue().strip()}\n  ok={ok}\n  bad={bad}")
    assert ok == {"ok": True, "reason": "actor == claimer"} and bad["ok"] is False
    assert "falls back to card claimed_by" in err.getvalue() and "schema unavailable" in err.getvalue()


def test_item1_corrected_identity_real_cli_finalize(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """验收(a): 已补正认领身份的卡跑真实 lybra finalize —— 旧身份 executor 被拒 ACTOR_MISMATCH 且零合入零写入;
    有效补正实例通过并完成本地合入(记录 push_status / deploy_status 如实); 原认领记录与原卡面字节未改。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    task = "aipos-f310-a1"
    gov, repo, tip = _prepare(tenv, task, claimed_by=BARE)  # 无 remote(仅本地仓) → 本地合入; 卡面 claimed_by=executor 裸角色名 = 实撞形
    card = gov / "5_tasks" / "queue" / "claimed" / f"{task}.md"
    claim_dir = gov / "5_tasks" / "records" / "claims" / task
    fixed = _fix(gov, task, dry_run=False, request_id="req-f310-a1")
    assert fixed["verdict"] == "PASS"
    frozen = (card.read_bytes(), sorted((p.name, p.read_bytes()) for p in claim_dir.iterdir()))
    head0 = _main_head(repo)
    # 旧身份(裸角色名 executor)= 拒 ACTOR_MISMATCH, 零合入零写入
    rc, out, err = _cli_finalize(task, BARE, repo, gov)
    assert rc != 0 and "ACTOR_MISMATCH" in out + err and fixed["correction_id"] in out + err
    assert _main_head(repo) == head0 and not _merged(repo, task, tip) and existing_finalization_records(gov, task) == []
    # 原实例(若卡面写成具体实例而补正到别处)同样拒: 用第二个任务验
    # 有效补正实例 = 通过并完成本地合入
    rc, out, err = _cli_finalize(task, EXEC_INST, repo, gov)
    assert rc == 0, out + err
    assert _merged(repo, task, tip) and _git(repo, "rev-parse", "card/" + task) == tip
    text = _record_text(gov, task)
    _show("[件①·记录]\n" + text)
    assert "push_status: not_applicable" in text and "deploy_status: not_applicable" in text
    assert (card.read_bytes(), sorted((p.name, p.read_bytes()) for p in claim_dir.iterdir())) == frozen
    assert require_frontmatter(card)[0]["claimed_by"] == BARE


# ---------------------------------------------------------------------------
# 件② 单源发布授权 finalize_publish_policy
# ---------------------------------------------------------------------------

def _policy(gov: Path | None, repo: Path, task: str = "RNG-F310") -> dict:
    return fz.finalize_publish_policy(gov, task, {}, repo)


def test_item2_policy_facts_no_remote_no_mechanism(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(a)(b) 无 remote = push_allowed=False(明晰 push_reason); 无部署机制 = deploy_allowed=False(理由取自唯一判据 deploy_mechanism_present)。"""
    gov = _gov(tmp_path / "gov")
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))
    (gov / "project.json").write_text(json.dumps({"project": "rng", "config_version": 1}), encoding="utf-8")
    repo = tmp_path / "product"
    _product(repo, deploy_stub=None)
    pol = _policy(gov, repo)
    _show(f"[件②·policy 无 remote 无机制] {pol}")
    assert pol["push_allowed"] is False and "no git remote" in pol["push_reason"] and pol["remotes"] == []
    assert pol["deploy_allowed"] is False and pol["deploy_reason"]
    assert pol["target_branch"] == pol["base_branch"] == "main"
    assert _build_finalize_command(task_id="RNG-F310", actor=RANGE_EXEC, code_repo_root=repo, governance_root=gov) == (
        f"lybra finalize --task-id RNG-F310 --actor {RANGE_EXEC} --workspace-root {repo} --governance-root {gov}")
    # 仓路径不存在 / 不是 git 仓 = 同样只读判定为不可推送(fail-closed, 不抛)
    assert _policy(gov, tmp_path / "nowhere")["push_allowed"] is False


def test_item2_policy_no_push_no_deploy_declarations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(c) repos.no_push → push_allowed=False; repos.no_deploy → deploy_allowed=False(经 deploy_mechanism_present 唯一判据);
    有远端 + 部署机制且未声明 = allowed/allowed(行为不变)。仓名不在 items = REPOS_CONFLICT(声明缺口 = fail-closed 抛出)。"""
    gov = _gov(tmp_path / "home" / "rng")
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))
    (gov / "project.json").write_text(json.dumps({"project": "rng", "config_version": 1}), encoding="utf-8")
    repo, origin = tmp_path / "product", tmp_path / "origin.git"
    _product(repo, origin=origin)  # 带部署桩 = 有部署机制
    allowed = _policy(gov, repo)
    assert allowed["push_allowed"] is True and allowed["deploy_allowed"] is True and allowed["push_reason"] is None
    set_project_repos(gov.parent, "rng", {"app": repo}, default="app", no_deploy=["app"], no_push=["app"])
    pol = _policy(gov, repo)
    _show(f"[件②·policy no_push+no_deploy] {pol}")
    assert pol["push_allowed"] is False and "repos.no_push" in pol["push_reason"] and pol["remotes"] == ["origin"]
    assert pol["deploy_allowed"] is False and "no_deploy" in pol["deploy_reason"]
    set_project_repos(gov.parent, "rng", {"app": repo}, default="app")  # 整段声明: 省略 = 清空
    assert project_repos(gov)["no_push"] == [] and "no_push" not in json.loads((gov / "project.json").read_text())["repos"]
    assert _policy(gov, repo)["push_allowed"] is True
    with pytest.raises(CardRepoUnresolved) as excinfo:
        set_project_repos(gov.parent, "rng", {"app": repo}, default="app", no_push=["ghost"])
    assert "REPOS_CONFLICT" in str(excinfo.value)
    # 声明坏(人肉写进 project.json 的幽灵 no_push)= 判定抛出(调用方 fail-closed), 不静默当允许
    pj = json.loads((gov / "project.json").read_text())
    pj["repos"]["no_push"] = ["ghost"]
    (gov / "project.json").write_text(json.dumps(pj), encoding="utf-8")
    with pytest.raises(CardRepoUnresolved):
        _policy(gov, repo)
    cmd = _build_finalize_command(task_id="RNG-F310", actor=RANGE_EXEC, code_repo_root=repo, governance_root=gov)
    _show(f"[件②·声明坏派生命令] {cmd}")
    assert "--push" not in cmd and "--deploy" not in cmd, "声明读不出 = fail-closed 不派生两个旗标"


def _gate_side_card_branch(repo: Path, task: str) -> str:
    """卡分支改动落在门侧路径(config/)= 部署缺口属门侧(FND-9 原自动部署触发条件)。"""
    _git(repo, "checkout", "-q", "-b", f"card/{task}")
    (repo / "config").mkdir(exist_ok=True)
    _write(repo / "config" / f"{task}.txt", "gate\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"{task}: gate-side")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return tip


def test_item2_local_only_repo_next_command_and_real_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验收(b): 仅本地仓(无 git remote 且无部署机制)—— next 派生命令不含 --push / --deploy; 真实 lybra finalize 只本地合入:
    不推送(无远端)、不触发任何隐式自动部署(无 .deploy), 记录 push_status=not_applicable / deploy_status=not_applicable。"""
    gov = _gov(tmp_path / "home" / "rng")
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))
    (gov / "project.json").write_text(json.dumps({"project": "rng", "config_version": 1}), encoding="utf-8")
    repo = tmp_path / "product"
    _product(repo, deploy_stub=None)
    set_project_repos(gov.parent, "rng", {"app": repo}, default="app")
    task = "RNG-F310"
    tip = _card_branch(repo, task)
    _verdict(gov, task, tip)
    cmd = _build_finalize_command(task_id=task, actor=RANGE_EXEC, code_repo_root=repo, governance_root=gov)
    _show(f"[件②·next 派生] {cmd}")
    assert cmd == f"lybra finalize --task-id {task} --actor {RANGE_EXEC} --workspace-root {repo} --governance-root {gov}"
    head0 = _git(repo, "rev-parse", "main")
    rc, out, err = _cli_finalize(task, RANGE_EXEC, repo, gov)
    assert rc == 0, out + err
    assert _merged(repo, task, tip) and _git(repo, "remote") == "" and not (repo / ".deploy").exists()
    text = _record_text(gov, task)
    _show("[件②·仅本地仓记录]\n" + text)
    assert "push_status: not_applicable" in text and "push_status_reason:" in text and "无 origin 远端" in text
    assert "deploy_status: not_applicable" in text and re.search(r"deployed: (False|false)", text) and "无部署机制" in text
    assert "Push: push_status=not_applicable" in out and "Deploy: deploy_status=not_applicable" in out
    assert "Invoking lybra-deploy" not in out and "auto-deploy" not in out and "deploy_status=not_applicable" in out  # 不调部署脚本, 出声不适用
    assert _git(repo, "rev-parse", "main") != head0


@pytest.mark.parametrize("scenario,flags,code,needle", [
    ("local_only", ("--push"), "FINALIZE_PUSH_NOT_ALLOWED", "no git remote"),
    ("local_only", ("--deploy"), "FINALIZE_DEPLOY_NOT_ALLOWED", "--deploy is not authorized"),
    ("local_only", ("--dry-run", "--push"), "FINALIZE_PUSH_NOT_ALLOWED", "no git remote"),
    ("no_push", ("--push"), "FINALIZE_PUSH_NOT_ALLOWED", "repos.no_push"),
    ("no_deploy", ("--deploy"), "FINALIZE_DEPLOY_NOT_ALLOWED", "no_deploy"),
    ("ghost_no_push", ("--push"), "FINALIZE_PUBLISH_POLICY_INVALID", "REPOS_CONFLICT"),
])
def test_item2_explicit_flags_fail_closed_before_any_side_effect(tenv: dict, monkeypatch: pytest.MonkeyPatch, scenario: str, flags: tuple[str, ...],
                                                               code: str, needle: str) -> None:
    """验收(c): 仅本地仓 / repos.no_push / repos.no_deploy 仓显式 --push / --deploy = 任何合并副作用前 fail-closed 拒收
    (main HEAD 未变、零合入、零记录、部署桩零调用、零推送); dry_run 同拒(未授权的调用本身就是错的)。声明坏(幽灵 no_push)= 同样零副作用。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    task = "aipos-f310-x"
    if scenario == "local_only":
        gov, repo, tip = _prepare(tenv, task)  # 无 remote、无部署桩、无声明
    elif scenario in ("no_push", "ghost_no_push"):
        gov, repo, tip = _prepare(tenv, task, origin=tenv["home"] / "origin.git", deploy_stub=True, no_push=(REPO_NAME,) if scenario == "no_push" else ())
        if scenario == "ghost_no_push":
            pj = json.loads((gov / "project.json").read_text())
            pj["repos"]["no_push"] = ["ghost"]
            (gov / "project.json").write_text(json.dumps(pj), encoding="utf-8")
    else:
        gov, repo, tip = _prepare(tenv, task, origin=tenv["home"] / "origin.git", deploy_stub=True, no_deploy=(REPO_NAME,))
    has_origin = (tenv["home"] / "origin.git").exists()
    head0 = _main_head(repo)
    remote0 = _git(repo, "ls-remote", "--heads", "origin") if has_origin else None  # 远端全部分支快照(零推送判据)
    rc, out, err = _cli_finalize(task, EXEC_INST, repo, gov, *((flags,) if isinstance(flags, str) else flags))
    assert rc != 0 and code in out + err and needle in out + err, out + err
    assert _main_head(repo) == head0 and not _merged(repo, task, tip) and existing_finalization_records(gov, task) == []
    assert not _stub_invoked(repo) and not (gov / "5_tasks" / "records" / "deployments").exists()
    if remote0 is not None:
        assert _git(repo, "ls-remote", "--heads", "origin") == remote0, "零推送"
        assert subprocess.run(["git", "-C", str(repo), "ls-remote", "--heads", "origin"], capture_output=True, text=True, check=True).stdout.count("\n") == 1


def test_item2_implicit_auto_deploy_retired_explicit_only(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """验收(b)/(④): 有部署机制且未声明 no_deploy 的仓, 未带 --deploy = 任何路径(净树 / 脏树门侧漂移)都不部署、不调部署桩,
    记录 deploy_status=not_attempted 并写明出口; 带 --deploy(项目授权)= 部署(续做路径同一实现)。dry_run 带部署桩也零调用。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    gov, repo, tip = _prepare(tenv, task="aipos-f310-d1", deploy_stub=True)
    task = "aipos-f310-d1"
    # 净树: 合并后 HEAD 未部署 → not_attempted, 桩零调用
    rc, out, err = _cli_finalize(task, EXEC_INST, repo, gov)
    assert rc == 0, out + err
    assert not _stub_invoked(repo) and "deploy_status=not_attempted" in out and "no implicit auto-deploy" in out
    text = _record_text(gov, task)
    _show("[件②·not_attempted 记录]\n" + text)
    assert "deploy_status: not_attempted" in text and re.search(r"deployed: (False|false)", text) and "--deploy was not given" in text
    # 续做带 --deploy = 部署(显式且授权), 追加记录 deploy_status=deployed(记录文件名含秒级时间戳: 隔 1s 避免同秒同名)
    time.sleep(1.1)
    rc, out, err = _cli_finalize(task, EXEC_INST, repo, gov, "--deploy")
    assert rc == 0, out + err
    assert _stub_invoked(repo) and (_repo_head_deployed(repo))
    records = existing_finalization_records(gov, task)
    assert len(records) == 2 and "deploy_status: deployed" in max(records, key=lambda r: r.name).read_text(encoding="utf-8")  # 追加(不覆盖): 首笔 not_attempted 原样保留
    assert min(records, key=lambda r: r.name).read_text(encoding="utf-8") == text, "只追加, 不改旧记录(首笔 not_attempted 原文不变)"
    # dry_run + --deploy(授权仓)= 预演零调用
    task3 = "aipos-f310-d3"
    gov, repo, tip3 = _prepare(tenv, task3, deploy_stub=True)
    rels_d3 = _release_names(repo)  # 同仓已有 d1 续做部署; 预演零调用 = 集合不变
    dry = fz.finalize_task(task3, EXEC_INST, repo, governance_root=gov, deploy=True, dry_run=True)
    _show(f"[件②·dry_run + --deploy 预演] {dry['verdict']}: {dry['message']}")
    assert dry["verdict"] == "PASS" and dry["deployed"] is False and _release_names(repo) == rels_d3 and not _merged(repo, task3, tip3), dry["message"]
    # (预演也落 finalization 记录 = 既有行为: 预演合并 action=merged 触发 F61 记录分支, 非本卡范围; 本卡只约束: 预演记录不得声称已部署)
    assert all(not re.search(r"deploy_status: deployed", r_.read_text(encoding="utf-8")) for r_ in existing_finalization_records(gov, task3))
    # 脏树门侧漂移(FND-9 原触发条件: 卡已合并 + 门侧留有未提交改动 → 脏树提交路径)+ 未带 --deploy = 只观测不部署
    task2 = "aipos-f310-d2"
    gov, repo, tip2 = _prepare(tenv, task2, deploy_stub=True)
    pre = _main_head(repo)
    _fake_deploy(repo, pre, "audited")  # 当前部署 = 合并前 main
    r = fz.finalize_task(task2, EXEC_INST, repo, governance_root=gov)
    assert r["verdict"] == "PASS" and r["deploy_status"] == "not_attempted", r["message"]
    rels_before = _release_names(repo)  # 含 d1 续做部署(同仓前一卡)与假部署; 本步起桩零调用 = 集合不变
    _write(repo / "config" / "uncommitted-gate.txt", "gate\n")
    time.sleep(1.1)
    r = fz.finalize_task(task2, EXEC_INST, repo, governance_root=gov)
    _show(f"[件②·脏树门侧漂移未带 --deploy] {r['verdict']}: {r['message']}\n" + "\n".join(f"  op: {op}" for op in r["operations"] if "Drift" in op or "deploy" in op.lower()))
    assert r["verdict"] == "PASS" and r["committed"] is True and r["deployed"] is False and r["deploy_status"] == "not_attempted"
    assert not _git(repo, "status", "--porcelain") and any(op.startswith("Drift check:") for op in r["operations"])
    assert any("Gate-side changes detected but --deploy was not given" in op for op in r["operations"])
    assert _fake_deploy_current(repo) == pre and _release_names(repo) == rels_before, "桩未被调用: 当前部署仍是合并前 main(合并提交与门侧提交都未部署)"
    assert "deploy_status: not_attempted" in _last_record_text(gov, task2)
    # 门侧提交(finalize 自建 feat(<task>) 提交)不在裁决绑定四式内: 其后再带 --deploy 重跑 = 部署完整性区间覆盖校验 BLOCK(既有规则, 非本卡范围;
    # 本卡只保证: 未带 --deploy 零部署 + 记录如实 not_attempted + 出口写明)。带 --deploy 的补部署以 d1 续做路径为准(上方已验)。
    r = fz.finalize_task(task2, EXEC_INST, repo, governance_root=gov, deploy=True)
    _show(f"[件②·门侧提交后带 --deploy 重跑] {r['verdict']}: {r['message']}")
    assert r["verdict"] == "BLOCK" and r["deployed"] is False and _release_names(repo) == rels_before, r["message"]


def _fake_deploy_current(repo: Path) -> str | None:
    link = repo / ".deploy" / "current"
    if not (link.exists() or link.is_symlink()):
        return None
    return (link / "VERSION").read_text(encoding="utf-8").split("git_commit:")[1].split()[0]


def _repo_head_deployed(repo: Path) -> bool:
    return _fake_deploy_current(repo) == _main_head(repo)


def test_item2_authorized_repo_zero_regression(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """验收(d)/(⑤): 有 remote + 部署机制且未声明 no_push / no_deploy(如 lybra 自身形)—— next 仍派生 --push --deploy;
    finalize --push --deploy 行为零回归(推送 origin/main = HEAD, 部署桩被调用, 记录 pushed / deployed)。"""
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tenv["gov"]))
    origin = tenv["home"] / "origin.git"
    gov, repo, tip = _prepare(tenv, "aipos-f310-z1", origin=origin, deploy_stub=True)
    task = "aipos-f310-z1"
    pol = _policy(gov, repo, task)
    assert pol["push_allowed"] is True and pol["deploy_allowed"] is True and pol["repo_name"] == REPO_NAME
    cmd = _build_finalize_command(task_id=task, actor=EXEC_INST, code_repo_root=repo, governance_root=gov)
    _show(f"[件②·授权仓派生] {cmd}")
    assert f"--push --deploy --workspace-root {repo} --governance-root {gov}" in cmd and cmd.index("--push") < cmd.index("--deploy")
    rc, out, err = _cli_finalize(task, EXEC_INST, repo, gov, "--push", "--deploy")
    assert rc == 0, out + err
    assert _git(repo, "rev-parse", "origin/main") == _main_head(repo) != tip and _merged(repo, task, tip)
    assert _repo_head_deployed(repo)
    text = _record_text(gov, task)
    _show("[件②·授权仓记录]\n" + text)
    assert "push_status: pushed" in text and "deploy_status: deployed" in text and re.search(r"deployed: (True|true)", text)
    assert "publish authorization (AIPOS-F310): push=allowed; deploy=allowed" in out  # 授权仓: 原路径(推送 + 显式部署)零回归


def test_item2_no_push_cli_roundtrip_and_schema(tenv: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """repos.no_push 只经 set-repos 写口(CLI --no-push, 同 --no-deploy 同构): 缺省预演零写入 + diff 可见; --confirm 写入; 省略 = 清空;
    schema/config.schema.json 声明 no_push(数组, 缺省 [])且 project.json 带该键通过 schema 校验。"""
    from tools.schema_loader import load_schema

    from test_aipos_f73d_loop_driver import init_governance_repo

    gov, repo = tenv["gov"], tenv["repo"]
    init_governance_repo(tenv["home"])  # AIPOS-F159 件①: --confirm 写后经同一提交口落账, 治理根须在治理仓(带 origin)内(F125 夹具同形)
    before = (gov / "project.json").read_bytes()
    base = ["project", "set-repos", PROJECT, "--repo", f"{REPO_NAME}={repo}", "--default", REPO_NAME, "--home-root", str(gov.parent)]
    rc, out, err = _run_cli([*base, "--no-push", REPO_NAME])
    _show(f"[set-repos --no-push 预演] rc={rc}\n{out.strip()[:800]}")
    assert rc == 0 and "repos.no_push" in out and REPO_NAME in out and (gov / "project.json").read_bytes() == before, "缺省预演零写入"
    rc, out, err = _run_cli([*base, "--no-push", REPO_NAME, "--confirm"])
    assert rc == 0, out + err
    assert json.loads((gov / "project.json").read_text())["repos"]["no_push"] == [REPO_NAME] and project_repos(gov)["no_push"] == [REPO_NAME]
    rc, out, err = _run_cli([*base, "--no-push", "ghost", "--confirm"])
    assert rc != 0 and "REPOS_CONFLICT" in out + err and json.loads((gov / "project.json").read_text())["repos"]["no_push"] == [REPO_NAME]
    rc, out, err = _run_cli([*base, "--confirm"])  # 整段声明: 省略 --no-push = 清空
    assert rc == 0 and project_repos(gov)["no_push"] == [] and "no_push" not in json.loads((gov / "project.json").read_text())["repos"]
    repos_schema = load_schema("config")
    node = repos_schema
    for key in ("configuration_sources", "project_json", "schema", "repos", "schema", "no_push"):
        node = node[key]
    assert node["type"] == "array" and node.get("default") == []
    assert "no_push" not in repos_schema["configuration_sources"]["project_json"]["schema"]["repos"]["schema"].get("required", [])
    # 单源: 派生端不再自带任何远端 / 部署机制判定(禁第二实现)
    src = (REPO_ROOT / "tools/aipos_cli" / "next_resolver.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "_build_finalize_command")
    body = "\n".join(ast.unparse(stmt) for stmt in fn.body[1:])  # 只核实现(去 docstring): 远端 / 部署机制判定不在派生端重实现
    assert body.count("finalize_publish_policy(") == 1 and '"remote"' not in body and "deploy_mechanism_present" not in body and "git " not in body


def test_item_e_new_copy_zero_cjk() -> None:
    """验收(e): F310 新文案零 CJK —— 发布授权判定(finalize_publish_policy)全部字符串、三处 BLOCK 文案(FINALIZE_PUSH_NOT_ALLOWED /
    FINALIZE_DEPLOY_NOT_ALLOWED / FINALIZE_PUBLISH_POLICY_INVALID)、身份补正说明、CLI 新增 Deploy 行, 字符串常量里无 CJK。"""
    fsrc = (REPO_ROOT / "tools/aipos_cli" / "finalize.py").read_text(encoding="utf-8")
    tree = ast.parse(fsrc)
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    policy_strings = [c.value for c in ast.walk(fns["finalize_publish_policy"]) if isinstance(c, ast.Constant) and isinstance(c.value, str)
                      and c.value is not ast.get_docstring(fns["finalize_publish_policy"])]
    assert policy_strings and not [s for s in policy_strings if CJK_RE.search(s)], [s for s in policy_strings if CJK_RE.search(s)]
    codes = {"FINALIZE_PUSH_NOT_ALLOWED", "FINALIZE_DEPLOY_NOT_ALLOWED", "FINALIZE_PUBLISH_POLICY_INVALID"}
    seen: set[str] = set()
    for node in ast.walk(fns["_finalize_task_impl"]):
        if not isinstance(node, (ast.If, ast.ExceptHandler)):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                cats = [v.value for k, v in zip(stmt.value.keys, stmt.value.values) if isinstance(k, ast.Constant) and k.value == "category"]
                if cats and cats[0] in codes:
                    seen.add(cats[0])
                    strings = [c.value for s in node.body if isinstance(s, ast.Assign) for c in ast.walk(s.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
                    strings += [c.value for c in ast.walk(stmt.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
                    assert not [s for s in strings if CJK_RE.search(s)], (cats[0], [s for s in strings if CJK_RE.search(s)])
    assert seen == codes, seen
    actor_strings = [c.value for c in ast.walk(fns["_actor_is_claimer"]) if isinstance(c, ast.Constant) and isinstance(c.value, str)
                     and "correction record" in c.value]
    assert actor_strings and not [s for s in actor_strings if CJK_RE.search(s)]
    cli_src = (REPO_ROOT / "tools/aipos_cli" / "aipos_cli.py").read_text(encoding="utf-8")
    cli_strings = [ln for ln in cli_src.splitlines() if "AIPOS-F310" in ln and not ln.lstrip().startswith("#")]  # F310 新增代码行(含 --no-push 帮助 / Deploy 行)
    cli_strings = [seg.strip('"\'') for ln in cli_strings for seg in re.findall(r'"([^"]*)"', ln)]
    assert cli_strings and not [s for s in cli_strings if CJK_RE.search(s)], [s for s in cli_strings if CJK_RE.search(s)]
    # 文案真实出口: 三类拒收码 / 新依据串在 finalize 源码中各只出现于单源实现与执法点(无第二处复制)
    assert fsrc.count('"FINALIZE_PUSH_NOT_ALLOWED"') == 1 and fsrc.count('"FINALIZE_DEPLOY_NOT_ALLOWED"') == 1
    assert fsrc.count('"FINALIZE_PUBLISH_POLICY_INVALID"') == 1 and fsrc.count("def finalize_publish_policy(") == 1
