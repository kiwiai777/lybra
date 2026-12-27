"""AIPOS-F335 — 说明与任务卡瘦身, 编号要求不丢失。

靶场全在临时目录(F90 loop 靶场 / F196 pi 靶场: 临时治理根与产品仓分离, 假执行体 + 假审计体), 不碰真实治理根与真实 pi。
  ① 字符上限(按渲染后的文本)与手册一页
  ② 红线零丢失, 规则登记完整, 退役候选由登记推出
  ③ 代码卡 / 文档卡 / 验证卡三种完整闭环, 只靠精简后的说明与开工材料
  ④ 编号核对: 正例、漏一条点名、同会话补一次、补不成照常走完、旧卡不核
  ⑤ 出卡: 模板、长度提醒、自动编号、机器节重写
"""
from __future__ import annotations

import ast
import copy
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402  — 靶场骨架唯一来源
import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f196_validation_to_pi as f196  # noqa: E402
import test_aipos_f197_noncode_pi_completion as f197  # noqa: E402
import test_aipos_f334_file_layout as f334  # noqa: E402
from test_aipos_f169_pi_model_declaration import _real_pi_template, install_fake_pi  # noqa: E402
from test_aipos_f187_kickoff_worktree_cleanup import _cli, _show  # noqa: E402
from test_aipos_f196_validation_to_pi import vrig  # noqa: E402,F401  — pi 靶场夹具
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import AUDITOR, DRIVER, EXEC  # noqa: E402
from test_aipos_f90_loop_one_stage import AUDIT, TASK, rig  # noqa: E402,F401
import tools.schema_loader as sl  # noqa: E402
from tools.aipos_cli import card_requirements as cr  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.loop_driver import run_loop  # noqa: E402
from tools.aipos_cli.rule_registry import charter_rules, render_red_lines, rule_registry  # noqa: E402
from tools.schema_loader import SchemaLoadError, load_schema  # noqa: E402

ROLES = ("executor", "auditor", "advisor", "lybra-advisor")
REQS = [{"id": "R1", "text": "页面能打开", "source": "Owner 2026-12-25 第 1 段"},
        {"id": "R2", "text": "旧数据照常显示", "source": "Owner 2026-12-25 第 2 段"},
        {"id": "R3", "text": "不改历史卡", "source": "Owner 2026-12-25 第 3 段"}]
CODE = "REQUIREMENTS_UNANSWERED"


# ---------------------------------------------------------------------------
# ① 字符上限
# ---------------------------------------------------------------------------

def _rendered(role: str, tmp_path: Path) -> str:
    """按最长的常见形态渲染: 长路径治理根 + 仓内工位(渲染后才是执行体真正读到的长度)。"""
    from tools.aipos_cli.charter_render import charter_render_context, render_charter

    gov = tmp_path / "home" / "somebody" / "ai-project-os" / "2_projects" / "a-rather-long-project-name"
    gov.mkdir(parents=True, exist_ok=True)
    (gov / "project.json").write_text(json.dumps({"project": gov.name, "config_version": 1}), encoding="utf-8")
    ctx = charter_render_context(gov, identity={"role": role, "instance": f"x.{gov.name}.some-host", "project": gov.name, "harness_root": str(gov)},
                                 product_commit="0" * 40)
    return render_charter((REPO_ROOT / "agents" / "roles" / role / "AGENTS.md").read_text(encoding="utf-8"), ctx)


def test_rendered_charters_and_manual_stay_within_the_suggested_length(tmp_path):
    from tools.aipos_cli.charter_render import charter_size_guard

    limits = charter_size_guard()["suggested_max_chars"]
    assert {k: limits[k] for k in ("executor", "auditor", "advisor")} == {"executor": 2000, "auditor": 2000, "advisor": 5000}
    sizes = {role: len(_rendered(role, tmp_path)) for role in ROLES}
    manual = len((REPO_ROOT / "agents/skills/advisor-commands/SKILL.md").read_text(encoding="utf-8"))
    _show(f"[①] 渲染后字符数 {sizes}; 命令手册 {manual}")
    assert all(sizes[role] <= limits[role] for role in ROLES), sizes
    assert manual <= 8000


_HISTORY = re.compile(r"AIPOS-F?\d+|(?<![A-Za-z])F\d{2,3}(?!\d)|实撞|事故叙述|20\d\d-\d\d-\d\d")


def test_instructions_carry_no_history(tmp_path):
    """出处、卡号、事故只在规则登记; 章程(渲染物, 渲染标记行除外)、命令手册、随卡技能都不写。"""
    texts = {f"charter:{role}": re.sub(r"<!--.*?-->", "", _rendered(role, tmp_path), flags=re.S) for role in ROLES}
    keep = {"lybra-onboarding", "lybra-master-advisor"}  # 本卡未改的两份专项手册(报告已注明)
    for path in sorted((REPO_ROOT / "agents" / "skills").glob("*/SKILL.md")):
        if path.parent.name not in keep:
            texts[f"skill:{path.parent.name}"] = path.read_text(encoding="utf-8")
    assert len(texts) >= 10
    assert {k: hits for k, t in texts.items() if (hits := _HISTORY.findall(t))} == {}


# ---------------------------------------------------------------------------
# ② 红线与规则登记
# ---------------------------------------------------------------------------

#: 每类红线的正文必须说到的意思(中 / 英); 只查这些, 不锁整句
_MUST_SAY = {
    "production": (("生产", "不可逆", "`lybra release`"), ("production", "`lybra release`")),
    "credentials": (("凭据", "报告"), ("credential", "report")),
    "core_tests": (("测试", "跳过"), ("test", "skip")),
    "boundary": (("项目",), ("project",)),
    "no_self_audit": (("审计", "自己"), ("audit", "yourself")),
}


def test_owner_red_lines_are_spelled_out_in_every_role(tmp_path):
    assert set(rule_registry()["required_categories"]) == set(_MUST_SAY)
    for role in ROLES:
        charter = _rendered(role, tmp_path)
        for lang, side in (("zh", 0), ("en", 1)):
            table = rule_registry()["texts"][lang]
            block = render_red_lines(role, lang)
            for category, words in _MUST_SAY.items():
                rules = [r for r in charter_rules(role) if r.get("category") == category]
                assert rules, (role, category)
                said = " ".join(table[r["id"]] for r in rules)
                assert all(w.lower() in said.lower() for w in words[side]), (role, lang, category, said)
                assert all(table[r["id"]] in block for r in rules)
                if lang == "zh":
                    assert all(table[r["id"]] in charter for r in rules), (role, category)
        assert not re.search(r"[\u4e00-\u9fff]", render_red_lines(role, "en"))


def test_missing_red_line_refuses_to_render(monkeypatch):
    """反向: 登记里拿掉一类红线 = 拒绝渲染, 不出缺红线的章程。"""
    def drop(decl: dict) -> None:
        for rule in decl["rules"]:
            if rule["category"] == "no_self_audit":
                rule["charter_roles"] = [r for r in rule["charter_roles"] if r != "auditor"]

    _declare(monkeypatch, drop)
    assert render_red_lines("executor", "zh")
    with pytest.raises(SchemaLoadError, match="no_self_audit"):
        render_red_lines("auditor", "zh")


def _defined(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    return names | {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}


def test_registry_points_at_real_code_and_real_tests():
    """登记写「由哪段代码执行」就必须真有那段代码, 而且有去掉它会失败的测试。"""
    for rule in rule_registry()["rules"]:
        for ref in rule["enforced_by"]:
            rel, name = ref.split(":", 1)
            assert (REPO_ROOT / rel).is_file() and name in _defined(REPO_ROOT / rel), (rule["id"], ref)
        for ref in rule["tests"]:
            rel, name = ref.split("::", 1)
            assert (REPO_ROOT / rel).is_file() and name.split("::")[-1] in _defined(REPO_ROOT / rel), (rule["id"], ref)
        assert bool(rule["enforced_by"]) == bool(rule["tests"]), rule["id"]


def test_self_audit_is_refused_when_the_verdict_is_written(rig):
    """登记 no_self_audit 的执行代码: 审计实例 = 执行实例 = 裁决写入口点名拒; 换成别的实例没有这条拒因。"""
    from tools.aipos_cli.board_adapter import _build_audit_verdict_preview

    f90._card(rig.gov, TASK, "claimed", claimed_by=EXEC, executor_completed_by=EXEC)
    for auditor, refused in ((EXEC, True), (AUDITOR, False)):
        f78._card(rig.gov, AUDIT, "claimed", assigned=auditor, task_mode="audit",
                  extra={"reviewed_task_id": TASK, "claimed_by": auditor, "audit": "", "audit_by": "", "reviewed_executor_instance": EXEC})
        got = _build_audit_verdict_preview(
            audit_task_id=AUDIT, audit_task_path=None, reviewed_task_id=TASK, actor=auditor, agent_instance=auditor, owner_policy_ref=f90.POLICY,
            audit_claim_id=None, audit_session_id=None, audit_dispatch_record_ref=None, reviewed_return_record_ref=None, verdict_value="PASS",
            findings_summary="x", evidence_refs=[], recommended_next_action=None, owner_waiver_ref=None, repo_root=rig.gov, dry_run=True)
        reasons = [r for r in got["blocking_reasons"] if r.startswith("INDEPENDENCE_FAILED")]
        assert bool(reasons) is refused, (auditor, got["blocking_reasons"])


def test_role_credentials_cannot_move_the_ledger():
    """登记 ledger_by_product / owner_decides 的执行代码: 执行、审计凭据不能认领或裁决; 顾问凭据拿不到 Owner 专属的确认权。"""
    from tools.mcp_server import tools as gate
    from tools.schema_loader import get_role_spec

    def allowed(role: str, verb: str, key: str = "required_scope") -> bool:
        with gate.request_capability_scope({"role": role, "role_class": role, "agent_instance": f"{role}.p.h", "projects": ["p"],
                                            "token_ref": "svc-x", "scopes": list(get_role_spec(role)["scopes"]), "expires_at": "2999-01-01T00:00:00Z"}):
            return gate._verb_scope_allowed(verb, key)

    for role in ("executor", "auditor"):
        assert not allowed(role, "lybra_queue_claim_confirm") and not allowed(role, "lybra_audit_verdict_confirm"), role
    assert allowed("advisor", "lybra_queue_claim_confirm")
    assert not allowed("advisor", "lybra_queue_claim_confirm", "also_requires_scope")


def _retire_candidates() -> set[str]:
    return {r["id"] for r in rule_registry()["rules"] if not r["category"] and not (r["incident"] and r["enforced_by"]) and "owner_ruling" not in r}


def _declare(monkeypatch, change) -> None:
    """登记换成改过的副本(change 就地改 rule_registry)。"""
    decl = copy.deepcopy(load_schema("roles"))
    change(decl["rule_registry"])
    real = sl.load_schema
    monkeypatch.setattr(sl, "load_schema", lambda name, *a, **k: decl if name == "roles" else real(name, *a, **k))


def test_owner_rulings_are_applied_and_no_candidate_is_left():
    """Owner 裁定(AIPOS-F343): 保留的照常写进原有角色的章程, 只留登记的哪份章程都不写, 退役的连文字一起删掉; 没有待定的候选。"""
    rules, texts = {r["id"]: r for r in rule_registry()["rules"]}, rule_registry()["texts"]
    assert _retire_candidates() == set()
    assert len(rules) == 19 and all(set(table) == set(rules) for table in texts.values())
    kept = {"owner_decides": {"advisor", "lybra-advisor"}, "no_retry_after_deny": {"executor", "auditor"},
            "shared_checkout": {"executor", "auditor", "advisor"}, "own_processes": {"executor", "auditor"}}
    registry_only = {"not_the_owner", "tier3_owner_only", "obey_revocation"}
    assert {i: r["owner_ruling"]["in_charter"] for i, r in rules.items() if "owner_ruling" in r} == {**dict.fromkeys(kept, True), **dict.fromkeys(registry_only, False)}
    assert {i: set(rules[i]["charter_roles"]) for i in (*kept, *registry_only)} == {**dict.fromkeys(registry_only, set()), **kept}
    for role in ROLES:
        for lang, table in texts.items():
            block = render_red_lines(role, lang)
            assert {i for i in rules if table[i] in block} == {i for i, r in rules.items() if role in r["charter_roles"]}, (role, lang)


def test_new_rule_without_ruling_is_a_candidate_and_stays_in_force(monkeypatch):
    """写不出事故或执行代码、Owner 又没裁定 = 退役候选, 去留未定前照常写在章程里; 有裁定的与红线类不是候选。"""
    def add(decl: dict) -> None:
        base = {"category": "", "charter_roles": ["executor"], "incident": "", "basis": "x", "enforced_by": [], "tests": []}
        decl["rules"] += [{**base, "id": "undecided"}, {**base, "id": "decided", "owner_ruling": {"in_charter": True, "source": "Owner"}},
                          {**base, "id": "red_line", "category": "boundary"}]
        for table in decl["texts"].values():
            table.update({i: f"text of {i}" for i in ("undecided", "decided", "red_line")})

    _declare(monkeypatch, add)
    assert _retire_candidates() == {"undecided"}
    assert "text of undecided" in render_red_lines("executor", "zh")


@pytest.mark.parametrize("rule_id,change", [
    ("own_processes", {"owner_ruling": "保留"}),
    ("own_processes", {"owner_ruling": {"in_charter": "yes", "source": "Owner"}}),
    ("own_processes", {"owner_ruling": {"in_charter": True, "source": " "}}),
    ("own_processes", {"charter_roles": []}),             # 裁定保留, 却没有角色写它
    ("not_the_owner", {"charter_roles": ["advisor"]}),    # 裁定只留登记, 却又写进章程
    ("not_the_owner", {"enforced_by": []}),               # 不写进章程, 也没有代码执行
])
def test_ruling_that_does_not_match_the_registry_is_refused(monkeypatch, rule_id, change):
    _declare(monkeypatch, lambda decl: next(r for r in decl["rules"] if r["id"] == rule_id).update(change))
    with pytest.raises(SchemaLoadError, match=f"{rule_id} owner_ruling"):
        rule_registry()


# ---------------------------------------------------------------------------
# ③ 三种闭环(假执行体 + 假审计体, 治理根与产品仓分离)
# ---------------------------------------------------------------------------

def _answers(ids: list[str], skip: tuple[str, ...] = ()) -> str:
    return "\n## 逐条结果\n" + "".join(f"- {i}: 已完成, 见证据\n" for i in ids if i not in skip)


def _code_loop(rig, *, requirements=REQS, skip: dict[str, tuple[str, ...]] | None = None) -> tuple[str, dict]:
    """代码卡: 执行体与审计体都只照 `lybra kickoff` 给的材料做(编号也只从那一行取)。"""
    f334._adopted(rig.gov, "new")
    extra = {"requirements": requirements} if requirements else {}
    f90._card(rig.gov, TASK, "pending", created_at=f334._iso(f334.timedelta(seconds=5)), **extra)
    seen: dict = {}

    def answer(task_id: str) -> str:
        asked = re.search(r"要求 (\S+): 报告正文每条以编号起行", seen[f"brief:{task_id}"])
        return _answers(asked.group(1).split("、"), (skip or {}).get(task_id, ())) if asked else ""

    return f334._run(rig, f334._agent_follows_kickoff(rig, seen, extra=answer)), seen


def _notices(gov: Path) -> str:
    """治理记录里的编号提醒(loop 运行记录里的续接登记不算)。"""
    texts = [p.read_text(encoding="utf-8") for p in sorted((gov / "5_tasks" / "records").rglob("*.md")) if "loop_runs" not in p.parts]
    return "\n".join(t for t in texts if CODE in t)


def _closure_text(gov: Path, card: str) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in f90._records(gov, "closures", card))


def _reports_answer(gov: Path, card: str) -> None:
    for name in (card, f"{card}R"):
        report = nr._check_verdict_artifact(gov, name, {"task_mode": "audit", "reviewed_task_id": card} if name != card else {}) or nr.card_report_path(gov, name)
        assert cr.unanswered(report.read_text(encoding="utf-8"), ["R1", "R2", "R3"]) == [], report


def test_code_card_closes_with_lean_instructions(rig):
    text, seen = _code_loop(rig)
    gov = rig.gov
    brief, audit_brief = seen[f"brief:{TASK}"], seen[f"brief:{AUDIT}"]
    _show(f"[③ 代码卡] 执行开工稿 {len(brief)} 字, 审计开工稿 {len(audit_brief)} 字\n{brief}")
    assert "R1、R2、R3" in brief and "R1、R2、R3" in audit_brief
    for role, body in (("executor", brief), ("auditor", audit_brief)):
        assert body.count(render_red_lines(role, "zh")) <= 1  # 红线在章程说一次, 开工稿不另抄
    audit_card = (gov / "5_tasks/queue/completed" / f"{AUDIT.lower()}.md").read_text(encoding="utf-8").split("---\n", 2)[2]
    for name, body in ((TASK, brief), (AUDIT, audit_brief), ("audit card", audit_card)):
        assert re.findall(r"AIPOS-F\d+|实撞", body) == [], name  # 产品写的文案不带历史卡号
    _reports_answer(gov, TASK)
    assert _notices(gov) == "" and (gov / "5_tasks/queue/completed" / f"{TASK.lower()}.md").is_file()
    assert "report_fix" not in text


def _pi_loop(rig, monkeypatch, card: str, policy: str, mode: str, **env):
    _real_pi_template(monkeypatch)
    install_fake_pi(rig.home / "fakepi", monkeypatch)
    monkeypatch.setenv("FAKE_EXEC_MODE", mode)
    monkeypatch.setenv("FAKE_AUDIT_MODE", "work")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    out = io.StringIO()
    res = run_loop(card, rig.gov, actor=DRIVER, policy_id=policy, out=out, interval=0.05, max_wait=90, max_steps=40)
    assert res.exit_code == 0 and res.outcome == "completed", out.getvalue()[-3000:]
    return out.getvalue()


def _docs_card(rig, monkeypatch) -> str:
    card = "PROBE-F335-D1"
    monkeypatch.setattr(f90, "_finalize_double", f197._real_finalize_for({card}))
    f197._docs_policy(rig.gov)
    f197._gov_card(rig.gov, card, audit=True, requirements=REQS)
    init_governance_repo(rig.gov)
    return card


def test_docs_card_closes_with_lean_instructions(vrig, monkeypatch):  # noqa: F811
    card = _docs_card(vrig, monkeypatch)
    _pi_loop(vrig, monkeypatch, card, f197.POL_DOCS, "docs")
    kickoff = (vrig.log / f"{card}.kickoff").read_text(encoding="utf-8")
    for name in (card, f"{card}R"):
        assert not re.findall(r"AIPOS-F\d+|实撞", (vrig.log / f"{name}.kickoff").read_text(encoding="utf-8")), name
    _show(f"[③ 文档卡] /go 开工提示 {len(kickoff)} 字\n{kickoff}")
    assert "R1、R2、R3" in kickoff and "R1、R2、R3" in (vrig.log / f"{card}R.kickoff").read_text(encoding="utf-8")
    _reports_answer(vrig.gov, card)
    assert _notices(vrig.gov) == "" and f90._records(vrig.gov, "closures", card)


def test_validation_card_closes_with_lean_instructions(vrig, monkeypatch):  # noqa: F811
    gov, card = vrig.gov, f196.VAL
    monkeypatch.setattr(f90, "_finalize_double", f196._real_finalize)
    f196._validation_card(vrig, requirements=REQS)
    init_governance_repo(gov)
    assert f196._vr(gov, "set-host", "--host", f196.HOST, "--ssh-alias", f196.ALIAS, "--owner-ref", f196.OWNER_REF, "--actor", DRIVER, "--confirm")[0] == 0
    decl = f196._declare_vr(vrig)
    assert f196._vr(gov, "run-start", "--id", decl, "--candidate", vrig.candidate, "--actor", DRIVER, "--confirm")[0] == 0
    main_before = f78._git(vrig.code_repo, "rev-parse", "main")
    _pi_loop(vrig, monkeypatch, card, f"{f196.POLICY_V}_validation", "validate")
    for name in (card, f"{card}R"):
        assert not re.findall(r"AIPOS-F\d+|实撞", (vrig.log / f"{name}.kickoff").read_text(encoding="utf-8")), name
        body = (gov / "5_tasks/queue/completed" / f"{name.lower()}.md").read_text(encoding="utf-8").split("---\n", 2)[2]
        assert not re.findall(r"AIPOS-F\d+|实撞", body), name
    _reports_answer(gov, card)
    assert f90._records(gov, "closures", card) and _notices(gov) == "" and f78._git(vrig.code_repo, "rev-parse", "main") == main_before


# ---------------------------------------------------------------------------
# ④ 编号核对
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body,missing", [
    ("- R1: 完成\n- R2: 完成\n- R3: 没做, 原因见下\n", []),
    ("| R1 | 完成 |\n| **R2** | 完成 |\n| `R3` | 完成 |\n", []),
    ("### R1\n\n完成\n\n### R2、R3\n\n两条都完成\n", []),
    ("1. R1 完成\n2. R2, R3: 完成\n", []),
    ("r1: ok\nR2: ok\n- [x] R3 ok\n", []),
    ("- R1: 完成\n- R3: 完成\n", ["R2"]),
    ("- R1: 完成\n- R2:\n- R3: 完成\n", ["R2"]),                      # 骨架留空 = 没说明
    ("- R1-R3: 全部完成\n", ["R1", "R2", "R3"]),                       # 范围写法不算逐条
    ("- R1: 完成\n```\nR2: 日志里碰巧有\n```\n- R3: 完成\n", ["R2"]),  # 代码块不算
    ("- R1: 完成\n- R3: 完成\n- R22: 别的编号\n", ["R2"]),
    ("结论: R1 R2 R3 都好\n", ["R1", "R2", "R3"]),
])
def test_unanswered_names_exactly_the_missing_ids(body, missing):
    assert cr.unanswered(body, ["R1", "R2", "R3"]) == missing


def test_missing_id_is_asked_once_in_the_same_session(vrig, monkeypatch):  # noqa: F811
    """执行报告漏 R2: loop 请同一会话补这一条, 不计返工、不停; 补齐后全程没有提醒。"""
    card = _docs_card(vrig, monkeypatch)
    text = _pi_loop(vrig, monkeypatch, card, f197.POL_DOCS, "docs", FAKE_SKIP_IDS="R2")
    first = json.loads((vrig.log / f"{card}.argv.json").read_text(encoding="utf-8"))
    again = json.loads((vrig.log / f"{card}.argv.resume1.json").read_text(encoding="utf-8"))
    assert first[first.index("--session-id") + 1] == again[again.index("--session-id") + 1]
    prompt = (vrig.log / f"{card}.resume1.prompt").read_text(encoding="utf-8")
    _show(f"[④ 补编号指令原文]\n{prompt}\n[loop 行]\n" + "\n".join(ln for ln in text.splitlines() if "R2" in ln))
    assert "没有说明要求 R2。" in prompt and "R1" not in prompt and "R3" not in prompt
    assert not (vrig.log / f"{card}.resume2.prompt").exists()
    _reports_answer(vrig.gov, card)  # 审计报告同样漏 R2 → 同样补齐
    path, _q = nr._find_task_in_queue(vrig.gov, card)
    assert not nr._read_frontmatter(path).get("rework_rounds") and _notices(vrig.gov) == ""


def test_still_missing_after_the_ask_is_named_everywhere_and_never_stops(vrig, monkeypatch):  # noqa: F811
    card = _docs_card(vrig, monkeypatch)
    _pi_loop(vrig, monkeypatch, card, f197.POL_DOCS, "docs", FAKE_SKIP_IDS="R2", FAKE_SKIP_STAY="1")
    gov = vrig.gov
    audit_card = (gov / "5_tasks/queue/completed" / f"{card.lower()}r.md").read_text(encoding="utf-8")
    assert "执行报告没有说明 R2, 请独立核验" in audit_card
    notices = _notices(gov)
    _show("[④ 提醒原文]\n" + "\n".join(ln for ln in notices.splitlines() if CODE in ln))
    assert "要求 R2" in notices and "R1、" not in notices
    closure = _closure_text(gov, card)
    _show("[④ 结案记录]\n" + "\n".join(ln for ln in closure.splitlines() if "R2" in ln))
    assert "结案时仍未说明的要求: R2" in closure
    assert not nr._read_frontmatter(gov / "5_tasks/queue/completed" / f"{card.lower()}.md").get("rework_rounds")


def test_code_card_of_a_subagent_goes_on_with_a_notice(rig):
    """不能由 loop 续接的子 agent: 漏的编号记提醒并点名, 照常派审、裁决、结案; 审计补上自己的说明就不再点审计报告。"""
    _text, _seen = _code_loop(rig, skip={TASK: ("R3",)})
    closure = _closure_text(rig.gov, TASK)
    assert "要求 R3" in _notices(rig.gov) and "结案时仍未说明的要求: R3" in closure
    assert f"{TASK}R/" not in closure
    assert "执行报告没有说明 R3" in (rig.gov / "5_tasks/queue/completed" / f"{AUDIT.lower()}.md").read_text(encoding="utf-8")


def test_old_card_without_ids_runs_as_before(rig):
    text, seen = _code_loop(rig, requirements=None)
    assert all("报告正文每条以编号起行" not in seen[k] for k in (f"brief:{TASK}", f"brief:{AUDIT}"))
    assert _notices(rig.gov) == "" and "仍未说明" not in _closure_text(rig.gov, TASK) and "没有说明" not in text


def test_requirement_notice_is_declared_in_the_shared_refusal_classes():
    """归类接在 F333 的同一张表里(提醒), 不另造一套; 拦截类里没有它。"""
    from tools.aipos_cli.gate_policy import gate_text

    classes = load_schema("transitions")["artifact_ingest"]["refusal_classes"]
    where = [k for k, v in classes.items() if CODE in json.dumps(v, ensure_ascii=False)]
    assert where == ["notice"] or CODE in json.dumps(classes.get("classes", {}).get("notice", {}), ensure_ascii=False), where
    assert cr.coverage_declaration()["notice_code"] == CODE and gate_text("notice", code=CODE, reason="x")


# ---------------------------------------------------------------------------
# ⑤ 出卡
# ---------------------------------------------------------------------------

def test_card_template_has_only_the_five_parts():
    from tools.aipos_cli.draft_writer import default_draft_body

    zh, en = default_draft_body("zh"), default_draft_body("en")
    assert re.findall(r"^## (.+)$", zh, re.M) == ["目标", "背景事实", "边界", "验收", "来源要求"]
    assert len(re.findall(r"^## ", en, re.M)) == 5 and not re.search(r"[\u4e00-\u9fff]", en)


def test_long_card_gets_a_reminder_not_a_refusal():
    from tools.aipos_cli.draft_writer import card_length_notice

    limit = load_schema("card")["body_template"]["suggested_max_chars"]
    assert card_length_notice("短" * limit) == []
    [line] = card_length_notice("长" * (limit + 1))
    _show(f"[⑤ 长度提醒] {line}")
    assert str(limit) in line and str(limit + 1) in line


def test_ids_are_filled_in_and_bad_shapes_are_named():
    card = {"requirements": ["第一条", {"text": "第二条", "source": "原话"}, {"id": "R2", "text": "第三条"}]}
    [note] = cr.number_card(card)
    assert cr.requirement_ids(card) == ["R1", "R3", "R2"] and "R1、R3、R2" in note
    assert card["requirements"][1]["source"] == "原话" and cr.number_card(card) == []
    problems = cr.requirement_problems([{"id": "R1", "text": "a"}, {"id": "R1", "text": "b"}, {"id": "一", "text": "c"}, {"id": "R4"}], lang="zh")
    assert len(problems) == 3 and any("R1 重复" in p for p in problems) and any("第 4 项缺 text" in p for p in problems)
    assert cr.requirement_problems(None) == [] and cr.requirement_problems("x", lang="en")


def test_requirement_without_a_source_gets_a_reminder():
    """每条要求要能指回 Owner 原话: 没写出处的点名提醒, 不拦; 写齐了或旧卡没有编号要求 = 不提醒。"""
    from tools.aipos_cli.draft_validator import validate_draft_metadata

    card = [{"text": "第一条", "source": "Owner 12-25 原话"}, "第二条"]
    result = validate_draft_metadata(REPO_ROOT, {"requirements": card})
    assert [w for w in result["warnings"] if "R2" in w and "出处" in w and "R1" not in w], result["warnings"]
    assert not any("出处" in r for r in result["blocking_reasons"])
    assert cr.source_notices(None) == [] and cr.source_notices([{"id": "R1", "text": "a", "source": "b"}]) == []
    assert "R1" in cr.source_notices([{"id": "R1", "text": "a"}], lang="en")[0]


# ---------------------------------------------------------------------------
# 帮助与声明
# ---------------------------------------------------------------------------

def test_help_notes_cover_what_the_manual_no_longer_says():
    """手册里删掉的参数要点在命令帮助里读得到(中英双语); 每条都挂在真实命令上。"""
    decl = load_schema("verbs")["cli_help_notes"]
    zh, en = decl["notes"]["zh"], decl["notes"]["en"]
    assert set(zh) == set(en) and len(zh) >= 10
    assert not [k for k, v in en.items() if re.search(r"[\u4e00-\u9fff]", json.dumps(v, ensure_ascii=False))]
    for command in sorted(zh):
        proc = subprocess.run([sys.executable, "-m", "tools.aipos_cli", *command.split(), "--help"], cwd=REPO_ROOT, capture_output=True, text=True,
                              env={**__import__("os").environ, "LYBRA_LANG": "zh", "COLUMNS": "400"})
        assert proc.returncode == 0, (command, proc.stderr[-300:])
        flat = re.sub(r"\s+", "", proc.stdout)
        note = zh[command] if isinstance(zh[command], str) else "".join(zh[command])
        assert re.sub(r"\s+", "", note)[:40] in flat, command
