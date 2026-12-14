"""AIPOS-F304 (P3-2 统一 Agent-first 无头 CLI 契约与跨项目总览): `lybra overview` + agent_cli_contract。

件① verbs.schema verbs.lybra_overview 声明(views / 错误码 / 退出码 / 看板对等矩阵 / 双语文案)与注册(governance_root_resolution.commands +
global_view_commands); 件② agent_cli_contract(统一 Agent 信封 + state_version fail-closed + 纯本地只读 collect_headless_overview,
数据 = 单源收集器原样, 严禁第二份聚合实现); 件③ aipos_cli 薄壳分派 + 对等矩阵每条 argv 在真实解析器可解析。
全部在 pytest tmp_path 内(临时 HOME / home 根 / 治理根); 不连门、不读真实凭据。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
from pathlib import Path

import pytest

CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
VIEWS = ["home", "projects", "onboarding", "project", "envelopes", "setup", "parity"]
AGENT_ENTRY_VIEW = "agent-entry"  # AIPOS-F307 件②: Personal Agent 自描述入口视图(清单只追加; 其声明 / 实现由 F307 夹具守)
ENVELOPE_FIELDS = {"contract_version", "verb", "request", "ok", "state_version", "generated_at", "idempotency_key", "data", "error"}


def _show(line: str) -> None:
    print(line, flush=True)


def _cli(*argv: str) -> tuple[int, str, str]:
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc or 0), out.getvalue(), err.getvalue()


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """临时 HOME + home 根下两个注册项目(alpha / beta), 与 F144 夹具同一脚手架(workspace_config.scaffold_project)。"""
    from tools.aipos_cli.workspace_config import scaffold_project, set_project_repos

    userhome = tmp_path / "userhome"
    (userhome / ".lybra").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(userhome))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_WORKSPACE_ROOT", "AIPOS_WORKSPACE_ROOT", "LYBRA_CONNECTION_JSON", "LYBRA_ACTIVE_PROJECT", "LYBRA_LANG"):
        monkeypatch.delenv(var, raising=False)
    home = userhome / "ai-project-os" / "2_projects"
    repos = {name: tmp_path / "repos" / name for name in ("alpha-core", "beta-web")}
    for path in repos.values():
        path.mkdir(parents=True)
    alpha = scaffold_project(home, "alpha", registered_by="owner.alpha")
    beta = scaffold_project(home, "beta", registered_by="owner.beta")
    set_project_repos(home, "alpha", {"alpha-core": repos["alpha-core"]}, default="alpha-core")
    set_project_repos(home, "beta", {"beta-web": repos["beta-web"]}, default="beta-web")
    for root in (alpha, beta):
        (root / "governance" / "decision_log").mkdir(parents=True, exist_ok=True)
        (root / "5_tasks" / "queue" / "pending").mkdir(parents=True, exist_ok=True)
        (root / ".lybra").mkdir(exist_ok=True)
        # 夹具凭据文件(假地址, 无令牌): 只用来证明总览输出不回显凭据文件内容
        (root / ".lybra" / "connection.json").write_text(
            json.dumps({"config_version": 1, "workspace_root": str(root), "mcp": {"rpc_url": "http://127.0.0.1:17118/mcp"}, "tokens": []}),
            encoding="utf-8")
    (userhome / ".lybra" / "config.json").write_text(
        json.dumps({"config_version": 2, "home_root": str(home), "active_project": "alpha"}), encoding="utf-8")
    return {"home": home, "alpha": alpha, "beta": beta, "userhome": userhome}


def _snapshot(root: Path) -> dict[str, tuple[float, int]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*") if p.is_file()}


def _declared_key_templates() -> tuple[str, str]:
    """幂等键两种模板取自声明 envelope_fields.idempotency_key 原文(返工 r1 F-1-1: 不写死实现常量, 声明改了测试跟着改):
    'lybra_overview:<view>:<state_version>(ok=false = lybra_overview:<view>:<error.code>); …' → (ok 模板, ok=false 模板)。"""
    from tools.aipos_cli.agent_cli_contract import overview_declaration

    decl = str(overview_declaration()["envelope_fields"]["idempotency_key"])
    ok_tpl, sep, rest = decl.partition("(ok=false = ")
    bad_tpl = rest.partition(")")[0]
    assert sep and "<view>" in ok_tpl and "<state_version>" in ok_tpl and "<view>" in bad_tpl and "<error.code>" in bad_tpl, decl
    return ok_tpl, bad_tpl


def _expected_key(view: str, *, state_version: str | None = None, code: str | None = None) -> str:
    """按声明模板填出期望键; 并要求 <view> 是独立一段(声明格式 = 动词:视图:指纹|错误码)。"""
    ok_tpl, bad_tpl = _declared_key_templates()
    tpl = bad_tpl if code else ok_tpl
    key = tpl.replace("<view>", view).replace("<state_version>", state_version or "").replace("<error.code>", code or "")
    parts = key.split(":")
    assert len(parts) == 3 and parts[1] == view, f"键须含 <view> 段: {key!r}"
    return key


# ===========================================================================
# 件① 声明
# ===========================================================================

def test_item1_declaration_registered_and_bilingual():
    from tools.aipos_cli.agent_cli_contract import overview_declaration, overview_views

    decl = overview_declaration()
    assert decl["contract_version"] == "1.0"
    assert overview_views() == VIEWS + [AGENT_ENTRY_VIEW]
    assert set(decl["view_sources"]) == set(VIEWS + [AGENT_ENTRY_VIEW])
    assert {k: v["project"] for k, v in decl["view_sources"].items()} == {
        "home": "none", "projects": "none", "onboarding": "none", "project": "required", "envelopes": "optional", "setup": "optional", "parity": "none",
        AGENT_ENTRY_VIEW: "none"}
    texts = decl["texts"]
    assert set(texts) == {"zh", "en"} and set(texts["zh"]) == set(texts["en"]), "zh/en 键集必须相等"
    cjk = [k for k, v in texts["en"].items() if CJK_RE.search(str(v))]
    assert not cjk, f"en 文案含 CJK: {cjk}"
    assert {b: decl["exit_codes"][b]["code"] for b in ("ok", "refused", "usage", "collect_failed")} == {"ok": 0, "refused": 1, "usage": 2, "collect_failed": 3}
    # 注册: 子命令级 --workspace-root 挂载口 + 全局视图命令(可凭活动项目解析)
    from tools.aipos_cli.workspace_config import governance_root_declaration

    g = governance_root_declaration()
    assert "overview" in g["commands"] and "overview" in g["global_view_commands"]
    # 对等矩阵: 看板声明的每条写例外 / 只读页都有 CLI 入口
    from tools.schema_loader import load_schema

    board = load_schema("verbs")["board_readonly"]
    assert [e["key"] for e in decl["board_parity"]["write_exceptions"]] == list(board["write_exceptions"])
    assert {p["page"] for p in decl["board_parity"]["readonly_pages"]} == set(load_schema("verbs")["board_readonly_pages"]["pages"]) | {"legacy_project", "inbox", "envelopes", "upgrade", "workstation"}


def test_item1_view_flag_has_no_argparse_choices():
    """--view 不设 argparse choices: 非法值由实现以声明码拒(--json 也是信封), 不让 argparse 抢答。"""
    from tools.aipos_cli.aipos_cli import build_parser
    from tools.aipos_cli.cli_self_describe import subcommand_parser

    sub = subcommand_parser(build_parser(), "overview", label="overview")
    view = next(a for a in sub._actions if a.dest == "view")
    assert view.choices is None and view.default == "home"
    assert all(VIEWS[i] in view.metavar for i in range(len(VIEWS)))
    names = {a.dest for a in sub._actions}
    assert {"project", "home_root", "show_all", "expected_state_version", "global_lang", "json", "workspace_root"} <= names


# ===========================================================================
# 件② 统一 Agent 信封 + state_version
# ===========================================================================

def test_item2_envelope_fields_and_state_version():
    from tools.aipos_cli.agent_cli_contract import (build_agent_envelope, canonical_json, contract_version, state_version_of,
                                                    verify_expected_state_version)

    data = {"b": 1, "a": [1, 2, {"z": "中文", "y": None}], "p": Path("/x/y")}
    env = build_agent_envelope("lybra_overview", data, request={"view": "parity"})
    assert set(env) == ENVELOPE_FIELDS
    assert env["contract_version"] == contract_version() == "1.0" and env["verb"] == "lybra_overview"
    assert env["ok"] is True and env["error"] is None and env["request"] == {"view": "parity"}
    assert env["state_version"] == hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()[:16]
    assert re.fullmatch(r"[0-9a-f]{16}", env["state_version"])
    assert env["idempotency_key"] == _expected_key("parity", state_version=env["state_version"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", env["generated_at"])
    assert env["data"] == {**data, "p": "/x/y"} and isinstance(env["data"], dict)
    # 同一数据 = 同一指纹(键序无关); 不同数据 = 不同指纹
    assert state_version_of({"a": 1, "b": 2}) == state_version_of({"b": 2, "a": 1})
    assert state_version_of({"a": 1}) != state_version_of({"a": 2})
    # view 显式参数与 request["view"] 同义; 缺省 = 声明缺省视图 home
    assert build_agent_envelope("lybra_overview", data, view="parity")["idempotency_key"] == env["idempotency_key"]
    assert build_agent_envelope("lybra_overview", data)["idempotency_key"] == _expected_key("home", state_version=env["state_version"])
    # 失败信封: state_version / data 皆空, 键 = 声明失败模板(含视图段)
    bad = build_agent_envelope("lybra_overview", data, ok=False, error={"code": "OVERVIEW_VIEW_INVALID", "message": "m", "exit_code": 2, "hint": "h"}, view="nope")
    assert bad["ok"] is False and bad["state_version"] is None and bad["data"] is None
    assert bad["error"] == {"code": "OVERVIEW_VIEW_INVALID", "message": "m", "exit_code": 2, "hint": "h"}
    assert bad["idempotency_key"] == _expected_key("nope", code="OVERVIEW_VIEW_INVALID")
    # verify: 缺省不检查; 相等通过; 不等 / 形状不对 = fail-closed(退出码 1)
    assert verify_expected_state_version(env["state_version"], None) is True
    assert verify_expected_state_version(env["state_version"], "") is True
    assert verify_expected_state_version(env["state_version"], env["state_version"]) is True
    from tools.aipos_cli.agent_cli_contract import AgentContractError

    for expected in ("0000000000000000", "abc", env["state_version"].upper()):
        with pytest.raises(AgentContractError) as got:
            verify_expected_state_version(env["state_version"], expected)
        assert got.value.code == "STATE_VERSION_MISMATCH" and got.value.exit_code == 1
    with pytest.raises(AgentContractError):
        verify_expected_state_version(None, env["state_version"])


def test_item2_views_equal_single_source_collectors(rig):
    """每个视图的 data == 单源收集器输出原样(只剔收集器自带的数据时刻字段 home.now / setup.checked_at 做比较)。"""
    from tools.aipos_cli import board_pages, envelope_board
    from tools.aipos_cli.agent_cli_contract import collect_headless_overview
    from tools.aipos_cli.board_home import collect_home

    home = rig["home"]

    def strip(d):
        d = json.loads(json.dumps(d, default=str))
        for k in ("now", "checked_at"):
            if isinstance(d, dict) and k in d:
                d.pop(k)
        for k in ("summary", "entry"):
            if isinstance(d, dict) and isinstance(d.get(k), dict):
                d[k] = {kk: vv for kk, vv in d[k].items() if kk not in ("checked_at", "at", "cached")}  # cached = 进程内缓存命中标记, 随调用次序
        return d

    got = {v: collect_headless_overview(home, view=v, project="alpha" if v in ("project", "envelopes", "setup") else None) for v in VIEWS}
    assert got["home"]["data"] | {"now": None} and strip(got["home"]["data"]) == strip(collect_home(home, show_all=False))
    assert strip(got["projects"]["data"]) == strip(board_pages.collect_overview(home, show_all=False))
    assert strip(got["onboarding"]["data"]) == strip(board_pages.collect_onboarding(home, show_all=False))
    assert strip(got["project"]["data"]) == strip(board_pages.collect_project(home, project="alpha", show_all=False))
    assert got["project"]["project"] == "alpha" and got["project"]["home_root"] == home.resolve()
    # envelopes: --project = 从单源 collect_envelopes 的 projects 选一条(不另算), 带 requested_project
    env = envelope_board.collect_envelopes(home)
    assert got["envelopes"]["data"]["requested_project"] == "alpha"
    assert got["envelopes"]["data"]["projects"] == [e for e in env["projects"] if e["project"] == "alpha"]
    assert {k: v for k, v in got["envelopes"]["data"].items() if k not in ("projects", "requested_project")} == \
        {k: v for k, v in env.items() if k != "projects"}
    assert strip(got["setup"]["data"]) == strip(board_pages.collect_setup(rig["alpha"], None)) and got["setup"]["project"] == "alpha"
    assert got["parity"]["data"]["all_parse_ok"] is True
    assert all(r["home_source"] for r in got.values())
    # --show-all 与 --project 的传递
    assert collect_headless_overview(home, view="projects", show_all=True)["data"]["show_all"] is True
    assert collect_headless_overview(home, view="setup", project="beta")["project"] == "beta"


def test_item2_pure_read_only_no_credentials_leak(rig):
    """所有视图跑完 home 根零写入; 信封里不出现凭据文件的任何内容(rpc_url / tokens)。"""
    from tools.aipos_cli.agent_cli_contract import collect_headless_overview

    home = rig["home"]
    secret = json.loads((rig["alpha"] / ".lybra" / "connection.json").read_text(encoding="utf-8"))
    before = _snapshot(home)
    blob = ""
    for v in VIEWS:
        for p in (None, "alpha"):
            if (v == "project" and p is None) or (v in ("home", "projects", "onboarding", "parity") and p):
                continue
            blob += json.dumps(collect_headless_overview(home, view=v, project=p, show_all=True), default=str, ensure_ascii=False)
    assert _snapshot(home) == before
    assert "tokens" not in blob, "凭据文件的 tokens 段绝不进总览输出"
    # 门地址只可能出现在 setup 视图 gate 行的 detail(= `lybra setup check` 单源自己的既有输出: 不可达时点名地址), 其余视图零出现
    gate_host = secret["mcp"]["rpc_url"].rstrip("/mcp")
    for v in VIEWS:
        text = json.dumps(collect_headless_overview(home, view=v, project="alpha" if v in ("project", "envelopes", "setup") else None), default=str)
        if v != "setup":
            assert gate_host not in text, v
    rows = collect_headless_overview(home, view="setup", project="alpha")["data"]["rows"]
    gate = next(r for r in rows if r["id"] == "gate")
    assert isinstance(gate["detail"], str)
    assert all(gate_host not in json.dumps(r, ensure_ascii=False) for r in rows if r["id"] != "gate")


# ===========================================================================
# 件② 错误码 / 退出码
# ===========================================================================

def test_item2_error_codes_and_exit_codes(rig, monkeypatch):
    from tools.aipos_cli.agent_cli_contract import AgentContractError, collect_headless_overview

    home = rig["home"]
    cases = [
        (dict(view="nope"), "OVERVIEW_VIEW_INVALID", 2),
        (dict(view="project"), "OVERVIEW_PROJECT_REQUIRED", 2),
        (dict(view="home", project="alpha"), "OVERVIEW_PROJECT_UNEXPECTED", 2),
        (dict(view="project", project="gamma"), "OVERVIEW_PROJECT_NOT_FOUND", 1),
        (dict(view="envelopes", project="gamma"), "OVERVIEW_PROJECT_NOT_FOUND", 1),
        (dict(view="setup", project="gamma"), "OVERVIEW_PROJECT_NOT_FOUND", 1),
    ]
    for kwargs, code, exit_code in cases:
        with pytest.raises(AgentContractError) as got:
            collect_headless_overview(home, **kwargs)
        _show(f"[错误码] {kwargs} -> {got.value.code} exit={got.value.exit_code}")
        assert got.value.code == code and got.value.exit_code == exit_code
        section = got.value.error_section("en")
        assert section["code"] == code and section["exit_code"] == exit_code and not CJK_RE.search(section["message"])
    # 收集器读不出 = OVERVIEW_COLLECT_FAILED(退出码 3), 原异常链保留
    from tools.aipos_cli import board_pages

    def boom(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr(board_pages, "collect_overview", boom)
    with pytest.raises(AgentContractError) as got:
        collect_headless_overview(home, view="projects")
    assert got.value.code == "OVERVIEW_COLLECT_FAILED" and got.value.exit_code == 3
    assert isinstance(got.value.__cause__, OSError) and "OSError" in got.value.error_section("zh")["message"]


def test_item3_cli_json_envelope_and_exit_codes(rig):
    home = rig["home"]
    rc, out, err = _cli("overview", "--view", "parity", "--home-root", str(home), "--json")
    env = json.loads(out)
    _show(f"[CLI parity] rc={rc} state_version={env['state_version']} all_parse_ok={env['data']['all_parse_ok']}\n{err}")
    assert rc == 0 and set(env) == ENVELOPE_FIELDS and env["ok"] is True and env["verb"] == "lybra_overview"
    assert env["request"] == {"view": "parity", "project": None, "show_all": False, "home_root": str(home.resolve())}
    assert env["idempotency_key"] == _expected_key("parity", state_version=env["state_version"])
    # 非法视图: --json 仍是信封, 退出码 2(argparse 不抢答); 键的 <view> 段 = 请求原词
    rc, out, _ = _cli("overview", "--view", "nope", "--home-root", str(home), "--json")
    env = json.loads(out)
    assert rc == 2 and env["ok"] is False and env["data"] is None and env["error"]["code"] == "OVERVIEW_VIEW_INVALID" and env["error"]["exit_code"] == 2
    assert env["idempotency_key"] == _expected_key("nope", code="OVERVIEW_VIEW_INVALID")
    # 文本模式: 拒因走 stderr, 退出码同
    rc, out, err = _cli("overview", "--view", "project", "--home-root", str(home))
    assert rc == 2 and out == "" and err.startswith("OVERVIEW_PROJECT_REQUIRED:") and "hint" not in err
    # 每个视图 --json ok + 退出码 0
    for v in VIEWS:
        argv = ["overview", "--view", v, "--home-root", str(home), "--json"] + (["--project", "alpha"] if v in ("project", "envelopes", "setup") else [])
        rc, out, err = _cli(*argv)
        assert rc == 0, f"{v}: rc={rc} {err}"
        env = json.loads(out)
        assert env["ok"] is True and env["request"]["view"] == v and env["error"] is None
        assert env["idempotency_key"] == _expected_key(v, state_version=env["state_version"])
    _show("[CLI] 7 视图 --json 全部 ok")


def test_item3_expected_state_version_guard(rig):
    home = rig["home"]
    rc, out, _ = _cli("overview", "--view", "parity", "--home-root", str(home), "--json")
    sv = json.loads(out)["state_version"]
    rc, out, err = _cli("overview", "--view", "parity", "--home-root", str(home), "--expected-state-version", sv, "--json")
    assert rc == 0 and json.loads(out)["state_version"] == sv
    rc, out, _ = _cli("overview", "--view", "parity", "--home-root", str(home), "--expected-state-version", "0000000000000000", "--json")
    env = json.loads(out)
    _show(f"[state_version 守卫] rc={rc} error={env['error']}")
    assert rc == 1 and env["ok"] is False and env["data"] is None and env["state_version"] is None
    assert env["error"]["code"] == "STATE_VERSION_MISMATCH" and env["error"]["exit_code"] == 1
    assert env["idempotency_key"] == _expected_key("parity", code="STATE_VERSION_MISMATCH")
    rc, out, err = _cli("overview", "--view", "parity", "--home-root", str(home), "--expected-state-version", "0000000000000000")
    assert rc == 1 and out == "" and err.startswith("STATE_VERSION_MISMATCH:")


def test_item3_workspace_root_derives_project_and_home(rig):
    """--workspace-root(全局 / 子命令级同义)= 治理根经 F144 解析: 其 project.json#project = --project 缺省; 与 --project 不同 = 冲突;
    未注册 / 非法根 = F144 拒因原码透传(退出码 1); home 根 = 注册了该治理根的上一级。"""
    alpha, beta = rig["alpha"], rig["beta"]
    rc, out, err = _cli("overview", "--view", "project", "--workspace-root", str(alpha), "--json")
    env = json.loads(out)
    _show(f"[--workspace-root] rc={rc} request={env.get('request')} error={env.get('error')}")
    assert rc == 0 and env["request"]["project"] == "alpha" and Path(env["request"]["home_root"]) == rig["home"].resolve()
    assert env["data"]["selected"]["project"] == "alpha"
    rc, out, _ = _cli("--workspace-root", str(beta), "overview", "--view", "project", "--json")
    assert rc == 0 and json.loads(out)["request"]["project"] == "beta"
    rc, out, _ = _cli("overview", "--view", "project", "--project", "alpha", "--workspace-root", str(beta), "--json")
    env = json.loads(out)
    assert rc == 2 and env["error"]["code"] == "OVERVIEW_PROJECT_CONFLICT" and env["error"]["exit_code"] == 2
    rc, out, _ = _cli("overview", "--view", "project", "--project", "beta", "--workspace-root", str(beta), "--json")
    assert rc == 0 and json.loads(out)["request"]["project"] == "beta"
    # 非法治理根: F144 原码透传, 退出码 1, 不回落
    rc, out, _ = _cli("overview", "--view", "home", "--workspace-root", str(rig["userhome"] / "elsewhere"), "--json")
    env = json.loads(out)
    _show(f"[非法治理根] rc={rc} error={env.get('error')}")
    assert rc == 1 and env["ok"] is False and env["error"]["code"] == "GOVERNANCE_ROOT_UNRESOLVED" and env["error"]["exit_code"] == 1
    # 不取项目的视图给了 --workspace-root 只定位 home 根
    rc, out, _ = _cli("overview", "--view", "projects", "--workspace-root", str(beta), "--json")
    env = json.loads(out)
    assert rc == 0 and env["request"]["project"] is None and Path(env["request"]["home_root"]) == rig["home"].resolve()


def test_item3_parity_matrix_verified_live(rig):
    from tools.aipos_cli.agent_cli_contract import parity_board

    board = parity_board()
    assert board["all_parse_ok"] is True, [(e["key"], e["parse_ok"]) for e in board["write_exceptions"]]
    flags = {e["key"]: (e["delegation_flag"], e["delegated_support"]) for e in board["write_exceptions"]}
    _show(f"[对等矩阵] {flags}")
    for key, (flag, support) in flags.items():
        assert support in ("owner_delegated", "owner_only")
        assert (support == "owner_delegated") == flag, f"{key}: 声明 {support} 与 CLI 是否挂 --delegation-id({flag})不一致"
    assert {k for k, (f, _) in flags.items() if f} == {"envelope_mint", "owner_inbox_decide", "enroll_code", "project_grant"}
    pages = {p["page"] for p in board["readonly_pages"]}
    assert {"home", "overview", "project", "roadmap", "onboarding", "engineering", "history", "setup", "inbox", "envelopes", "upgrade", "workstation", "legacy_project"} == pages
    assert all(p["parse_ok"] for p in board["readonly_pages"])


def _cjk_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if CJK_RE.search(ln)]


def test_item3_text_mode_is_summary_and_en_has_no_cjk(rig):
    home = rig["home"]
    rc, out, err = _cli("overview", "--view", "projects", "--home-root", str(home))
    _show(f"[文本 projects zh] rc={rc}\n{out}{err}")
    assert rc == 0 and "alpha" in out and "beta" in out and "state_version" in out and "--json" in out and err == ""
    for v in VIEWS:
        argv = ["overview", "--view", v, "--home-root", str(home), "--lang", "en"] + (["--project", "alpha"] if v in ("project", "envelopes", "setup") else [])
        rc, out, err = _cli(*argv)
        bad = _cjk_lines(out)
        assert rc == 0 and not bad and not _cjk_lines(err), f"{v}: stdout={bad} stderr={_cjk_lines(err)}"
        if v == "projects":
            assert "projects: 2 registered" in out
        if v == "project":
            assert "selected project: alpha" in out and "in-flight" in out
        if v == "parity":
            assert "[write exception]" in out and "[read-only page]" in out and "parses yes" in out
        if v == "setup":
            assert "setup check:" in out
    rc, out, err = _cli("overview", "--view", "nope", "--home-root", str(home), "--lang", "en")
    assert rc == 2 and out == "" and err.startswith("OVERVIEW_VIEW_INVALID: ") and not CJK_RE.search(err)
    _show("[文本 en] 7 视图 + 拒因 零 CJK(stdout + stderr)")


# ===========================================================================
# 返工 r1(审计 verdict_AIPOS-F304_20261213_103955): F-1-1 幂等键 <view> 段 / F-3-1 --workspace-root 路径 en 零 CJK
# ===========================================================================

def test_rework1_idempotency_key_carries_view_segment(rig):
    """F-1-1: 成功与失败信封的 idempotency_key 都含 <view> 段且与声明模板一致; 不同视图同一拒因 = 不同键(含透传码)。"""
    home = rig["home"]
    keys = {}
    for v in VIEWS:
        argv = ["overview", "--view", v, "--home-root", str(home), "--json"] + (["--project", "alpha"] if v in ("project", "envelopes", "setup") else [])
        rc, out, _ = _cli(*argv)
        env = json.loads(out)
        assert rc == 0 and env["ok"] is True
        keys[v] = env["idempotency_key"]
        assert env["idempotency_key"] == _expected_key(v, state_version=env["state_version"])
    assert len(set(keys.values())) == len(VIEWS)
    # 同一拒因(OVERVIEW_PROJECT_UNEXPECTED: 不取项目的视图给了 --project)在不同视图下 = 不同键, 每条仍按声明模板填出
    refused = {}
    for v in ("home", "projects", "onboarding", "parity"):
        rc, out, _ = _cli("overview", "--view", v, "--project", "alpha", "--home-root", str(home), "--json")
        env = json.loads(out)
        assert rc == 2 and env["error"]["code"] == "OVERVIEW_PROJECT_UNEXPECTED"
        refused[v] = env["idempotency_key"]
        assert refused[v] == _expected_key(v, code="OVERVIEW_PROJECT_UNEXPECTED")
    assert len(set(refused.values())) == 4, f"不同视图同一拒因须不同键: {refused}"
    # 非法 --view: <view> 段 = 请求原词, 与合法视图的键不同
    rc, out, _ = _cli("overview", "--view", "nope", "--home-root", str(home), "--json")
    invalid = json.loads(out)["idempotency_key"]
    assert invalid == _expected_key("nope", code="OVERVIEW_VIEW_INVALID") and invalid not in refused.values()
    # STATE_VERSION_MISMATCH 与治理根透传码同样分视图
    mismatch = {}
    for v in ("projects", "parity"):
        rc, out, _ = _cli("overview", "--view", v, "--home-root", str(home), "--expected-state-version", "0000000000000000", "--json")
        env = json.loads(out)
        assert rc == 1 and env["error"]["code"] == "STATE_VERSION_MISMATCH"
        mismatch[v] = env["idempotency_key"]
        assert mismatch[v] == _expected_key(v, code="STATE_VERSION_MISMATCH")
    assert mismatch["projects"] != mismatch["parity"]
    unresolved = set()
    for v in ("home", "projects"):
        rc, out, _ = _cli("overview", "--view", v, "--workspace-root", str(rig["userhome"] / "elsewhere"), "--json")
        env = json.loads(out)
        assert rc == 1 and env["error"]["code"] == "GOVERNANCE_ROOT_UNRESOLVED"
        unresolved.add(env["idempotency_key"])
        assert env["idempotency_key"] == _expected_key(v, code="GOVERNANCE_ROOT_UNRESOLVED")
    assert len(unresolved) == 2
    _show(f"[F-1-1] ok={keys}\n[F-1-1] same-reject={refused}\n[F-1-1] pass-through={sorted(unresolved)}")


def test_rework1_workspace_root_path_en_has_no_cjk_stdout_and_stderr(rig):
    """F-3-1: --workspace-root 路径(治理根已注册、未给 --home-root)7/7 视图 + 未注册根 / 两处冲突分支, --lang en 的 stdout 与 stderr 均零 CJK;
    来源标签与事实相符(不是「显式 --home-root」), 双语。"""
    alpha, home = rig["alpha"], rig["home"]
    for v in VIEWS:  # 可选项目视图的 --project 缺省 = 治理根 project.json#project(alpha), 无需显式给
        argv = ["overview", "--view", v, "--workspace-root", str(alpha), "--lang", "en"]
        rc, out, err = _cli(*argv)
        bad_out, bad_err = _cjk_lines(out), _cjk_lines(err)
        _show(f"[F-3-1 en --workspace-root] view={v} rc={rc} cjk_out={len(bad_out)} cjk_err={len(bad_err)}")
        assert rc == 0 and not bad_out and not bad_err, f"{v}: stdout={bad_out} stderr={bad_err}"
        assert not any("--home-root" in ln for ln in out.splitlines() if "source:" in ln), f"{v}: 来源标签谎称显式 --home-root"
        source_line = next(ln for ln in out.splitlines() if "source:" in ln)
        assert "derived from --workspace-root" in source_line, source_line
    # 全局级 --workspace-root 同义
    rc, out, err = _cli("--workspace-root", str(alpha), "overview", "--view", "projects", "--lang", "en")
    assert rc == 0 and not _cjk_lines(out) and not _cjk_lines(err)
    # 未注册治理根: F144 原码透传, 文本与 --json 都是声明 en 文案
    elsewhere = str(rig["userhome"] / "elsewhere")
    rc, out, err = _cli("overview", "--view", "home", "--workspace-root", elsewhere, "--lang", "en")
    _show(f"[F-3-1 en 未注册根 text] rc={rc}\n{err}")
    assert rc == 1 and out == "" and err.startswith("GOVERNANCE_ROOT_UNRESOLVED: ") and not _cjk_lines(err)
    rc, out, err = _cli("overview", "--view", "home", "--workspace-root", elsewhere, "--lang", "en", "--json")
    env = json.loads(out)
    assert rc == 1 and env["ok"] is False and env["error"]["code"] == "GOVERNANCE_ROOT_UNRESOLVED" and env["error"]["exit_code"] == 1
    assert not CJK_RE.search(json.dumps(env["error"], ensure_ascii=False)) and not _cjk_lines(err)
    # 全局与子命令级 --workspace-root 指向不同 = GOVERNANCE_ROOT_CONFLICT, 同样零 CJK
    rc, out, err = _cli("--workspace-root", str(alpha), "overview", "--view", "home", "--workspace-root", elsewhere, "--lang", "en")
    assert rc == 1 and out == "" and err.startswith("GOVERNANCE_ROOT_CONFLICT: ") and not _cjk_lines(err)
    rc, out, _ = _cli("--workspace-root", str(alpha), "overview", "--view", "home", "--workspace-root", elsewhere, "--lang", "en", "--json")
    env = json.loads(out)
    assert rc == 1 and env["error"]["code"] == "GOVERNANCE_ROOT_CONFLICT" and not CJK_RE.search(json.dumps(env["error"], ensure_ascii=False))
    assert env["idempotency_key"] == _expected_key("home", code="GOVERNANCE_ROOT_CONFLICT")
    # zh 同一路径 = 双语的另一面; 给了 --home-root 则来源如实为显式
    rc, out, err = _cli("overview", "--view", "projects", "--workspace-root", str(alpha))
    assert rc == 0 and "由 --workspace-root 推导" in out and "显式 --home-root" not in out and err == ""
    rc, out, err = _cli("overview", "--view", "projects", "--workspace-root", str(alpha), "--home-root", str(home), "--lang", "en")
    assert rc == 0 and "(source: explicit --home-root)" in out and not _cjk_lines(err)
    _show("[F-3-1] --workspace-root 路径 7 视图 + 未注册根 + 冲突, en stdout/stderr 零 CJK")


def test_rework1_workspace_root_undeclared_project_is_declined_not_crash(rig):
    """返工中发现: 治理根 project.json 未声明 project 时 _resolve_request 重读 declared_project_id 抛 ValueError 裸崩(无信封, 连不取项目的
    视图也崩); 声明 = view=project → OVERVIEW_PROJECT_NOT_FOUND(退出码 1), 其余视图只据治理根定位 home 根。"""
    from tools.aipos_cli.workspace_config import scaffold_project

    gamma = scaffold_project(rig["home"], "gamma", registered_by="owner.gamma")
    pj = gamma / "project.json"
    doc = json.loads(pj.read_text(encoding="utf-8"))
    doc.pop("project", None)
    pj.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    rc, out, err = _cli("overview", "--view", "project", "--workspace-root", str(gamma), "--lang", "en", "--json")
    env = json.loads(out)
    _show(f"[未声明项目 project 视图] rc={rc} error={env.get('error')}")
    assert rc == 1 and env["ok"] is False and env["data"] is None
    assert env["error"]["code"] == "OVERVIEW_PROJECT_NOT_FOUND" and env["error"]["exit_code"] == 1
    assert env["idempotency_key"] == _expected_key("project", code="OVERVIEW_PROJECT_NOT_FOUND")
    assert "declares no project" in env["error"]["message"] and str(gamma) in env["error"]["message"] and not CJK_RE.search(json.dumps(env, ensure_ascii=False))
    # 文本 en: 同一码, stdout 空, stderr 零 CJK
    rc, out, err = _cli("overview", "--view", "project", "--workspace-root", str(gamma), "--lang", "en")
    assert rc == 1 and out == "" and err.startswith("OVERVIEW_PROJECT_NOT_FOUND: ") and not _cjk_lines(err)
    # 文本 zh
    rc, out, err = _cli("overview", "--view", "project", "--workspace-root", str(gamma))
    assert rc == 1 and err.startswith("OVERVIEW_PROJECT_NOT_FOUND: --workspace-root 治理根") and "未声明 project" in err
    # 显式 --project 覆盖缺省(可选)
    rc, out, _ = _cli("overview", "--view", "project", "--project", "alpha", "--workspace-root", str(gamma), "--json")
    env = json.loads(out)
    assert rc == 0 and env["ok"] is True and env["request"]["project"] == "alpha" and Path(env["request"]["home_root"]) == rig["home"].resolve()
    # 不取项目 / 可选项目的视图: 只据治理根定位 home 根, 不崩
    for v in ("home", "projects", "onboarding", "parity", "envelopes"):
        rc, out, err = _cli("overview", "--view", v, "--workspace-root", str(gamma), "--json")
        env = json.loads(out)
        assert rc == 0 and env["ok"] is True, f"{v}: rc={rc} {err}"
        assert env["request"]["project"] is None and Path(env["request"]["home_root"]) == rig["home"].resolve()
    rc, out, err = _cli("overview", "--view", "setup", "--workspace-root", str(gamma), "--json")
    env = json.loads(out)
    assert rc == 0 and env["ok"] is True and env["request"]["project"] in {"alpha", "beta"}  # setup 落到首个可见未暂停项目, 不猜成 gamma


# ===========================================================================
# 返工 r2(审计 verdict_AIPOS-F304_20261213_133744): F-N1 setup 项目选取规则 = board_pages._pick_entry 单一实现 / F-N2 空串 --view /
# F-N3 setup 专用 OVERVIEW_PROJECT_REQUIRED 文案 / F-N4 文本模式 setup 项目行 / F-N5 声明归码单一
# ===========================================================================

def _set_status(root: Path, status: str) -> None:
    """夹具项目 project.json#status(唯一读取口 workspace_config.project_status; 值域 active | paused | test, test = 看板隐藏)。"""
    pj = root / "project.json"
    doc = json.loads(pj.read_text(encoding="utf-8"))
    doc["status"] = status
    pj.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _set_active_project(userhome: Path, name: str) -> None:
    cfg = userhome / ".lybra" / "config.json"
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    doc["active_project"] = name
    cfg.write_text(json.dumps(doc), encoding="utf-8")


def _record_setup_calls(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """记下 collect_setup 实际被叫用的治理根(所检查的项目 = 事实, 不靠信封自述)。"""
    from tools.aipos_cli import board_pages

    calls: list[Path] = []
    real = board_pages.collect_setup
    monkeypatch.setattr(board_pages, "collect_setup", lambda root, params: calls.append(Path(root).resolve()) or real(root, params))
    return calls


def test_rework2_setup_default_project_is_first_visible_unpaused_not_active(rig, monkeypatch):
    """F-N1(a): 活动项目(beta) ≠ 首个可见未暂停项目(alpha)时, 不带 --project 的 `--view setup` 检查 alpha(= board_pages._pick_entry 同一规则,
    不读 home 活动项目, 也不读 LYBRA_ACTIVE_PROJECT); 显式 --project 优先。F-N4: 文本模式输出所检查的项目名(zh / en, en 零 CJK)。"""
    from tools.aipos_cli.agent_cli_contract import collect_headless_overview
    from tools.aipos_cli.board_pages import _pick_entry, home_entries, visible_entries
    from tools.aipos_cli.workspace_config import project_status

    home = rig["home"]
    _set_active_project(rig["userhome"], "beta")
    assert project_status(rig["alpha"]) == project_status(rig["beta"]) == "active"
    entries = home_entries(home)
    shown, _hidden = visible_entries(entries, False)
    assert _pick_entry(entries, shown, None)["name"] == "alpha", "夹具前提: alpha = 首个可见未暂停项目, 活动项目 = beta"
    calls = _record_setup_calls(monkeypatch)
    for env_extra in (None, "beta"):  # 全局配置 active_project=beta; 再加环境变量 LYBRA_ACTIVE_PROJECT=beta —— 两路活动项目都不参与选取
        monkeypatch.delenv("LYBRA_ACTIVE_PROJECT", raising=False)
        if env_extra:
            monkeypatch.setenv("LYBRA_ACTIVE_PROJECT", env_extra)
        rc, out, err = _cli("overview", "--view", "setup", "--home-root", str(home), "--json")
        env = json.loads(out)
        _show(f"[F-N1 setup 缺省 active={env_extra or 'beta(config)'}] rc={rc} request={env.get('request')} checked={calls[-1:]}")
        assert rc == 0 and env["ok"] is True and env["request"]["view"] == "setup" and env["request"]["project"] == "alpha"
        assert calls[-1] == rig["alpha"].resolve(), "实际自检的治理根 = alpha(不是活动项目 beta)"
    assert collect_headless_overview(home, view="setup")["project"] == "alpha" and calls[-1] == rig["alpha"].resolve()
    rc, out, _ = _cli("overview", "--view", "setup", "--project", "beta", "--home-root", str(home), "--json")
    env = json.loads(out)
    assert rc == 0 and env["request"]["project"] == "beta" and calls[-1] == rig["beta"].resolve()
    # F-N4: 文本模式点名所检查的项目(多项目 home 根下据此辨别检查对象)
    for lang, needle in ((None, "自检项目: alpha"), ("en", "setup project: alpha")):
        argv = ["overview", "--view", "setup", "--home-root", str(home)] + (["--lang", "en"] if lang else [])
        rc, out, err = _cli(*argv)
        _show(f"[F-N4 setup 文本 {lang or 'zh'}] rc={rc}\n{out}{err}")
        assert rc == 0 and err == "" and any(ln.startswith(needle) for ln in out.splitlines()), out
        if lang == "en":
            assert not _cjk_lines(out)


def test_rework2_setup_ladder_and_workspace_root_follow_pick_entry(rig, monkeypatch):
    """F-N1 梯子其余两级 = _pick_entry 同一规则: 可见项目全暂停 = 首个可见(不是 REQUIRED); 可见为空(全部看板隐藏)= OVERVIEW_PROJECT_REQUIRED
    (setup 文案); 按名可选中隐藏 / 暂停项目。F-N1(b)(c): --workspace-root 治理根声明项目 = --project 缺省(优先于首个未暂停与活动项目), 与
    --project 不同 = OVERVIEW_PROJECT_CONFLICT(setup 与 envelopes / project 同等)。"""
    from tools.aipos_cli.agent_cli_contract import AgentContractError, collect_headless_overview

    home, alpha, beta = rig["home"], rig["alpha"], rig["beta"]
    calls = _record_setup_calls(monkeypatch)
    _set_status(alpha, "paused")
    _set_active_project(rig["userhome"], "alpha")  # 活动项目 = 已暂停的 alpha: 既不读活动项目, 也不选暂停项目
    rc, out, _ = _cli("overview", "--view", "setup", "--home-root", str(home), "--json")
    env = json.loads(out)
    _show(f"[F-N1 setup alpha 暂停] rc={rc} request={env.get('request')} checked={calls[-1:]}")
    assert rc == 0 and env["request"]["project"] == "beta" and calls[-1] == beta.resolve()
    # --workspace-root 治理根声明项目 alpha ≠ 活动项目 ≠ 首个未暂停(beta): 声明项目胜出
    rc, out, _ = _cli("overview", "--view", "setup", "--workspace-root", str(alpha), "--json")
    env = json.loads(out)
    _show(f"[F-N1(b) setup --workspace-root alpha] rc={rc} request={env.get('request')} checked={calls[-1:]}")
    assert rc == 0 and env["request"]["project"] == "alpha" and calls[-1] == alpha.resolve()
    rc, out, _ = _cli("--workspace-root", str(alpha), "overview", "--view", "setup", "--json")
    assert rc == 0 and json.loads(out)["request"]["project"] == "alpha" and calls[-1] == alpha.resolve()
    # 与声明项目不同 = 冲突(三视图同等); 相同 = 放行
    for v in ("setup", "envelopes", "project"):
        rc, out, err = _cli("overview", "--view", v, "--workspace-root", str(alpha), "--project", "beta", "--lang", "en", "--json")
        env = json.loads(out)
        _show(f"[F-N1(c) {v} 冲突] rc={rc} error={env.get('error')}")
        assert rc == 2 and env["error"]["code"] == "OVERVIEW_PROJECT_CONFLICT" and env["error"]["exit_code"] == 2
        assert env["idempotency_key"] == _expected_key(v, code="OVERVIEW_PROJECT_CONFLICT")
    rc, out, _ = _cli("overview", "--view", "setup", "--workspace-root", str(alpha), "--project", "alpha", "--json")
    assert rc == 0 and json.loads(out)["request"]["project"] == "alpha" and calls[-1] == alpha.resolve()
    # 可见项目全暂停 = 首个可见(alpha)
    _set_status(beta, "paused")
    got = collect_headless_overview(home, view="setup")
    assert got["project"] == "alpha" and calls[-1] == alpha.resolve()
    # 可见为空(全部 test = 看板隐藏)= REQUIRED(setup 专用文案); 按名仍可选
    _set_status(alpha, "test")
    _set_status(beta, "test")
    with pytest.raises(AgentContractError) as got:
        collect_headless_overview(home, view="setup")
    _show(f"[F-N1 setup 无可见项目] code={got.value.code} text={got.value.text}")
    assert got.value.code == "OVERVIEW_PROJECT_REQUIRED" and got.value.exit_code == 2 and got.value.text == "error_project_required_setup"
    assert collect_headless_overview(home, view="setup", project="beta")["project"] == "beta" and calls[-1] == beta.resolve()


def test_rework2_empty_view_string_is_refused_not_defaulted(rig):
    """F-N2: 显式 `--view ""` = 非法视图, fail-closed 拒 OVERVIEW_VIEW_INVALID(退出码 2; --json 仍是信封, request.view / 键的 <view> 段 = 原词空串,
    不静默当缺省 home); 只有未传 --view 才取缺省 home; API 层同口径。"""
    from tools.aipos_cli.agent_cli_contract import AgentContractError, build_agent_envelope, collect_headless_overview

    home, alpha = rig["home"], rig["alpha"]
    rc, out, _ = _cli("overview", "--view", "", "--home-root", str(home), "--json")
    env = json.loads(out)
    _show(f"[F-N2 --view ''] rc={rc} request={env.get('request')} error={env.get('error')}")
    assert rc == 2 and env["ok"] is False and env["data"] is None and env["state_version"] is None
    assert env["error"]["code"] == "OVERVIEW_VIEW_INVALID" and env["error"]["exit_code"] == 2 and env["request"]["view"] == ""
    assert env["idempotency_key"] == _expected_key("", code="OVERVIEW_VIEW_INVALID")
    rc, out, err = _cli("overview", "--view", "", "--home-root", str(home), "--lang", "en")
    assert rc == 2 and out == "" and err.startswith("OVERVIEW_VIEW_INVALID: ") and not _cjk_lines(err)
    # --workspace-root / --project 路径同拒(视图核验先于项目规则)
    for argv in (["overview", "--view", "", "--workspace-root", str(alpha), "--json"],
                 ["overview", "--view", "", "--project", "alpha", "--home-root", str(home), "--json"]):
        rc, out, _ = _cli(*argv)
        env = json.loads(out)
        assert rc == 2 and env["error"]["code"] == "OVERVIEW_VIEW_INVALID" and env["idempotency_key"] == _expected_key("", code="OVERVIEW_VIEW_INVALID")
    # 对照: 未传 --view = 缺省 home; 空格串早已拒
    rc, out, _ = _cli("overview", "--home-root", str(home), "--json")
    assert rc == 0 and json.loads(out)["request"]["view"] == "home"
    rc, out, _ = _cli("overview", "--view", " ", "--home-root", str(home), "--json")
    assert rc == 2 and json.loads(out)["error"]["code"] == "OVERVIEW_VIEW_INVALID" and json.loads(out)["idempotency_key"] == _expected_key(" ", code="OVERVIEW_VIEW_INVALID")
    # API 层: 签名缺省 = home; 显式空串 / None 不回落缺省
    assert collect_headless_overview(home)["project"] is None and collect_headless_overview(home)["data"]
    for bad in ("", None):
        with pytest.raises(AgentContractError) as got:
            collect_headless_overview(home, view=bad)
        assert got.value.code == "OVERVIEW_VIEW_INVALID" and got.value.exit_code == 2
    # 信封: 未给视图 = 缺省 home 段; 显式空串 = 原词段(不压成 home)
    env = build_agent_envelope("lybra_overview", {"a": 1})
    assert env["idempotency_key"] == _expected_key("home", state_version=env["state_version"])
    bad = build_agent_envelope("lybra_overview", None, ok=False, error={"code": "OVERVIEW_VIEW_INVALID", "message": "m", "exit_code": 2, "hint": "h"}, view="")
    assert bad["idempotency_key"] == _expected_key("", code="OVERVIEW_VIEW_INVALID") != _expected_key("home", code="OVERVIEW_VIEW_INVALID")
    bad = build_agent_envelope("lybra_overview", None, ok=False, error={"code": "OVERVIEW_VIEW_INVALID", "message": "m", "exit_code": 2, "hint": "h"}, request={"view": ""})
    assert bad["idempotency_key"] == _expected_key("", code="OVERVIEW_VIEW_INVALID")


def test_rework2_setup_required_text_names_setup_view(rig, tmp_path):
    """F-N3: 空 home 根下 `--view setup` → OVERVIEW_PROJECT_REQUIRED 用 setup 专用文案(点名 view=setup, 不再说成 view=project), 双语,
    en 零 CJK; view=project 缺 --project 仍用 project 文案(两键并存, zh/en 键集相等由 test_item1 守)。"""
    from tools.aipos_cli.agent_cli_contract import overview_declaration

    empty = tmp_path / "empty-home"
    empty.mkdir()
    rc, out, err = _cli("overview", "--view", "setup", "--home-root", str(empty), "--lang", "en")
    _show(f"[F-N3 setup 空 home en] rc={rc}\n{out}{err}")
    first = err.splitlines()[0]
    assert rc == 2 and out == "" and err.startswith("OVERVIEW_PROJECT_REQUIRED: ") and not _cjk_lines(err)
    assert "view=setup" in first and "view=project" not in first and "--project <name>" in first and str(empty.resolve()) in first
    rc, out, err = _cli("overview", "--view", "setup", "--home-root", str(empty))
    first = err.splitlines()[0]
    _show(f"[F-N3 setup 空 home zh] rc={rc}\n{err}")
    assert rc == 2 and out == "" and err.startswith("OVERVIEW_PROJECT_REQUIRED: ") and "view=setup" in first and "view=project" not in first and "--project" in first
    rc, out, _ = _cli("overview", "--view", "setup", "--home-root", str(empty), "--json")
    env = json.loads(out)
    assert rc == 2 and env["error"]["code"] == "OVERVIEW_PROJECT_REQUIRED" and env["error"]["exit_code"] == 2 and env["request"]["view"] == "setup"
    assert "view=setup" in env["error"]["message"] and env["idempotency_key"] == _expected_key("setup", code="OVERVIEW_PROJECT_REQUIRED")
    # 对照: view=project 缺 --project = project 文案(原键不动), 键不同
    rc, out, err = _cli("overview", "--view", "project", "--home-root", str(empty), "--lang", "en")
    assert rc == 2 and err.startswith("OVERVIEW_PROJECT_REQUIRED: view=project needs --project")
    rc, out, _ = _cli("overview", "--view", "project", "--home-root", str(empty), "--json")
    assert json.loads(out)["idempotency_key"] == _expected_key("project", code="OVERVIEW_PROJECT_REQUIRED")
    texts = overview_declaration()["texts"]
    for lang in ("zh", "en"):
        assert "view=setup" in texts[lang]["error_project_required_setup"] and "view=project" in texts[lang]["error_project_required"]
    assert not CJK_RE.search(texts["en"]["error_project_required_setup"]) and not CJK_RE.search(texts["en"]["setup_project_line"])
    assert "{project}" in texts["zh"]["setup_project_line"] and "{project}" in texts["en"]["setup_project_line"]


def test_rework2_declaration_aligned_with_pick_entry_and_single_attribution():
    """F-N1 / F-N5 / F-N2(声明单源): description 与 view_sources.setup 写明 setup 项目选取 = board_pages._pick_entry 同一规则(不读活动项目)、
    治理根声明项目「仅 project / envelopes / setup 视图采用」且三者适用 OVERVIEW_PROJECT_CONFLICT; OVERVIEW_PROJECT_REQUIRED 单一归码(不再与
    OVERVIEW_PROJECT_NOT_FOUND 在「治理根未声明项目」上重叠); --view 空串 = OVERVIEW_VIEW_INVALID。"""
    from tools.aipos_cli.agent_cli_contract import overview_declaration

    decl = overview_declaration()
    desc = str(decl["description"])
    assert "home 活动项目" not in desc and "仅 project / envelopes 视图采用" not in desc, "不实文案须删"
    assert "board_pages._pick_entry" in desc and "首个可见未暂停项目" in desc and "否则首个可见项目" in desc
    assert "仅 project / envelopes / setup 视图采用" in desc and "OVERVIEW_PROJECT_CONFLICT" in desc
    assert "board_pages._pick_entry" in str(decl["view_sources"]["setup"]["collector"])
    codes = decl["error_codes"]
    required = str(codes["OVERVIEW_PROJECT_REQUIRED"])
    assert "且 --workspace-root 未声明项目" not in required, "F-N5: 与 NOT_FOUND 重叠的从句须删"
    assert "OVERVIEW_PROJECT_NOT_FOUND" in required and "view=setup" in required
    assert "未声明 project" in str(codes["OVERVIEW_PROJECT_NOT_FOUND"])
    assert "空串" in str(codes["OVERVIEW_VIEW_INVALID"]), "F-N2: 声明写明空串 = OVERVIEW_VIEW_INVALID"
    view_desc = str(decl["parameters"]["properties"]["view"]["description"])
    assert "空串" in view_desc and "OVERVIEW_VIEW_INVALID" in view_desc and "未传" in view_desc


def test_item3_declared_envelope_fields_must_match_implementation(monkeypatch):
    """声明与实现不符 = SchemaLoadError(不猜)。"""
    from tools.aipos_cli import agent_cli_contract as acc
    from tools.schema_loader import SchemaLoadError

    monkeypatch.setattr(acc, "ENVELOPE_FIELDS", ENVELOPE_FIELDS - {"request"})
    with pytest.raises(SchemaLoadError):
        acc.build_agent_envelope("lybra_overview", {"a": 1})
    monkeypatch.setattr(acc, "ENVELOPE_FIELDS", tuple(ENVELOPE_FIELDS))
    # 声明有、实现无(视图未分派)= SchemaLoadError, 不猜
    monkeypatch.setattr(acc, "_DECL", {"contract_version": "1.0", "views": ["home", "ghost"], "view_project_modes": ["none", "optional", "required"],
                                       "view_sources": {"home": {"project": "none"}, "ghost": {"project": "none"}},
                                       "error_codes": {"X": 1}, "exit_codes": {"ok": {"code": 0}, "refused": {"code": 1}, "usage": {"code": 2}, "collect_failed": {"code": 3}},
                                       "board_parity": {"write_exceptions": [], "readonly_pages": []}, "texts": {"zh": {"a": "1"}, "en": {"a": "1"}},
                                       "envelope_fields": dict.fromkeys(ENVELOPE_FIELDS)})
    with pytest.raises(SchemaLoadError):
        acc.collect_headless_overview(Path("/nonexistent-home"), view="ghost")
    # 声明缺块(无 exit_codes)= fail-closed
    monkeypatch.setattr(acc, "_DECL", None)
    monkeypatch.setattr(acc, "load_schema", lambda _name: {"verbs": {acc.OVERVIEW_VERB: {"contract_version": "1.0", "views": ["home"],
                                                                                       "view_sources": {"home": {"project": "none"}}}}})
    with pytest.raises(SchemaLoadError):
        acc.overview_declaration()
