"""Token 优化回归测试:工具输出外部化、微压缩/完整压缩、Prompt 前缀缓存、用量/预算监控。

运行:uv run python -m unittest discover -s tests -v
临时工作区与 scratch 都位于项目 data/ 内并在结束时清理。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from langchain.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage
from langchain_core.messages import AIMessageChunk

from nanocode_core import config, settings
from nanocode_core.agent import compact, graph, history, llm, offload, usage
from nanocode_core.agent.tools import tools_by_name
from nanocode_core.api.runtime import config_for
from nanocode_core.common import scratch
from nanocode_core.common.runtime import (
    ApprovalSwitch,
    reset_approval_switch,
    reset_session_id,
    reset_workspace,
    set_approval_switch,
    set_session_id,
    set_workspace,
)
from nanocode_core.common.text import estimate_message_tokens

TMP_ROOT = Path(config.DATA_DIR, "_test_token_tmp")


class TokenTestBase(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="token-", dir=TMP_ROOT))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        token = set_workspace(str(self.ws))
        self.addCleanup(reset_workspace, token)
        self.sessions: list[str] = []
        # 用量持久化的专门用例在 tests/test_usage.py(内存 SQLite 隔离);
        # 本文件只验证优化行为,避免 fake 模型调用写入真实 data/nanocode.db
        patcher = mock.patch.object(usage, "record_response_usage", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for session_id in self.sessions:
            scratch.cleanup_session(session_id)
        try:
            scratch.scratch_root().rmdir()
        except OSError:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        try:
            TMP_ROOT.rmdir()
        except OSError:
            pass

    def new_session(self) -> str:
        session_id = f"test-token-{uuid.uuid4().hex[:8]}"
        self.sessions.append(session_id)
        return session_id

    def bind_session(self, session_id: str):
        token = set_session_id(session_id)
        self.addCleanup(reset_session_id, token)
        return token


class OffloadTests(TokenTestBase):
    def test_bash_large_output_offloaded_to_project_scratch_and_readable(self):
        session_id = self.new_session()
        switch_token = set_approval_switch(ApprovalSwitch(False))
        self.addCleanup(reset_approval_switch, switch_token)
        state = {
            "messages": [
                AIMessage(
                    content="",
                    id="a1",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"cmd": "python -c \"print('x' * 10000)\""},
                            "id": "call-big",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        }
        out = graph.tool_node(state, config_for(session_id))
        content = str(out["messages"][0].content)
        self.assertIn("[Output offloaded:", content)
        self.assertIn("10000 chars", content)
        self.assertIn("call-big", content)
        self.assertIn(f"data/scratch/{session_id}/call-big.txt", content)
        self.assertLess(len(content), 3000)
        self.assertNotIn("x" * 6000, content)

        parsed = offload.parse_offload_stub(content)
        self.assertIsNotNone(parsed)
        scratch_file = Path(config.PROJECT_ROOT) / parsed["path"]
        self.assertTrue(scratch_file.is_file())
        self.assertIn("x" * 10000, scratch_file.read_text(encoding="utf-8"))
        # 外部化文件在项目目录内,不在用户主目录
        self.assertTrue(
            str(scratch_file.resolve()).startswith(str(Path(config.PROJECT_ROOT).resolve()))
        )

        # 模型可用现有 read 工具按路径恢复完整输出(即使选定工作区不是项目根)
        restored = tools_by_name["read"].invoke({"path": parsed["path"]})
        self.assertIn("x" * 10000, restored)
        self.assertNotIn("error:", restored[:20])

    def test_bash_summary_keeps_tail_and_error_lines(self):
        session_id = self.new_session()
        text = "\n".join(f"line {i} padded output" for i in range(600))
        text += "\nERROR boom happened here\n"
        self.assertGreater(len(text), settings.TOOL_OUTPUT_OFFLOAD_CHARS)
        stub = offload.maybe_offload(
            "bash", text, session_id=session_id, tool_call_id="call-bash"
        )
        self.assertIn("[Output offloaded:", stub)
        self.assertIn("ERROR boom happened here", stub)
        self.assertIn("line 599 padded output", stub)
        self.assertNotIn("line 300 padded output", stub)
        parsed = offload.parse_offload_stub(stub)
        full = (Path(config.PROJECT_ROOT) / parsed["path"]).read_text(encoding="utf-8")
        self.assertIn("line 300 padded output", full)

    def test_grep_and_glob_summaries_keep_limited_path_list(self):
        session_id = self.new_session()
        grep_text = "\n".join(f"src/file{i}.py:{i}: match needle" for i in range(400))
        grep_stub = offload.maybe_offload(
            "grep", grep_text, session_id=session_id, tool_call_id="call-grep"
        )
        self.assertIn("src/file0.py", grep_stub)
        self.assertIn("unique=400 matches=400", grep_stub)
        self.assertNotIn("src/file399.py", grep_stub)
        self.assertIn("more precise pattern", grep_stub)
        grep_full = Path(
            config.PROJECT_ROOT
        ) / offload.parse_offload_stub(grep_stub)["path"]
        self.assertIn(
            "src/file399.py:399: match needle", grep_full.read_text(encoding="utf-8")
        )

        glob_text = "\n".join(f"dir/file{i}.py" for i in range(400))
        glob_stub = offload.maybe_offload(
            "glob", glob_text, session_id=session_id, tool_call_id="call-glob"
        )
        self.assertIn("dir/file0.py", glob_stub)
        self.assertIn("total=400", glob_stub)
        self.assertNotIn("dir/file399.py", glob_stub)
        self.assertIn("more precise pattern", glob_stub)

    def test_read_large_file_default_range_and_bounds(self):
        large = self.ws / "large.txt"
        large.write_text(
            "\n".join(f"content-{i}" for i in range(1, 1001)), encoding="utf-8"
        )
        head = tools_by_name["read"].invoke({"path": "large.txt"})
        self.assertIn("1: content-1", head)
        self.assertNotIn("401: content-401", head)
        self.assertIn("total 1000 lines", head)
        self.assertIn("next offset=401", head)
        page = tools_by_name["read"].invoke(
            {"path": "large.txt", "offset": 401, "limit": 10}
        )
        self.assertIn("401: content-401", page)
        self.assertIn("410: content-410", page)
        self.assertNotIn("411: content-411", page)

    def test_offload_failure_degrades_with_readable_error(self):
        with mock.patch.object(
            scratch, "write_scratch", side_effect=OSError("disk full")
        ):
            stub = offload.maybe_offload(
                "bash", "y" * 9000, session_id="s", tool_call_id="c"
            )
        self.assertIn("[Output offload failed: OSError: disk full]", stub)
        self.assertLess(len(stub), 6000)


class MicrocompactAndCompactionTests(TokenTestBase):
    def _turn_messages(self, turns: int, tool_chars: int = 3000) -> list:
        messages = []
        for i in range(turns):
            messages.append(HumanMessage(content=f"user {i}", id=f"u{i}"))
            messages.append(
                AIMessage(
                    content="",
                    id=f"a{i}",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"cmd": f"echo {i}"},
                            "id": f"call{i}",
                            "type": "tool_call",
                        }
                    ],
                )
            )
            messages.append(
                ToolMessage(
                    content=f"result-{i} " + "Z" * tool_chars,
                    tool_call_id=f"call{i}",
                    name="bash",
                    id=f"t{i}",
                )
            )
            messages.append(AIMessage(content=f"done {i}", id=f"d{i}"))
        return messages

    def test_microcompact_keeps_recent_results_and_externalizes_old(self):
        session_id = self.new_session()
        messages = self._turn_messages(8, tool_chars=5000)
        compacted, changed = history.microcompact_messages(
            messages, session_id, keep_tool_results=6, persist=True
        )
        self.assertEqual(len(compacted), len(messages))
        stubs = [m for m in compacted if isinstance(m, ToolMessage) and str(m.content).startswith("[Tool result compacted:")]
        self.assertEqual(len(stubs), 2)  # 8 条结果保留最近 6 条,前 2 条 stubbed
        self.assertEqual(len(changed), 2)
        for index in range(2):
            stub = compacted[index * 4 + 2]
            self.assertIsInstance(stub, ToolMessage)
            parsed = offload.parse_compact_stub(str(stub.content))
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["tool"], "bash")
            self.assertEqual(parsed["call_id"], f"call{index}")
            self.assertEqual(parsed["chars"], len(f"result-{index} ") + 5000)
            self.assertIn(f"data/scratch/{session_id}/call{index}.txt", parsed["path"])
            full = Path(config.PROJECT_ROOT) / parsed["path"]
            self.assertIn("Z" * 5000, full.read_text(encoding="utf-8"))
            self.assertEqual(stub.tool_call_id, f"call{index}")
            self.assertEqual(stub.id, f"t{index}")
        # 最近 6 条工具结果保持完整
        for idx in range(2, 8):
            tool_msg = compacted[idx * 4 + 2]
            self.assertIn("Z" * 5000, str(tool_msg.content))
        # 工具调用/结果配对与角色顺序未被破坏
        repaired = history.ensure_tool_results(compacted)
        self.assertEqual(len(repaired), len(compacted))
        self.assertTrue(all(isinstance(m, (HumanMessage, AIMessage, ToolMessage)) for m in repaired))

    def test_session_delete_cleans_scratch_directory(self):
        from nanocode_core import storage

        session_id = self.new_session()
        path, _ = scratch.write_scratch(session_id, "call-x.txt", "payload")
        self.assertTrue((Path(config.PROJECT_ROOT) / path).is_file())
        storage.touch_session(session_id, message="temp")
        storage.delete_session(session_id)
        self.assertFalse(scratch.session_dir(session_id).exists())

    def test_microcompact_skips_replacement_if_offload_fails(self):
        session_id = self.new_session()
        messages = self._turn_messages(8, tool_chars=5000)
        with mock.patch.object(scratch, "write_scratch", side_effect=OSError("disk full")):
            compacted, changed = history.microcompact_messages(
                messages, session_id, keep_tool_results=6, persist=True
            )
        self.assertEqual(changed, [])
        self.assertIn("Z" * 5000, str(compacted[2].content))

    def test_split_history_keeps_recent_complete_turns(self):
        messages = []
        for i in range(4):
            messages.append(HumanMessage(content=f"u{i}", id=f"u{i}"))
            messages.append(AIMessage(content=f"a{i}", id=f"a{i}"))
        with mock.patch.object(history, "KEEP_RECENT_MESSAGES", 2), mock.patch.object(
            history, "KEEP_RECENT_TOKENS", 0
        ), mock.patch.object(history, "KEEP_RECENT_TURNS", 2):
            old, kept = history.split_history(messages)
        self.assertEqual(kept[0].id, "u2")
        self.assertEqual([m.id for m in kept], ["u2", "a2", "u3", "a3"])
        self.assertEqual([m.id for m in old], ["u0", "a0", "u1", "a1"])

    def test_needs_compaction_threshold_uses_ratio_and_input_budget(self):
        state = {"messages": [HumanMessage(content="x")]}
        with mock.patch.object(
            compact, "split_history", return_value=([HumanMessage(content="old")], [state["messages"][0]])
        ), mock.patch.object(compact, "CONTEXT_WINDOW", 1000), mock.patch.object(
            compact, "AUTO_COMPACT_RATIO", 0.75
        ), mock.patch.object(compact, "MAX_INPUT_TOKENS", 900):
            with mock.patch.object(compact, "context_usage", return_value={"tokens": 749}):
                self.assertFalse(compact.needs_compaction(state))
            with mock.patch.object(compact, "context_usage", return_value={"tokens": 750}):
                self.assertTrue(compact.needs_compaction(state))
            # 可配置的单轮最大输入预算低于窗口阈值时提前触发
            with mock.patch.object(compact, "MAX_INPUT_TOKENS", 600):
                with mock.patch.object(compact, "context_usage", return_value={"tokens": 600}):
                    self.assertTrue(compact.needs_compaction(state))

    def test_compact_node_microcompacts_and_preserves_paths_and_turns(self):
        session_id = self.new_session()
        messages = self._turn_messages(8, tool_chars=3000)
        captured: dict = {}

        def fake_summarize(to_summarize, existing_summary, focus):
            captured["messages"] = list(to_summarize)
            captured["existing"] = existing_summary
            captured["focus"] = focus
            return "## SESSION INTENT\nkeep working\n\n## FILES & ARTIFACTS\nrefer data/scratch"

        with mock.patch.object(history, "KEEP_RECENT_TURNS", 2), mock.patch.object(
            compact, "KEEP_RECENT_MESSAGES", 2
        ), mock.patch.object(compact, "KEEP_RECENT_TOKENS", 0), mock.patch.object(
            history, "MICROCOMPACT_KEEP_TOOL_RESULTS", 2
        ), mock.patch.object(compact, "summarize", fake_summarize):
            out = compact.compact_node(
                {"messages": messages, "summary": "", "compaction": None},
                config_for(session_id),
            )
        self.assertIn("SESSION INTENT", out["summary"])
        self.assertEqual(out["compact_request"], None)
        self.assertTrue(isinstance(out["messages"][0], RemoveMessage))
        kept = out["messages"][1:]
        self.assertEqual(kept[0].id, "u6")  # 最近 2 个完整 turn
        self.assertEqual(len(kept), 8)
        self.assertIn("Z" * 3000, str(kept[-2].content))  # 最近工具结果完整
        # 被摘要区间里旧的大工具结果已是一行 stub,且保留外部化路径
        stub_texts = [
            str(m.content)
            for m in captured["messages"]
            if isinstance(m, ToolMessage) and str(m.content).startswith("[Tool result compacted:")
        ]
        self.assertTrue(stub_texts)
        self.assertIn(f"data/scratch/{session_id}/", stub_texts[0])
        self.assertNotIn("Z" * 3000, "".join(str(m.content) for m in captured["messages"]))
        self.assertIn("externalized tool-output reference", compact.SUMMARY_PROMPT)
        rendered = compact.render_for_summary([ToolMessage(content="[Output offloaded: 1 lines, 9999 chars, tool=bash, call_id=c -> data/scratch/s/c.txt]", tool_call_id="c")])
        self.assertIn("data/scratch/s/c.txt", rendered)
        self.assertEqual(out["compaction"]["kept"], len(kept))
        self.assertFalse(out["compaction"]["skipped"])


class PromptCacheAndUsageTests(TokenTestBase):
    def test_system_prefix_stable_and_summary_outside_stable_prefix(self):
        prompts: list[list] = []

        class FakeStream:
            def stream(self, prompt):
                prompts.append(list(prompt))
                yield AIMessageChunk(content="ok", id=f"resp-{len(prompts)}")

        state1 = {
            "messages": [HumanMessage(content="hi", id="u1")],
            "summary": "SUMMARY_ONE",
        }
        state2 = {
            "messages": [HumanMessage(content="hi", id="u1"), HumanMessage(content="again", id="u2")],
            "summary": "SUMMARY_TWO",
        }
        with mock.patch.object(llm, "model_for_effort", lambda effort: FakeStream()):
            llm.llm_call(state1)
            llm.llm_call(state2)
        self.assertEqual(len(prompts), 2)
        first_system_1 = prompts[0][0]
        first_system_2 = prompts[1][0]
        self.assertIsInstance(first_system_1, SystemMessage)
        self.assertEqual(first_system_1.content, first_system_2.content)
        self.assertNotIn("SUMMARY_ONE", first_system_1.content)
        self.assertNotIn("SUMMARY_TWO", first_system_2.content)
        # 动态摘要作为前缀后的独立 SystemMessage 存在
        self.assertTrue(
            any(
                isinstance(m, SystemMessage) and "SUMMARY_ONE" in str(m.content)
                for m in prompts[0][1:]
            )
        )
        self.assertTrue(
            any(
                isinstance(m, SystemMessage) and "SUMMARY_TWO" in str(m.content)
                for m in prompts[1][1:]
            )
        )
        # 工具定义顺序稳定
        names1 = [t.name for t in llm.active_tools()]
        names2 = [t.name for t in llm.active_tools()]
        self.assertEqual(names1, names2)

    def test_llm_call_microcompacts_old_tool_results_and_persists_stubs(self):
        session_id = self.new_session()
        self.bind_session(session_id)
        messages = []
        for i in range(8):
            messages.append(
                AIMessage(
                    content="",
                    id=f"a{i}",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"cmd": f"echo {i}"},
                            "id": f"call{i}",
                            "type": "tool_call",
                        }
                    ],
                )
            )
            messages.append(
                ToolMessage(
                    content=f"res-{i} " + "W" * 5000,
                    tool_call_id=f"call{i}",
                    name="bash",
                    id=f"t{i}",
                )
            )
        prompts: list[list] = []

        class FakeStream:
            def stream(self, prompt):
                prompts.append(list(prompt))
                yield AIMessageChunk(content="ok", id="resp-micro")

        with mock.patch.object(llm, "model_for_effort", lambda effort: FakeStream()):
            out = llm.llm_call({"messages": messages})
        prompt_text = "".join(str(getattr(m, "content", "")) for m in prompts[0])
        self.assertIn("[Tool result compacted:", prompt_text)
        # 旧的第 0/1 条大型结果不再以原文进入 prompt;最近 6 条仍完整保留
        self.assertNotIn("res-0 " + "W" * 5000, prompt_text)
        self.assertNotIn("res-1 " + "W" * 5000, prompt_text)
        self.assertIn("res-7 " + "W" * 5000, prompt_text)
        changed = [m for m in out["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual(len(changed), 2)  # 8 条工具结果保留最近 6 条,前 2 条一行化
        self.assertEqual([m.id for m in changed], ["t0", "t1"])
        for msg in changed:
            parsed = offload.parse_compact_stub(str(msg.content))
            self.assertIsNotNone(parsed)
            self.assertIn("W" * 5000, (Path(config.PROJECT_ROOT) / parsed["path"]).read_text(encoding="utf-8"))
        self.assertTrue(any(isinstance(m, AIMessage) for m in out["messages"]))

    def test_llm_call_logs_usage_and_cache_hit(self):
        class FakeStream:
            def stream(self, prompt):
                yield AIMessageChunk(
                    content="ok",
                    id="resp-usage",
                    usage_metadata={
                        "input_tokens": 100,
                        "output_tokens": 5,
                        "total_tokens": 105,
                        "input_token_details": {"cache_read": 40},
                    },
                )

        state = {"messages": [HumanMessage(content="hi", id="u1")]}
        with mock.patch.object(llm, "model_for_effort", lambda effort: FakeStream()):
            with self.assertLogs("nanocode_core.agent.llm", level="INFO") as logs:
                out = llm.llm_call(state)
        joined = "\n".join(logs.output)
        self.assertIn("input=100", joined)
        self.assertIn("output=5", joined)
        self.assertIn("cache_read=40", joined)
        self.assertIn("cache_hit=40.0%", joined)
        response = [m for m in out["messages"] if isinstance(m, AIMessage)][-1]
        self.assertEqual(response.usage_metadata["input_tokens"], 100)

    def test_extract_usage_and_context_usage_cache_fields(self):
        parsed = usage.extract_usage(
            {"input_tokens": 200, "output_tokens": 10, "input_token_details": {"cache_read": 150}},
            None,
        )
        self.assertEqual(parsed["cache_read"], 150)
        self.assertEqual(parsed["cache_hit_rate"], 75.0)
        parsed_ds = usage.extract_usage(
            None,
            {"token_usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 80}},
        )
        self.assertEqual(parsed_ds["input_tokens"], 100)
        self.assertEqual(parsed_ds["output_tokens"], 20)
        self.assertEqual(parsed_ds["cache_read"], 80)
        self.assertEqual(parsed_ds["cache_hit_rate"], 80.0)

        anchor = AIMessage(
            content="answer",
            id="a1",
            usage_metadata={
                "input_tokens": 1000,
                "output_tokens": 50,
                "total_tokens": 1050,
                "input_token_details": {"cache_read": 600, "cache_creation": 100},
            },
        )
        ctx = usage.context_usage([HumanMessage(content="q"), anchor], "summary")
        self.assertTrue(ctx["exact"])
        self.assertEqual(ctx["cache_read"], 600)
        self.assertEqual(ctx["cache_creation"], 100)
        self.assertEqual(ctx["cache_hit_rate"], 60.0)
        self.assertEqual(ctx["auto_compact_percent"], 75.0)
        self.assertEqual(ctx["soft_compact_percent"], 65.0)
        self.assertIn("max_input_tokens", ctx)

    def test_typical_multi_tool_task_reduces_estimated_tokens(self):
        session_id = self.new_session()
        raw_contents = [f"result-{i} " + "Q" * 5000 for i in range(8)]
        raw_messages = []
        for i, content in enumerate(raw_contents):
            raw_messages.append(
                AIMessage(
                    content="",
                    id=f"a{i}",
                    tool_calls=[
                        {"name": "bash", "args": {"cmd": f"echo {i}"}, "id": f"call{i}", "type": "tool_call"}
                    ],
                )
            )
            raw_messages.append(ToolMessage(content=content, tool_call_id=f"call{i}", name="bash", id=f"t{i}"))
        before_tokens = sum(estimate_message_tokens(m) for m in raw_messages)
        offloaded = []
        for i, content in enumerate(raw_contents):
            stub = offload.maybe_offload(
                "bash", content, session_id=session_id, tool_call_id=f"call{i}"
            )
            offloaded.append(
                AIMessage(
                    content="",
                    id=f"a{i}",
                    tool_calls=[
                        {"name": "bash", "args": {"cmd": f"echo {i}"}, "id": f"call{i}", "type": "tool_call"}
                    ],
                )
            )
            offloaded.append(ToolMessage(content=stub, tool_call_id=f"call{i}", name="bash", id=f"t{i}"))
        micro, _ = history.microcompact_messages(offloaded, session_id, keep_tool_results=6, persist=True)
        after_tokens = sum(estimate_message_tokens(m) for m in micro)
        self.assertLess(after_tokens, before_tokens / 5)
        # 信息未永久丢失:每个 call 的完整输出都能从 stub 指向的 scratch 文件回读
        for i, content in enumerate(raw_contents):
            tool_msg = [m for m in micro if isinstance(m, ToolMessage) and m.tool_call_id == f"call{i}"][0]
            parsed = offload.parse_offload_stub(str(tool_msg.content)) or offload.parse_compact_stub(str(tool_msg.content))
            self.assertIsNotNone(parsed, tool_msg.content)
            self.assertIn(content, (Path(config.PROJECT_ROOT) / parsed["path"]).read_text(encoding="utf-8"))


class QualityGateAndSubagentTokenTests(TokenTestBase):
    def test_quality_gate_failure_log_externalized_and_summary_compact(self):
        from nanocode_core.agent import quality_gate

        session_id = self.new_session()
        self.bind_session(session_id)
        script = (
            "import sys\n"
            "for i in range(200): print(f'line {i}')\n"
            "print('FAILED important_case')\n"
            "print('ERROR detail boom')\n"
            "sys.exit(1)\n"
        )
        (self.ws / "verify.toml").write_text(
            "timeout = 10\n"
            f"commands = [{{ argv = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}], "
            "label = 'big-fail' }]\n",
            encoding="utf-8",
        )
        result = quality_gate.run_quality_gate(self.ws, source="tool", emit=False)
        self.assertFalse(result["ok"])
        command = result["commands"][0]
        self.assertTrue(command["log_path"].startswith(f"data/scratch/{session_id}/"))
        full = (Path(config.PROJECT_ROOT) / command["log_path"]).read_text(encoding="utf-8")
        self.assertEqual(full.count("\n"), 202)
        self.assertIn("line 150", full)
        self.assertLessEqual(len(result["summary"]), settings.VERIFY_SUMMARY_MAX_CHARS)
        self.assertIn("FAILED important_case", result["summary"])
        self.assertIn("full log: data/scratch/", result["summary"])
        self.assertNotIn("line 150", result["summary"])

    def test_subagent_result_hard_capped_and_full_output_offloaded(self):
        session_id = self.new_session()
        self.bind_session(session_id)
        long_text = "A" * 6000 + "SUBAGENT_END_MARKER"

        class Bound:
            def invoke(self, messages):
                return AIMessage(content=long_text, id="m-final")

        class Chat:
            def bind_tools(self, tool_list):
                return Bound()

        with mock.patch.object(llm, "chat_model", lambda: Chat()):
            result = tools_by_name["subagent"].invoke({"task": "summarize", "mode": "readonly"})
        self.assertLessEqual(len(result), settings.SUBAGENT_RESULT_MAX_CHARS)
        self.assertIn("[Subagent output truncated:", result)
        marker = "data/scratch/"
        start = result.index(marker)
        path_text = result[start:].split(";", 1)[0].strip().rstrip("]")
        full = (Path(config.PROJECT_ROOT) / path_text).read_text(encoding="utf-8")
        self.assertIn("SUBAGENT_END_MARKER", full)
        self.assertIn("A" * 6000, full)


if __name__ == "__main__":
    unittest.main()
