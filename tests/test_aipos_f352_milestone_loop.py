"""AIPOS-F352: `lybra loop --milestone` 推进一个里程碑到达标, 或停下并一次说清。

单卡推进是真实子进程(tests/milestone_rig.py), 门与执行体 / 审计体是本机替身; 不连远程、不起模型。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import milestone_rig as mr
from milestone_rig import MILESTONE, records
from test_aipos_f73d_loop_driver import init_governance_repo
from tools.aipos_cli import milestone_loop as ml
from tools.aipos_cli import next_resolver as nr
from tools.aipos_cli.loop_driver import load_loop_contract

CODES = {k: v["code"] for k, v in load_loop_contract()["exit_codes"].items()}
ALL = ["PROBE-A", "PROBE-B", "PROBE-C", "PROBE-D", "PROBE-E"]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return mr.build(tmp_path, monkeypatch)


def _calls(rig) -> list[tuple[str, str]]:
    """子进程执行过的产品命令(动词, 卡), 按先后。"""
    out = []
    for line in (rig.tmp / "calls.log").read_text(encoding="utf-8").splitlines():
        rc, *cmd = json.loads(line)
        if rc == 0 and "--task-id" in cmd:
            verb = cmd[2] if cmd[1] in ("queue", "audit") else "ingest " + cmd[cmd.index("--kind") + 1] if cmd[1] == "artifact" else cmd[1]
            out.append((verb, cmd[cmd.index("--task-id") + 1]))
    return out


def _once_each(rig, cards: list[str]) -> None:
    """没有重复认领、交回、合入、结案。"""
    calls = _calls(rig)
    for verb in ("claim", "finalize", "close"):
        for card in cards:
            assert calls.count((verb, card)) <= 1, (verb, card, calls)
    for card in cards:
        assert len(records(rig, "claims", card)) == 1 and len(records(rig, "returns", card)) == 1, card
        assert len(records(rig, "finalizations", card)) == (0 if card in ("PROBE-B", "PROBE-E") else 1), card


def _merges(rig) -> list[str]:
    return mr._git(rig.code_repo, "log", "--format=%s", "main").splitlines()


# ===========================================================================
# 验收 1: 一条命令走完
# ===========================================================================

def test_five_mixed_cards_close_with_one_command(rig, monkeypatch):
    mr.five_cards(rig)
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    assert result.exit_code == 0 and result.outcome == "completed", text
    assert result.closed == ALL and result.progress == {"met": 2, "total": 2, "done": 5, "cards": 5}
    assert "roadmap" in result.commands[0] and "--confirm" in result.commands[0]  # 标完成仍由 Owner 确认
    assert "status: active" in (rig.gov / "governance" / "roadmap.yaml").read_text(encoding="utf-8")
    _once_each(rig, ALL)
    # 先后: 依赖结案之后才开始; A 与 B 同时在跑
    at = {c: next(i for i, x in enumerate(lines) if x.startswith(f"{c}「")) for c in ALL}
    done = {c: next(i for i, x in enumerate(lines) if x.startswith(f"{c}: 已结案")) for c in ALL}
    for card, deps in {"PROBE-C": ["PROBE-A"], "PROBE-D": ["PROBE-B"], "PROBE-E": ["PROBE-C", "PROBE-D"]}.items():
        assert all(done[d] < at[card] for d in deps), text
    assert max(at["PROBE-A"], at["PROBE-B"]) < min(done["PROBE-A"], done["PROBE-B"])
    # 重跑同一条命令: 不再起任何卡
    before = _calls(rig)
    again, _lines = mr.drive(rig, monkeypatch)
    assert again.exit_code == 0 and _calls(rig) == before


# ===========================================================================
# 验收 2: 审计不通过
# ===========================================================================

def test_a_failed_audit_stops_only_what_depends_on_it_and_a_rerun_finishes(rig, monkeypatch):
    mr.five_cards(rig)
    mr.set_plan(rig, {"verdict": {"PROBE-A": ["FAIL", "PASS"]}})
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    assert result.exit_code == CODES["milestone_stopped"] and result.closed == ["PROBE-B", "PROBE-D"], text
    stop = {s.subject: s for s in result.stops}
    assert set(stop) == {"PROBE-A", "PROBE-C", "PROBE-E"}, text
    assert stop["PROBE-A"].kind == "card" and stop["PROBE-A"].who == "顾问" and "FAIL" in stop["PROBE-A"].why, text
    assert "queue rework --task-id PROBE-A" in stop["PROBE-A"].todo and "lybra kickoff --task-id PROBE-A" in stop["PROBE-A"].todo, text
    assert not stop["PROBE-C"].who and "PROBE-A" in stop["PROBE-C"].why
    assert result.resume in lines[-1]
    # 顾问登记返工并派人改完后, 重跑同一条命令
    _register_rework(rig, "PROBE-A")
    mr.executor_work(rig, "PROBE-A", value=2)
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == 0 and result.closed == ALL, "\n".join(lines)
    assert len(records(rig, "claims", "PROBE-A")) == 1 and len(records(rig, "finalizations", "PROBE-A")) == 1
    assert mr._git(rig.code_repo, "show", "main:a/service.py") == "VALUE = 2"


def _register_rework(rig, card: str) -> None:
    verdict = nr._read_frontmatter(records(rig, "audit_verdicts", card)[-1])["verdict_id"]
    _cli(rig, "queue", "rework", "--task-id", card, "--actor", mr.DRIVER, "--verdict-ref", verdict, "--focus-items", '["改取值"]',
         "--acceptance-criteria", '["取值为 2"]', "--confirm")


def _cli(rig, *argv: str) -> None:
    """顾问自己运行的产品命令(门请求进程内处理)。"""
    done = mr.advisor_cli(rig, *argv)
    assert done.returncode == 0, done.stdout + done.stderr


def test_rerun_before_the_rework_is_back_waits_for_it(rig, monkeypatch):
    """登记返工后、交回还没落盘就重跑: 接着等, 不再以同一个原因停。"""
    mr.code_card(rig, "PROBE-A", "a")
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    init_governance_repo(rig.gov)
    mr.set_plan(rig, {"verdict": {"PROBE-A": ["FAIL", "PASS"]}})
    result, _lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == CODES["milestone_stopped"]
    _register_rework(rig, "PROBE-A")
    result, lines = mr.drive(rig, monkeypatch)  # 等待中的替身执行体这时才交回
    assert result.exit_code == 0, "\n".join(lines)


# ===========================================================================
# 验收 3: 被杀后重跑
# ===========================================================================

@pytest.mark.parametrize("verb", ["claim", "return", "finalize", "close"])
def test_killed_after_a_step_the_same_command_carries_on(rig, verb):
    mr.code_card(rig, "PROBE-A", "a")
    mr.docs_card(rig, "PROBE-B", depends_on=["PROBE-A"])
    mr.roadmap(rig)
    init_governance_repo(rig.gov)
    mr.set_plan(rig, {"die_after": verb, "die_card": "PROBE-A"})
    dead = mr.drive_process(rig)
    assert dead.returncode == -9, dead.stdout + dead.stderr
    assert not records(rig, "claims", "PROBE-B")
    done = mr.drive_process(rig)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = _calls(rig)
    assert calls.count(("claim", "PROBE-A")) == 1 and calls.count(("finalize", "PROBE-A")) == 1 and calls.count(("close", "PROBE-A")) == 1, calls
    _once_each(rig, ["PROBE-A", "PROBE-B"])
    assert mr._git(rig.gov, "status", "--porcelain") == ""  # 结案后落账也续完


def test_only_the_driver_is_killed_the_running_card_is_not_started_twice(rig):
    mr.code_card(rig, "PROBE-A", "a")
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    init_governance_repo(rig.gov)
    mr.set_plan(rig, {"die_after": "claim", "die_card": "PROBE-A", "driver_only": True, "slow": 3})
    assert mr.drive_process(rig).returncode == -9
    done = mr.drive_process(rig)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "接着等它, 不另起" in done.stdout and "第 1 次" not in done.stdout, done.stdout
    _once_each(rig, ["PROBE-A"])


# ===========================================================================
# 验收 4: 停因
# ===========================================================================

def _stops(result) -> dict[str, str]:
    return {s.subject: s.why for s in result.stops}


def test_cycle_missing_card_and_outside_dependency_are_named(rig, monkeypatch):
    mr.code_card(rig, "PROBE-A", "a", depends_on=["PROBE-C"])
    mr.code_card(rig, "PROBE-C", "c", depends_on=["PROBE-A"])
    mr.code_card(rig, "PROBE-D", "d", depends_on=["PROBE-GONE"])
    mr.code_card(rig, "PROBE-X", "b", milestone="", criteria=None)
    mr.code_card(rig, "PROBE-F", "f", depends_on=["PROBE-X"])
    mr.docs_card(rig, "PROBE-B")
    mr.roadmap(rig, criteria=(("C1", "代码可用"), ("C2", "说明齐全", "artifact"), ("C3", "没人做的")))
    init_governance_repo(rig.gov)
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    why = _stops(result)
    assert result.exit_code == CODES["milestone_stopped"] and result.closed == ["PROBE-B"], text
    assert "PROBE-A → PROBE-C → PROBE-A" in why["PROBE-A"] and "成环" in why["PROBE-C"]
    assert "PROBE-GONE" in why["PROBE-D"] and "不存在" in why["PROBE-D"]
    assert "PROBE-X" in why["PROBE-F"] and "里程碑外" in why["PROBE-F"]
    assert "没有卡覆盖" in why["C3"]


def test_owner_check_is_handed_to_the_owner(rig, monkeypatch):
    mr.docs_card(rig, "PROBE-B")
    mr.roadmap(rig, criteria=(("C2", "Owner 看过", "owner_check"),))
    init_governance_repo(rig.gov)
    result, lines = mr.drive(rig, monkeypatch)
    stop = result.stops[0]
    assert result.exit_code == CODES["milestone_stopped"] and stop.subject == "C2" and stop.who == "Owner", "\n".join(lines)
    assert "roadmap verify" in stop.todo


def test_short_authorization_moves_nothing_and_asks_once(rig, monkeypatch):
    mr.five_cards(rig)
    mr.policy(rig.gov, mr.CODE_POLICY, "code", max_tasks=2)  # 三张代码卡, 只剩两张额度
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    assert result.exit_code == CODES["no_envelope"] and not (rig.tmp / "calls.log").exists(), text
    assert "还能放行 2 张" in text and len(result.commands) == 1 and "envelope mint" in result.commands[0], text


def test_authorization_that_runs_out_midway_finishes_the_running_card(rig, monkeypatch):
    from datetime import datetime, timedelta, timezone

    mr.code_card(rig, "PROBE-A", "a")
    mr.code_card(rig, "PROBE-C", "c", depends_on=["PROBE-A"])
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    init_governance_repo(rig.gov)
    real = ml.Driver.collect

    def expire(self, tid, code):  # 第一张做完时授权恰好到期
        soon = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mr.policy(rig.gov, mr.CODE_POLICY, "code", expires_at=soon)
        real(self, tid, code)

    monkeypatch.setattr(ml.Driver, "collect", expire)
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    assert result.exit_code == CODES["no_envelope"] and result.closed == ["PROBE-A"], text
    assert "授权中途失效" in text and result.commands and not records(rig, "claims", "PROBE-C"), text
    assert "没有推进任何卡" not in text and "这些卡开不了:\n  - PROBE-C: " in text, text
    # 等人那一步的说明因提到凭据被隐去时, 指到原文所在的日志
    log = ml.run_dir(rig.gov, mr.MILESTONE) / "PROBE-A.log"
    assert "整行已隐去" not in text and f"看 {log} 末尾" in text and "敲 /go" in log.read_text(encoding="utf-8"), text


def test_second_driver_steps_back(rig, monkeypatch):
    mr.docs_card(rig, "PROBE-B")
    mr.roadmap(rig, criteria=(("C2", "说明", "artifact"),))
    init_governance_repo(rig.gov)
    directory = ml.run_dir(rig.gov, MILESTONE)
    with ml.single_driver(directory, "advisor.other"):
        result, lines = mr.drive(rig, monkeypatch)
        assert result.exit_code == CODES["already_running"] and "advisor.other" in lines[-1] and f"pid {os.getpid()}" in lines[-1]
        assert not (rig.tmp / "calls.log").exists()
    result, _lines = mr.drive(rig, monkeypatch)  # 锁随持有者放开, 不留死锁
    assert result.exit_code == 0


def test_owner_pause_stops_that_card_only(rig, monkeypatch):
    mr.code_card(rig, "PROBE-A", "a")
    mr.docs_card(rig, "PROBE-B")
    mr.roadmap(rig)
    init_governance_repo(rig.gov)
    _cli(rig, "queue", "pause", "--task-id", "PROBE-A", "--relayed-by", mr.DRIVER, "--owner-words", "先停, 等方案", "--confirm")
    result, lines = mr.drive(rig, monkeypatch)
    text = "\n".join(lines)
    stop = result.stops[0]
    assert result.closed == ["PROBE-B"] and stop.subject == "PROBE-A" and stop.who == "Owner" and "resume" in stop.todo, text
    assert not records(rig, "claims", "PROBE-A")


# ===========================================================================
# 选卡、并行、入口
# ===========================================================================

def test_overlapping_cards_and_the_default_limit_run_one_at_a_time(rig, monkeypatch):
    mr.code_card(rig, "PROBE-A", "a", priority="medium")
    mr.code_card(rig, "PROBE-A2", "a", lane={"repo": str(rig.code_repo), "paths": ["a/"], "roles": ["executor"]}, priority="high")
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    init_governance_repo(rig.gov)
    running: list[int] = []
    real = ml.Driver.start

    def start(self, view, tid):
        running.append(len(self.active))
        real(self, view, tid)

    monkeypatch.setattr(ml.Driver, "start", start)
    _result, lines = mr.drive(rig, monkeypatch)
    started = [x.split("「")[0] for x in lines if "开始推进" in x]
    assert started[:2] == ["PROBE-A2", "PROBE-A"] and running == [0] * len(running), "\n".join(lines)


def test_milestone_that_cannot_run_says_so(rig, monkeypatch):
    init_governance_repo(rig.gov)
    result, lines = mr.drive(rig, monkeypatch)
    assert result.exit_code == CODES["not_derivable"] and "还没有路线图" in lines[-1]
    mr.docs_card(rig, "PROBE-B")
    for status, code, word in (("planned", "not_derivable", "roadmap"), ("dropped", "not_derivable", "已放弃"), ("done", "completed", "已标为完成")):
        mr.roadmap(rig, status=status)
        result, lines = mr.drive(rig, monkeypatch)
        assert result.exit_code == CODES[code] and word in lines[-1], (status, lines)


def test_stop_signal_reaches_the_running_cards(rig):
    """停推进进程: 单卡进程一起收口, 重跑续做。"""
    mr.code_card(rig, "PROBE-A", "a")
    mr.roadmap(rig, criteria=(("C1", "代码可用"),))
    init_governance_repo(rig.gov)
    mr.set_plan(rig, {"hold": ["PROBE-A"]})
    proc = mr.start_process(rig)
    marker = rig.tmp / "holding"
    deadline = time.monotonic() + 60
    while not marker.exists() and time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    assert marker.exists(), proc.communicate(timeout=30)
    child_pid = int(marker.read_text())
    proc.terminate()
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == -15 and "重跑同一条命令" in out, out + err
    assert not Path(f"/proc/{child_pid}").exists()
    mr.set_plan(rig, {})
    done = mr.drive_process(rig)
    assert done.returncode == 0, done.stdout + done.stderr
    _once_each(rig, ["PROBE-A"])


def test_cli_rejects_both_and_keeps_the_single_card_form(rig, capsys):
    from tools.aipos_cli.aipos_cli import main

    assert main(["loop", "--task-id", "X-1", "--milestone", "M1", "--workspace-root", str(rig.gov)]) == 2
    assert "--milestone" in capsys.readouterr().err
    assert main(["loop", "--workspace-root", str(rig.gov)]) == 2
    assert "--task-id" in capsys.readouterr().err


def test_texts_have_both_languages_and_every_text_is_used():
    decl = ml.declaration()
    zh, en = decl["texts"]["zh"], decl["texts"]["en"]
    assert set(zh) == set(en) and not [k for k, v in en.items() if any("\u4e00" <= c <= "\u9fff" for c in v)]
    src = "".join((mr.REPO_ROOT / "tools" / "aipos_cli" / f"{n}.py").read_text(encoding="utf-8") for n in ("milestone_loop", "loop_driver"))
    declared = {*decl["restart"]["end_reasons"].values(), *decl["restart"]["end_codes"].values()}
    assert [k for k in zh if f'"{k}"' not in src and f"'{k}'" not in src and k not in declared] == []
