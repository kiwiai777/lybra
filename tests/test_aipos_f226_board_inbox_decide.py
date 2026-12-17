"""AIPOS-F226 — 看板收件箱一键裁决(看板写例外③): Owner 在「待你决定」页对每个选项点按钮(预演 → 确认)即落 Owner 本人裁决;
顾问下次 loop / next / loop status 直接读到裁决续推进, 话术降为折叠兜底。

件① 写路由 = verbs.lybra_owner_inbox.board.decide.write_path, 安全判定全部经 F172 同一框架 envelope_board.handle_owner_write
    (Owner 会话 / Origin / workspace / 本会话一次性预演令牌 / 看板审计日志), 裁决本身 = owner_inbox.decide 同一实现(预演 / --confirm);
    记录 captured_by / 会话指纹 / 登录方式 / 来源 IP 同 F172 信封签发口径, relayed_by = owner, owner_words = Owner 一句或选项标签。
件② 顾问侧零转达: reaudit / extend_rework / release 各裁决落定后, 顾问 `lybra loop status` / `lybra next` 读到裁决与接续命令;
    看板该事项移入「已裁决待接续」(F201 relays 同一推导), 顾问接续后自动消失。

靶场 = 临时 HOME + 临时治理根(git 仓 + 临时远端裸仓)+ 进程内门替身(F90 靶场)+ 测试进程内线程起的看板(测试 Owner 会话, 测试端口);
人肉期样本全部自造(F202 连续 BLOCK / F222 返工上限 / F168 needs_owner 构件, 禁第二份)。全程不碰真实治理根 / 生产看板 / 真实凭据 / 真门。
验收原文经 _show 打到 stdout(RETURN 证据)。

AIPOS-F314 (Phase 5-3): the board under web/ has been removed entirely, so the three cases that drove the board write route
(`/api/owner/inbox/decide`: one-click decide with the advisor reading the result, each refusal with its reason, withdraw = CLI decide)
were removed with it. Kept: the declaration-level guard (owner_inbox.board_decide_declaration / verbs.board_readonly write exceptions /
single F172 framework) and the run-all discovery check (the `RW` / `NO` / `WORDS` sample constants went with the fixture tier F228 no longer imports).
返工 1: handle_board_decide / handle_owner_write 亦删(产品零引用), 源码断言改为「不复活」。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402

TASK = f90.TASK
DECIDE_PATH = "/api/owner/inbox/decide"


def _show(text: str) -> None:
    print(text, flush=True)


def _git(repo: Path, *argv: str) -> str:
    return subprocess.run(["git", "-c", "core.quotepath=false", *argv], cwd=str(repo), check=True, capture_output=True,
                          text=True).stdout.strip()


# ===========================================================================
# 靶场(三类人肉期样本 + 进程内看板)/ 件① 一键裁决两跳 / 件② 顾问零转达 / 件① 拒因 —— AIPOS-F314: 看板 web/ 已整体删除,
# 这三条看板写路由用例(测试进程内线程起的看板 + 测试 Owner 会话)随之移除; 裁决实现 owner_inbox.decide 的 CLI 用例见 F168 / F201。
# ===========================================================================

def test_declaration_single_framework_and_guards():
    """声明 / 单一实现 / 只读例外清单(AIPOS-F314: 看板 web/ 已整体删除 —— 只留数据层半边: owner_inbox.board_decide_declaration 与
    verbs.board_readonly 写例外清单同一真相, 信封签发与收件箱裁决两条写路由不同; 看板 app.py 路由 / inbox-decide.js / CJK 守卫 /
    i18n 模板的断言随看板移除)。"""
    from tools.aipos_cli.envelope_board import board_envelopes_declaration
    from tools.aipos_cli.owner_inbox import board_decide_declaration

    spec = board_decide_declaration()
    verbs = json.loads((REPO_ROOT / "schema" / "verbs.schema.json").read_text(encoding="utf-8"))
    ro = verbs["board_readonly"]
    _show(f"[声明] write_path={spec['write_path']} script={spec['script_path']} 写例外清单={ro['write_exceptions']}")
    assert spec["write_path"] == DECIDE_PATH and list(ro["write_exceptions"])[:3] == ["envelope_mint", "project_upgrade", "owner_inbox_decide"]  # AIPOS-F269: 清单只追加(④ project_new)
    assert spec["write_path"] != board_envelopes_declaration()["write_path"]
    # AIPOS-F314 返工 1: 看板写处理函数 handle_board_decide(及其唯一框架 envelope_board.handle_owner_write / 一次性预演令牌 / 看板审计日志)
    # 产品零引用, 已删除 —— 原「处理函数只经 F172 框架」的源码断言随删, 改核其不复活。
    src = (REPO_ROOT / "tools" / "aipos_cli" / "owner_inbox.py").read_text(encoding="utf-8")
    assert "def handle_board_decide(" not in src and "handle_owner_write(" not in src


def test_f226_fixture_discovered_by_runall():
    from tools.aipos_cli.workspace_config import default_test_contract, is_test_file

    assert is_test_file("tests/test_aipos_f226_board_inbox_decide.py", default_test_contract())
