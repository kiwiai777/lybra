from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tools.aipos_cli import aipos_cli
from tools.aipos_cli.service_mode import connection_path, start_report


class CliErgonomicsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _run_cli(self, args: list[str]) -> tuple[int, str]:
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):  # AIPOS-F314: 退役提示落 stderr, 一并留档供断言
            code = aipos_cli.main(args)
        self._last_stderr = stderr.getvalue()
        return code, stdout.getvalue()

    def _make_workspace(self) -> Path:
        workspace = self.root / "workspace"
        for state in ("pending", "claimed", "completed", "blocked"):
            (workspace / "5_tasks" / "queue" / state).mkdir(parents=True, exist_ok=True)
        (workspace / ".lybra").mkdir(parents=True, exist_ok=True)
        (workspace / ".lybra" / "config.json").write_text(
            json.dumps(
                {
                    "workspace_root": ".",
                    "board": {"host": "127.0.0.1", "port": 7117},
                    "mcp": {
                        "host": "127.0.0.1",
                        "port": 7118,
                        "transport_token_env": "LYBRA_MCP_TOKEN",
                        "capability_token_env": "LYBRA_CAPABILITY_TOKEN",
                    },
                }
            ),
            encoding="utf-8",
        )
        return workspace

    def test_mcp_wrapper_uses_workspace_discovery_and_config_defaults(self) -> None:
        workspace = self._make_workspace()
        with patch("tools.mcp_server.http_sse.run_http_server", return_value=0) as run_http_server:
            code, _raw = self._run_cli(["mcp", "--workspace-root", str(workspace)])

        self.assertEqual(code, 0)
        config = run_http_server.call_args.args[0]
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 7118)

    def test_serve_status_outputs_redacted_connection_config(self) -> None:
        workspace = self._make_workspace()
        # AIPOS-226: connection.json defaults to ~/.lybra/local/; pin it under the temp dir via
        # --connection-json so the test stays isolated from the real runtime root.
        conn = self.root / "runtime" / "local" / "connection.json"
        start_report(
            workspace,
            board_host="127.0.0.1",
            board_port=7117,
            mcp_host="127.0.0.1",
            mcp_port=7118,
            start_processes=False,
            connection_target=conn,
        )
        config = json.loads(conn.read_text(encoding="utf-8"))
        raw_tokens = [item["token"] for item in config["tokens"]]

        code, raw = self._run_cli(
            ["--workspace-root", str(workspace), "serve", "--connection-json", str(conn), "status", "--json"]
        )
        result = json.loads(raw)

        self.assertEqual(code, 0)
        self.assertEqual(result["operation"], "serve_status")
        self.assertEqual(result["connection"]["mcp"]["rpc_url"], "http://127.0.0.1:7118/mcp")
        for token in raw_tokens:
            self.assertNotIn(token, raw)


if __name__ == "__main__":
    unittest.main()
