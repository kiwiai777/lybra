"""AIPOS-271 — board 无感登录 CLI 客户端(``board open`` / ``board approve``)单元测试。

覆盖:
  - ``load_role_token``:角色精确 / role=None 优先级 / 缺失抛错。
  - ``resolve_board_url`` / ``build_login_url`` 优先级。

AIPOS-F314(Phase 5-3): 看板 web.board.app 已随产品仓 web/ 整体删除, ``lybra board open / approve`` 处理函数同步删除;
原「CLI 客户端 ↔ 真实 board server 集成」用例(mint_otc / OTC redeem / approve_device 设备码流)无服务端可测, 随之移除。
``board_login.py`` 只读能力件保留(workspace_config 仍引用 resolve_board_url), 本文件只覆盖其纯函数。

红线钉:原始 token 不进 stdout/不写 argv。零依赖(stdlib)。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.aipos_cli.board_login import (
    build_login_url,
    load_role_token,
    resolve_board_url,
    token_fingerprint,
    token_fingerprint as _token_fingerprint,  # 与 connection.json 同算法(sha256 前 12 hex); 原 web.board.app._token_fingerprint 同实现
)


class LoadRoleTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = "owner-cli-XYZ"
        self.exec = "exec-cli-ABC"
        self.aud = "aud-cli-DEF"
        self.conn = self.root / "connection.json"
        self.conn.write_text(
            json.dumps({"board": {"url": "http://127.0.0.1:7117"}, "tokens": [
                {"role": "executor", "token": self.exec, "fingerprint": _token_fingerprint(self.exec)},
                {"role": "auditor", "token": self.aud, "fingerprint": _token_fingerprint(self.aud)},
                {"role": "owner", "token": self.owner, "fingerprint": _token_fingerprint(self.owner)},
            ]}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_explicit_role(self) -> None:
        tok, role = load_role_token(self.conn, role="auditor")
        self.assertEqual((tok, role), (self.aud, "auditor"))

    def test_role_none_prefers_owner(self) -> None:
        tok, role = load_role_token(self.conn)
        self.assertEqual(role, "owner")
        self.assertEqual(tok, self.owner)

    def test_role_none_without_owner_takes_preferred_pool(self) -> None:
        self.conn.write_text(
            json.dumps({"tokens": [
                {"role": "executor", "token": self.exec, "fingerprint": _token_fingerprint(self.exec)},
                {"role": "auditor", "token": self.aud, "fingerprint": _token_fingerprint(self.aud)},
            ]}),
            encoding="utf-8",
        )
        tok, role = load_role_token(self.conn)
        self.assertEqual(role, "auditor")  # preferred order: auditor before executor

    def test_missing_role_raises(self) -> None:
        with self.assertRaises(ValueError):
            load_role_token(self.conn, role="nope")

    def test_empty_tokens_raises(self) -> None:
        self.conn.write_text(json.dumps({"tokens": []}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_role_token(self.conn)

    def test_fingerprint_is_not_raw_token(self) -> None:
        self.assertEqual(token_fingerprint(self.owner), "sha256:" + _token_fingerprint(self.owner).split(":", 1)[1])
        self.assertNotIn(self.owner, token_fingerprint(self.owner))


class ResolveUrlTests(unittest.TestCase):
    def test_explicit_url_wins(self) -> None:
        self.assertEqual(resolve_board_url(url="http://example.com:9000/"), "http://example.com:9000")

    def test_host_port(self) -> None:
        self.assertEqual(resolve_board_url(host="1.2.3.4", port=8000), "http://1.2.3.4:8000")

    def test_connection_json_board_url(self) -> None:
        tmp = tempfile.mkdtemp()
        conn = Path(tmp) / "connection.json"
        conn.write_text(json.dumps({"board": {"url": "http://9.9.9.9:4242"}}), encoding="utf-8")
        self.assertEqual(resolve_board_url(conn), "http://9.9.9.9:4242")

    def test_default_when_nothing(self) -> None:
        tmp = tempfile.mkdtemp()
        conn = Path(tmp) / "nope.json"  # 不存在
        self.assertEqual(resolve_board_url(conn), "http://127.0.0.1:7117")

    def test_build_login_url(self) -> None:
        self.assertEqual(build_login_url("http://h:1", "/login?otc=abc"), "http://h:1/login?otc=abc")
        self.assertEqual(build_login_url("http://h:1/", "https://abs/x"), "https://abs/x")
