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
from nanocode_core.agent import skills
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

    def test_tree_and_read_write_roundtrip(self):
        res = self.client.get("/api/code/tree", params={"workspace": str(self.ws)}).json()
        self.assertTrue(res["ok"])
        names = [entry["name"] for entry in res["entries"]]
        self.assertEqual(
            set(names),
            {"hello.py", "sub", "big.txt", "bin.dat", ".env", ".gitignore", ".git"},
        )
        self.assertEqual(res["entries"][0]["type"], "dir")  # 目录排前面
        self.assertFalse(res["truncated"])
        self.assertEqual(res["total"], 7)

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

        saved = self.client.post(
            "/api/code/file",
            json={"workspace": str(self.ws), "path": "hello.py", "content": "x = 1\n"},
        ).json()
        self.assertTrue(saved["ok"])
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
            json={"workspace": str(self.ws), "path": ".env", "content": "SECRET=2\n"},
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
