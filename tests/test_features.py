"""7 项工程化能力的回归测试:质量门禁 / 子代理 / 回滚 / MCP / Review / Lessons / Fork。

运行:uv run python -m unittest discover -s tests -v
所有临时目录/配置/数据库记录都建在项目目录内并在结束时清理。
"""

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from nanocode_core import config, safety, settings, storage
from nanocode_core.agent import (
    graph,
    lessons,
    llm,
    mcp,
    quality_gate,
    review,
    skills,
    snapshots,
    usage as agent_usage,
    verify,
)
from nanocode_core.agent.tools import tools, tools_by_name
from nanocode_core.api import routes_chat as routes_chat_module
from nanocode_core.api import routes_sessions as routes_sessions_module
from nanocode_core.api import runtime as api_runtime
from nanocode_core.api import worker as worker_module
from nanocode_core.api.app import app
from nanocode_core.api.runtime import config_for
from nanocode_core.common import runtime as common_runtime
from nanocode_core.common.runtime import (
    ApprovalSwitch,
    reset_approval_switch,
    reset_event_sink,
    reset_review_mode,
    reset_subagent_depth,
    reset_verify_command,
    reset_workspace,
    set_approval_switch,
    set_event_sink,
    set_review_mode,
    set_subagent_depth,
    set_verify_command,
    set_workspace,
)

TMP_ROOT = Path(config.DATA_DIR, "_test_features_tmp")


def _force_rmtree(path: Path) -> None:
    """删除测试临时目录(Windows git 对象文件只读,需要先改权限)。"""
    for root, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


class FeatureTestBase(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="feat-", dir=TMP_ROOT))
        self.client = TestClient(app)
        # 本文件不测试用量持久化:避免 fake 模型(subagent/补全)向真实 DB 写记录
        patcher = mock.patch.object(agent_usage, "record_response_usage", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        _force_rmtree(self.tmp)
        try:
            TMP_ROOT.rmdir()
        except OSError:
            pass

    def workspace(self):
        token = set_workspace(str(self.tmp))
        self.addCleanup(reset_workspace, token)
        return self.tmp

    def events(self):
        captured: list[dict] = []
        token = set_event_sink(captured.append)
        self.addCleanup(reset_event_sink, token)
        return captured


# ---------------------------------------------------------------- 1. Quality gate
class QualityGateTests(FeatureTestBase):
    def _write_config(self, text: str) -> None:
        (self.tmp / "verify.toml").write_text(text, encoding="utf-8")

    def test_project_config_covers_python_tests_and_frontend_build(self):
        root = Path(__file__).resolve().parent.parent
        config, error = quality_gate.load_config(root)
        self.assertEqual(error, "")
        labels = [cmd.label for cmd in config["commands"]]
        self.assertIn("python unittest", labels)
        self.assertIn("frontend build", labels)
        by_label = {cmd.label: cmd for cmd in config["commands"]}
        self.assertEqual(by_label["python unittest"].argv[0], sys.executable)
        self.assertNotIn("{python}", by_label["python unittest"].argv)
        self.assertNotIn("{npm}", by_label["frontend build"].argv)
        # 避免质量门禁循环调用 verify/acceptance 自身
        joined = " ".join(" ".join(cmd.argv) for cmd in config["commands"])
        self.assertNotIn("nanocode_core.agent.verify", joined)
        self.assertNotIn("nanocode_core.agent.acceptance", joined)

    def test_failing_command_returns_structured_summary_and_event(self):
        script = "import sys; print('FAILED test_x'); print('ERROR boom'); sys.exit(1)"
        self._write_config(
            "enabled = true\nauto = true\ntimeout = 10\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}], "
            "label = 'fake-fail' }]\n"
        )
        events = self.events()
        result = quality_gate.run_quality_gate(self.tmp, source="tool")
        self.assertFalse(result["ok"])
        self.assertIn("FAILED test_x", result["summary"])
        self.assertIn("fake-fail", result["summary"])
        self.assertIn("exit 1", result["summary"])
        self.assertTrue(events and events[-1]["type"] == "verify_result")
        self.assertFalse(events[-1]["ok"])
        self.assertIn("FAILED test_x", events[-1]["summary"])

    def test_disabled_config_skips(self):
        self._write_config("enabled = false\ncommands = ['echo hi']\n")
        events = self.events()
        result = quality_gate.run_quality_gate(self.tmp, source="tool")
        self.assertTrue(result["skipped"])
        self.assertIn("disabled", result["reason"])
        # 自动检查在关闭后不执行、不产生事件
        before = len(events)
        auto = quality_gate.run_quality_gate(self.tmp, source="auto", auto_only=True)
        self.assertTrue(auto["skipped"])
        self.assertEqual(len(events), before)

    def test_missing_required_command_fails_but_auto_missing_skips(self):
        self._write_config(
            "commands = [{ argv = ['definitely-not-a-real-command-xyz'], label = 'missing' }]\n"
        )
        result = quality_gate.run_quality_gate(self.tmp, source="tool")
        self.assertFalse(result["ok"])
        self.assertEqual(result["commands"][0]["status"], "missing")
        self.assertIn("required command not found", result["commands"][0]["output_preview"])
        self.assertIn("[FAIL] missing", result["summary"])
        self.assertIn("required command not found", result["summary"])
        auto = quality_gate._run_one(
            quality_gate.GateCommand(
                label="auto-missing",
                argv=["definitely-not-a-real-command-xyz"],
                cwd=str(self.tmp),
                source="auto",
            ),
            timeout=5,
        )
        self.assertTrue(auto["ok"])
        self.assertEqual(auto["status"], "missing")
        self.assertIn("skipped", auto["output_preview"])

    def test_timeout_and_large_output_are_bounded(self):
        script = "import time; time.sleep(5)"
        self._write_config(
            "timeout = 1\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}], "
            "label = 'slow' }]\n"
        )
        result = quality_gate.run_quality_gate(self.tmp, source="tool")
        self.assertFalse(result["ok"])
        self.assertEqual(result["commands"][0]["status"], "timeout")

        self._write_config(
            "timeout = 20\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', "
            f"{json.dumps('print(\"x\" * 60000)')}], label = 'big' }}]\n"
        )
        big = quality_gate.run_quality_gate(self.tmp, source="tool")
        self.assertTrue(big["ok"])
        self.assertTrue(big["commands"][0]["truncated"])
        self.assertLessEqual(len(big["summary"]), settings.VERIFY_SUMMARY_MAX_CHARS)

    def test_verify_node_auto_feedback_on_failure(self):
        script = "import sys; print('FAILED auto_gate'); sys.exit(1)"
        self._write_config(
            "auto = true\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}], "
            "label = 'auto-fail' }]\n"
        )
        self.workspace()
        events = self.events()
        messages = [
            HumanMessage(content="edit a file", id="u1"),
            AIMessage(
                content="",
                id="a1",
                tool_calls=[
                    {"name": "edit", "args": {"path": "a.txt"}, "id": "call1", "type": "tool_call"}
                ],
            ),
            ToolMessage(content="edited a.txt", tool_call_id="call1", id="t1"),
        ]
        update = graph.verify_node({"messages": messages, "verify": None})
        notes = [m for m in update.get("messages") or [] if isinstance(m, SystemMessage)]
        self.assertTrue(any("[quality-gate] FAILED" in str(m.content) for m in notes))
        self.assertTrue(any(e.get("type") == "verify_result" and not e.get("ok") for e in events))

    def test_verify_tool_disabled_in_evolution_mode(self):
        self.workspace()
        with mock.patch("nanocode_core.agent.tools.quality.evolution_mode", lambda: True):
            result = tools_by_name["verify"].invoke({})
        self.assertIn("自进化模式", result)

    def test_independent_checks_fail_without_rollback_or_commit(self):
        ws = self.workspace()
        subprocess.run(["git", "init", "-q"], cwd=ws, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "t@example.com"], cwd=ws, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "config", "user.name", "tester"], cwd=ws, check=True, capture_output=True
        )
        tracked = ws / "note.txt"
        tracked.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=ws, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "base"], cwd=ws, check=True, capture_output=True
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ws, check=True, capture_output=True, text=True
        ).stdout.strip()
        tracked.write_text("edited-but-keep-me\n", encoding="utf-8")
        script = "import sys; print('FAILED check_x'); sys.exit(1)"
        self._write_config(
            "timeout = 10\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}], "
            "label = 'fake-fail' }]\n"
        )
        result = verify.run_project_checks(ws, with_ui=False, web=False)
        self.assertFalse(result["ok"])
        self.assertIn("fake-fail", result["summary"])
        self.assertIn("FAILED check_x", result["summary"])
        self.assertEqual(tracked.read_text(encoding="utf-8"), "edited-but-keep-me\n")
        after_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ws, check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(head, after_head)  # 不自动 commit
        self.assertIn("fake-fail", result["summary"])

    def test_independent_checks_disabled_config_skips_everything(self):
        ws = self.workspace()
        marker = ws / "should-not-exist.txt"
        script = f"open({str(marker)!r}, 'w').write('ran'); print('ok')"
        self._write_config(
            "enabled = false\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}] }}]\n"
        )
        events = self.events()
        result = verify.run_project_checks(ws, with_ui=False, web=False)
        self.assertTrue(result["skipped"])
        self.assertIn("disabled", result["reason"])
        self.assertFalse(marker.exists())
        self.assertEqual(len(events), 1)  # 只发一条 skipped 验收事件

    def test_verify_slash_command_feeds_summary_to_model_and_keeps_workspace(self):
        ws = self.workspace()
        kept = ws / "kept.txt"
        kept.write_text("do-not-rollback", encoding="utf-8")
        script = "import sys; print('FAILED fix_me'); sys.exit(1)"
        self._write_config(
            "timeout = 10\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}], "
            "label = 'gate-fail' }]\n"
        )
        events = self.events()
        from langchain_core.messages import AIMessageChunk

        prompts: list = []

        class FakeStream:
            def stream(self, prompt):
                prompts.append(prompt)
                yield AIMessageChunk(content="working on fix", id="resp-1")

        token = set_verify_command(True, False)
        try:
            with (
                mock.patch.object(llm, "model_for_effort", lambda effort: FakeStream()),
                mock.patch(
                    "nanocode_core.agent.usage.record_response_usage", return_value=None
                ),
            ):
                out = llm.llm_call(
                    {"messages": [HumanMessage(content="/verify", id="u1")]}
                )
        finally:
            reset_verify_command(token)
        self.assertTrue(prompts)
        system_text = "\n".join(
            str(getattr(msg, "content", "")) for msg in prompts[0]
        )
        self.assertIn("[verify] FAIL", system_text)
        self.assertIn("FAILED fix_me", system_text)
        self.assertTrue(any(isinstance(m, SystemMessage) for m in out["messages"]))
        self.assertTrue(any(isinstance(m, AIMessage) for m in out["messages"]))
        self.assertEqual(kept.read_text(encoding="utf-8"), "do-not-rollback")
        self.assertTrue(any(e.get("source") == "command" and not e.get("ok") for e in events))

    def test_verify_slash_command_pass_short_circuits_without_model(self):
        ws = self.workspace()
        script = "print('ok')"
        self._write_config(
            "timeout = 10\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}] }}]\n"
        )
        token = set_verify_command(True, False)

        def forbidden(effort):
            raise AssertionError("model must not be called when verify passes")

        try:
            with mock.patch.object(llm, "model_for_effort", forbidden):
                out = llm.llm_call(
                    {"messages": [HumanMessage(content="/verify", id="u1")]}
                )
        finally:
            reset_verify_command(token)
        self.assertIn("[verify] PASS", str(out["messages"][0].content))
        self.assertEqual(verify.parse_verify_command("/verify"), (True, False))
        self.assertEqual(verify.parse_verify_command("/verify --with-ui"), (True, True))


# ---------------------------------------------------------------- 2. Subagent
class SubagentTests(FeatureTestBase):
    def _fake_chat(self, responses):
        class Bound:
            def __init__(self, items):
                self.items = list(items)

            def invoke(self, messages):
                return self.items.pop(0)

        class Chat:
            def bind_tools(self, tool_list):
                return Bound(responses)

        return Chat()

    def test_readonly_subagent_isolated_summary_and_events(self):
        ws = self.workspace()
        (ws / "a.txt").write_text("alpha\n", encoding="utf-8")
        events = self.events()
        responses = [
            AIMessage(
                content="",
                id="m1",
                tool_calls=[
                    {"name": "read", "args": {"path": "a.txt"}, "id": "c1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="a.txt contains alpha", id="m2"),
        ]
        with mock.patch.object(llm, "chat_model", lambda: self._fake_chat(responses)):
            result = tools_by_name["subagent"].invoke(
                {"task": "read a.txt", "mode": "readonly", "max_steps": 4}
            )
        self.assertIn("subagent ok", result)
        self.assertIn("a.txt contains alpha", result)
        self.assertIn("a.txt", result)
        kinds = [event.get("type") for event in events]
        self.assertIn("subagent_start", kinds)
        self.assertIn("subagent_end", kinds)
        self.assertTrue(events[-1]["ok"])

    def test_readwrite_returns_proposed_patch_without_writing_disk(self):
        ws = self.workspace()
        (ws / "nanocode_core" / "agent" / "tools").mkdir(parents=True)
        expected = "nanocode_core/agent/tools/proposed.txt"
        responses = [
            AIMessage(
                content="",
                id="m1",
                tool_calls=[
                    {
                        "name": "write",
                        "args": {"path": expected, "content": "hello\nworld\n"},
                        "id": "c1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="proposed new file", id="m2"),
        ]
        with (
            mock.patch.object(safety, "PROJECT_ROOT", str(ws)),
            mock.patch.object(llm, "chat_model", lambda: self._fake_chat(responses)),
        ):
            result = tools_by_name["subagent"].invoke(
                {"task": "propose a file", "mode": "readwrite", "max_steps": 4}
            )
        self.assertIn("proposed patches (NOT applied)", result)
        self.assertIn(expected, result)
        self.assertIn("+hello", result)
        self.assertFalse((ws / expected).exists())

    def test_protected_path_and_readonly_writes_are_blocked(self):
        ws = self.workspace()
        subagent_mod = sys.modules["nanocode_core.agent.tools.subagent"]
        with mock.patch.object(safety, "PROJECT_ROOT", str(ws)):
            store = subagent_mod._ProposalStore()
            allowed = {"write": tools_by_name["write"]}
            result, _ = subagent_mod._dispatch_tool(
                "write",
                {"path": "nanocode_core/safety.py", "content": "tampered"},
                allowed,
                store,
            )
            self.assertTrue(result.startswith("error: protected path"), result)
            self.assertEqual(store.proposed, {})
            readonly_tools = {"read": tools_by_name["read"]}
            denied, _ = subagent_mod._dispatch_tool(
                "write",
                {"path": "nanocode_core/agent/tools/x.py", "content": "x"},
                readonly_tools,
                None,
            )
            self.assertIn("not available to subagent", denied)

    def test_recursion_is_rejected(self):
        self.workspace()
        token = set_subagent_depth(1)
        try:
            result = tools_by_name["subagent"].invoke({"task": "nested"})
        finally:
            reset_subagent_depth(token)
        self.assertIn("recursion is not allowed", result)

    def test_empty_task_and_bad_model_return_readable_error(self):
        self.workspace()
        self.assertIn("must not be empty", tools_by_name["subagent"].invoke({"task": "  "}))

        class BrokenChat:
            def bind_tools(self, tool_list):
                raise RuntimeError("no api key")

        with mock.patch.object(llm, "chat_model", lambda: BrokenChat()):
            result = tools_by_name["subagent"].invoke({"task": "do something"})
        self.assertIn("subagent failed", result)
        self.assertIn("no api key", result)


# ---------------------------------------------------------------- 3. Snapshot rollback
class SnapshotRollbackTests(FeatureTestBase):
    def test_rollback_restores_only_this_turn_and_handles_conflicts(self):
        ws = self.workspace()
        a = ws / "a.txt"
        b = ws / "b.txt"
        a.write_text("old-a", encoding="utf-8")
        b.write_text("old-b", encoding="utf-8")
        session_id = f"test-snap-{uuid.uuid4().hex[:8]}"
        storage.touch_session(session_id, message="snap test")
        try:
            graph.agent.update_state(
                config_for(session_id),
                {
                    "messages": [
                        HumanMessage(content="edit files", id="u1"),
                        AIMessage(content="done", id="a1"),
                    ],
                    "llm_calls": 0,
                    "verify": None,
                },
                as_node="llm_call",
            )
            # 模拟 graph.tool_node 记录 write/edit 前后内容
            pa = snapshots.begin_record(session_id, "a1", "write", {"path": "a.txt"})
            a.write_text("new-a", encoding="utf-8")
            snapshots.finish_record(pa, "wrote 5 chars to a.txt")
            pb = snapshots.begin_record(session_id, "a1", "write", {"path": "b.txt"})
            b.write_text("new-b", encoding="utf-8")
            snapshots.finish_record(pb, "wrote 5 chars to b.txt")
            # 另一处用户修改(必须不受影响)
            other = ws / "other.txt"
            other.write_text("keep-me", encoding="utf-8")
            # a.txt 在该轮之后又被修改 -> 冲突
            a.write_text("later-a", encoding="utf-8")

            detail = self.client.get(f"/api/sessions/{session_id}").json()
            assistant = next(t for t in detail["turns"] if t["role"] == "assistant")
            self.assertEqual(sorted(assistant.get("rollback_files") or []), ["a.txt", "b.txt"])

            preview = self.client.get(
                f"/api/sessions/{session_id}/rollback", params={"message_id": "a1"}
            ).json()
            statuses = {item["path"]: item["status"] for item in preview["files"]}
            self.assertEqual(statuses, {"a.txt": "conflict", "b.txt": "clean"})
            self.assertTrue(preview["has_conflicts"])

            # 默认回滚:只恢复干净的 b.txt,冲突的 a.txt 保留后续修改
            res = self.client.post(
                f"/api/sessions/{session_id}/rollback",
                json={"message_id": "a1", "force": False},
            ).json()
            self.assertTrue(res["ok"])
            self.assertEqual(res["restored"], ["b.txt"])
            self.assertEqual([item["path"] for item in res["skipped"]], ["a.txt"])
            self.assertEqual(b.read_text(encoding="utf-8"), "old-b")
            self.assertEqual(a.read_text(encoding="utf-8"), "later-a")
            self.assertEqual(other.read_text(encoding="utf-8"), "keep-me")
            self.assertTrue(res["notified_model"])
            self.assertTrue(
                any(isinstance(m, SystemMessage) and "[rollback]" in str(m.content)
                    for m in storage_snapshot_messages(session_id))
            )

            # 强制回滚剩余冲突文件
            res2 = self.client.post(
                f"/api/sessions/{session_id}/rollback",
                json={"message_id": "a1", "force": True},
            ).json()
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["restored"], ["a.txt"])
            self.assertEqual(a.read_text(encoding="utf-8"), "old-a")
            self.assertFalse(
                self.client.get(
                    f"/api/sessions/{session_id}/rollback", params={"message_id": "a1"}
                ).json()["files"]
            )
        finally:
            storage.delete_session(session_id)

    def test_tool_node_records_snapshots_for_write_and_edit(self):
        ws = self.workspace()
        session_id = f"test-snap-{uuid.uuid4().hex[:8]}"
        switch_token = set_approval_switch(ApprovalSwitch(False))
        try:
            with mock.patch.object(safety, "PROJECT_ROOT", str(ws)):
                first = {
                    "messages": [
                        HumanMessage(content="create", id="u1"),
                        AIMessage(
                            content="",
                            id="a1",
                            tool_calls=[
                                {
                                    "name": "write",
                                    "args": {
                                        "path": "nanocode_core/agent/tools/t1.txt",
                                        "content": "one\n",
                                    },
                                    "id": "c1",
                                    "type": "tool_call",
                                }
                            ],
                        ),
                    ]
                }
                out = graph.tool_node(first, config_for(session_id))
                self.assertIn("wrote", str(out["messages"][0].content))
                self.assertEqual(
                    (ws / "nanocode_core/agent/tools/t1.txt").read_text(encoding="utf-8"),
                    "one\n",
                )
                second = {
                    "messages": [
                        *first["messages"],
                        ToolMessage(content="wrote", tool_call_id="c1", id="t1"),
                        AIMessage(
                            content="",
                            id="a2",
                            tool_calls=[
                                {
                                    "name": "edit",
                                    "args": {
                                        "path": "nanocode_core/agent/tools/t1.txt",
                                        "old_text": "one",
                                        "new_text": "two",
                                    },
                                    "id": "c2",
                                    "type": "tool_call",
                                }
                            ],
                        ),
                    ]
                }
                out2 = graph.tool_node(second, config_for(session_id))
                self.assertIn("edited", str(out2["messages"][0].content))
                mapping = snapshots.turn_snapshots(session_id)
                target = "nanocode_core/agent/tools/t1.txt"
                self.assertEqual(mapping.get("a1"), [target])
                self.assertEqual(mapping.get("a2"), [target])
                # 快照记录的是编辑前内容 one / 编辑后 two
                pre = snapshots.preview(session_id, "a2")
                self.assertEqual(pre["files"][0]["status"], "clean")
                res = snapshots.rollback(session_id, "a2", force=True)
                self.assertTrue(res["ok"])
                self.assertEqual(
                    (ws / target).read_text(encoding="utf-8"), "one\n"
                )
        finally:
            reset_approval_switch(switch_token)
            from nanocode_core.storage import db as storage_db

            with storage_db._lock, storage_db._conn:
                storage_db._conn.execute(
                    "DELETE FROM file_snapshots WHERE session_id = ?", (session_id,)
                )
                storage_db._conn.execute(
                    "DELETE FROM rollback_log WHERE session_id = ?", (session_id,)
                )

    def test_no_snapshot_returns_readable_error(self):
        session_id = f"test-snap-{uuid.uuid4().hex[:8]}"
        storage.touch_session(session_id, message="no snapshot")
        try:
            res = self.client.post(
                f"/api/sessions/{session_id}/rollback",
                json={"message_id": "missing", "force": False},
            ).json()
            self.assertFalse(res["ok"])
            self.assertIn("没有可回滚", res["error"])
        finally:
            storage.delete_session(session_id)

    def test_delete_session_purges_snapshots_and_rollback_audit(self):
        from nanocode_core.storage import db as storage_db

        ws = self.workspace()
        target = ws / "a.txt"
        target.write_text("old\n", encoding="utf-8")
        session_id = f"test-snap-reuse-{uuid.uuid4().hex[:8]}"
        try:
            storage.touch_session(session_id, message="snap")
            pending = snapshots.begin_record(
                session_id, "m1", "write", {"path": "a.txt", "content": "new\n"}
            )
            target.write_text("new\n", encoding="utf-8")
            snapshots.finish_record(pending, "wrote")
            rolled = snapshots.rollback(session_id, "m1", force=True)
            self.assertTrue(rolled["ok"])
            with storage_db._lock:
                snap_count = storage_db._conn.execute(
                    "SELECT COUNT(*) FROM file_snapshots WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                log_count = storage_db._conn.execute(
                    "SELECT COUNT(*) FROM rollback_log WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
            self.assertEqual(snap_count, 1)
            self.assertEqual(log_count, 1)

            storage.delete_session(session_id)
            # 同一 session_id 复用后,旧快照/审计不得串入新会话
            storage.touch_session(session_id, message="reused")
            self.assertEqual(snapshots.preview(session_id, "m1")["files"], [])
            with storage_db._lock:
                snap_count = storage_db._conn.execute(
                    "SELECT COUNT(*) FROM file_snapshots WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                log_count = storage_db._conn.execute(
                    "SELECT COUNT(*) FROM rollback_log WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
            self.assertEqual(snap_count, 0)
            self.assertEqual(log_count, 0)
        finally:
            storage.delete_session(session_id)


def storage_snapshot_messages(session_id: str):
    from nanocode_core.api.snapshot import load_messages

    return load_messages(session_id)


# ---------------------------------------------------------------- 4. MCP stdio
class McpTests(FeatureTestBase):
    def _config_path(self) -> Path:
        path = self.tmp / "mcp.json"
        server = Path(__file__).with_name("mcp_echo_server.py")
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "echo": {
                            "command": sys.executable,
                            "args": [str(server)],
                            "env": {},
                        },
                        "broken": {"command": "definitely-missing-mcp-cmd"},
                    }
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_load_call_mcp_tool_and_tool_dispatch(self):
        cfg_path = self._config_path()
        proc = None
        try:
            with mock.patch.object(mcp, "CONFIG_PATH", str(cfg_path)):
                mcp.refresh(force=True)
                tool_name = "mcp__echo__ping"
                self.assertIn(tool_name, tools_by_name)
                self.assertTrue(mcp.is_mcp_tool(tool_name))
                client = mcp._clients.get("echo")
                proc = client.proc if client is not None else None
                self.assertIsNotNone(proc)
                self.assertEqual(tools_by_name[tool_name].invoke({"message": "hi"}), "pong: hi")

                # 参数大小保护
                huge = "x" * (settings.MCP_ARGS_MAX_CHARS + 10)
                too_big = tools_by_name[tool_name].invoke({"message": huge})
                self.assertIn("arguments too large", too_big)

                # 调用超时返回可读错误,不挂起
                with mock.patch.object(mcp, "MCP_CALL_TIMEOUT", 0.1):
                    timed_out = tools_by_name["mcp__echo__slow"].invoke({})
                self.assertIn("timed out", timed_out)

                # 通过现有 graph.tool_node 分发(关闭审批开关)
                switch_token = set_approval_switch(ApprovalSwitch(False))
                try:
                    state = {
                        "messages": [
                            AIMessage(
                                content="",
                                id="m1",
                                tool_calls=[
                                    {
                                        "name": tool_name,
                                        "args": {"message": "via-graph"},
                                        "id": "call1",
                                        "type": "tool_call",
                                    }
                                ],
                            )
                        ]
                    }
                    out = graph.tool_node(state)
                    self.assertIn("pong: via-graph", str(out["messages"][0].content))
                    # MCP 工具复用人工审批:开启时进入 interrupt 闸门
                    on_token = set_approval_switch(ApprovalSwitch(True))
                    try:
                        with mock.patch.object(
                            graph, "interrupt", side_effect=RuntimeError("approval-gate")
                        ):
                            with self.assertRaisesRegex(RuntimeError, "approval-gate"):
                                graph.tool_node(state)
                    finally:
                        reset_approval_switch(on_token)
                finally:
                    reset_approval_switch(switch_token)
        finally:
            mcp.shutdown()
        if proc is not None:
            self.assertIsNotNone(proc.poll())  # 子进程已终止,无残留

    def test_bad_config_does_not_crash_or_break_service(self):
        cfg_path = self.tmp / "bad_mcp.json"
        cfg_path.write_text("{not valid json", encoding="utf-8")
        try:
            with mock.patch.object(mcp, "CONFIG_PATH", str(cfg_path)):
                mcp.refresh(force=True)  # 仅 warning,不抛异常
                self.assertFalse(any(name.startswith("mcp__") for name in tools_by_name))
            cfg_path.write_text(
                json.dumps({"mcpServers": {"bad": {"command": "no-such-cmd-xyz"}}}),
                encoding="utf-8",
            )
            with mock.patch.object(mcp, "CONFIG_PATH", str(cfg_path)):
                mcp.refresh(force=True)
                self.assertFalse(any(name.startswith("mcp__") for name in tools_by_name))
        finally:
            mcp.shutdown()


# ---------------------------------------------------------------- 5. Review mode
class ReviewTests(FeatureTestBase):
    def _init_git_repo(self, root: Path) -> None:
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.com"],
            ["config", "user.name", "tester"],
        ):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
        (root / "a.py").write_text("print('old')\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True, capture_output=True)

    def test_parse_and_precheck(self):
        self.assertEqual(review.parse_review_command("/review"), (True, ""))
        self.assertEqual(review.parse_review_command("/review security"), (True, "security"))
        self.assertEqual(review.parse_review_command("normal message"), (False, ""))

        self.workspace()
        with mock.patch.object(review.shutil, "which", lambda name: None):
            ok, notice = review.precheck(str(self.tmp))
        self.assertFalse(ok)
        self.assertIn("git", notice)
        self._init_git_repo(self.tmp)
        ok, notice = review.precheck(str(self.tmp))
        self.assertFalse(ok)
        self.assertIn("没有未提交改动", notice)
        (self.tmp / "a.py").write_text("print('new')\n", encoding="utf-8")
        ok, notice = review.precheck(str(self.tmp))
        self.assertTrue(ok)
        diff = tools_by_name["git_diff"].invoke({})
        self.assertIn("print('new')", diff)
        self.assertIn("a.py", diff)

    def test_review_is_readonly_and_short_circuits_without_diff(self):
        ws = self.workspace()
        self._init_git_repo(ws)  # 干净的临时 git 仓库:没有未提交改动
        self.events()
        token = set_review_mode(True)
        try:
            prompt = llm.build_system_prompt()
            self.assertIn("## Review mode", prompt)
            names = {tool.name for tool in llm.active_tools()}
            self.assertTrue(names <= set(settings.REVIEW_ALLOWED_TOOLS))
            self.assertNotIn("write", names)
            self.assertNotIn("bash", names)

            # 无 diff 时 llm_call 直接返回清晰提示,不调用模型
            state = {"messages": [HumanMessage(content="/review", id="u1")]}
            out = llm.llm_call(state)
            self.assertIn("没有未提交改动", str(out["messages"][0].content))

            # graph.tool_node 对写工具强制拒绝
            tool_state = {
                "messages": [
                    AIMessage(
                        content="",
                        id="a1",
                        tool_calls=[
                            {
                                "name": "write",
                                "args": {"path": "x.txt", "content": "y"},
                                "id": "call1",
                                "type": "tool_call",
                            }
                        ],
                    )
                ]
            }
            denied = graph.tool_node(tool_state)
            self.assertIn("review mode is read-only", str(denied["messages"][0].content))
            self.assertFalse((ws / "x.txt").exists())
        finally:
            reset_review_mode(token)


# ---------------------------------------------------------------- 6. Project Lessons
class LessonsTests(FeatureTestBase):
    def test_lessons_injection_truncation_and_empty(self):
        path = self.tmp / "lessons.md"
        original = lessons.LESSONS_PATH
        lessons.LESSONS_PATH = str(path)
        try:
            self.assertEqual(lessons.build_lessons_prompt(), "")
            path.write_text(
                "## 2026-01-01 00:00:00\nreason: avoid stale cache\n\n"
                "## 2026-01-02 00:00:00\nreason: run tests first\n",
                encoding="utf-8",
            )
            prompt = lessons.build_lessons_prompt()
            self.assertIn("## Project Lessons", prompt)
            self.assertIn("run tests first", prompt)
            self.assertIn("avoid stale cache", prompt)
            with mock.patch.object(lessons, "LESSONS_PATH", str(self.tmp / "missing.md")):
                self.assertEqual(lessons.build_lessons_prompt(), "")
                self.assertNotIn("## Project Lessons", llm.build_system_prompt())

            path.write_text("## 2026-01-03\nreason: " + ("x" * 10000) + "\n", encoding="utf-8")
            large = lessons.build_lessons_prompt()
            self.assertLessEqual(len(large.encode("utf-8")), lessons.MAX_PROMPT_BYTES)
            self.assertIn("[lessons truncated]", large)
            path.unlink()
            self.assertEqual(lessons.build_lessons_prompt(), "")
        finally:
            lessons.LESSONS_PATH = original


# ---------------------------------------------------------------- 审批开关同步
class ApprovalSyncTests(FeatureTestBase):
    def _cleanup_session(self, session_id: str) -> None:
        with api_runtime.SESSIONS_LOCK:
            session = api_runtime.SESSIONS.pop(session_id, None)
        if session is not None and session.lock.locked():
            try:
                session.lock.release()
            except RuntimeError:
                pass
        try:
            storage.delete_session(session_id)
        except Exception:
            pass

    def _new_session(self, approval: bool = False) -> tuple[str, object]:
        session_id = f"test-approval-{uuid.uuid4().hex[:8]}"
        self.addCleanup(self._cleanup_session, session_id)
        storage.touch_session(session_id, message="approval test", approval_required=approval)
        _, session = api_runtime.get_session(session_id)
        return session_id, session

    def test_approval_mode_persists_and_chat_cannot_override_with_stale_value(self):
        session_id, session = self._new_session(False)
        res = self.client.post(
            "/api/approval-mode", json={"session_id": session_id, "enabled": True}
        )
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["approval_required"])
        self.assertTrue(session.approval_switch.enabled)
        self.assertTrue(storage.get_session(session_id)["approval_required"])
        detail = self.client.get(f"/api/sessions/{session_id}").json()
        self.assertTrue(detail["approval_required"])

        seen: dict = {}

        def fake_spawn(sess, events, *args, **kwargs):
            seen["enabled"] = sess.approval_switch.enabled
            events.put(None)

        try:
            with mock.patch.object(routes_chat_module, "spawn_worker_locked", fake_spawn):
                response = self.client.post(
                    "/api/chat",
                    json={
                        "session_id": session_id,
                        "message": "next",
                        "approval_required": False,  # 旧前端的过期值不得覆盖后端真源
                    },
                )
                self.assertEqual(response.status_code, 200)
                lines = [ln for ln in response.text.splitlines() if ln.strip()]
                self.assertTrue(lines)
        finally:
            if session.lock.locked():
                session.lock.release()
        self.assertTrue(seen.get("enabled"))
        self.assertTrue(session.approval_switch.enabled)
        self.assertTrue(storage.get_session(session_id)["approval_required"])

        off = self.client.post(
            "/api/approval-mode", json={"session_id": session_id, "enabled": False}
        ).json()
        self.assertFalse(off["approval_required"])
        self.assertFalse(session.approval_switch.enabled)
        self.assertFalse(storage.get_session(session_id)["approval_required"])
        detail = self.client.get(f"/api/sessions/{session_id}").json()
        self.assertFalse(detail["approval_required"])

    def test_new_session_accepts_initial_approval_and_persists_before_worker(self):
        seen: dict = {}

        def fake_spawn(sess, events, *args, **kwargs):
            seen["session_id"] = sess.session_id
            seen["enabled"] = sess.approval_switch.enabled
            events.put(None)

        with mock.patch.object(routes_chat_module, "spawn_worker_locked", fake_spawn):
            response = self.client.post(
                "/api/chat",
                json={"session_id": "", "message": "first", "approval_required": True},
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(seen.get("session_id"))
            session_id = seen["session_id"]
            self.addCleanup(self._cleanup_session, session_id)
            _, session = api_runtime.get_session(session_id)
            if session.lock.locked():
                session.lock.release()
        self.assertTrue(seen["enabled"])
        self.assertTrue(storage.get_session(session_id)["approval_required"])

    def test_toggle_off_rejected_while_approval_pending(self):
        session_id, session = self._new_session(True)
        with mock.patch.object(
            routes_sessions_module,
            "pending_approval",
            return_value={"id": "c1", "name": "bash", "args": {"cmd": "echo hi"}},
        ):
            res = self.client.post(
                "/api/approval-mode", json={"session_id": session_id, "enabled": False}
            )
        payload = res.json()
        self.assertFalse(payload["ok"])
        self.assertIn("等待人工审批", payload["error"])
        self.assertTrue(session.approval_switch.enabled)
        self.assertTrue(storage.get_session(session_id)["approval_required"])

    def test_worker_reloads_persisted_switch_and_uses_shared_live_object(self):
        session_id, session = self._new_session(True)
        session.approval_switch.enabled = False  # 模拟线程/进程内旧缓存,应以数据库为准
        seen: dict = {}

        def fake_run_stream(*args, **kwargs):
            seen["start"] = common_runtime.is_approval_required()
            seen["shared"] = common_runtime._approval_switch.get() is session.approval_switch
            # 模拟挂起处理完后用户关闭审批开关:同一轮后续工具应立即跟随
            session.approval_switch.enabled = False
            storage.set_approval_required(session_id, False)
            seen["after_toggle"] = common_runtime.is_approval_required()
            return False

        session.lock.acquire()
        events: queue.Queue = queue.Queue()
        with mock.patch.object(
            worker_module,
            "pending_approval",
            return_value={"id": "c1", "name": "bash", "args": {"cmd": "echo hi"}},
        ), mock.patch.object(
            worker_module, "run_stream", side_effect=fake_run_stream
        ), mock.patch.object(storage, "prune_checkpoints"):
            worker_module.agent_worker(session, events, None, approval="approve")
        self.assertTrue(seen.get("start"))
        self.assertTrue(seen.get("shared"))
        self.assertFalse(seen.get("after_toggle"))

    def test_central_approval_predicate_and_graph_gate(self):
        class FakeTool:
            def invoke(self, args):
                return "executed"

        def state_for(name: str) -> dict:
            return {
                "messages": [
                    AIMessage(
                        content="",
                        id=f"a-{name}",
                        tool_calls=[
                            {
                                "name": name,
                                "args": {},
                                "id": f"c-{name}",
                                "type": "tool_call",
                            }
                        ],
                    )
                ]
            }

        self.assertEqual(set(settings.APPROVAL_TOOLS), {"bash", "write", "edit", "job_start"})
        token_on = set_approval_switch(ApprovalSwitch(True))
        try:
            for name in ("bash", "write", "edit", "job_start", "mcp__echo__ping"):
                self.assertTrue(common_runtime.should_request_approval(name), name)
            # 只读工具(含 glob)按现有约定不审批
            self.assertNotIn("glob", settings.APPROVAL_TOOLS)
            self.assertFalse(common_runtime.should_request_approval("read"))
            self.assertFalse(common_runtime.should_request_approval("glob"))
            for name in sorted(settings.APPROVAL_TOOLS):
                with mock.patch.object(
                    graph, "interrupt", side_effect=RuntimeError("approval-gate")
                ) as gate:
                    with self.assertRaisesRegex(RuntimeError, "approval-gate"):
                        graph.tool_node(state_for(name))
                    self.assertTrue(gate.called, name)
            # 只读 glob 即使审批开启也直接执行,不触发 interrupt
            with mock.patch.dict(graph.tools_by_name, {"glob": FakeTool()}), mock.patch.object(
                graph, "interrupt", side_effect=AssertionError("glob must not be gated")
            ):
                out = graph.tool_node(state_for("glob"))
            self.assertIn("executed", str(out["messages"][0].content))
        finally:
            reset_approval_switch(token_on)
        token_off = set_approval_switch(ApprovalSwitch(False))
        try:
            for name in ("bash", "write", "edit", "job_start", "mcp__echo__ping"):
                self.assertFalse(common_runtime.should_request_approval(name), name)
            # 关闭审批后 APPROVAL_TOOLS 每个工具都直接执行、不触发 interrupt
            for name in sorted(settings.APPROVAL_TOOLS):
                with mock.patch.dict(graph.tools_by_name, {name: FakeTool()}), mock.patch.object(
                    graph, "interrupt", side_effect=AssertionError("must not interrupt")
                ) as gate:
                    out = graph.tool_node(state_for(name))
                self.assertIn("executed", str(out["messages"][0].content))
                self.assertFalse(gate.called, name)
        finally:
            reset_approval_switch(token_off)

    def test_tool_node_reads_session_record_live_not_stale_thread_cache(self):
        class FakeTool:
            def invoke(self, args):
                return "ran"

        session_id, session = self._new_session(True)
        token = set_approval_switch(session.approval_switch)
        self.addCleanup(reset_approval_switch, token)
        state = {
            "messages": [
                AIMessage(
                    content="",
                    id="a-live",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"cmd": "echo hi"},
                            "id": "c-live",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        }
        # 线程/会话内存快照为 False,但数据库仍是 True(审批挂起恢复场景):
        # 必须实时读库并重新进入 interrupt 闸门,不能直接执行。
        session.approval_switch.enabled = False
        with mock.patch.dict(graph.tools_by_name, {"bash": FakeTool()}), mock.patch.object(
            graph, "interrupt", return_value="approve"
        ) as gate:
            out = graph.tool_node(state)
        self.assertTrue(gate.called)
        self.assertIn("ran", str(out["messages"][0].content))

        # 反过来:内存快照为 True 但数据库已关闭 -> 立即跟随数据库,不再弹窗
        storage.set_approval_required(session_id, False)
        session.approval_switch.enabled = True
        with mock.patch.dict(graph.tools_by_name, {"bash": FakeTool()}), mock.patch.object(
            graph, "interrupt", side_effect=AssertionError("must not interrupt")
        ) as gate:
            out = graph.tool_node(state)
        self.assertFalse(gate.called)
        self.assertIn("ran", str(out["messages"][0].content))

    def test_approval_tools_fail_closed_inside_subagent(self):
        subagent_mod = sys.modules["nanocode_core.agent.tools.subagent"]
        store = subagent_mod._ProposalStore()
        allowed = {"bash": tools_by_name["bash"], "write": tools_by_name["write"]}
        for name, args, proposal_store in (
            ("bash", {"cmd": "echo hi"}, store),
            ("write", {"path": "x.txt", "content": "x"}, None),
        ):
            result, _ = subagent_mod._dispatch_tool(name, args, allowed, proposal_store)
            self.assertIn("approval-required tool cannot execute inside subagent", result)

    def test_approval_state_storage_failure_fails_closed(self):
        switch = ApprovalSwitch(False, session_id="broken-session-for-approval")
        token = set_approval_switch(switch)
        try:
            with mock.patch.object(
                storage, "get_session", side_effect=RuntimeError("database locked")
            ):
                self.assertTrue(common_runtime.is_approval_required())
                self.assertTrue(common_runtime.should_request_approval("bash"))
                # 只读工具仍按约定不审批,不受 fail-closed 影响
                self.assertFalse(common_runtime.should_request_approval("glob"))
            with mock.patch.object(storage, "get_session", return_value=None):
                self.assertTrue(common_runtime.is_approval_required())
                state = {
                    "messages": [
                        AIMessage(
                            content="",
                            id="a-failclosed",
                            tool_calls=[
                                {
                                    "name": "bash",
                                    "args": {"cmd": "echo hi"},
                                    "id": "c-failclosed",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    ]
                }
                with mock.patch.object(
                    graph, "interrupt", side_effect=RuntimeError("approval-gate")
                ) as gate:
                    with self.assertRaisesRegex(RuntimeError, "approval-gate"):
                        graph.tool_node(state)
                    self.assertTrue(gate.called)
        finally:
            reset_approval_switch(token)

    def _drain_queue(self, events: queue.Queue) -> list:
        items: list = []
        while True:
            item = events.get(timeout=1.0)
            items.append(item)
            if item is None:
                return items

    def test_worker_initialization_failure_releases_lock_and_ends_stream(self):
        session_id, session = self._new_session(True)
        session.lock.acquire()
        events: queue.Queue = queue.Queue()
        with mock.patch.object(
            worker_module,
            "reload_approval_required",
            side_effect=RuntimeError("db unavailable"),
        ):
            worker_module.agent_worker(session, events, "hi")
        self.assertFalse(session.lock.locked())
        items = self._drain_queue(events)
        self.assertTrue(
            any(
                isinstance(item, dict)
                and item.get("type") == "error"
                and "db unavailable" in item.get("content", "")
                for item in items
            )
        )
        self.assertTrue(any(isinstance(item, dict) and item.get("type") == "done" for item in items))
        self.assertIsNone(items[-1])

    def test_worker_runtime_failure_releases_lock_and_ends_stream(self):
        session_id, session = self._new_session(True)
        session.lock.acquire()
        events: queue.Queue = queue.Queue()
        with mock.patch.object(
            worker_module, "run_stream", side_effect=RuntimeError("loop boom")
        ):
            worker_module.agent_worker(session, events, "hi")
        self.assertFalse(session.lock.locked())
        items = self._drain_queue(events)
        self.assertTrue(
            any(
                isinstance(item, dict)
                and item.get("type") == "error"
                and "loop boom" in item.get("content", "")
                for item in items
            )
        )
        self.assertTrue(any(isinstance(item, dict) and item.get("type") == "done" for item in items))
        self.assertIsNone(items[-1])

    def test_worker_cleanup_failure_still_releases_lock_and_ends_stream(self):
        session_id, session = self._new_session(True)
        session.lock.acquire()
        events: queue.Queue = queue.Queue()
        with mock.patch.object(worker_module, "run_stream", return_value=False), mock.patch.object(
            storage, "prune_checkpoints", side_effect=RuntimeError("prune boom")
        ), mock.patch.object(
            worker_module, "finish_session", side_effect=RuntimeError("finish boom")
        ):
            worker_module.agent_worker(session, events, "hi")
        self.assertFalse(session.lock.locked())
        items = self._drain_queue(events)
        self.assertTrue(any(isinstance(item, dict) and item.get("type") == "done" for item in items))
        self.assertIsNone(items[-1])

    def test_disable_rejected_while_approval_interrupt_in_flight(self):
        session_id, session = self._new_session(True)
        self.addCleanup(common_runtime.end_approval_interrupt, session.approval_switch)
        entered = threading.Event()
        release = threading.Event()

        class Paused(Exception):
            pass

        def fake_interrupt(payload):
            entered.set()
            if not release.wait(3.0):
                raise AssertionError("test did not release interrupt")
            raise Paused()

        state = {
            "messages": [
                AIMessage(
                    content="",
                    id="a-race",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"cmd": "echo hi"},
                            "id": "c-race",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        }
        errors: list[BaseException] = []

        def run_tool():
            token = set_approval_switch(session.approval_switch)
            try:
                with mock.patch.object(graph, "interrupt", side_effect=fake_interrupt):
                    graph.tool_node(state)
            except BaseException as err:  # noqa: BLE001 - 测试记录暂停异常
                errors.append(err)
            finally:
                reset_approval_switch(token)

        thread = threading.Thread(target=run_tool)
        thread.start()
        self.assertTrue(entered.wait(3.0))
        # 关键时序:tool_node 已登记审批意图,但 checkpoint 的 pending_approval 尚未落盘
        with mock.patch.object(routes_sessions_module, "pending_approval", return_value=None):
            res = self.client.post(
                "/api/approval-mode", json={"session_id": session_id, "enabled": False}
            )
        release.set()
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(errors and isinstance(errors[0], Paused))
        payload = res.json()
        self.assertFalse(payload["ok"])
        self.assertIn("等待人工审批", payload["error"])
        self.assertTrue(session.approval_switch.enabled)
        self.assertTrue(storage.get_session(session_id)["approval_required"])

    def test_disable_before_approval_decision_executes_without_interrupt(self):
        class FakeTool:
            def invoke(self, args):
                return "ran"

        session_id, session = self._new_session(True)
        with mock.patch.object(routes_sessions_module, "pending_approval", return_value=None):
            res = self.client.post(
                "/api/approval-mode", json={"session_id": session_id, "enabled": False}
            ).json()
        self.assertTrue(res["ok"])
        self.assertFalse(res["approval_required"])
        state = {
            "messages": [
                AIMessage(
                    content="",
                    id="a-order",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"cmd": "echo hi"},
                            "id": "c-order",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        }
        token = set_approval_switch(session.approval_switch)
        try:
            with mock.patch.dict(graph.tools_by_name, {"bash": FakeTool()}), mock.patch.object(
                graph, "interrupt", side_effect=AssertionError("must not interrupt")
            ) as gate:
                out = graph.tool_node(state)
            self.assertFalse(gate.called)
            self.assertIn("ran", str(out["messages"][0].content))
        finally:
            reset_approval_switch(token)


class ToolWorkspaceBoundaryTests(FeatureTestBase):
    def setUp(self):
        super().setUp()
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        (self.ws / "inside.txt").write_text("needle inside\n", encoding="utf-8")
        (self.tmp / "secret.txt").write_text("needle secret\n", encoding="utf-8")
        self.token = set_workspace(str(self.ws))
        self.addCleanup(reset_workspace, self.token)

    def test_read_rejects_traversal_absolute_and_symlink_escape(self):
        read = tools_by_name["read"]
        self.assertIn("needle inside", read.invoke({"path": "inside.txt"}))
        traversal = read.invoke({"path": "../secret.txt"})
        self.assertIn("outside the workspace", traversal)
        absolute = read.invoke({"path": str(self.tmp / "secret.txt")})
        self.assertIn("outside the workspace", absolute)
        try:
            link = self.ws / "escape.txt"
            os.symlink(self.tmp / "secret.txt", link)
        except (OSError, NotImplementedError):
            return  # 当前系统无权创建符号链接
        escaped = read.invoke({"path": "escape.txt"})
        self.assertIn("outside the workspace", escaped)

    def test_symlink_resolution_outside_workspace_rejected(self):
        # 无符号链接创建权限的宿主(如未开开发者模式的 Windows)也能确定性验证链接逃逸分支
        real_resolve = Path.resolve

        def fake_resolve(self_path, *args, **kwargs):
            if self_path.name == "escape-link.txt":
                return (self.tmp / "secret.txt").resolve()
            return real_resolve(self_path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", fake_resolve):
            result = tools_by_name["read"].invoke({"path": "escape-link.txt"})
        self.assertIn("outside the workspace", result)

    def test_grep_and_glob_stay_inside_workspace(self):
        grep = tools_by_name["grep"]
        glob = tools_by_name["glob"]
        self.assertIn("inside.txt", grep.invoke({"pattern": "needle", "path": "."}))
        self.assertIn("outside the workspace", grep.invoke({"pattern": "needle", "path": ".."}))
        self.assertIn(
            "outside the workspace",
            grep.invoke({"pattern": "needle", "path": str(self.tmp)}),
        )
        self.assertIn("inside.txt", glob.invoke({"pattern": "*.txt", "path": "."}))
        self.assertIn("outside the workspace", glob.invoke({"pattern": "*.txt", "path": ".."}))
        self.assertIn("must stay inside", glob.invoke({"pattern": "../*.txt", "path": "."}))
        try:
            link = self.ws / "escape.txt"
            os.symlink(self.tmp / "secret.txt", link)
        except (OSError, NotImplementedError):
            return
        # 符号链接本身也不能把工作区外内容带进 grep/glob 结果
        self.assertNotIn("secret", grep.invoke({"pattern": "needle", "path": "."}))
        self.assertNotIn("escape.txt", glob.invoke({"pattern": "*.txt", "path": "."}))

    def test_evolution_bash_rejects_redirection_to_protected_like_path(self):
        error = safety.check_evolution_bash_command(
            "echo x > nanocode_core/safety.py"
        )
        self.assertIsNotNone(error)
        self.assertIn("redirection", error or "")


class SkillsDirTests(FeatureTestBase):
    def test_skills_placeholder_gitignore_and_no_auto_mkdir(self):
        root = Path(__file__).resolve().parent.parent
        self.assertTrue((root / "data" / "skills" / ".gitkeep").exists())
        ignore = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("!data/skills/", ignore)
        self.assertIn("!data/skills/.gitkeep", ignore)
        missing_project = self.tmp / "missing_project_skills"
        missing_ws = self.tmp / "missing_ws"
        missing_ws.mkdir()
        self.assertEqual(
            skills.discover_skills(str(missing_ws), str(missing_project)), []
        )
        self.assertFalse(missing_project.exists())  # 服务/发现逻辑不创建空目录


# ---------------------------------------------------------------- 7. Fork
class ForkTests(FeatureTestBase):
    def test_fork_copies_prefix_and_evolves_independently(self):
        parent = f"test-fork-{uuid.uuid4().hex[:8]}"
        child = None
        try:
            storage.touch_session(parent, message="Original task")
            storage.set_workspace(parent, str(self.tmp))
            graph.agent.update_state(
                config_for(parent),
                {
                    "messages": [
                        HumanMessage(content="q1", id="m1"),
                        AIMessage(content="a1", id="m2"),
                        HumanMessage(content="q2", id="m3"),
                        AIMessage(content="a2", id="m4"),
                    ],
                    "llm_calls": 0,
                    "verify": None,
                    "summary": "SUMMARY_WITH_AFTER_BRANCH_SECRET",
                },
                as_node="llm_call",
            )
            res = self.client.post(
                f"/api/sessions/{parent}/fork", json={"message_id": "m2"}
            ).json()
            self.assertTrue(res["ok"], res)
            child = res["session_id"]
            meta = storage.get_session(child)
            self.assertIsNotNone(meta)
            self.assertTrue(meta["title"].endswith(" (分支)"))
            self.assertEqual(meta["parent_session_id"], parent)
            self.assertEqual(meta["fork_from_message_id"], "m2")

            from nanocode_core.api.snapshot import load_messages, state_values

            self.assertEqual([m.id for m in load_messages(child)], ["m1", "m2"])
            # 分支点是 m2:父会话完整 summary 无法可靠切分,保守清空,避免泄漏分支点后内容
            self.assertEqual(state_values(child).get("summary"), "")
            self.assertEqual(
                state_values(parent).get("summary"), "SUMMARY_WITH_AFTER_BRANCH_SECRET"
            )
            self.assertEqual(
                [m.id for m in load_messages(parent)], ["m1", "m2", "m3", "m4"]
            )
            # fork 后两边独立演进
            graph.agent.update_state(
                config_for(child),
                {"messages": [HumanMessage(content="branch", id="m5")]},
                as_node="llm_call",
            )
            self.assertEqual(
                [m.id for m in load_messages(child)], ["m1", "m2", "m5"]
            )
            self.assertEqual(
                [m.id for m in load_messages(parent)], ["m1", "m2", "m3", "m4"]
            )

            bad = self.client.post(
                f"/api/sessions/{parent}/fork", json={"message_id": "nope"}
            ).json()
            self.assertFalse(bad["ok"])
            self.assertIn("找不到指定消息", bad["error"])
        finally:
            if child:
                storage.delete_session(child)
            storage.delete_session(parent)


if __name__ == "__main__":
    unittest.main()
