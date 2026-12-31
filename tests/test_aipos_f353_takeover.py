"""AIPOS-F353 R3: 总顾问凭 Owner 委托接手另一项目的卡(判定唯一实现 handoff_takeover)。

夹具 = F134 双顾问靶场(治理根与产品仓分离、按 token 定身份的进程内真门)+ F306 总顾问凭据与委托。全部在 tmp_path。

门侧放行受托方的两处接线在 tools/mcp_server/tools.py(本卡车道外, 待单独合入); 这里由 gate_wired 把同样两处接到产品函数
gate_driver_identity / seat_identities, 产品接上之后该夹具自动不再替换。
"""
from __future__ import annotations

import inspect
import io
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f134_multi_advisor_lane_envelope as f134  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401
from test_aipos_f134_multi_advisor_lane_envelope import two  # noqa: E402,F401
from test_aipos_f306_master_advancer_and_rebind import MASTER_LOOP, OWNER_CAP, _loop_env  # noqa: E402
from tools.aipos_cli import handoff as hf  # noqa: E402
from tools.aipos_cli import handoff_takeover as ht  # noqa: E402
from tools.aipos_cli import owner_delegation as od  # noqa: E402
from tools.aipos_cli.board_adapter import amend_task  # noqa: E402
from tools.aipos_cli.frontmatter import require_frontmatter  # noqa: E402
from tools.aipos_cli.loop_driver import exit_code_for, load_loop_contract, run_loop  # noqa: E402
from tools.aipos_cli.loop_run_record import LoopRunRecorder  # noqa: E402
from tools.aipos_cli.queue_mutation import mutate_queue_task  # noqa: E402

CARD, ORIGINAL = f134.OAK_CARD, f134.ADV_OAK
MASTER = "lybra-advisor.hub.h1"  # 来自另一个项目的总顾问


@pytest.fixture
def field(two, monkeypatch):  # noqa: F811
    """一张由 oak 顾问派发、由 oak 顾问的信封覆盖的待办卡 + 总顾问凭据。"""
    home = _loop_env(two, monkeypatch, token_role_class="lybra-advisor")
    token = next(t for t, c in f134.CAPS.items() if c.get("agent_instance") == MASTER_LOOP)
    monkeypatch.setitem(f134.CAPS, token, {**f134.CAPS[token], "agent_instance": MASTER})
    conn = Path(two.conn)
    conn.write_text(conn.read_text(encoding="utf-8").replace(MASTER_LOOP, MASTER), encoding="utf-8")
    f134._lane_card(two.gov, CARD, "oak")
    card = next((two.gov / "5_tasks/queue/pending").glob("*.md"))
    card.write_text(re.sub(r"created_by: .*", f"created_by: {ORIGINAL}", card.read_text(encoding="utf-8")), encoding="utf-8")
    from tools.aipos_cli.custom_roles import register_custom_role

    register_custom_role(two.gov, "advisor-oak", "advisor", by="fixture", reason="fixture")
    init_governance_repo(two.gov)
    two.deleg_home, two.project = home, json.loads((two.gov / "project.json").read_text(encoding="utf-8"))["project"]
    return two


@pytest.fixture
def gate_wired(monkeypatch):
    """门侧接线(tools/mcp_server/tools.py)不在本卡车道: 这里在夹具内按同样判定接上; 门已接线时直接用真实的门。"""
    from tools.mcp_server import tools as gate

    if "handoff_takeover" in inspect.getsource(gate):
        return
    own = gate._driver_token_identity

    def driver(cap):
        root, instance = gate._repo_root(), str(cap.get("agent_instance") or "")
        return own(cap) or ("advisor" if ht.is_master(root, instance) and ht.delegation_for(root, instance).get("allowed") else None)

    monkeypatch.setattr(gate, "_driver_token_identity", driver)
    original = gate._match_envelope_for_identities

    def match(repo_root, *, snapshot, task_id, identities, **kw):
        seat = ht.seat_identities(repo_root, need_takeover=True, actor=str(gate._capability_token().get("agent_instance") or ""),
                                  task_id=str(snapshot.get("task_id") or task_id))
        return original(repo_root, snapshot=snapshot, task_id=task_id, identities=[*identities, *seat], **kw)

    monkeypatch.setattr(gate, "_match_envelope_for_identities", match)


def _delegate(field, **kw) -> str:
    out = od.issue_delegation(field.deleg_home, **{"delegate_instance": MASTER, "projects": [field.project], "owner_intent_ref": "f353-owner-words",
                                             "issuer_capability": OWNER_CAP, "dry_run": False, **kw})
    assert out["ok"], out
    return str(out["delegation_id"])


def _loop(field, actor: str, **kw):
    out = io.StringIO()
    res = run_loop(CARD, field.gov, actor=actor, out=out, **{"watch": f90._agent_watch(field, []), "interval": 0.05, "max_wait": 5, "max_steps": 30, **kw})
    return res, out.getvalue()


def _kinds(field) -> list[str]:
    return [r["kind"] for r in sorted(hf.list_handoffs(field.gov, task_id=CARD), key=lambda r: r["created_at"])]


def _tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in (root / "5_tasks").rglob("*") if p.is_file()}


def test_master_takes_a_card_to_the_end_and_gives_it_back(field, gate_wired):
    delegation = _delegate(field)
    res, text = _loop(field, MASTER)
    assert (res.exit_code, res.outcome) == (0, "completed"), text
    taken, given = sorted(hf.list_handoffs(field.gov, task_id=CARD), key=lambda r: r["kind"])
    # 是谁、凭什么、原来是谁、何时归还
    assert (taken["kind"], taken["from_actor"], taken["delegation_id"], taken["original_advisor"], taken["owner_intent_ref"]) == (
        "takeover", MASTER, delegation, ORIGINAL, "f353-owner-words")
    assert (given["kind"], given["from_actor"], given["in_reply_to"], given["to_instance"]) == ("takeover_return", MASTER, taken["handoff_id"], ORIGINAL)
    assert given["created_at"] >= taken["created_at"] == given["taken_over_at"]
    assert ht.current_takeover(field.gov, CARD) is None
    run = require_frontmatter(Path(res.run_record))[0]
    assert (run["driver"], run["driver_mode"], run["delegation_id"]) == (MASTER, "delegated_master_advancer", delegation)
    # 门上每一步都以总顾问自己的凭据提交, 不冒用原顾问; 审计仍由审计实例认领并出裁决
    assert {who for _verb, who in f134.TokenGate.calls} == {MASTER}
    verdicts = list((field.gov / "5_tasks/records").rglob("verdict_*.md"))
    assert verdicts and all(require_frontmatter(v)[0].get("auditor", require_frontmatter(v)[0].get("agent_instance")) != MASTER for v in verdicts)
    from tools.aipos_cli.handoff_cli import entry_view

    assert [i["kind"] for i in entry_view(field.gov, ORIGINAL)["inbound"]] == ["takeover_return"]  # 原顾问开工即见归还
    assert ht._runs(field.gov, CARD)[0]


def _none(field):
    return "DELEGATION_NOT_FOUND"


def _revoked(field):
    assert od.revoke_delegation(field.deleg_home, delegation_id=_delegate(field), reason="x", revoked_by="owner")["ok"]
    return "DELEGATION_REVOKED"


def _expired(field):
    _delegate(field, expires_at="2026-01-02T00:00:00Z")
    return "DELEGATION_EXPIRED"


def _other_project(field):
    _delegate(field, projects=["another"])
    return "DELEGATION_PROJECT_NOT_COVERED"


def _other_op(field):
    _delegate(field, allowed_ops=["project_new"])
    return "DELEGATION_OP_NOT_ALLOWED"


@pytest.mark.parametrize("case", [_none, _revoked, _expired, _other_project, _other_op])
def test_without_a_valid_delegation_only_reading_and_answering(field, gate_wired, case):
    code = case(field)
    before = _tree(field.gov)
    with pytest.raises(hf.HandoffError) as exc:
        ht.take_over(field.gov, task_id=CARD, actor=MASTER, confirm=True)
    assert exc.value.code == "TAKEOVER_REFUSED"
    for lang in ("zh", "en"):
        said = exc.value.localized(lang)
        assert code in said and f"lybra owner delegate issue --delegate {MASTER} --projects {field.project}" in said
    assert not re.search(r"[一-鿿]", exc.value.localized("en").split("lybra owner delegate")[0]), exc.value.localized("en")
    res, _text = _loop(field, MASTER)
    assert res.exit_code == exit_code_for(load_loop_contract(), "not_derivable") and code in res.message
    out = mutate_queue_task(field.gov, "withdraw", task_id=CARD, actor=MASTER, reason="x", dry_run=True)
    assert any(code in r for r in out["blocking_reasons"]), out["blocking_reasons"]
    assert _tree(field.gov) == before  # 零写入
    asked = hf.write_handoff(field.gov, task_id=CARD, kind="escalation", from_actor=ORIGINAL, to_role="lybra-advisor", summary="求助", confirm=True)
    from tools.aipos_cli.aipos_cli import main

    assert main(["--workspace-root", str(field.gov), "handoff", "reply", "--handoff-id", asked["handoff_id"], "--from-actor", MASTER, "--summary", "看过了",
                 "--confirm"]) == 0


def test_original_advisor_at_work_blocks_takeover(field, gate_wired):
    _delegate(field)
    recorder = LoopRunRecorder(field.gov, CARD, driver=ORIGINAL, contract=load_loop_contract(), warn=lambda _m: None)
    before = _tree(field.gov)
    with pytest.raises(hf.HandoffError) as exc:
        ht.take_over(field.gov, task_id=CARD, actor=MASTER, confirm=True)
    said = exc.value.localized("zh")
    assert ORIGINAL in said and recorder.run_id in said and "lybra handoff write" in said
    assert _tree(field.gov) == before
    recorder.end(outcome="interrupted", exit_code=3, reason="interrupted", message="停")
    assert ht.take_over(field.gov, task_id=CARD, actor=MASTER, confirm=True)["original_advisor"] == ORIGINAL


def test_only_one_side_can_change_the_card(field, gate_wired):
    delegation = _delegate(field)

    def withdraw(actor: str) -> list[str]:
        return mutate_queue_task(field.gov, "withdraw", task_id=CARD, actor=actor, reason="x", dry_run=True)["blocking_reasons"]

    def amend(actor: str) -> str:
        return json.dumps(amend_task(task_id=CARD, actor=actor, amendments={"title": "新标题"}, amendment_reason="x", repo_root=field.gov),
                          ensure_ascii=False)

    assert any("还没有接手" in r for r in withdraw(MASTER)) and "还没有接手" in amend(MASTER)
    assert withdraw(ORIGINAL) == [] and "正由" not in amend(ORIGINAL)
    ht.take_over(field.gov, task_id=CARD, actor=MASTER, reason="原顾问解决不了", confirm=True)
    assert ht.take_over(field.gov, task_id=CARD, actor=MASTER, confirm=True)["already"] and _kinds(field) == ["takeover"]
    assert withdraw(MASTER) == [] and "正由" not in amend(MASTER)
    assert any(MASTER in r and delegation in r for r in withdraw(ORIGINAL)) and "正由" in amend(ORIGINAL)
    res, text = _loop(field, ORIGINAL)
    assert res.exit_code == exit_code_for(load_loop_contract(), "not_derivable") and MASTER in res.message, text
    with pytest.raises(hf.HandoffError):
        ht.give_back(field.gov, task_id=CARD, actor=ORIGINAL, confirm=True)
    assert withdraw("exec.lybra.test") == withdraw("owner") == []  # 其余角色照旧由各自的规则管
    ht.give_back(field.gov, task_id=CARD, actor=MASTER, confirm=True)
    assert withdraw(ORIGINAL) == [] and any("还没有接手" in r for r in withdraw(MASTER))
    assert ht.give_back(field.gov, task_id=CARD, actor=MASTER, confirm=True)["none"]
    # 委托一撤销, 接手随即失效, 不挡原顾问
    ht.take_over(field.gov, task_id=CARD, actor=MASTER, confirm=True)
    assert od.revoke_delegation(field.deleg_home, delegation_id=delegation, reason="x", revoked_by="owner")["ok"]
    assert withdraw(ORIGINAL) == [] and ht.current_takeover(field.gov, CARD) is None


def test_takeover_never_widens_what_the_project_signed(field, gate_wired):
    """原顾问自己的信封盖不住这张卡 = 总顾问接手也推不动, 没推进任何步就归还。"""
    _delegate(field)
    (field.gov / "5_tasks/policies" / f"{f134.POL_OAK}.md").unlink()
    res, text = _loop(field, MASTER)
    assert res.exit_code == exit_code_for(load_loop_contract(), "no_envelope"), text
    assert _kinds(field).count("takeover") == _kinds(field).count("takeover_return") == 1 and not f134.TokenGate.calls


def test_master_keeps_the_card_when_the_loop_stops_midway(field, gate_wired):
    _delegate(field)
    res, text = _loop(field, MASTER, watch=f134._stop_watch, max_wait=1)
    assert res.exit_code not in (0,) and ht.current_takeover(field.gov, CARD)["from_actor"] == MASTER, text
    assert f"lybra handoff giveback --task-id {CARD} --actor {MASTER} --confirm" in text


def test_command_line_takeover_and_giveback(field, capsys, monkeypatch):
    from tools.aipos_cli.aipos_cli import main

    monkeypatch.setenv("LYBRA_LANG", "zh")
    _delegate(field)
    argv = ["--workspace-root", str(field.gov), "handoff"]
    assert main([*argv, "takeover", "--task-id", CARD, "--actor", MASTER]) == 0
    assert "预演" in capsys.readouterr().out and _kinds(field) == []
    assert main([*argv, "takeover", "--task-id", CARD, "--actor", MASTER, "--confirm"]) == 0
    assert f"lybra loop --task-id {CARD} --actor {MASTER}" in capsys.readouterr().out
    assert main(["--workspace-root", str(field.gov), "next"]) == 0
    assert "【接手】由总顾问推进中的卡" in capsys.readouterr().out
    assert main([*argv, "giveback", "--task-id", CARD, "--actor", MASTER, "--confirm"]) == 0
    assert ORIGINAL in capsys.readouterr().out and sorted(_kinds(field)) == ["takeover", "takeover_return"]
    assert main([*argv, "takeover", "--task-id", "NOPE-1", "--actor", MASTER, "--confirm"]) == 1
    assert main([*argv, "takeover", "--task-id", CARD, "--actor", ORIGINAL, "--confirm"]) == 1  # 项目顾问不是可受托角色


def test_master_needs_no_delegation_in_its_own_project(field):
    own = f"lybra-advisor.{field.project}.h9"
    assert ht.change_refusal(field.gov, CARD, own) is None
    assert ht.change_refusal(field.gov, CARD, MASTER) is not None
    assert ht.card_role_gate(field.gov, CARD, own, "advisor")["ok"] is False  # 返工 / 打回仍须项目顾问, 或持接手记录


def test_borrowed_authority_needs_a_takeover_record(field):
    """只有委托、没有接手记录: 门不借给它原顾问的授权范围, 返工 / 打回也不放行; 接手后可以, 归还后收回。"""
    _delegate(field)

    def allowed() -> tuple[bool, bool]:
        return bool(ht.seat_identities(field.gov, actor=MASTER, task_id=CARD, need_takeover=True)), ht.card_role_gate(field.gov, CARD, MASTER, "advisor")["ok"]

    assert allowed() == (False, False)
    ht.take_over(field.gov, task_id=CARD, actor=MASTER, confirm=True)
    assert allowed() == (True, True)
    assert ht.card_role_gate(field.gov, CARD, ORIGINAL, "advisor")["ok"] is False
    ht.give_back(field.gov, task_id=CARD, actor=MASTER, confirm=True)
    assert allowed() == (False, False) and ht.card_role_gate(field.gov, CARD, ORIGINAL, "advisor")["ok"] is True


def test_missing_delegation_record_directory_is_not_permission(field, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr(od, "resolve_driver_delegation", broken)
    assert ht.delegation_for(field.gov, MASTER)["allowed"] is False
    assert ht.seat_identities(field.gov, actor=MASTER, task_id=CARD) == []
