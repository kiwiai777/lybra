"""AIPOS-F307 (P4-2 Personal Agent 自描述入口): 件① 总顾问技能 agents/skills/lybra-master-advisor/SKILL.md + 分发声明;
件② `lybra overview --view agent-entry`(verbs.lybra_overview.agent_entry 声明单源, 实现唯一 = agent_cli_contract.agent_entry_board)。

靶场: F304 rig(临时 HOME + home 根下两个注册项目, 夹具凭据文件无令牌)+ F303 issue_delegation 真实签发 / 撤销(临时 home 根下 _lybra/delegations);
无真实凭据、不连门、不写真实治理根; 全部输出都在临时目录。

覆盖(卡面验收):
- 件①: 技能 frontmatter(name / description / version / role: lybra-advisor)与既有技能同形; 四面齐(跨项目 24h 进展与诊断 / 代位推进 + 红线
  「只推进已定路线 / 解堵, 不改写深度规划与架构」/ 平台配置与项目顾问换绑 / 安全红线: 永不 svc-owner、Tier3 = Owner 本机 owner confirm、
  离线 owner delegate revoke、总顾问换绑仅 Owner owner delegate rebind); 零项目字面 / 零门(F83 ZERO_GATE_PATTERN, F84 CARD_PATTERN /
  PROJECT_LITERAL_PATTERN 同判据)、零凭据; bash 示例占位换成合法值后全部被 lybra argparse 解析、不教已退役子命令;
  distribution.schema 登记(kind skills, applies_to_roles == ["lybra-advisor"], copy_tree), 经 F83 同一构建器落到 lybra-advisor 角色。
- 件②: views 追加 agent-entry(view_sources / project none); agent_entry 声明 fail-closed; --json 信封 9 字段, data 形状(声明原样 + home_root /
  active_delegation_count 只计数 / board_retirement.mode / skill_exists / 每条能力 parse_ok · delegation_flag 当场核验, all_parse_ok);
  文本模式精炼 zh / en(en 零 CJK, 含 --workspace-root 路径与拒因分支); 拒因(给了 --project / STATE_VERSION_MISMATCH);
  幂等键 / 指纹(同真相同指纹, 受托数变 = 指纹变); skill_exists 缺件如实 false; 不回显凭据。
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f83_skills_zero_gate as f83  # noqa: E402  — 零门判据 / 分发构建器(禁第二套)
import test_aipos_f84_advisor_skills_generic as f84  # noqa: E402  — 技能通用性判据 / 占位登记表(禁第二套)
from test_aipos_f304_agent_first_cli_contract import CJK_RE, ENVELOPE_FIELDS, _cli, rig  # noqa: E402,F401  — F304 夹具 / CLI 入口 / CJK 判据(pytest 夹具复用)
from tools.aipos_cli import owner_delegation as od  # noqa: E402
from tools.schema_loader import SchemaLoadError, load_schema  # noqa: E402

SKILL_NAME = "lybra-master-advisor"
SKILL_REL = Path("agents/skills") / SKILL_NAME / "SKILL.md"
SKILL_PATH = REPO_ROOT / SKILL_REL
DISTRIBUTION_ID = "lybra-master-advisor-skills"
VIEW = "agent-entry"
MASTER = "lybra-advisor.alpha.testbox"
MASTER2 = "lybra-advisor.alpha.otherbox"

# 技能里新增的占位(F84 登记表之外), 值只为 argparse 解析合法(夹具, 不是真项目 / 真实例)
OWN_PLACEHOLDERS = {
    "<日期>": "2026-01-01",
    "<总顾问实例>": MASTER,
    "<新总顾问实例>": MASTER2,
    "<项目顾问实例>": "advisor.alpha.testbox",
    "<受托ID>": "dlg-fixture-7f3a9c",
    "<待确认ID>": "chs-fixture-1a2b",
    "<等秒>": "30",
    "<到期秒数>": "86400",
    "<任务数>": "3",
    "<会话消息>": "finish the failing tests and return",
    "<模式>": "feedback",
    "<返工要点JSON>": '["fix a"]',
    "<验收标准JSON>": '["passes"]',
    "<任务模式=角色类>": "docs=subagent",
    "<SHA>": "0123456789abcdef0123456789abcdef01234567",
    "<树哈希>": "0123456789abcdef0123456789abcdef01234567",
    "<命令签名>": "pytest",
    "<撤销原因>": "delegate instance retired",
}
PLACEHOLDER_VALUES = {**f84.PLACEHOLDER_VALUES, **OWN_PLACEHOLDERS}

FACETS = {  # 四面各一句锚文(标题行原文片段)
    "cross_project": "跨项目 24h 进展与诊断",
    "delegated_advance": "代位推进",
    "platform_and_rebind": "平台配置与项目顾问换绑",
    "safety": "安全红线",
}
RED_LINES = {  # 红线必须教到「认得出即可」的 Owner 专属命令与禁令
    "svc_owner": "svc-owner",
    "tier3": "lybra owner confirm",
    "offline_revoke": "lybra owner delegate revoke",
    "master_rebind": "lybra owner delegate rebind",
    "advance_settled_only": "只推进已定路线",
    "no_rewrite": "不改写深度规划与架构",
}
CREDENTIAL_LEAK_RE = re.compile(r"(?i)bearer\s+\S+|sk-[A-Za-z0-9]{8,}|\"tokens\"\s*:\s*\[\s*\{|mcp_token\s*[:=]")


def _skill_text() -> str:
    return SKILL_PATH.read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict[str, str]:
    head = text.split("---", 2)
    assert head[0] == "" and head[2], "技能须以 YAML frontmatter 开头"
    out: dict[str, str] = {}
    for line in head[1].strip().splitlines():
        key, sep, value = line.partition(":")
        assert sep, line
        out[key.strip()] = value.strip()
    return out


def _run_json(rig: dict[str, Any], *extra: str) -> tuple[int, dict[str, Any], str]:
    rc, out, err = _cli("overview", "--view", VIEW, "--json", "--home-root", str(rig["home"]), *extra)
    return rc, (json.loads(out) if out.strip().startswith("{") else {}), out + err


def _cap_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for rows in data["capabilities"].values() for row in rows]


# ===========================================================================
# 件① 技能正文
# ===========================================================================

def test_item1_skill_frontmatter_matches_existing_skill_shape():
    text = _skill_text()
    fm = _frontmatter(text)
    assert fm["name"] == SKILL_NAME
    assert fm["role"] == "lybra-advisor", "总顾问技能只挂 lybra-advisor 角色"
    assert re.fullmatch(r"\d+\.\d+\.\d+", fm["version"]), fm["version"]
    assert "agent-entry" in fm["description"] and fm["description"].strip()
    assert set(fm) >= {"name", "description", "version", "role"}
    # 与既有技能同形: advisor-commands 的 frontmatter 键集是本技能的子集(既有四键)
    peer = _frontmatter((REPO_ROOT / "agents/skills/advisor-commands/SKILL.md").read_text(encoding="utf-8"))
    assert set(peer) <= set(fm), (sorted(peer), sorted(fm))
    assert f84.PLACEHOLDER_NOTE in text, "占位说明块(以本工位 .lybra/role 与 project.json 为准)必须照既有技能写"


def test_item1_skill_covers_four_facets_and_red_lines():
    text = _skill_text()
    for name, anchor in FACETS.items():
        assert anchor in text, f"缺面 {name}: {anchor}"
    for name, anchor in RED_LINES.items():
        assert anchor in text, f"缺红线 {name}: {anchor}"
    # 红线 = 认得出即可, 不是给总顾问敲的: 四条 Owner 专属命令都标在「安全红线」节(第 四 节)
    safety = text.split("## 四、安全红线", 1)[1]
    for anchor in ("lybra owner confirm", "lybra owner delegate revoke", "lybra owner delegate rebind"):
        assert anchor in safety
    assert "任何命令不得写 `--token-role owner`" in text, "红线须明写: 总顾问不出示 Owner 身份"
    assert all(text[max(0, m.start() - 3):m.start()] == "不 `" for m in re.finditer(r"curl /mcp", text)), "curl /mcp 只能作为禁令出现"
    # 代位推进红线: 只推进已定路线 / 解堵, 不改写深度规划与架构
    advance = text.split("## 二、代位推进", 1)[1].split("## 三、", 1)[0]
    assert "只推进已定路线" in advance and "不改写深度规划与架构" in advance


def test_item1_skill_is_generic_zero_gate_zero_credentials():
    text = _skill_text()
    for no, line in enumerate(text.splitlines(), 1):
        assert not f83.ZERO_GATE_PATTERN.search(line), f"F83 零门判据命中 L{no}: {line}"
        assert not f84.CARD_PATTERN.search(line), f"卡号 / 主机 / 路径字面 L{no}: {line}"
        assert not f84.PROJECT_LITERAL_PATTERN.search(line), f"项目字面 L{no}: {line}"
        assert not CREDENTIAL_LEAK_RE.search(line), f"疑似凭据 L{no}: {line}"
    assert "kiwiai-dev" not in text and "/home/kiwi" not in text and "/claim" not in text
    # 入口命令 = 卡面原文
    assert "lybra overview --view agent-entry --json" in text


def test_item1_skill_examples_parse_and_never_teach_retired_commands():
    from tools.aipos_cli.aipos_cli import build_parser

    text = _skill_text()
    examples = f84._lybra_examples(text)
    assert len(examples) >= 20, examples
    parser = build_parser()
    for raw in examples:
        unknown = sorted({m for m in f84.PLACEHOLDER_RE.findall(raw) if m not in PLACEHOLDER_VALUES})
        assert not unknown, f"未登记占位 {unknown}: {raw}"
        line = raw
        for key, value in PLACEHOLDER_VALUES.items():
            line = line.replace(key, value)
        assert "<" not in line and ">" not in line.replace("-->", ""), f"占位未替换干净: {line}"
        argv = shlex.split(line)[1:]
        assert argv[0] not in f84.RETIRED_SUBCOMMANDS, raw
        assert "--token-role" not in argv or argv[argv.index("--token-role") + 1] == "lybra-advisor", raw
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"示例不被 lybra argparse 解析: {raw}\n  → {line}\n  {err.getvalue().strip().splitlines()[-1:]}")
    # 写命令示例: 带两跳旗标的子命令, --dry-run 与 --confirm 两种形都教了(先预演后执行); Owner 专属动作只需认得出预演形
    joined = "\n".join(examples)
    for sub in ("session continue", "project set-execution"):
        dry = [e for e in examples if e.startswith(f"lybra {sub} ") and "--dry-run" in e]
        commit = [e for e in examples if e.startswith(f"lybra {sub} ") and "--confirm" in e]
        assert dry and commit, f"{sub} 须同时教 --dry-run 与 --confirm 两形"
    assert "lybra owner confirm <待确认ID> --home-root <home根> --dry-run" in joined
    assert "lybra owner confirm <待确认ID> --home-root <home根> --confirm" in joined
    assert any(e.startswith("lybra owner delegate rebind ") and "--dry-run" in e for e in joined.splitlines())
    assert not any(e.startswith("lybra owner delegate rebind ") and "--confirm" in e for e in examples), "Owner 专属动作不教确认形(只认得出)"
    # 命令速查表登记了示例里用到的每个占位
    table = text.split("## 命令速查", 1)[1]
    used = {m for raw in examples for m in f84.PLACEHOLDER_RE.findall(raw)}
    missing = sorted(p for p in used if p not in table and p not in f84.PLACEHOLDER_VALUES)
    assert not missing, f"速查表缺占位: {missing}"


def test_item1_skill_registered_in_distribution_for_lybra_advisor():
    dists = load_schema("distribution")["distributions"]
    hits = [d for d in dists if d.get("distribution_id") == DISTRIBUTION_ID]
    assert len(hits) == 1, DISTRIBUTION_ID
    d = hits[0]
    assert d["kind"] == "skills" and d["operation"] == "copy_tree", d
    assert d["applies_to_roles"] == ["lybra-advisor"], d["applies_to_roles"]
    assert d["source"] == {"repo": "lybra", "path": "agents/skills"} and d["filter"]["include"] == [SKILL_NAME]
    assert d["version_strategy"] == "git_commit_hash"
    assert SKILL_PATH.is_file()
    # 经 F83 同一构建器: lybra-advisor(类 advisor)分到该技能, 其它角色不分
    files = f83._distributed_skill_files((("lybra-advisor", "advisor"),))
    assert f"agents/skills/{SKILL_NAME}/SKILL.md" in files and files[f"agents/skills/{SKILL_NAME}/SKILL.md"] == SKILL_PATH
    for role, cls in (("advisor", "advisor"), ("executor", "executor"), ("auditor", "auditor")):
        assert not any(SKILL_NAME in k for k in f83._distributed_skill_files(((role, cls),))), f"{role} 不应分到总顾问技能"


# ===========================================================================
# 件② 声明 + 视图
# ===========================================================================

def test_item2_declaration_appends_agent_entry_view():
    from tools.aipos_cli.agent_cli_contract import AGENT_ENTRY_VIEW, agent_entry_declaration, overview_declaration, overview_views

    decl = overview_declaration()
    assert AGENT_ENTRY_VIEW == VIEW
    assert overview_views() == [v for v in overview_views() if v != VIEW] + [VIEW], "清单只追加: agent-entry 在末位"
    assert decl["view_sources"][VIEW]["project"] == "none" and "collector" in decl["view_sources"][VIEW]
    assert VIEW in decl["description"] and VIEW in decl["error_codes"]["OVERVIEW_PROJECT_UNEXPECTED"]
    ae = agent_entry_declaration()
    assert ae is decl["agent_entry"]
    assert ae["skill_name"] == SKILL_NAME and ae["skill_relpath"] == str(SKILL_REL) and ae["role"] == "lybra-advisor"
    assert (REPO_ROOT / ae["skill_relpath"]).is_file()
    assert ae["distribution_id"] == DISTRIBUTION_ID
    assert ae["driver_mode"] == "delegated_master_advancer", "与 F306 总顾问推进器同一驱动模式名"
    assert ae["boundaries"] and all(v is True for v in ae["boundaries"].values())
    for key in ("never_hold_svc_owner", "tier3_confirm_owner_local_only", "advance_settled_routes_only",
                "never_rewrite_deep_planning_or_architecture", "master_advisor_rebind_owner_only", "stop_on_delegation_revoked"):
        assert key in ae["boundaries"], key
    assert ae["access_modes"] == ["read", "delegated", "owner_only"]
    groups = set(ae["capabilities"])
    assert {"cross_project_query", "delegated_advance", "session_continue", "route_model", "project_advisor_rebind",
            "master_rebind_owner_only", "tier3_owner_confirm", "offline_revoke"} <= groups
    # 每条能力的占位都登记在 parse_values(条目 values 可覆盖); Owner 专属组只含 owner_only, 只读组只含 read
    registered = set(ae["parse_values"])
    for group, entries in ae["capabilities"].items():
        assert entries, group
        for e in entries:
            tokens = e["argv"] + e.get("preview_argv", [])
            for token in tokens:
                for holder in f84.PLACEHOLDER_RE.findall(token):
                    assert holder in registered or holder in (e.get("values") or {}), f"{e['key']}: {holder}"
            if e["access"] == "read":
                assert "preview_argv" not in e and "--confirm" not in e["argv"] and "--dry-run" not in e["argv"], e["key"]
            else:
                assert "preview_argv" in e or e.get("no_preview_reason"), e["key"]
                if "preview_argv" in e:
                    assert "--confirm" not in e["preview_argv"] and e["preview_argv"] != e["argv"], e["key"]
    for group in ("master_rebind_owner_only", "tier3_owner_confirm", "offline_revoke"):
        assert {e["access"] for e in ae["capabilities"][group]} == {"owner_only"}, group
    assert {e["access"] for e in ae["capabilities"]["cross_project_query"]} == {"read"}
    # 双语文案: 键集同, en 零 CJK, 标签恰好覆盖组 / 访问级别 / 边界
    zh, en = ae["texts"]["zh"], ae["texts"]["en"]
    assert set(zh) == set(en)
    assert not [k for k, v in en.items() if CJK_RE.search(json.dumps(v, ensure_ascii=False))]
    for table in (zh, en):
        assert set(table["groups"]) == groups and set(table["access"]) == set(ae["access_modes"])
        assert set(table["boundaries"]) == set(ae["boundaries"])
    assert "{skill_name}" in zh["skill_line"] and "{skill_relpath}" in en["skill_line"] and "{exists}" in zh["skill_line"]


def test_item2_declaration_is_fail_closed(monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli import agent_cli_contract as acc

    good = acc.overview_declaration()["agent_entry"]

    def broken(mutate: Any) -> None:
        decl = {**acc.overview_declaration(), "agent_entry": json.loads(json.dumps(good))}
        mutate(decl["agent_entry"])
        monkeypatch.setattr(acc, "overview_declaration", lambda: decl)
        monkeypatch.setattr(acc, "_DECL", None)
        with pytest.raises(SchemaLoadError):
            acc.agent_entry_declaration()

    broken(lambda b: b["boundaries"].__setitem__("never_hold_svc_owner", "yes"))
    broken(lambda b: b.pop("role"))
    broken(lambda b: b["capabilities"]["delegated_advance"][1].pop("no_preview_reason"))  # loop_step: 无预演形又无点名叫由
    broken(lambda b: b["capabilities"]["cross_project_query"][2].__setitem__("access", "admin"))
    broken(lambda b: b["capabilities"]["cross_project_query"][2].__setitem__("argv", ["brief", "--since", "<未登记>"]))
    broken(lambda b: b["texts"]["en"]["groups"].pop("offline_revoke"))
    broken(lambda b: b["texts"]["en"].__setitem__("yes", "是"))
    broken(lambda b: b.pop("texts"))
    broken(lambda b: b.pop("parse_values"))


def test_item2_json_envelope_shape_and_live_verification(rig: dict[str, Any]):
    rc, env, raw = _run_json(rig)
    assert rc == 0, raw
    assert set(env) == ENVELOPE_FIELDS
    assert env["verb"] == "lybra_overview" and env["ok"] is True and env["error"] is None
    assert env["request"] == {"view": VIEW, "project": None, "show_all": False, "home_root": str(rig["home"].resolve())}
    assert re.fullmatch(r"[0-9a-f]{16}", env["state_version"])
    assert env["idempotency_key"] == f"lybra_overview:{VIEW}:{env['state_version']}"
    data = env["data"]
    assert set(data) >= {"skill_name", "skill_relpath", "distribution_id", "role", "driver_mode", "boundaries", "access_modes",
                         "capabilities", "home_root", "active_delegation_count", "board_retirement", "skill_exists", "all_parse_ok"}
    decl = load_schema("verbs")["verbs"]["lybra_overview"]["agent_entry"]
    for key in ("skill_name", "skill_relpath", "distribution_id", "role", "driver_mode", "boundaries", "access_modes"):
        assert data[key] == decl[key], key
    assert data["home_root"] == str(rig["home"])
    assert data["active_delegation_count"] == 0
    # AIPOS-F314(Phase 5-3): 看板彻底退役 —— board_retirement.mode 由 headless_default 改 retired; 其余键(替代入口 / 顾问)不变
    assert data["board_retirement"] == {"mode": "retired", "default_no_board": True,
                                        "replacement_entry": "lybra overview", "replacement_agent": "lybra-advisor"}
    assert data["skill_exists"] is True and data["all_parse_ok"] is True
    rows = _cap_rows(data)
    assert len(rows) == sum(len(v) for v in decl["capabilities"].values())
    keys = [r["key"] for r in rows]
    assert len(keys) == len(set(keys)), keys
    for row in rows:
        assert set(row) >= {"key", "access", "argv", "command", "parse_ok", "delegation_flag"}
        assert row["parse_ok"] is True and isinstance(row["delegation_flag"], bool), row
        assert row["command"].startswith("lybra ") and len(row["command"].split(" ")) == len(row["argv"]) + 1, row
        if "preview_argv" in row:
            assert row["preview_command"] == "lybra " + " ".join(row["preview_argv"])
            assert "--dry-run" in row["preview_argv"] or "--confirm" not in row["preview_argv"]
    by_key = {r["key"]: r for r in rows}
    assert by_key["overview_agent_entry"]["command"] == "lybra overview --view agent-entry --home-root <home_root> --json"
    assert by_key["overview_views"]["command"] == "lybra overview --view <view> --home-root <home_root> --json"
    # delegation_flag 如实: 带 --delegation-id 的子命令 True, 不带的 False(与 parity 视图同一核验)
    assert by_key["project_grant_upgrade_continuous"]["delegation_flag"] is True
    assert by_key["roles_enroll_code_advisor"]["delegation_flag"] is True
    assert by_key["owner_inbox"]["delegation_flag"] is False
    # Owner 专属组只给认得出的命令, 总顾问不得出示 owner 身份
    for row in rows:
        if "--token-role" in row["argv"]:
            assert row["argv"][row["argv"].index("--token-role") + 1] == "lybra-advisor", row["key"]
    # JSON 信封语言中性: 不含 CJK 文案(能力行 / 边界键全 ASCII; 仅 no_preview_reason 为声明原文)
    assert not CJK_RE.search(raw.replace(by_key.get("loop_step", {}).get("no_preview_reason", ""), ""))


def test_item2_text_mode_bilingual_and_en_zero_cjk(rig: dict[str, Any], monkeypatch: pytest.MonkeyPatch):
    home = str(rig["home"])
    rc, out, err = _cli("overview", "--view", VIEW, "--home-root", home)
    assert rc == 0, err
    assert "agent-entry" in out and SKILL_NAME in out and "agents/skills/lybra-master-advisor/SKILL.md" in out
    assert "在位 是" in out and "角色 lybra-advisor" in out and "在册受托 0 份" in out and "retired" in out  # AIPOS-F314: mode=retired
    assert "[跨项目查询]" in out and "[安全" not in out and "[离线撤销(仅 Owner)]" in out
    assert "解析 是" in out and out.count("lybra ") >= 20 and "不改写深度规划与架构" in out
    assert not CJK_RE.search(err), err
    # --lang en: 零 CJK, 含 --workspace-root 定位 home 根那条
    for extra in (("--lang", "en", "--home-root", home), ("--lang", "en", "--workspace-root", str(rig["alpha"]))):
        rc, out, err = _cli("overview", "--view", VIEW, *extra)
        assert rc == 0, err
        assert not CJK_RE.search(out), [l for l in out.splitlines() if CJK_RE.search(l)]
        assert not CJK_RE.search(err), err
        assert "agent-entry" in out and f"Skill: {SKILL_NAME} (agents/skills/lybra-master-advisor/SKILL.md) · present yes" in out
        assert "role lybra-advisor · driver mode delegated_master_advancer · active delegations 0 · board retired" in out  # AIPOS-F314
        assert "[cross-project query] lybra overview --view agent-entry --home-root <home_root> --json · parses yes · read-only" in out
        assert "[master rebind (Owner only)] lybra owner delegate rebind" in out and "· Owner only" in out
        assert "boundaries: never hold the svc-owner credential" in out and "never rewrite deep planning or architecture" in out
    # 全局 --lang 与子命令级同义(F304 既有全局旗标)
    rc, out, err = _cli("--lang", "en", "overview", "--view", VIEW, "--home-root", home)
    assert rc == 0 and not CJK_RE.search(out), (rc, out, err)
    # 缺件: 文本模式点名期望路径(en 零 CJK), 信封 skill_exists 如实 false, 解析核验不受影响
    from tools.aipos_cli import agent_cli_contract as acc

    monkeypatch.setattr(acc, "_skill_file_root", lambda: Path("/nonexistent-f307"))
    rc, out, err = _cli("overview", "--view", VIEW, "--home-root", home)
    assert rc == 0, err
    assert "在位 否" in out and "Skill 文件不在位" in out and "agents/skills/lybra-master-advisor/SKILL.md" in out
    rc, out, err = _cli("overview", "--view", VIEW, "--lang", "en", "--home-root", home)
    assert rc == 0 and not CJK_RE.search(out), out
    assert "present no" in out and "Skill file missing: expected agents/skills/lybra-master-advisor/SKILL.md" in out
    rc, env, raw = _run_json(rig)
    assert rc == 0 and env["data"]["skill_exists"] is False and env["data"]["all_parse_ok"] is True, raw


def test_item2_skill_missing_is_reported_not_guessed(rig: dict[str, Any], monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli import agent_cli_contract as acc

    monkeypatch.setattr(acc, "_skill_file_root", lambda: rig["userhome"] / "nowhere")
    rc, env, raw = _run_json(rig)
    assert rc == 0 and env["data"]["skill_exists"] is False, raw
    assert env["data"]["skill_relpath"] == str(SKILL_REL), "声明路径不因缺件改写"
    assert env["data"]["all_parse_ok"] is True, "缺件只影响 skill_exists, 命令模板核验照旧"


def test_item2_active_delegation_count_is_count_only(rig: dict[str, Any]):
    home = rig["home"]
    issued = od.issue_delegation(home, delegate_instance=MASTER, projects=["alpha"], owner_intent_ref="Owner approved master advance (fixture)",
                                 issuer_role="owner", dry_run=False)
    assert issued["ok"] and issued["wrote"]
    second = od.issue_delegation(home, delegate_instance=MASTER2, projects=["alpha", "beta"], owner_intent_ref="Owner approved second master (fixture)",
                                 issuer_role="owner", dry_run=False)
    assert second["ok"] and second["wrote"]
    rc, env, raw = _run_json(rig)
    assert rc == 0 and env["data"]["active_delegation_count"] == 2, raw
    # 只计数: 不带受托 ID / 实例 / 事由 / 过期等任何受托内容, 也不带凭据文件内容
    dumped = json.dumps(env, ensure_ascii=False)
    for secret in (issued["delegation_id"], second["delegation_id"], MASTER, MASTER2, "Owner approved", "tokens", "rpc_url", "17118"):
        assert secret not in dumped, secret
    assert not any(k in env["data"] for k in ("delegations", "active_delegations", "delegate_instance"))
    # 撤销一份 → 计数随之变, 指纹随之变(同真相同指纹)
    sv_before = env["state_version"]
    od.revoke_delegation(home, delegation_id=issued["delegation_id"], reason="fixture revoke", dry_run=False)
    rc, env2, raw2 = _run_json(rig)
    assert rc == 0 and env2["data"]["active_delegation_count"] == 1, raw2
    assert env2["state_version"] != sv_before
    rc, env3, _ = _run_json(rig)
    assert env3["state_version"] == env2["state_version"] and env3["idempotency_key"] == env2["idempotency_key"]
    # 文本模式同样只有数
    rc, out, err = _cli("overview", "--view", VIEW, "--home-root", str(home))
    assert "在册受托 1 份" in out and MASTER2 not in out and second["delegation_id"] not in out


def test_item2_errors_project_unexpected_and_state_version_mismatch(rig: dict[str, Any]):
    home = str(rig["home"])
    rc, env, raw = _run_json(rig, "--project", "alpha")
    assert rc == 2 and env["ok"] is False and env["data"] is None and env["error"]["code"] == "OVERVIEW_PROJECT_UNEXPECTED", raw
    assert env["error"]["exit_code"] == 2 and env["idempotency_key"] == f"lybra_overview:{VIEW}:OVERVIEW_PROJECT_UNEXPECTED"
    rc, out, err = _cli("overview", "--view", VIEW, "--project", "alpha", "--home-root", home)
    assert rc == 2 and "OVERVIEW_PROJECT_UNEXPECTED" in err, err
    # 指纹守卫: 过期真相 fail-closed
    rc, env, raw = _run_json(rig)
    rc2, env2, raw2 = _run_json(rig, "--expected-state-version", "0" * 16)
    assert rc2 == 1 and env2["ok"] is False and env2["error"]["code"] == "STATE_VERSION_MISMATCH" and env2["data"] is None, raw2
    rc3, env3, _ = _run_json(rig, "--expected-state-version", env["state_version"])
    assert rc3 == 0 and env3["ok"] is True
    # --lang en 的拒因信封与文本都零 CJK
    for extra in (("--project", "alpha", "--lang", "en"), ("--expected-state-version", "0" * 16, "--lang", "en")):
        rc, out, err = _cli("overview", "--view", VIEW, "--home-root", home, "--json", *extra)
        assert rc in (1, 2) and not CJK_RE.search(out + err), out + err
    # 带了 --project 的拒因文案在声明里点名 agent-entry(清单追加不漏拒因分支)
    decl = load_schema("verbs")["verbs"]["lybra_overview"]
    assert VIEW in decl["error_codes"]["OVERVIEW_PROJECT_UNEXPECTED"]
    assert "agent-entry" in decl["description"]


def test_item2_help_and_parser_expose_view():
    from tools.aipos_cli.aipos_cli import build_parser

    rc, out, err = _cli("overview", "--help")
    assert rc == 0, err
    assert "agent-entry" in out and "home|projects|onboarding|project|envelopes|setup|parity|agent-entry" in out
    parser = build_parser()
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        ns = parser.parse_args(["overview", "--view", VIEW, "--json"])
    assert ns.view == VIEW and ns.json is True
