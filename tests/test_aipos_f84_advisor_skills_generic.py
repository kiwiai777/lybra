"""AIPOS-F84: 技能与装配遗留清理三件(F83 缺口 G1/G2/G3/G5/G7, Owner 2026-09-24 裁定)

件① 顾问侧技能项目无关: 顾问侧技能 = distribution 声明里 advisor 技能集减去 executor/auditor 技能集(与门同一构建器)。
    grep 实例名/项目名/机器名/绝对路径/`/claim` 零命中(白名单须带「反例/禁止」标注, 当前为空); 开头一句占位说明;
    ```bash 块内 `lybra ...` 示例把尖括号占位换成合法值后须被 aipos_cli.build_parser() 解析(未知占位 = 红, 逼映射同步)。
    技能不渲染(copy_tree 原样分发), 不新增渲染机制。
件② card-policy-author 退役: 母本目录删除; 任何分发声明不含; 全仓引用只剩退役注记与夹具。
件③ 死代码与过时文案: schema_loader 两个零调用函数删除(含 __all__); 两份 README 装配清单单源 = distribution.schema;
    (turn_advancer/rules.py 审计卡文案一项: 该模块随 AIPOS-F91 退役删除, 其夹具随删。)

纯读产品树 + 解析器, 不连门、不写任何工位/治理根; token 不涉及。
"""
from __future__ import annotations

import contextlib
import io
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f83_skills_zero_gate import _distributed_skill_files  # noqa: E402  (F83 同一声明构建器, 禁第二套判据)

#: 卡面靶场 grep(原文) + 项目字面扩展(他项目名/本项目信封与实例前缀/旧示例卡号)
CARD_PATTERN = re.compile(r"advisor\.lybra\.|kiwiai-dev|/home/kiwi|~/projects/lybra|/claim")
PROJECT_LITERAL_PATTERN = re.compile(
    r"exec\.lybra\.|audit(or)?\.lybra\.|pol_lybra|--project lybra|chris|AIPOS-XXX|lybra 项目|advisor\.<project>"
)
#: 说明性反例白名单: {相对路径: [行内片段, ...]}; 命中行须同时带「反例」或「禁止」标注。当前为空 = 零命中。
WHITELIST: dict[str, list[str]] = {}
#: 技能开头的占位说明(卡面原文)
PLACEHOLDER_NOTE = "示例中的尖括号为占位, 以本工位 .lybra/role 与 project.json 为准"
#: 占位 → 合法值(仅供解析; 新占位须在此登记, 否则红)
PLACEHOLDER_VALUES = {
    "<卡ID>": "PROJ-1",
    "<卡ID小写>": "proj-1",
    "<续卡ID>": "PROJ-1B",
    "<你的顾问实例>": "advisor.proj.host",
    "<执行体实例>": "exec.proj.host",
    "<审计体实例>": "audit.proj.host",
    "<项目名>": "proj",
    "<治理根>": "/tmp/f84-gov",
    "<项目根>": "/tmp/f84-gov/proj",
    "<代码仓>": "/tmp/f84-code",
    "<信封ID>": "pol_proj_1",
    "<裁决记录ID>": "verdict_PROJ-1_x",
    "<工位目录>": "/tmp/f84-ws",
    "<注册码>": "LYBRAENROLL1.fixture-not-a-code",
    "<门地址>": "http://127.0.0.1:7118",
    "<输出目录>": "/tmp/f84-out",
    "<清单文件>": "/tmp/f84-paths.txt",
    "<到期时间>": "2026-11-01T00:00:00Z",
    "<主机>": "kiwiai-dev",  # AIPOS-F224: lybra project grant --host(主机标签)
    "<步骤号>": "1",
    # AIPOS-F331: 临时目录清单与清理(lybra project scratch)占位
    "<预演摘要>": "sc1.0.0",
    "<清单中的完整路径>": "/tmp/f84-scratch/proj-1",
    "<临时目录>": "/tmp/f84-scratch/trial",
    "<临时目录用途>": "trial",
    "<保留原因>": "sample",
    "<到期日>": "2027-01-31",
    "<保留天数>": "30",
    "<Owner依据>": "OWNER-REF",
    # AIPOS-F339: 旧验证环境归档(lybra project scratch archive)占位
    "<目录>": "/tmp/f84-scratch/proj-1",
    "<归档号>": "arc_0123456789abcdef",
    # AIPOS-F337: 旧文件整理(lybra project tidy)占位
    "<子项目>": "web",
    "<名字>": "2026-01-01-note",
    "<执行编号>": "file_tidy_host_20260101_000000",
    # AIPOS-F92: 九步接入流程(lybra-onboarding / advisor-commands)新增占位
    "<home根>": "/tmp/f84-home",
    "<会话目录>": "/tmp/f84-session",
    "<审计工位目录>": "/tmp/f84-ws-audit",
    "<仓名>": "app",
    "<产品仓>": "/tmp/f84-code/app",
    "<Owner工作区>": "/tmp/f84-home/ops",
    "<Owner凭据>": "/tmp/f84-home/ops/.lybra/connection.json",
    "<卡稿JSON>": "/tmp/f84-card.json",
    "<草稿路径>": "5_tasks/drafts/proj-1.md",
    # AIPOS-F110: 跨机工位接入步骤占位
    "<门机别名>": "gate-host",
    "<材料访问说明>": "经 ssh gate-host 读写",
    # AIPOS-F136 件③: codex 顾问接入(他机会话)占位
    "<会话所在机>": "mac-probe",
    # AIPOS-F157 件③: enroll-deliver 跨机(--ssh)与向导三张信封分列占位
    "<ssh目标>": "kiwi@ws-host",
    "<驱动方信封ID>": "pol_proj_loop_1",
    "<执行信封ID>": "pol_proj_exec_1",
    "<审计信封ID>": "pol_proj_audit_1",
    # AIPOS-F162 件②: 已结案卡补充审计占位
    "<已结案卡ID>": "PROJ-12",
    "<争议摘要>": "dispute",
    "<审计须在自己分配工作树重跑的命令>": "pytest",
    # AIPOS-F318: 跨顾问交接回执占位
    "<摘要>": "Platform API rate limit hit",
    "<handoff_id>": "handoff_PROJ-1_20261218_083650_abcd1234",
    # AIPOS-F169: pi 模型切换(set-model)占位
    "<provider/id>": "kiwiai/qwen3.7-plus",
    "<Owner指示摘要>": "Owner 指示(夹具)",
    # AIPOS-F170: Owner 待决(loop note / owner inbox / owner decide)占位
    "<要定什么>": "方案二选一",
    "<键=标签>": "plan_a=方案A",
    "<建议>": "建议 plan_a",
    "<一句话理由>": "请求已过时",  # AIPOS-F232: loop note --retract-reason
    "<事项ID>": "OI-0123456789",
    "<选项键>": "acknowledge",
    "<Owner原话摘要>": "Owner 原话(夹具)",
    # AIPOS-F171: 路线图声明与编辑(lybra roadmap)/ 卡稿挂接占位
    "<lane>": "core",
    "<里程碑id>": "M1",
    "<标准id>": "M1-C1",
    "<id>": "M1",
    "<一句话目标>": "第一阶段目标",
    "<可核对的一句话>": "可核对的一句话",
    # AIPOS-F175: Owner 抽查结论(lybra roadmap verify --note)占位
    "<哪里不对>": "分页位置不对",
    # AIPOS-F185 件②: 撤换在途卡(lybra queue supersede, F184 顾问章程补丁)占位
    "<原卡>": "PROJ-1",
    "<新卡>": "PROJ-2",
    # AIPOS-F196: 非代码工作交 pi(pi 执行工位接入 / 手写章程接管 / 执行方式 / 目标主机 ssh / 验证根)占位
    "<执行角色>": "executor",
    "<Owner裁决引用>": "Owner-ruling-fixture",
    "<子agent执行实例>": "exec.proj.advhost",
    "<主机标签>": "mac-probe",
    "<ssh别名>": "mac-probe",
    "<Owner授权>": "Owner-grant-fixture",
    "<目标主机主目录>": "/Users/probe",
    "<主机指纹>": "hfp1:0123456789abcdef0123456789abcdef",
    "<声明id>": "vr-proj-1-executor-1",
    "<卡面候选>": "0123456789abcdef0123456789abcdef01234567",
    # AIPOS-F197: 只写治理根的卡顾问复核结案(mark-concluded --report-path)占位
    "<Return相对路径>": "task_cards/PROJ-1/RETURN.md",
    # AIPOS-F205: 已认领环境卡补候选绑定(queue amend --restricted)占位
    "<来源卡>": "PROJ-0",
    "<已结案卡>": "PROJ-1",  # AIPOS-F207: queue correct
    "<Owner原话>": "Owner 原话(夹具)",
    "<原结案错在哪>": "原结案错在哪(夹具)",
    # AIPOS-F221 件②: 快车道复核不通过打回返工(mark-concluded --outcome rework)占位
    "<返工要点>": "返工要点(夹具)",
    "<验收标准>": "验收标准(夹具)",
    # AIPOS-F225 件③: 顾问升 Owner 必带第一档事由(loop note --owner-reason)
    "<第一档事由键>": "direction_fork",
    # AIPOS-F262 件①: 接入向导授权引用 = 项目常设授权 ID
    "<授权ID>": "auth_proj",
}
PLACEHOLDER_RE = re.compile(r"<[^<>\s'\"]+>")
#: 已退役的子命令(示例不得再教)
RETIRED_SUBCOMMANDS = {"next-step", "turn-advancer"}


def _advisor_side_skill_files() -> dict[str, Path]:
    advisor = _distributed_skill_files((("advisor", "advisor"),))
    worker = _distributed_skill_files((("executor", "executor"), ("auditor", "auditor")))
    return {rel: p for rel, p in advisor.items() if rel not in worker}


def _lybra_examples(text: str) -> list[str]:
    """```bash 块内的 `lybra ...` 行(续行合并, 去行尾注释)。"""
    out: list[str] = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.S):
        block = re.sub(r"\\\n\s*", " ", block)
        for line in block.splitlines():
            line = line.split(" #", 1)[0].strip()
            if line.startswith("lybra "):
                out.append(line)
    return out


def _substitute(line: str) -> str:
    unknown = sorted({m for m in PLACEHOLDER_RE.findall(line) if m not in PLACEHOLDER_VALUES})
    assert not unknown, f"未登记占位 {unknown}: {line}"
    for k, v in PLACEHOLDER_VALUES.items():
        line = line.replace(k, v)
    assert "<" not in line and "..." not in line.replace('"..."', ""), line
    return line


def _git_grep(term: str) -> dict[str, int]:
    out = subprocess.run(["git", "grep", "-n", "-F", term, "--", "."], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert out.returncode in (0, 1), out.stderr
    by_file: dict[str, int] = {}
    for line in out.stdout.splitlines():
        f = line.split(":", 1)[0]
        by_file[f] = by_file.get(f, 0) + 1
    return by_file


# ===========================================================================
# 件① 顾问侧技能项目无关
# ===========================================================================

def test_item1_advisor_side_skills_inventory():
    files = _advisor_side_skill_files()
    print("顾问侧技能(advisor 集 − executor/auditor 集):", list(files))
    assert set(files) == {
        "agents/skills/advisor-commands/SKILL.md",
        "agents/skills/card-author/SKILL.md",
        "agents/skills/lybra-onboarding/SKILL.md",
        "agents/skills/truth-first-drafting/SKILL.md",
        "agents/skills/truth-navigator/SKILL.md",
    }
    assert all(p.is_file() for p in files.values())


def test_item1_advisor_skills_grep_zero_hits():
    hits: list[str] = []
    for rel, path in _advisor_side_skill_files().items():
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not (CARD_PATTERN.search(line) or PROJECT_LITERAL_PATTERN.search(line)):
                continue
            allowed = any(frag in line for frag in WHITELIST.get(rel, [])) and ("反例" in line or "禁止" in line)
            if not allowed:
                hits.append(f"{rel}:{no}: {line.strip()}")
    print("grep 命中(白名单外):", hits or "0")
    assert hits == []


def test_item1_placeholder_note_at_skill_head():
    for rel, path in _advisor_side_skill_files().items():
        head = "\n".join(path.read_text(encoding="utf-8").splitlines()[:16])
        assert PLACEHOLDER_NOTE in head, rel


def test_item1_command_examples_parse():
    from tools.aipos_cli.aipos_cli import build_parser

    total = 0
    per_skill: dict[str, int] = {}
    for rel, path in _advisor_side_skill_files().items():
        examples = _lybra_examples(path.read_text(encoding="utf-8"))
        per_skill[rel] = len(examples)
        for raw in examples:
            line = _substitute(raw)
            argv = shlex.split(line)[1:]
            assert argv[0] not in RETIRED_SUBCOMMANDS, raw
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    args = build_parser().parse_args(argv)
            except SystemExit as exc:
                raise AssertionError(f"argparse 拒: {raw}\n  → {line}\n  {err.getvalue().strip()}") from exc
            lead = argv[2:] if argv[:1] == ["--workspace-root"] else argv  # AIPOS-F92: 顶层 --workspace-root 在子命令前
            assert args.command == lead[0], raw
            total += 1
            print(f"PARSE OK  {rel.split('/')[2]}: {line}")
    print("每技能示例数:", per_skill, "合计:", total)
    assert per_skill["agents/skills/lybra-onboarding/SKILL.md"] >= 8


def test_manual_commands_and_options_exist():
    """AIPOS-F335: 手册改为「情况 → 命令」表, 没有代码块示例; 表里每个 `lybra …` 命令都存在, 同一行提到的每个选项都属于该行某个命令。"""
    import argparse

    from tools.aipos_cli.aipos_cli import build_parser

    def resolve(words: list[str]):
        node, path = build_parser(), []
        for word in words:
            sub = next((a for a in node._actions if isinstance(a, argparse._SubParsersAction)), None)
            if sub is None or word not in sub.choices:
                break
            node, path = sub.choices[word], [*path, word]
        return node, path

    text = (REPO_ROOT / "agents/skills/advisor-commands/SKILL.md").read_text(encoding="utf-8")
    checked = set()
    for line in text.splitlines():
        spans = re.findall(r"`([^`]+)`", line)
        commands = [s.split()[1:] for s in spans if s.startswith("lybra ") and not s.startswith("lybra --workspace-root")]
        known: set[str] = set()
        for words in commands:
            node, path = resolve(words)
            names = [w for w in words if not w.startswith(("-", "<"))]
            values = {w for prev, w in zip(words, words[1:]) if prev.startswith("--")}
            assert path and [w for w in names if w not in values and w not in path] in ([], ["decision"], ["doc"]), line
            sub = next((a for a in node._actions if isinstance(a, argparse._SubParsersAction)), None)
            assert sub is None or not sub.required, f"命令没写全: {line}"
            known |= set(node._option_string_actions)
            checked.add(" ".join(path))
        options = {w for s in spans for w in s.split() if w.startswith("--")}
        if commands:
            assert options <= known, (sorted(options - known), line)
    print(f"手册命令 {len(checked)} 个: {sorted(checked)}")
    assert len(checked) >= 60


def test_item1_no_gate_self_claim_teaching_and_skills_not_rendered():
    """不教执行体/审计体自领; 技能仍 copy_tree 原样分发(无渲染机制)。"""
    from tools.schema_loader import load_schema

    card_author = (REPO_ROOT / "agents/skills/card-author/SKILL.md").read_text(encoding="utf-8")
    assert "/claim" not in card_author
    assert "自产审计卡" not in card_author
    decl = load_schema("distribution")
    for d in decl["distributions"]:
        if d.get("kind") == "skills":
            assert d["operation"] == "copy_tree", d["distribution_id"]
    for path in _advisor_side_skill_files().values():
        assert "{{" not in path.read_text(encoding="utf-8")  # 无章程式渲染占位


# ===========================================================================
# 件② card-policy-author 退役
# ===========================================================================

def test_item2_card_policy_author_retired_zero_refs():
    from tools.schema_loader import load_schema

    assert not (REPO_ROOT / "agents/skills/card-policy-author").exists()
    decl = load_schema("distribution")
    for d in decl["distributions"]:
        assert "card-policy-author" not in (d.get("filter") or {}).get("include", []), d["distribution_id"]
    refs = _git_grep("card-policy-author")
    print("card-policy-author 引用:", refs)
    assert set(refs) <= {
        "schema/distribution.schema.json",  # advisor-skills notes 退役注记
        "tests/test_aipos_f84_advisor_skills_generic.py",  # 本夹具
        "tests/run-all.sh",  # run-all F84 块标题文字(AIPOS-F91 自 lybra-loop/tests 迁出)
    }
    assert "card-policy-author 母本退役" in json_text("schema/distribution.schema.json")


def json_text(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


# ===========================================================================
# 件③ 死代码与过时文案
# ===========================================================================

def test_item3_schema_loader_dead_functions_removed():
    import tools.schema_loader as schema_loader

    for name in ("get_role_tool_package", "get_roles_with_tool_package"):
        assert not hasattr(schema_loader, name), name
        assert name not in schema_loader.__all__, name
        refs = _git_grep(name)
        print(name, "引用:", refs)
        assert set(refs) <= {"tests/test_aipos_f83_skills_zero_gate.py", "tests/test_aipos_f84_advisor_skills_generic.py"}
    assert all(hasattr(schema_loader, n) for n in schema_loader.__all__)


def test_item3_readmes_single_source_is_distribution_schema():
    for rel in ("agents/README.md", "agents/roles/README.md"):
        text = json_text(rel)
        assert "distribution.schema.json" in text, rel
        assert "roles[].tool_package" not in text and "get_role_tool_package" not in text, rel
        assert "roles.schema.json 单一源" not in text and "roles.schema.json 一条数据" not in text, rel
    print("agents/roles/README.md 标题:", [l for l in json_text("agents/roles/README.md").splitlines() if l.startswith("## 装配清单")])
