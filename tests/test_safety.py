"""安全内核 / 自进化 / checkpoint 清理 / 上下文窗口配置的回归测试。

运行:uv run python -m unittest discover -s tests -v
临时目录建在项目 data/ 内并清理。
"""

import io
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nanocode_core import safety, settings
from nanocode_core.agent.tools import shell as shell_tool
from nanocode_core.agent.tools import tools_by_name
from nanocode_core.storage import db as storage_db

TMP_ROOT = Path(settings.DATA_DIR, "_test_safety_tmp")


class PathPolicyTests(unittest.TestCase):
    def test_evolvable_and_protected_paths_are_disjoint(self):
        self.assertEqual(safety.path_policy_conflicts(), [])

    def test_changed_paths_normalized_and_blacklist_wins(self):
        self.assertIsNone(safety.check_changed_paths(["nanocode_core/agent/tools/x.py"]))
        self.assertIsNone(safety.check_changed_paths(["frontend/src/App.tsx"]))
        self.assertIsNone(
            safety.check_changed_paths(["./nanocode_core/agent/tools/../tools/x.py"])
        )

        # 反斜杠 / .. 规范化后仍能识别受保护路径
        self.assertIn(
            "protected path",
            safety.check_changed_paths(["nanocode_core\\safety.py"]) or "",
        )
        self.assertIn(
            "protected path",
            safety.check_changed_paths(["nanocode_core/agent/tools/../../safety.py"]) or "",
        )
        # 越出项目根的路径直接拒绝
        for bad in ("../outside.py", "/etc/passwd", "C:\\Windows\\x"):
            self.assertIn(
                "escapes project root", safety.check_changed_paths([bad]) or ""
            )
        # 即使未来白名单与黑名单意外重叠,黑名单优先
        with mock.patch.object(
            safety,
            "PROTECTED_PATHS",
            (*safety.PROTECTED_PATHS, "nanocode_core/agent/llm.py"),
        ):
            blocked = safety.check_changed_paths(["nanocode_core/agent/llm.py"])
        self.assertIn("protected path", blocked or "")

    def test_write_path_rejects_traversal_and_protected(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="safety-", dir=TMP_ROOT))
        try:
            target, error = safety.resolve_workspace_path("../outside.txt", cwd=str(tmp))
            self.assertEqual(target, "")
            self.assertIn("outside the workspace", error)
            _, error = safety.check_write_path(
                "nanocode_core/safety.py", cwd=safety.PROJECT_ROOT
            )
            self.assertIn("protected path", error)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                TMP_ROOT.rmdir()
            except OSError:
                pass


class EvolutionBashTests(unittest.TestCase):
    def test_whitelist_allows_read_only_and_blocks_bypass(self):
        for allowed in (
            "git status",
            "ls -la",
            "pwd",
            "uv run python -m compileall -q nanocode_core",
            "uv run python evals/runner.py --json",
        ):
            self.assertIsNone(safety.check_evolution_bash_command(allowed), allowed)

        for blocked, needle in (
            ("git status && rm -rf x", "shell operators"),
            ("git status; ls", "shell operators"),
            ("uv run python -c 'print(1)'", "inline execution"),
            ("cat data/config.json", "data/ or evals/"),
            ("uv run python evals/runner.py --update-baseline", "--update-baseline"),
            ("git diff --output=foo", "option"),
            ("git diff ../outside", "path traversal"),
            ("echo hi", "only allows whitelisted"),
        ):
            error = safety.check_evolution_bash_command(blocked)
            self.assertIsNotNone(error, blocked)
            self.assertIn(needle, error or "", blocked)

    def test_evolution_mode_bash_uses_arg_list_without_shell(self):
        class FakeProc:
            def __init__(self, args, **kwargs):
                self.returncode = 0
                self.stdout = io.StringIO("ok\n")
                self.stderr = io.StringIO("")
                captured.update(args=args, kwargs=kwargs)

            def poll(self):
                return 0

        captured: dict = {}
        with (
            mock.patch.object(shell_tool, "evolution_mode", lambda: True),
            mock.patch.object(shell_tool, "is_cancelled", lambda: False),
            mock.patch.object(shell_tool, "workspace", lambda: safety.PROJECT_ROOT),
            mock.patch.object(shell_tool.subprocess, "Popen", FakeProc),
        ):
            result = tools_by_name["bash"].invoke({"cmd": "git status"})
        self.assertEqual(result, "ok")
        self.assertEqual(captured["args"], ["git", "status"])
        self.assertIs(captured["kwargs"]["shell"], False)

    def test_normal_mode_bash_still_uses_shell(self):
        class FakeProc:
            def __init__(self, args, **kwargs):
                self.returncode = 0
                self.stdout = io.StringIO("ok\n")
                self.stderr = io.StringIO("")
                captured.update(args=args, kwargs=kwargs)

            def poll(self):
                return 0

        captured: dict = {}
        with (
            mock.patch.object(shell_tool, "evolution_mode", lambda: False),
            mock.patch.object(shell_tool, "is_cancelled", lambda: False),
            mock.patch.object(shell_tool, "workspace", lambda: safety.PROJECT_ROOT),
            mock.patch.object(shell_tool.subprocess, "Popen", FakeProc),
        ):
            result = tools_by_name["bash"].invoke({"cmd": "echo hi"})
        self.assertEqual(result, "ok")
        self.assertEqual(captured["args"], "echo hi")
        self.assertIs(captured["kwargs"]["shell"], True)


class NetworkBoundaryTests(unittest.TestCase):
    def test_launch_refuses_non_loopback_host(self):
        import contextlib

        from nanocode_core import launch
        from nanocode_core.common.runtime import is_loopback_address

        for host in ("127.0.0.1", "::1", "localhost", "testclient"):
            self.assertTrue(is_loopback_address(host), host)
        for host in ("0.0.0.0", "192.168.1.20", "", "example.com"):
            self.assertFalse(is_loopback_address(host), host)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = launch.main(["web", "--host", "0.0.0.0", "--no-browser"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝启动", stderr.getvalue())
        self.assertIn("身份认证", stderr.getvalue())


class CheckpointPruneTests(unittest.TestCase):
    @staticmethod
    def _conn():
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE checkpoints (thread_id TEXT, checkpoint_ns TEXT, checkpoint_id TEXT)"
        )
        conn.execute(
            "CREATE TABLE writes (thread_id TEXT, checkpoint_ns TEXT, checkpoint_id TEXT, channel TEXT)"
        )
        return conn

    def test_old_interrupt_checkpoint_is_preserved(self):
        conn = self._conn()
        for index in range(1, 6):
            conn.execute(
                "INSERT INTO checkpoints VALUES (?, '', ?)",
                ("t1", f"000{index}"),
            )
        conn.execute(
            "INSERT INTO writes VALUES ('t1', '', '0001', '__interrupt__')"
        )
        conn.execute("INSERT INTO writes VALUES ('t1', '', '0002', 'messages')")
        conn.commit()

        deleted = storage_db._prune_thread(conn, "t1", "", keep=2)
        kept = {
            row["checkpoint_id"]
            for row in conn.execute("SELECT checkpoint_id FROM checkpoints").fetchall()
        }
        self.assertEqual(deleted, 2)
        self.assertEqual(kept, {"0001", "0004", "0005"})
        channels = {
            (row["checkpoint_id"], row["channel"])
            for row in conn.execute("SELECT checkpoint_id, channel FROM writes").fetchall()
        }
        # 挂起点的写入必须保留,普通旧写入随旧 checkpoint 清掉
        self.assertEqual(channels, {("0001", "__interrupt__")})

    def test_latest_checkpoint_always_kept_for_stopped_thread(self):
        conn = self._conn()
        for index in range(1, 4):
            conn.execute(
                "INSERT INTO checkpoints VALUES (?, '', ?)",
                ("t2", f"000{index}"),
            )
        conn.commit()
        storage_db._prune_thread(conn, "t2", "", keep=1)
        kept = [
            row["checkpoint_id"]
            for row in conn.execute("SELECT checkpoint_id FROM checkpoints").fetchall()
        ]
        self.assertEqual(kept, ["0003"])


class ContextWindowTests(unittest.TestCase):
    def test_env_override_and_fallback(self):
        with mock.patch.dict(os.environ, {settings.CONTEXT_WINDOW_ENV: "128000"}):
            self.assertEqual(settings._context_window(), 128000)
        for bad in ("", "abc", "0", "-10"):
            with mock.patch.dict(os.environ, {settings.CONTEXT_WINDOW_ENV: bad}):
                self.assertEqual(settings._context_window(), settings.DEFAULT_CONTEXT_WINDOW)


if __name__ == "__main__":
    unittest.main()
