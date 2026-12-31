"""AIPOS-F352: 审过并合入的代码在同一张卡里部署到测试环境(卡面 test_deploy, 走 F349 的服务发布)。

假服务、假 ssh 与「主机」都在本机临时目录(tests/service_release_rig.py), 不连任何远程。
"""
from __future__ import annotations

import json
import os
import time

import pytest

import milestone_rig as mr
import service_release_rig as sr
from milestone_rig import records
from test_aipos_f73d_loop_driver import init_governance_repo
from tools.aipos_cli import card_deploy
from tools.aipos_cli import milestone_loop as ml
from tools.aipos_cli.loop_driver import load_loop_contract

CODES = {k: v["code"] for k, v in load_loop_contract()["exit_codes"].items()}
CARD = "PROBE-A"
DEPLOY = {"target": sr.TARGET, "package": "app-2.py"}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    rig = mr.build(tmp_path, monkeypatch)
    data = json.loads((rig.gov / "project.json").read_text(encoding="utf-8"))
    data["repos"] = {"default": "web", "items": {"web": str(rig.code_repo)}}
    mr._write(rig.gov / "project.json", json.dumps(data))
    sr.f251._fake_ssh(tmp_path, monkeypatch)
    rig.svc = sr.Rig({"tmp": tmp_path, "gov": rig.gov})
    rig.svc.start()
    init_governance_repo(rig.gov)
    rc, out, err = rig.svc.declare()
    assert rc == 0, out + err
    yield rig
    rig.svc.close()


def _ready(rig, plan: dict | None = None, **card) -> None:
    mr.code_card(rig, CARD, "a", **{"test_deploy": DEPLOY, **card})
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    mr._git(rig.gov, "add", "-A")
    mr._git(rig.gov, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "cards")
    mr._git(rig.gov, "push", "-q")
    mr.set_plan(rig, {"build": {CARD: str(rig.svc.package("2"))}, **(plan or {})})


def _deployments(rig) -> list[dict]:
    return [mr.nr._read_frontmatter(p) for p in (rig.gov / "5_tasks" / "records" / "deployments").rglob("deployment_*.md")]


def test_merged_code_is_deployed_to_the_test_environment_in_the_same_card(rig, monkeypatch):
    _ready(rig)
    result, lines = mr.drive(rig, monkeypatch)
    log = (ml.run_dir(rig.gov, mr.MILESTONE) / f"{CARD}.log").read_text(encoding="utf-8")
    assert result.exit_code == 0 and rig.svc.wait_up().startswith("version=2"), "\n".join(lines) + log
    (record,) = _deployments(rig)
    merge = mr.nr._read_frontmatter(records(rig, "finalizations", CARD)[0])["merge_commit"]
    assert record["commit"] == merge and record["production_changed"] is False and record["outcome"] == "active"
    assert log.index("run finalize") < log.index("run deploy") < log.index("run close"), log
    assert rig.svc.started() == ["1", "2"]


@pytest.mark.parametrize("moment", ["switch", "deploy"])
def test_killed_around_the_switch_never_deploys_twice(rig, moment):
    _ready(rig, {"die_after": moment, "die_card": CARD})
    assert mr.drive_process(rig).returncode == -9
    assert len(_deployments(rig)) == (0 if moment == "switch" else 1) and not records(rig, "closures", CARD)
    done = mr.drive_process(rig)
    assert done.returncode == 0, done.stdout + done.stderr
    assert rig.svc.started() == ["1", "2"] and len(_deployments(rig)) == 1
    assert len(records(rig, "finalizations", CARD)) == 1 and len(records(rig, "closures", CARD)) == 1


def test_changed_parameters_stop_before_the_switch_and_the_merge_stands(rig, monkeypatch):
    _ready(rig)
    rig.svc.config.write_text("db: {}\n", encoding="utf-8")  # 服务启动后有人改了配置文件
    os.utime(rig.svc.config, (time.time() + 5,) * 2)
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    stop = result.stops[0]
    assert result.exit_code == CODES["milestone_stopped"] and stop.subject == CARD and stop.who == "顾问", text
    assert "代码已合入" in stop.why and "--accept=--config.location" in stop.why and "--reason" in stop.todo, text
    assert rig.svc.started() == ["1"] and not _deployments(rig)
    assert mr._git(rig.code_repo, "show", "main:a/service.py") == "VALUE = 1" and records(rig, "finalizations", CARD)
    # 顾问核过这处改动, 自己预演一份; 重跑直接执行它
    merge = mr.nr._read_frontmatter(records(rig, "finalizations", CARD)[0])["merge_commit"]
    assert f"release plan --task-id {CARD} --target {sr.TARGET} --commit {merge} --package " in stop.todo, text
    done = mr.advisor_cli(rig, "release", "plan", "--task-id", CARD, "--target", sr.TARGET, "--commit", merge, "--actor", mr.DRIVER,
                          "--package", str(rig.tmp / "app-2.py"), "--accept=--config.location", "--reason", "配置改动已核对")
    assert done.returncode == 0, done.stdout + done.stderr
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == 0 and rig.svc.started() == ["1", "2"], "\n".join(lines)
    assert len(records(rig, "finalizations", CARD)) == 1


def test_missing_build_output_is_named_and_the_step_can_be_dropped(rig, monkeypatch):
    _ready(rig, {"build": {}})
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == CODES["milestone_stopped"] and "没有登记过的构建产物" in result.stops[0].why, "\n".join(lines)
    done = mr.advisor_cli(rig, "queue", "amend", "--task-id", CARD, "--restricted", "--actor", mr.DRIVER, "--amendments", '{"test_deploy": {}}',
                          "--amendment-reason", "这次不部署")
    assert done.returncode == 0, done.stdout + done.stderr
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == 0 and rig.svc.started() == ["1"], "\n".join(lines)


def test_only_a_declared_test_service_of_the_same_repository_is_accepted(rig):
    card = {"task_id": CARD, "project": "lybra", "lane": {"repo": str(rig.code_repo), "paths": ["a/"], "roles": ["executor"]}}

    def why(value, **over) -> str:
        return " ".join(card_deploy.problems({**card, **over, "test_deploy": value}, rig.gov))

    assert why(DEPLOY) == "" and why({}) == "" and card_deploy.problems(card, rig.gov) == []
    assert "test_deploy" in why("api") and "test_deploy" in why({"target": "api", "host": "x"})
    assert why({"target": "nowhere"})
    path = rig.gov / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["release_targets"][sr.TARGET]["environment"] = "production"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert "测试环境" in why(DEPLOY)
    from tools.aipos_cli.release_target import ReleaseTargetError

    mr.code_card(rig, CARD, "a", test_deploy=DEPLOY)
    with pytest.raises(ReleaseTargetError, match="测试环境"):
        card_deploy.deploy_card(rig.gov, task_id=CARD, actor=mr.EXEC)


def test_a_newer_version_that_contains_the_commit_is_not_replaced_by_the_older_one(rig, monkeypatch):
    _ready(rig)
    old = mr._git(rig.code_repo, "rev-parse", "main")
    assert mr.drive(rig, monkeypatch)[0].exit_code == 0
    assert card_deploy.deployed(rig.gov, sr.TARGET, old, rig.code_repo)
    mr._write(rig.code_repo / "later.txt", "x\n")
    mr._git(rig.code_repo, "add", "later.txt")
    mr._git(rig.code_repo, "commit", "-q", "-m", "later")
    assert card_deploy.deployed(rig.gov, sr.TARGET, mr._git(rig.code_repo, "rev-parse", "main"), rig.code_repo) is None


def test_a_card_that_deploys_is_always_audited_and_its_host_must_be_granted(rig, monkeypatch):
    from tools.aipos_cli import auto_check, deployment_authorization

    mr.code_card(rig, CARD, "a", test_deploy=DEPLOY)
    view_cards = {CARD: {"metadata": mr.nr._read_frontmatter(rig.gov / "5_tasks" / "queue" / "pending" / f"{CARD.lower()}.md"), "queue_state": "pending"}}
    # 项目授权含代码车道但不含部署主机 = 启动时就说缺主机, 并给扩大命令
    auth = _grant(rig, hosts=[])
    coverage = ml.check_coverage(rig.gov, view_cards, actor=mr.DRIVER, role="advisor", policy_id=auth)
    assert not coverage.ok and sr.f251.HOST in coverage.reasons[0][1] and f"--host {sr.f251.HOST}" in " ".join(coverage.commands), coverage
    # 单卡推进走到部署这一步也同样停下, 交 Owner 扩大
    from tools.aipos_cli import release_target as rt

    monkeypatch.setattr(rt, "_latest_claim_ref", lambda *a: auth)
    monkeypatch.setattr(card_deploy, "merged_commit", lambda *a: mr._git(rig.code_repo, "rev-parse", "main"))
    with pytest.raises(rt.ReleaseTargetError) as refused:
        card_deploy.deploy_card(rig.gov, task_id=CARD, actor=mr.EXEC)
    told = card_deploy.stopped_message(rig.gov, CARD, refused.value)
    assert told.startswith("RELEASE_NOT_AUTHORIZED: ") and f"--host {sr.f251.HOST}" in told and rig.svc.started() == ["1"], told
    _grant(rig, hosts=[sr.f251.HOST], action="extend")
    assert ml.check_coverage(rig.gov, view_cards, actor=mr.DRIVER, role="advisor", policy_id=auth).ok
    # 低档改动也不走自动检查
    monkeypatch.setattr(mr.nr, "return_record_subject", lambda *a: {"commit_sha": "a" * 40, "base_sha": "b" * 40, "tree_hash": "c" * 40})
    monkeypatch.setattr(auto_check, "classify_change", lambda *a, **k: {"tier": auto_check.risk_tier_order()[0], "reasons": []})
    monkeypatch.setattr(deployment_authorization, "audited_range_declaration", lambda: {"base_key": "base_sha"})
    fm = view_cards[CARD]["metadata"]
    assert auto_check.assess(rig.gov, CARD, fm, "r")["code"] == "test_deploy"
    assert auto_check.assess(rig.gov, CARD, {**fm, "test_deploy": {}}, "r")["code"] == "no_commands"


def _grant(rig, *, hosts: list[str], action: str = "grant") -> str:
    from tools.aipos_cli import autonomy_policy as ap
    from tools.aipos_cli.board_adapter import record_owner_decision

    block = ap.authorization_block(rig.gov, action=action, lanes=[{"repo": "web", "task_modes": ["code"], "drivers": [mr.DRIVER]}],
                                   hosts=["test", *hosts],
                                   zones_open=[], max_tasks=10, expires_at="2999-01-01T00:00:00Z")
    payload = {"decision_id": f"grant-{block['authorization_id']}-r{int(block['base_revision']) + 1:04d}", "project_authorization": block,
               "actor": "owner", "decided_by_ref": "owner"}
    preview = record_owner_decision(payload, dry_run=True, repo_root=rig.gov, actor="owner")
    assert not preview.get("blocking_reasons"), preview
    mr._write(rig.gov / preview["data"]["authorization_path"], preview["data"]["authorization_markdown"])
    return str(block["authorization_id"])
