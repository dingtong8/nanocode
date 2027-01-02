"""后端接口与健壮性测试:输入补全静默失败、CodeDock 端点、Skills 列表、流式截断。

运行:uv run python -m unittest discover -s tests -v
临时工作区建在项目 data/ 内并在测试结束清理,不触碰用户主目录。
"""

import io
import os
import queue
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from langchain.messages import AIMessage, ToolMessage

from nanocode_core import config
from nanocode_core.agent import skills, usage as agent_usage
from nanocode_core.api import routes_chat, routes_code
from nanocode_core.api.app import app
from nanocode_core.api.worker import emit_tool_ends
from nanocode_core.settings import STREAM_TOOL_RESULT_MAX_CHARS

TMP_ROOT = Path(config.DATA_DIR, "_test_api_tmp")


class ApiTestBase(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="api-", dir=TMP_ROOT))
        self.client = TestClient(app)
        # 本文件不测试用量持久化:避免 fake 模型调用向真实 data/nanocode.db 写记录
        patcher = mock.patch.object(agent_usage, "record_response_usage", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        try:
            TMP_ROOT.rmdir()
        except OSError:
            pass


class CompletionEndpointTests(ApiTestBase):
    def _post(self, payload):
        return self.client.post("/api/completion", json=payload)

    def test_short_input_does_not_call_model(self):
        calls = []

        class FakeModel:
            def invoke(self, messages):
                calls.append(messages)
                return AIMessage(content="unexpected")

        with mock.patch.object(routes_chat.llm, "completion_model", lambda: FakeModel()):
            res = self._post({"input": "hi"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"completion": ""})
        self.assertEqual(calls, [])

    def test_success_cleans_output_first_line_and_duplicate_draft(self):
        class FakeModel:
            def invoke(self, messages):
                return AIMessage(content="hello there!\nsecond line")

        with mock.patch.object(routes_chat.llm, "completion_model", lambda: FakeModel()):
            res = self._post({"input": "hello", "context": "greeting"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["completion"], " there!")

    def test_model_exception_returns_empty_not_500(self):
        class BadModel:
            def invoke(self, messages):
                raise RuntimeError("boom")

        with mock.patch.object(routes_chat.llm, "completion_model", lambda: BadModel()):
            res = self._post({"input": "hello world"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"completion": ""})

    def test_timeout_returns_empty(self):
        class SlowModel:
            def invoke(self, messages):
                time.sleep(0.2)
                return AIMessage(content="late")

        with (
            mock.patch.object(routes_chat.llm, "completion_model", lambda: SlowModel()),
            mock.patch.object(routes_chat, "COMPLETION_TIMEOUT", 0.02),
        ):
            res = self._post({"input": "hello world"})
            # 等后台补全线程自然结束,保证测试期间的 usage mock 覆盖到它的收尾记录
            time.sleep(0.3)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"completion": ""})

    def test_long_input_is_truncated_and_output_capped(self):
        seen = {}

        class FakeModel:
            def invoke(self, messages):
                seen["prompt"] = str(messages[-1].content)
                return AIMessage(content="z" * 500)

        long_input = "x" * 3000 + "TAIL  "
        with mock.patch.object(routes_chat.llm, "completion_model", lambda: FakeModel()):
            res = self._post({"input": long_input})
        self.assertEqual(res.status_code, 200)
        self.assertIn("TAIL", seen["prompt"])
        self.assertLessEqual(seen["prompt"].count("x"), 2048)
        self.assertEqual(len(res.json()["completion"]), 200)


class CodeEndpointTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.ws = self.tmp / "ws"
        (self.ws / "sub").mkdir(parents=True)
        (self.ws / "hello.py").write_text(
            "import os\nfrom x import y\n\ndef greet(name):\n    value = 1\n    return value\n\nclass Foo:\n    pass\n",
            encoding="utf-8",
        )
        (self.ws / "sub" / "note.txt").write_text("hello", encoding="utf-8")
        (self.ws / ".env").write_text("SECRET=1", encoding="utf-8")
        (self.ws / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        (self.ws / ".git").mkdir()
        (self.ws / "big.txt").write_bytes(b"x" * (1024 * 1024 + 10))
        (self.ws / "bin.dat").write_bytes(b"\x00\x01abc")
        (self.ws / "nonutf8.txt").write_bytes(b"\xff\xfeabc")
        # 测试工作区位于项目 data/ 内;把项目根指到临时工作区,避免所有文件都命中 data/ 受保护前缀
        project_patch = mock.patch.object(routes_code, "PROJECT_ROOT", str(self.ws))
        project_patch.start()
        self.addCleanup(project_patch.stop)

    def test_tree_and_read_write_roundtrip(self):
        res = self.client.get("/api/code/tree", params={"workspace": str(self.ws)}).json()
        self.assertTrue(res["ok"])
        names = [entry["name"] for entry in res["entries"]]
        self.assertEqual(
            set(names),
            {
                "hello.py",
                "sub",
                "big.txt",
                "bin.dat",
                "nonutf8.txt",
                ".env",
                ".gitignore",
                ".git",
            },
        )
        self.assertEqual(res["entries"][0]["type"], "dir")  # 目录排前面
        self.assertFalse(res["truncated"])
        self.assertEqual(res["total"], 8)

        res = self.client.get(
            "/api/code/tree", params={"workspace": str(self.ws), "path": "sub"}
        ).json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["entries"][0]["path"], "sub/note.txt")

        res = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "hello.py"}
        ).json()
        self.assertTrue(res["ok"])
        self.assertIn("def greet", res["content"])
        self.assertTrue(res["hash"])

        saved = self.client.post(
            "/api/code/file",
            json={
                "workspace": str(self.ws),
                "path": "hello.py",
                "content": "x = 1\n",
                "base_hash": res["hash"],
            },
        ).json()
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["hash"])
        self.assertNotEqual(saved["hash"], res["hash"])
        self.assertEqual((self.ws / "hello.py").read_text(encoding="utf-8"), "x = 1\n")

    def test_tree_truncates_large_directories(self):
        many = self.ws / "many"
        many.mkdir()
        for index in range(6):
            (many / f"f{index}.txt").write_text("x", encoding="utf-8")
        with mock.patch.object(routes_code, "CODE_TREE_MAX_ENTRIES", 3):
            res = self.client.get(
                "/api/code/tree", params={"workspace": str(self.ws), "path": "many"}
            ).json()
        self.assertTrue(res["ok"])
        self.assertTrue(res["truncated"])
        self.assertEqual(res["total"], 6)
        self.assertEqual(len(res["entries"]), 3)

    def test_hidden_file_can_be_read_and_saved(self):
        res = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": ".env"}
        ).json()
        self.assertTrue(res["ok"])
        self.assertIn("SECRET=1", res["content"])
        saved = self.client.post(
            "/api/code/file",
            json={
                "workspace": str(self.ws),
                "path": ".env",
                "content": "SECRET=2\n",
                "base_hash": res["hash"],
            },
        ).json()
        self.assertTrue(saved["ok"])
        self.assertEqual((self.ws / ".env").read_text(encoding="utf-8"), "SECRET=2\n")

    def test_path_traversal_and_missing_file_rejected(self):
        res = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "../outside.txt"}
        ).json()
        self.assertFalse(res["ok"])
        self.assertIn("outside the workspace", res["error"])

        res = self.client.post(
            "/api/code/file",
            json={"workspace": str(self.ws), "path": "missing.txt", "content": "x"},
        ).json()
        self.assertFalse(res["ok"])
        self.assertIn("文件不存在", res["error"])

    def test_large_and_binary_files_rejected(self):
        res = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "big.txt"}
        ).json()
        self.assertFalse(res["ok"])
        self.assertIn("过大", res["error"])

        res = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "bin.dat"}
        ).json()
        self.assertFalse(res["ok"])
        self.assertIn("二进制", res["error"])

    def test_protected_path_requires_explicit_user_confirmation(self):
        protected = self.ws / "nanocode_core" / "safety.py"
        protected.parent.mkdir(parents=True)
        protected.write_text("OLD = 1\n", encoding="utf-8")
        with mock.patch.object(routes_code, "PROJECT_ROOT", str(self.ws)):
            read = self.client.get(
                "/api/code/file",
                params={"workspace": str(self.ws), "path": "nanocode_core/safety.py"},
            ).json()
            self.assertTrue(read["ok"])
            self.assertTrue(read["protected"])
            self.assertEqual(read["protected_path"], "nanocode_core/safety.py")

            denied = self.client.post(
                "/api/code/file",
                json={
                    "workspace": str(self.ws),
                    "path": "nanocode_core/safety.py",
                    "content": "NEW = 2\n",
                },
            ).json()
            self.assertFalse(denied["ok"])
            self.assertTrue(denied["protected"])
            self.assertIn("受保护路径", denied["error"])
            self.assertEqual(protected.read_text(encoding="utf-8"), "OLD = 1\n")

            saved = self.client.post(
                "/api/code/file",
                json={
                    "workspace": str(self.ws),
                    "path": "nanocode_core/safety.py",
                    "content": "NEW = 2\n",
                    "base_hash": read["hash"],
                    "confirm_protected": True,
                },
            ).json()
            self.assertTrue(saved["ok"])
            self.assertEqual(protected.read_text(encoding="utf-8"), "NEW = 2\n")

    def test_non_utf8_file_rejected_losslessly(self):
        res = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "nonutf8.txt"}
        ).json()
        self.assertFalse(res["ok"])
        self.assertIn("UTF-8", res["error"])
        self.assertEqual((self.ws / "nonutf8.txt").read_bytes(), b"\xff\xfeabc")

    def test_save_detects_external_modification_conflict(self):
        opened = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "hello.py"}
        ).json()
        base_hash = opened["hash"]
        (self.ws / "hello.py").write_bytes(b"external change\n")

        conflict = self.client.post(
            "/api/code/file",
            json={
                "workspace": str(self.ws),
                "path": "hello.py",
                "content": "my local edit\n",
                "base_hash": base_hash,
            },
        ).json()
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "conflict")
        self.assertEqual(conflict["current_content"], "external change\n")
        self.assertNotEqual(conflict["current_hash"], base_hash)
        # 冲突时不得覆盖磁盘上的新内容
        self.assertEqual((self.ws / "hello.py").read_bytes(), b"external change\n")

        # 缺少 base_hash 也不能无条件保存
        missing = self.client.post(
            "/api/code/file",
            json={"workspace": str(self.ws), "path": "hello.py", "content": "x\n"},
        ).json()
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "conflict")

        # 用户在确认冲突后以最新哈希显式覆盖
        overwritten = self.client.post(
            "/api/code/file",
            json={
                "workspace": str(self.ws),
                "path": "hello.py",
                "content": "my local edit\n",
                "base_hash": conflict["current_hash"],
            },
        ).json()
        self.assertTrue(overwritten["ok"])
        self.assertEqual((self.ws / "hello.py").read_text(encoding="utf-8"), "my local edit\n")

    def test_save_failure_leaves_no_temp_file_or_partial_content(self):
        opened = self.client.get(
            "/api/code/file", params={"workspace": str(self.ws), "path": "hello.py"}
        ).json()
        original_bytes = (self.ws / "hello.py").read_bytes()
        with mock.patch.object(routes_code.os, "replace", side_effect=OSError("disk full")):
            failed = self.client.post(
                "/api/code/file",
                json={
                    "workspace": str(self.ws),
                    "path": "hello.py",
                    "content": "partial\n",
                    "base_hash": opened["hash"],
                },
            ).json()
        self.assertFalse(failed["ok"])
        self.assertIn("保存失败", failed["error"])
        self.assertEqual((self.ws / "hello.py").read_bytes(), original_bytes)
        self.assertEqual(list(self.ws.glob(".*.tmp")), [])
        self.assertTrue(opened["ok"])

    def test_non_loopback_client_is_rejected(self):
        remote = TestClient(app, client=("192.168.1.50", 50000))
        res = remote.get("/api/health")
        self.assertEqual(res.status_code, 403)
        self.assertIn("仅允许本机访问", res.json()["error"])
        # 本地来源保持可用
        self.assertEqual(self.client.get("/api/health").status_code, 200)

    def test_python_symbols_and_invalid_syntax(self):
        content = (
            "import os\nimport os.path as osp\nfrom x import y\n\n"
            "def f(a):\n    b = 1\n    return b\n\nclass C:\n    pass\n"
        )
        res = self.client.post("/api/code/symbols", json={"content": content}).json()
        self.assertTrue(res["ok"])
        self.assertTrue({"os", "osp", "y", "f", "a", "b", "C"}.issubset(set(res["symbols"])))

        bad = self.client.post(
            "/api/code/symbols", json={"content": "def broken(:\n"}
        ).json()
        self.assertTrue(bad["ok"])
        self.assertEqual(bad["symbols"], [])

    def test_skills_endpoint_lists_valid_skills(self):
        write = self.ws / ".nanocode" / "skills" / "demo"
        write.mkdir(parents=True)
        (write / "SKILL.md").write_text(
            '---\nname: "demo"\ndescription: "Demo skill"\n---\nbody\n',
            encoding="utf-8",
        )
        empty_project = self.tmp / "project_skills"
        with mock.patch.object(skills, "PROJECT_SKILLS_DIR", str(empty_project)):
            res = self.client.get("/api/skills", params={"workspace": str(self.ws)}).json()
        self.assertTrue(res["ok"])
        self.assertEqual(
            res["skills"], [{"name": "demo", "description": "Demo skill"}]
        )

    def test_skills_endpoint_empty_when_missing(self):
        empty_ws = self.tmp / "empty_ws"
        empty_ws.mkdir()
        empty_project = self.tmp / "empty_project_skills"
        with mock.patch.object(skills, "PROJECT_SKILLS_DIR", str(empty_project)):
            res = self.client.get("/api/skills", params={"workspace": str(empty_ws)}).json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["skills"], [])


class StreamGuardTests(unittest.TestCase):
    def test_emit_tool_ends_truncates_huge_result_with_marker(self):
        raw = "A" * 20_000 + "B" * 20_000
        events: queue.Queue = queue.Queue()
        msg = ToolMessage(content=raw, tool_call_id="call-1")
        emit_tool_ends(events, [msg])
        event = events.get_nowait()
        self.assertEqual(event["type"], "tool_end")
        self.assertLess(len(event["result"]), len(raw))
        self.assertIn("[truncated", event["result"])
        self.assertGreater(len(event["result"]), STREAM_TOOL_RESULT_MAX_CHARS)
        self.assertTrue(event["result"].startswith("A"))
        self.assertTrue(event["result"].endswith("B"))
        self.assertFalse(event["cancelled"])


if __name__ == "__main__":
    unittest.main()
