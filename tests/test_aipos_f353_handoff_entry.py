"""AIPOS-F353: 交接直接送到对方入口, 总顾问凭委托可以接手任何项目。

夹具: 一个 home 根下三个项目 —— pine / oak(各有项目顾问)+ hub(总顾问所在)。全部在 tmp_path, 不连门、不读真实治理根。
接手推进到结案的全链(卡 / 门 / 产品仓分离)见 test_aipos_f353_takeover.py。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tools.aipos_cli import handoff as hf  # noqa: E402
from tools.aipos_cli import handoff_cli as hc  # noqa: E402
from tools.aipos_cli.aipos_cli import main  # noqa: E402

LEGACY = Path(__file__).resolve().parent / "fixtures" / "f353_legacy_handoffs"
PINE_ADV, OAK_ADV, MASTER = "advisor.pine.h1", "advisor.oak.h1", "lybra-advisor.hub.h1"
CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
OWNER_WORDS = "先把登录修好，别动支付。"


def _project(home: Path, name: str, instance: str, role: str) -> Path:
    root = home / name
    for state in ("pending", "claimed", "completed", "blocked", "withdrawn"):
        (root / "5_tasks" / "queue" / state).mkdir(parents=True)
    for folder in ("governance/decision_log/2026-12", "governance/stage_archive", "8_outputs", ".lybra"):
        (root / folder).mkdir(parents=True)
    repo = home.parent / f"product-{name}"
    repo.mkdir()
    (root / "project.json").write_text(json.dumps({"project": name, "repos": {"default": "app", "items": {"app": str(repo)}}}), encoding="utf-8")
    (root / ".lybra" / "connection.json").write_text(json.dumps(
        {"tokens": [{"role": role, "role_class": role, "agent_instance": instance, "token": f"fixture-{name}", "scopes": []}]}), encoding="utf-8")
    return root


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path / "home"
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(root))
    monkeypatch.setenv("LYBRA_LANG", "zh")
    for name in ("AIPOS_WORKSPACE_ROOT", "LYBRA_WORKSPACE_ROOT", "LYBRA_CONNECTION_JSON"):
        monkeypatch.delenv(name, raising=False)
    return SimpleNamespace(root=root, pine=_project(root, "pine", PINE_ADV, "advisor"), oak=_project(root, "oak", OAK_ADV, "advisor"),
                           hub=_project(root, "hub", MASTER, "lybra-advisor"))


def _run(capsys, *argv: str, code: int = 0) -> str:
    capsys.readouterr()
    rc = main(list(argv))
    out = capsys.readouterr()
    assert rc == code, (argv, rc, out.out, out.err)
    return out.out if code == 0 else out.err


def _hid(text: str) -> str:
    return re.search(r"handoff_[\w-]+_[0-9a-f]{8}", text).group(0)


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def _card(root: Path, task_id: str, state: str = "claimed", **extra: str) -> None:
    fields = {"task_id": task_id, "title": f"{task_id} 标题", "project": root.name, "task_mode": "code", "status": state,
              "assigned_to": f"exec.{root.name}.h1", "agent_instance": f"exec.{root.name}.h1", "created_by": f"advisor.{root.name}.h1", **extra}
    (root / "5_tasks" / "queue" / state / f"{task_id.lower()}.md").write_text(
        "---\n" + "".join(f"{k}: {v}\n" for k, v in fields.items()) + f"---\n# {task_id}\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# R1 / R2: 求助 → 总顾问开工即见 → 答复 → 原项目开工即见并签收
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry", ["next", "brief"])
def test_question_reaches_master_and_answer_comes_back(home, capsys, entry):
    out = _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--summary", "登录接口在两台机器上结果不同",
               "--tried", "重启过服务, 换过浏览器", "--quote", OWNER_WORDS, "--quote-source", "governance/decision_log/2026-12/a.md",
               "--evidence", "task_cards/PINE-1/run_long/login.log", "--next-action", "请判断是不是平台缺陷", "--confirm")
    question = _hid(out)
    assert f"{question}.md" in out and "总顾问" in out  # 写完即说清落点与谁会看到

    seen = _run(capsys, "--workspace-root", str(home.hub), entry)
    head = seen.split("===")[0]
    for expected in ("发给你的未处理交接 1 条", "登录接口在两台机器上结果不同", "重启过服务", OWNER_WORDS, "governance/decision_log/2026-12/a.md",
                     "task_cards/PINE-1/run_long/login.log", "请判断是不是平台缺陷", f"来自 {PINE_ADV}（项目 pine", "项目级"):
        assert expected in head, (expected, head)
    assert question in _run(capsys, "overview", "--home-root", str(home.root))
    assert question not in _run(capsys, "--workspace-root", str(home.oak), entry)  # 不相干的项目看不到

    # 照抄入口给的答复命令
    command = re.search(r"答复: (lybra handoff reply .*)", head).group(1).replace("<...>", "'是平台缺陷, 已修'")
    import shlex

    reply = _hid(_run(capsys, *shlex.split(command)[1:]))
    assert question not in _run(capsys, "--workspace-root", str(home.hub), entry)

    back = _run(capsys, "--workspace-root", str(home.pine), entry)
    assert "是平台缺陷, 已修" in back and f"来自 {MASTER}（项目 hub" in back and reply in back
    ack = re.search(r"只签收: (lybra handoff ack .*)", back).group(1)
    _run(capsys, *shlex.split(ack)[1:])
    assert "没有发给你的未处理交接" in _run(capsys, "--workspace-root", str(home.pine), entry)
    records = sorted(hf.list_handoffs(home.pine), key=lambda r: r["kind"])
    assert [(r["kind"], r["acked"], r.get("in_reply_to")) for r in records] == [("escalation", True, None), ("reply", True, question)]


def test_handoff_between_two_projects_and_answer_to_an_answer(home, capsys):
    sent = _hid(_run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--to-project", "oak", "--task-id", "OAK-7",
                     "--summary", "接口字段改名了", "--confirm"))
    assert (home.oak / "5_tasks/records/closures/OAK-7" / f"{sent}.md").is_file()  # 落在对方项目
    assert "你递出去、对方还没处理的 1 条" in _run(capsys, "--workspace-root", str(home.pine), "next")
    assert "来自 advisor.pine.h1（项目 pine，卡 OAK-7" in _run(capsys, "--workspace-root", str(home.oak), "next")
    first = _hid(_run(capsys, "--workspace-root", str(home.oak), "handoff", "reply", "--handoff-id", sent, "--summary", "旧名还要留多久", "--confirm"))
    assert first in _run(capsys, "--workspace-root", str(home.pine), "next")
    second = _hid(_run(capsys, "--workspace-root", str(home.pine), "handoff", "reply", "--handoff-id", first, "--summary", "留到月底", "--confirm"))
    assert second in _run(capsys, "--workspace-root", str(home.oak), "next")
    err = _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--to-project", "elm", "--summary", "x", "--confirm", code=1)
    assert "HANDOFF_PROJECT_UNKNOWN" in err and "hub, oak, pine" in err


def test_dry_run_writes_nothing_and_bad_input_is_refused(home, capsys):
    before = _files(home.root)
    _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--summary", "s")
    for argv, code in ((["--summary", "s", "--quote", "只有原话"], "HANDOFF_INVALID"),
                       (["--summary", "s", "--kind", "takeover"], "HANDOFF_INVALID"),
                       (["--summary", "s", "--from-actor", "<your-instance>"], "HANDOFF_INVALID"),  # 没替换的占位
                       (["--summary", "s", "--attach", str(home.pine / "missing.log")], "HANDOFF_MATERIAL_INVALID")):
        assert code in _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", *argv, "--confirm", code=1)
    assert _files(home.root) == before


def test_next_json_keeps_its_shape(home, capsys):
    _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--summary", "求助", "--confirm")
    capsys.readouterr()
    assert main(["--workspace-root", str(home.hub), "next", "--json"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == [] and "求助" in out.err


def test_unreadable_record_is_named_not_skipped(home, capsys):
    folder = home.pine / "5_tasks/records/closures/PINE-9"
    folder.mkdir(parents=True)
    (folder / "handoff_PINE-9_broken.md").write_text("not a record", encoding="utf-8")
    assert "handoff_PINE-9_broken.md" in _run(capsys, "--workspace-root", str(home.pine), "next")


# ---------------------------------------------------------------------------
# R4: 新会话一条命令
# ---------------------------------------------------------------------------


def test_one_command_resumes_on_any_machine_or_model(home, tmp_path, capsys, monkeypatch):
    from tools.aipos_cli import roadmap_drift

    _card(home.pine, "PINE-1")
    _card(home.pine, "PINE-2", "blocked")
    _card(home.pine, "PINE-3", "completed")
    log = home.pine / "governance/decision_log/2026-12"
    (log / "2026-12-30-old.md").write_text("---\nstatus: superseded\n---\n# 旧决定\n", encoding="utf-8")
    (log / "2026-12-31-new.md").write_text("---\nstatus: approved\ndate: 2026-12-31\n---\n# 登录先于支付\n", encoding="utf-8")
    _run(capsys, "--workspace-root", str(home.oak), "handoff", "write", "--to-project", "pine", "--summary", "接口已就绪", "--confirm")
    monkeypatch.setattr(roadmap_drift, "roadmap_status", lambda root: {"milestones": [
        {"id": "m1", "title": "登录上线", "status": "active", "progress": {"met": 1, "total": 3}, "last_activity": None},
        {"id": "m0", "title": "立项", "status": "done", "progress": {"met": 1, "total": 1}, "last_activity": None}]})
    here = _run(capsys, "--workspace-root", str(home.pine), "brief")
    top = here.split("=" * 80)[0]
    for expected in ("接口已就绪", "【在途卡】2 张", "PINE-1", "PINE-2", "2026-12-31 登录先于支付", "m1 登录上线: 验收项已达成 1/3", "接着做: lybra next"):
        assert expected in top, (expected, top)
    assert "PINE-3" not in top and "旧决定" not in top and "m0" not in top
    # 换机器 / 换模型 = 另一个 HOME、目录与会话环境; 看到的是同一份
    monkeypatch.setenv("HOME", str(tmp_path / "another-machine"))
    monkeypatch.setenv("ANTHROPIC_MODEL", "another-model")
    monkeypatch.chdir(tmp_path)
    assert _run(capsys, "--workspace-root", str(home.pine), "brief").split("=" * 80)[0] == top
    data = json.loads(_run(capsys, "--workspace-root", str(home.pine), "brief", "--json"))
    assert {"handoffs", "cards", "decisions", "milestones"} == set(data["entry"]) and [m["id"] for m in data["entry"]["milestones"]] == ["m1"]


# ---------------------------------------------------------------------------
# R5: 长文与附件(含他机)
# ---------------------------------------------------------------------------


def test_long_handoff_with_attachments_from_another_machine(home, tmp_path, capsys):
    """他机 = 另一个目录里的 tar 流经管道进 lybra(与 `tar | ssh <host> lybra …` 同一输入), 不连任何主机。"""
    other = tmp_path / "other-machine"
    other.mkdir()
    (other / "body.md").write_text("# 长交接\n" + "一段说明。\n" * 500, encoding="utf-8")
    (other / "trace.log").write_text("line\n" * 100, encoding="utf-8")
    (other / "shot.png").write_bytes(b"\x89PNG\0\0data")
    (other / "probe.py").write_text("print(1)\n", encoding="utf-8")
    _run(capsys, "--workspace-root", str(home.pine), "next")  # 首次运行产生的缓存不算交接产物
    before = _files(home.root)
    tar = subprocess.run(["tar", "-cf", "-", "-C", str(other), "body.md", "trace.log", "shot.png", "probe.py"], check=True, capture_output=True).stdout
    done = subprocess.run([sys.executable, "-m", "tools.aipos_cli.aipos_cli", "--workspace-root", str(home.pine), "handoff", "write", "--bundle", "-",
                           "--body-file", "body.md", "--summary", "长交接", "--confirm"], input=tar, capture_output=True, cwd=REPO_ROOT, env=os.environ)
    assert done.returncode == 0, done.stderr.decode()
    hid = _hid(done.stdout.decode())
    store = home.pine / "governance" / "handoff" / hid
    assert str(store) in done.stdout.decode()
    assert _files(home.root) - before == {f"pine/5_tasks/records/closures/PROJECT-LEVEL/{hid}.md", *(
        f"pine/governance/handoff/{hid}/{n}" for n in ("body.md", "trace.log", "shot.png", "probe.py.txt"))}  # 成果目录与其他位置零新文件
    assert (store / "body.md").read_bytes() == (other / "body.md").read_bytes() and (store / "shot.png").read_bytes() == (other / "shot.png").read_bytes()
    record = hf.list_handoffs(home.pine)[0]
    for item in [record["body_file"], *record["attachments"]]:
        assert hashlib.sha256((home.pine / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    seen = _run(capsys, "--workspace-root", str(home.hub), "next")
    opened = [Path(p) for p in re.findall(r"(?:正文|附件): (/\S+)", seen)]
    assert len(opened) == 4 and all(p.is_file() for p in opened)  # 对方开工给的路径直接能打开


def test_same_directory_as_project_where(home, capsys):
    where = _run(capsys, "project", "where", "--workspace-root", str(home.pine), "--kind", "handoff")
    assert str(hf.material_dir(home.pine, "x").parent) in where
    assert str(hf.material_dir(home.pine, "x").parent) in _run(capsys, "--workspace-root", str(home.pine), "next")


def test_remote_command_uses_declared_host(home, capsys):
    assert "从别的机器写" not in _run(capsys, "--workspace-root", str(home.pine), "next")  # 没声明主机 = 不猜
    path = home.pine / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["workstations"] = {PINE_ADV: {"gate_ssh_alias": "gatehost", "material_access": "remote_link"}}
    path.write_text(json.dumps(data), encoding="utf-8")
    line = re.search(r"从别的机器写: (.*)", _run(capsys, "--workspace-root", str(home.pine), "next")).group(1)
    assert line.startswith("tar -cf - <body.md> <files> | ssh gatehost ") and f"--workspace-root {home.pine}" in line and "--bundle -" in line


def _tar(entries: list[tuple[str, bytes | None]]) -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/hosts"
                bundle.addfile(info)
            else:
                info.size = len(data)
                bundle.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


def test_bundle_never_writes_outside_the_handoff_directory(home):
    assert [m.name for m in hf.read_material_bundle(_tar([("../../escape.txt", b"x")]), None)] == ["escape.txt"]  # 只取末段名
    for entries, body in (([("link", None)], None), ([("a.txt", b"1"), ("d/A.TXT", b"2")], None), ([("a.txt", b"1")], "body.md"), ([(".env", b"1")], None),
                          ([(f"{i}.txt", b"x") for i in range(21)], None)):
        with pytest.raises(hf.HandoffError) as exc:
            hf.read_material_bundle(_tar(entries), body)
        assert exc.value.code == "HANDOFF_MATERIAL_INVALID"
    with pytest.raises(hf.HandoffError):
        hf.read_material_bundle(io.BytesIO(b"not a tar"), None)


def test_credentials_are_refused_everywhere_without_writing(home, tmp_path, capsys):
    secret = "password=" + "Zx9" * 6 + "!q"
    leak = tmp_path / "leak.txt"
    leak.write_text(f"配置\n{secret}\n", encoding="utf-8")
    before = _files(home.root)
    for argv in (["--summary", secret], ["--summary", "s", "--tried", secret], ["--summary", "s", "--evidence", secret],
                 ["--summary", "s", "--quote", secret, "--quote-source", "x"], ["--summary", "s", "--attach", str(leak)],
                 ["--summary", "s", "--body-file", str(leak)]):
        err = _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", *argv, "--confirm", code=1)
        assert "HANDOFF_CREDENTIAL_DETECTED" in err and "Zx9" not in err, argv
    assert _files(home.root) == before


def test_records_and_material_are_committed_together(home, tmp_path, capsys):
    from test_aipos_f73d_loop_driver import init_governance_repo

    init_governance_repo(home.pine)
    note = tmp_path / "note.log"
    note.write_text("x\n", encoding="utf-8")
    hid = _hid(_run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--summary", "带附件", "--attach", str(note), "--confirm"))
    git = lambda *a: subprocess.run(["git", "-C", str(home.pine), *a], check=True, capture_output=True, text=True).stdout  # noqa: E731
    assert git("status", "--porcelain") == ""
    assert {f"5_tasks/records/closures/PROJECT-LEVEL/{hid}.md", f"governance/handoff/{hid}/note.log"} <= set(
        git("show", "--name-only", "--format=", "origin/main").split())


# ---------------------------------------------------------------------------
# 已有记录 / 限时 / 文案
# ---------------------------------------------------------------------------


def test_existing_records_read_the_same(home, capsys):
    """现有 13 条交接的去标识副本(含一条没有 record_type 的早期记录、一条记在别的项目里的): 全部可读, 只有一条未签收。"""
    for name in ("hub", "pine"):
        shutil.copytree(LEGACY / name / "closures", home.root / name / "5_tasks" / "records" / "closures", dirs_exist_ok=True)
    before = {p: p.read_bytes() for p in home.root.rglob("*.md")}
    data = json.loads(_run(capsys, "handoff", "list", "--workspace-root", str(home.hub), "--home-root", str(home.root), "--json"))
    assert data["count"] == 13
    assert [h["handoff_id"] for h in data["handoffs"] if not h["acked"]] == ["handoff_PINE-6_20261223_022357_a8917c26"]
    pending = json.loads(_run(capsys, "handoff", "list", "--workspace-root", str(home.hub), "--home-root", str(home.root), "--pending-only", "--json"))
    assert pending["count"] == 1
    out = _run(capsys, "--workspace-root", str(home.pine), "next")
    assert "你递出去、对方还没处理的 1 条" in out and "handoff_PINE-6_20261223_022357_a8917c26 → owner" in out
    assert {p: p.read_bytes() for p in home.root.rglob("*.md")} == before


def test_entry_commands_stop_in_time_and_say_what_is_missing(home, capsys, monkeypatch):
    from tools.aipos_cli import agent_cli_contract, brief, next_resolver

    for i in range(6):
        _card(home.pine, f"PINE-{i}", priority="high" if i == 4 else "low")
    _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--to-project", "pine", "--from-actor", OAK_ADV, "--summary", "先看我", "--confirm")
    monkeypatch.setitem(hf._handoff_declaration()["entry"], "budget_seconds", 0.4)
    real = next_resolver.derive_next_step

    def slow(value):
        def call(*args, **kwargs):
            time.sleep(0.25)
            return value(*args, **kwargs)
        return call

    monkeypatch.setattr(next_resolver, "derive_next_step", slow(real))
    out = _run(capsys, "--workspace-root", str(home.pine), "next")
    assert out.index("先看我") < out.index("[claimed") and "PINE-4" in out  # 交接在前, 优先级高的先算
    left = int(re.search(r"其余 (\d) 张卡的下一步 还没算完。看完整结果: lybra next --full", out).group(1))
    assert 1 <= left <= 5
    full = _run(capsys, "--workspace-root", str(home.pine), "next", "--full")
    assert "还没算完" not in full and all(f"PINE-{i}" in full for i in range(6))

    monkeypatch.setattr(brief, "_collect_sections", slow(slow(slow(brief._collect_sections))))
    out = _run(capsys, "--workspace-root", str(home.pine), "brief")
    assert "先看我" in out and "【在途卡】6 张" in out and "简报的其余几节 还没算完。看完整结果: lybra brief --full" in out
    assert "【1. 阶段坐标】" in _run(capsys, "--workspace-root", str(home.pine), "brief", "--full")

    _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--summary", "问总顾问", "--confirm")
    monkeypatch.setattr(agent_cli_contract, "collect_headless_overview", slow(slow(slow(agent_cli_contract.collect_headless_overview))))
    out = _run(capsys, "overview", "--home-root", str(home.root))
    assert "问总顾问" in out and "各项目汇总 还没算完" in out


def test_english_output_has_no_chinese(home, capsys):
    _run(capsys, "--workspace-root", str(home.pine), "handoff", "write", "--summary", "Need help", "--tried", "restart", "--quote", "Fix login first",
         "--quote-source", "decision log", "--next-action", "Decide", "--confirm")
    out = _run(capsys, "--lang", "en", "--workspace-root", str(home.hub), "next").split("===")[0]
    body = "\n".join(line for line in out.splitlines() if not line.startswith("治理根"))
    assert "Need help" in body and not CJK.search(body), body
    texts = hf._handoff_declaration()["texts"]
    assert set(texts["zh"]) == set(texts["en"])
    assert not [k for k, v in texts["en"].items() if CJK.search(v)]
    fields = lambda s: set(re.findall(r"{(\w+)}", s))  # noqa: E731
    assert not [k for k in texts["zh"] if fields(texts["zh"][k]) != fields(texts["en"][k])]


def test_within_passes_errors_through():
    assert hc.within(time.monotonic() + 5, lambda: 3) == (True, 3)
    assert hc.within(time.monotonic() + 0.05, lambda: time.sleep(0.5)) == (False, None)
    with pytest.raises(KeyError):
        hc.within(time.monotonic() + 5, lambda: {}["x"])
