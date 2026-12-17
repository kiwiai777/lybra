"""AIPOS-F117: 入口与文字收尾——看板导入收敛到 project new、过时文案改读声明、文档棘轮扩面
(gap #53/#52/#51/#54/#57/#62/#65/#75/#78)。

① 看板「导入既有项目」(Owner 10-04 裁定 gap #53): 建项目 = project_structure.import_project_structure →
   workspace_config.scaffold_project(`lybra project new` 唯一实现), 落点 = <home 根>/<项目名>(home 根同 project new 的
   AIPOS-226 优先级梯), 不再建 ~/.lybra/workspaces/。靶场 = 真起看板进程(临时端口 + 临时 HOME + 临时 home 根 + 临时
   repo-root), 经 HTTP 登录后 POST /api/project-structure/import(目录模式 + 文件模式), 断言产物与 project new 同形、
   ~/.lybra/workspaces 未出现; `lybra project import` CLI 同一实现。gap #52: v1 写入方 write_workspace_config /
   default_workspace_config 删除; serve 与看板读 .lybra/config.json 同一读取口 workspace_runtime_config。
② 过时文案: BRANCH_WRONG_BASE 出口教 merge(读 transitions N5.branch_integration.base_sync, gap #75);
   dispatch_exception 改读驱动方(gap #57); lybra_loop.launch 条件⑥ 与 enums harness 描述按卡号取 kickoff(gap #65);
   F110 拉起声明不再提已删的 kickoff 危险字符模块(gap #78, F103 夹具豁免撤销); gap #54 两处(tools.py workspace_init 注释、agent watch
   --gate-url help)已由 AIPOS-F101/F103 消解, 此处守不回流。
③ roles.schema custom_roles 不再手写 builtin_classes(漏 advisor), 内置类 = roles[] 全集; 队列终态读 enums terminal
   声明, withdrawn 卡推导为终态(gap #62)。
④ 文档棘轮扩面见 tests/test_aipos_f96_docs_retired_practice_ratchet.py(0_control_plane/ 入扫描面); 此处守模板协议文档已删。

只写 pytest tmp_path(临时 HOME / home 根 / repo-root), 看板只起在临时端口并在 finally 内收尸; 不连生产门、不写真实治理根/工位。

AIPOS-F314 (Phase 5-3): the board under web/ has been removed entirely, so the real-board-process range (`board_range`) and the two
"board import = 405 BOARD_READ_ONLY" cases were removed with it; `lybra project import` / `project new` CLI cases and the
v1-writer-retired guard (now serve-side only) stay.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LYBRA_BIN = REPO_ROOT / "bin" / "lybra"
sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli.project_structure import emit_yaml  # noqa: E402


def _show(line: str) -> None:
    print(line, flush=True)


def _isolated_env(home: Path, gov_home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LYBRA_", "AIPOS_"))}
    env["HOME"] = str(home)
    env["LYBRA_HOME_ROOT"] = str(gov_home)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _source_workspace(root: Path) -> Path:
    """一个「既有项目」: 有 project.json(带代码仓)、治理文档与普通文档。"""
    (root / "5_tasks" / "queue" / "pending").mkdir(parents=True)
    (root / "governance").mkdir(parents=True)
    (root / "project.json").write_text(json.dumps({"project": "legacy", "code_repo": "/code/legacy", "config_version": 1}),
                                       encoding="utf-8")
    (root / "governance" / "decision_log.md").write_text("# Decisions\n", encoding="utf-8")
    (root / "governance" / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (root / "README.md").write_text("# Legacy\n\nAn existing project.\n", encoding="utf-8")
    return root


def _structure_file(path: Path, name: str = "from-file") -> Path:
    path.write_text(emit_yaml({
        "schema_version": 1,
        "project_name": name,
        "code_repos": ["/code/from-file"],
        "governance_files": {"decision_log": "governance/decision_log.md"},
        "doc_manifest": [{"source_path": "governance/plan.md", "target_path": "governance/plan.md", "kind": "governance"}],
    }), encoding="utf-8")
    return path


def _assert_project_new_shape(root: Path, name: str, code_repo: str) -> None:
    from tools.aipos_cli.task_loader import QUEUE_SKELETON_STATES, queue_root_for
    from tools.aipos_cli.workspace_config import governance_paths, stage_archive_root

    decl = json.loads((root / "project.json").read_text(encoding="utf-8"))
    assert decl["project"] == name and decl["code_repo"] == code_repo and decl["config_version"] == 1, decl
    for state in QUEUE_SKELETON_STATES:
        assert (Path(queue_root_for(root)) / state).is_dir(), state
    paths = governance_paths(root)
    assert paths["decision_log"].is_file()
    snaps = [p for p in stage_archive_root(root).glob("*.md") if p.name.lower() != "readme.md"]  # AIPOS-F145: 唯一读取口
    assert snaps, "project new 首份阶段快照「项目创建」"
    assert (root / "migration-checklist.md").is_file()
    # 原第二实现的产物不再出现
    assert not (root / ".lybra" / "config.json").exists()
    assert not (root / "README.md").exists()


# ---------------------------------------------------------------------------
# ① 看板导入靶场(真看板进程, 临时端口) —— AIPOS-F314: 看板 web/ 已整体删除, board_range 夹具与两条看板导入只读用例随之移除;
#    建项目单一入口 lybra project new / project import 的 CLI 用例保留在下方
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(url: str, *, body: dict | None = None, cookie: str | None = None) -> tuple[int, dict, str | None]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET")
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}"), resp.headers.get("Set-Cookie")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}"), None


def test_item1_import_reuses_scaffold_project_single_implementation(tmp_path, monkeypatch):
    """导入建项目只经 scaffold_project(打桩计数); 产品代码再无 ~/.lybra/workspaces 落点。"""
    from tools.aipos_cli import project_structure, workspace_config

    calls: list[tuple] = []
    real = workspace_config.scaffold_project

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(workspace_config, "scaffold_project", spy)
    result = project_structure.import_project_structure(_structure_file(tmp_path / "s.yaml", "spy-proj"), tmp_path / "gh",
                                                        actor="f117.probe")
    assert result["ok"] and len(calls) == 1, (result, calls)
    assert calls[0][0][1] == "spy-proj" and calls[0][1]["registered_by"] == "f117.probe"
    src = (REPO_ROOT / "tools" / "aipos_cli" / "project_structure.py").read_text(encoding="utf-8")
    for retired in ("STANDARD_FIVE_PIECE = ", "LYBRA_IGNORE_PATTERNS = ", '"workspace_root": "."', "def import_project_from_yaml"):
        assert retired not in src, retired
    proc = subprocess.run(["git", "grep", "-n", "-F", '"workspaces" / ', "--", "tools", ":!**/tests/**"],  # AIPOS-F314: web/ 已删
                          cwd=REPO_ROOT, capture_output=True, text=True)
    assert proc.returncode == 1, proc.stdout  # 1 = 无命中


def test_item1_cli_project_import_same_implementation(tmp_path):
    home, gov_home = tmp_path / "home", tmp_path / "govhome"
    home.mkdir()
    sf = _structure_file(tmp_path / "structure.yaml", "cli-imported")
    env = _isolated_env(home, gov_home)
    env.pop("LYBRA_HOME_ROOT")
    base = ["node", str(LYBRA_BIN), "project", "import", str(sf), "--home-root", str(gov_home), "--actor", "f117.cli"]
    dry = subprocess.run(base + ["--dry-run"], cwd=str(home), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                         text=True, timeout=120)
    _show(f"[① lybra project import --dry-run] exit {dry.returncode}\n{dry.stdout}{dry.stderr}")
    assert dry.returncode == 0 and not (gov_home / "cli-imported").exists()
    real = subprocess.run(base, cwd=str(home), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    _show(f"[① lybra project import] exit {real.returncode}\n{real.stdout}{real.stderr}")
    assert real.returncode == 0, real.stderr
    _assert_project_new_shape(gov_home / "cli-imported", "cli-imported", "/code/from-file")
    assert json.loads((gov_home / "cli-imported" / "project.json").read_text(encoding="utf-8"))["registered_by"] == "f117.cli"
    assert not (home / ".lybra" / "workspaces").exists()


def test_item1_v1_writer_retired_and_config_read_single_source(tmp_path):
    """gap #52: v1 写入方删除; serve(_config_defaults)读 .lybra/config.json 经 workspace_runtime_config。
    AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除 —— 原「看板 _runtime_config_defaults 与 serve 同一读取口」半边断言随之移除。"""
    from tools.aipos_cli import aipos_cli, workspace_config

    assert not hasattr(workspace_config, "write_workspace_config")
    assert not hasattr(workspace_config, "default_workspace_config")
    assert "workspace_runtime_config(" in (REPO_ROOT / "tools/aipos_cli/aipos_cli.py").read_text(encoding="utf-8")
    ws = tmp_path / "ws"
    (ws / ".lybra").mkdir(parents=True)
    assert aipos_cli._config_defaults(ws)["config_path"] is None  # 文件缺 = 全缺省
    assert aipos_cli._config_defaults(ws)["mcp_port"] == workspace_config.DEFAULT_MCP_PORT
    (ws / ".lybra" / "config.json").write_text(json.dumps({"board": {"port": 1}, "mcp": {"transport_token_env": "X_TOK"}}),
                                               encoding="utf-8")
    cli_view = aipos_cli._config_defaults(ws)
    assert cli_view["board_port"] == 1 and cli_view["transport_token_env"] == "X_TOK"
    (ws / ".lybra" / "config.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError):
        aipos_cli._config_defaults(ws)  # 启动路径 fail-closed


def test_item1_runtime_config_reader_non_strict_reports_error_and_falls_back(tmp_path):
    """AIPOS-F314 返工 1: 看板登录地址读者 board_login.resolve_board_url 随看板登录客户端整体删除, 本条改测同一读取口
    workspace_runtime_config 的只读面(strict=False): .lybra/config.json 的 board 段照读、读坏不静默(config_error 带原文)并取缺省;
    启动路径 strict=True 读坏原样抛(fail-closed)。"""
    from tools.aipos_cli.workspace_config import DEFAULT_BOARD_HOST, DEFAULT_BOARD_PORT, workspace_runtime_config

    ws = tmp_path / "ws"
    (ws / ".lybra").mkdir(parents=True)
    cfg = ws / ".lybra" / "config.json"
    cfg.write_text(json.dumps({"board": {"url": "http://ws.example:2/"}}), encoding="utf-8")
    view = workspace_runtime_config(ws, strict=False)
    assert view["board_declared"] and view["board_url"] == "http://ws.example:2/" and view["config_error"] is None
    cfg.write_text(json.dumps({"board": {"host": "10.0.0.1", "port": 3}}), encoding="utf-8")
    view = workspace_runtime_config(ws, strict=False)
    assert (view["board_host"], view["board_port"], view["board_url"]) == ("10.0.0.1", 3, None)
    cfg.write_text(json.dumps({"mcp": {}}), encoding="utf-8")  # 未写 board 段 = 缺省
    view = workspace_runtime_config(ws, strict=False)
    assert not view["board_declared"] and (view["board_host"], view["board_port"]) == (DEFAULT_BOARD_HOST, DEFAULT_BOARD_PORT)
    cfg.write_text("{bad", encoding="utf-8")
    view = workspace_runtime_config(ws, strict=False)
    assert view["config_error"] and not view["board_declared"], "读坏不静默: 错误原文进 config_error"
    assert (view["board_host"], view["board_port"]) == (DEFAULT_BOARD_HOST, DEFAULT_BOARD_PORT)  # 取缺省
    with pytest.raises(ValueError):
        workspace_runtime_config(ws, strict=True)


# ---------------------------------------------------------------------------
# ② 过时文案改读声明 / 改正
# ---------------------------------------------------------------------------


def _schema(name: str) -> dict:
    return json.loads((REPO_ROOT / "schema" / f"{name}.schema.json").read_text(encoding="utf-8"))


def test_item2_branch_wrong_base_exit_reads_base_sync_declaration(monkeypatch):
    from tools.aipos_cli import board_adapter
    from tools.schema_loader import SchemaLoadError

    decl = _schema("transitions")["nodes"]["N5"]["branch_integration"]["base_sync"]
    assert "merge" in decl["command"] and "rebase" not in decl["command"]
    rendered = board_adapter.base_sync_command("card/X-1", "main")
    _show(f"[② BRANCH_WRONG_BASE 出口] {rendered}")
    assert rendered == "git checkout card/X-1 && git merge main"
    src = (REPO_ROOT / "tools" / "aipos_cli" / "board_adapter.py").read_text(encoding="utf-8")
    assert "git rebase" not in src
    import tools.schema_loader as sl

    monkeypatch.setattr(sl, "get_branch_integration", lambda *a, **k: {"base_branch": "main"})
    with pytest.raises(SchemaLoadError):
        board_adapter.base_sync_command("card/X-1", "main")  # 声明缺 = fail-closed, 不回落写死命令


#: 已删模块名(F103 删除物零引用夹具守它; 本夹具不写其字面, 拼接构造)
_DELETED_KICKOFF_MODULE = "kickoff" + "_safe"


def test_item2_declaration_texts_current():
    transitions, verbs, enums = _schema("transitions"), _schema("verbs"), _schema("enums")
    exc = transitions["record_authenticity"]["submission_identity"]["dispatch_exception"]
    assert "驱动方" in exc and "owner-dispatch" not in exc  # gap #57
    launch = json.dumps(verbs, ensure_ascii=False)
    assert "next_card.task_id = 等待目标卡" not in launch and _DELETED_KICKOFF_MODULE not in launch  # gap #65 / #78
    assert "--task-id <等待目标卡>" in launch
    harness = enums["enums"]["harness"]["description"]
    assert "my-tasks --task-id <等待目标卡>" in harness and "= my-tasks next_card.kickoff 原文" not in harness  # gap #65
    f103 = (REPO_ROOT / "tests" / "test_aipos_f103_retire_connector_single_envelope.py").read_text(encoding="utf-8")
    assert f'("{_DELETED_KICKOFF_MODULE}", "schema/verbs.schema.json")' not in f103  # gap #78 豁免撤销


def test_item2_gap54_stays_resolved():
    tools_py = (REPO_ROOT / "tools" / "mcp_server" / "tools.py").read_text(encoding="utf-8")
    assert "workspace_init" not in tools_py
    proc = subprocess.run([sys.executable, "-m", "tools.aipos_cli.aipos_cli", "agent", "watch", "--help"], cwd=str(REPO_ROOT),
                          env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and "--gate-url" not in proc.stdout, proc.stdout


# ---------------------------------------------------------------------------
# ③ roles builtin 类单源 + 终态读声明
# ---------------------------------------------------------------------------


def test_item3_custom_role_builtin_classes_single_source():
    from tools.aipos_cli.custom_roles import _builtin_role_names, validate_builtin_class

    roles = _schema("roles")
    assert "builtin_classes" not in roles["custom_roles"]  # 手写第二份(漏 advisor)已删
    declared = {spec["role"] for spec in roles["roles"]}
    assert "advisor" in declared and _builtin_role_names() == declared
    assert validate_builtin_class("advisor") == (True, None)
    import tools.schema_loader as sl

    assert not hasattr(sl, "get_builtin_role_classes")


def test_item3_withdrawn_is_terminal_by_declaration(tmp_path):
    from tools.aipos_cli import task_loader
    from tools.aipos_cli.next_resolver import derive_next_step
    from tools.aipos_cli.workspace_config import scaffold_project

    values = _schema("enums")["enums"]["queue_state"]["values"]
    assert all(isinstance(v.get("terminal"), bool) for v in values)
    assert task_loader.QUEUE_TERMINAL_STATES == tuple(v["value"] for v in values if v["terminal"]) == ("completed", "withdrawn")
    root = scaffold_project(tmp_path / "gh", "probe")
    wdir = Path(task_loader.queue_root_for(root)) / "withdrawn"
    wdir.mkdir(parents=True)
    (wdir / "probe-w1.md").write_text("---\ntask_id: PROBE-W1\ntitle: w\nstatus: withdrawn\ntask_mode: code\n---\n# w\n",
                                      encoding="utf-8")
    result = derive_next_step("PROBE-W1", root)
    _show(f"[③ withdrawn 推导] {json.dumps(result, ensure_ascii=False)}")
    assert result["derivable"] is True and result["current_state"] == "withdrawn" and result["triggered_by"] == "none"
    assert not result["missing_records"]


# ---------------------------------------------------------------------------
# ④ 已删模板/init 的协议文档不回流 + 登记
# ---------------------------------------------------------------------------


def test_item4_template_protocol_doc_removed():
    assert not (REPO_ROOT / "0_control_plane" / "templates" / "workspace_template_protocol.md").exists()
    f105 = (REPO_ROOT / "tests" / "test_aipos_f105_single_project_entry.py").read_text(encoding="utf-8")
    assert "LANE_BLOCKED: set[str] = set()" in f105


def test_fixture_registered_in_runall():
    runall = (REPO_ROOT / "tests" / "run-all.sh").read_text(encoding="utf-8")
    from tools.aipos_cli.workspace_config import runall_unregistered  # AIPOS-F109 件④: 登记判据 = 门同一实现(清单 discover = 命中式样即登记)

    assert runall_unregistered(["tests/test_aipos_f117_entry_text_cleanup.py"], runall)[0] == []
    assert subprocess.run(["bash", "-n", str(REPO_ROOT / "tests" / "run-all.sh")]).returncode == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "-s"]))
