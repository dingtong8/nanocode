"""Token 用量持久化、定价与统计接口测试。

所有数据库用例使用内存 SQLite(替换 storage_db._conn),不会写入或污染
项目 data/nanocode.db;不依赖外网或真实模型。
"""

import json
import os
import sqlite3
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from langchain.messages import AIMessage, HumanMessage
from langchain_core.messages import AIMessageChunk

from nanocode_core import pricing, settings
from nanocode_core.agent import compact, llm, usage
from nanocode_core.agent.tools import tools_by_name
from nanocode_core.api import routes_chat
from nanocode_core.api.app import app
from nanocode_core.common.runtime import reset_session_id, set_session_id
from nanocode_core.storage import db as storage_db

TOKEN_USAGE_DDL = """
CREATE TABLE token_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'complete',
    call_type TEXT NOT NULL DEFAULT 'other'
)
"""


class BrokenConn:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, *args, **kwargs):
        raise RuntimeError("db unavailable")


class UsageDbTestBase(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(TOKEN_USAGE_DDL)
        self.conn.commit()
        self.addCleanup(self.conn.close)
        patcher = mock.patch.object(storage_db, "_conn", self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def insert_row(
        self,
        created_at: str,
        *,
        model: str = "deepseek-flash",
        prompt: int = 0,
        completion: int = 0,
        hit: int = 0,
        miss: int = 0,
        reasoning: int = 0,
        cost: float = 0.0,
        session_id: str = "sess-1",
        status: str = "complete",
        call_type: str = "chat",
    ) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO token_usage (session_id, created_at, model, prompt_tokens, "
                "completion_tokens, cache_hit_tokens, cache_miss_tokens, reasoning_tokens, "
                "cost, status, call_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    created_at,
                    model,
                    prompt,
                    completion,
                    hit,
                    miss,
                    reasoning,
                    cost,
                    status,
                    call_type,
                ),
            )
            return int(cursor.lastrowid)

    def rows(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM token_usage ORDER BY id").fetchall()


class PricingRuleTests(unittest.TestCase):
    """价格表、高峰/空闲判定与费用公式(固定时间戳)。"""

    def test_peak_boundaries_beijing_weekday(self):
        cases = [
            ("2026-03-04T08:59:59+08:00", False),
            ("2026-03-04T09:00:00+08:00", True),
            ("2026-03-04T11:59:59+08:00", True),
            ("2026-03-04T12:00:00+08:00", False),
            ("2026-03-04T13:59:59+08:00", False),
            ("2026-03-04T14:00:00+08:00", True),
            ("2026-03-04T17:59:59+08:00", True),
            ("2026-03-04T18:00:00+08:00", False),
            # 不带时区按北京时间处理
            ("2026-03-04T10:00:00", True),
            # UTC 02:00 == 北京时间 10:00
            ("2026-03-04T02:00:00Z", True),
            ("2026-03-04T00:30:00Z", False),
            # 周末全天空闲(周六/周日)
            ("2026-03-07T10:00:00+08:00", False),
            ("2026-03-08T15:00:00+08:00", False),
            # 法定节假日按空闲(2026-10-01 周四 / 2026-02-18 周三春节)
            ("2026-10-01T10:00:00+08:00", False),
            ("2026-02-18T15:00:00+08:00", False),
        ]
        for stamp, expected in cases:
            with self.subTest(stamp=stamp):
                self.assertEqual(pricing.is_peak(stamp), expected)

    def test_cost_matches_pricing_table_peak_and_off_peak(self):
        # deepseek-flash: 命中 80万,未命中 20万,输出 5万
        off_stamp = "2026-03-04T08:00:00+08:00"
        peak_stamp = "2026-03-04T10:30:00+08:00"
        self.assertAlmostEqual(
            pricing.calculate_cost(
                "deepseek-flash", off_stamp, 1_000_000, 50_000, 800_000, 200_000
            ),
            (800_000 * 0.02 + 200_000 * 1.0 + 50_000 * 4.0) / 1_000_000,
            places=12,
        )
        self.assertAlmostEqual(
            pricing.calculate_cost(
                "deepseek-flash", peak_stamp, 1_000_000, 50_000, 800_000, 200_000
            ),
            0.832,
            places=12,
        )
        # deepseek-v4-pro: 命中 60万,未命中 40万,输出 10万
        self.assertAlmostEqual(
            pricing.calculate_cost(
                "deepseek-v4-pro", off_stamp, 1_000_000, 100_000, 600_000, 400_000
            ),
            3.24,
            places=12,
        )
        self.assertAlmostEqual(
            pricing.calculate_cost(
                "deepseek-v4-pro", peak_stamp, 1_000_000, 100_000, 600_000, 400_000
            ),
            6.48,
            places=12,
        )

    def test_cost_derives_missing_cache_miss_from_prompt_minus_hit(self):
        off_stamp = "2026-03-04T08:00:00+08:00"
        explicit = pricing.calculate_cost(
            "deepseek-flash", off_stamp, 100_000, 10_000, 60_000, 40_000
        )
        derived = pricing.calculate_cost(
            "deepseek-flash", off_stamp, 100_000, 10_000, 60_000
        )
        self.assertAlmostEqual(explicit, derived, places=12)

    def test_unknown_model_falls_back_to_current_default_with_warning(self):
        stamp = "2026-03-04T08:00:00+08:00"
        args = (stamp, 1_000_000, 100_000, 600_000, 400_000)
        with mock.patch.object(settings, "MODEL", "deepseek-flash"):
            with self.assertLogs("nanocode_core.pricing", level="WARNING") as logs:
                unknown_cost = pricing.calculate_cost("mystery-model", *args)
            self.assertAlmostEqual(
                unknown_cost, pricing.calculate_cost("deepseek-flash", *args), places=12
            )
            self.assertIn("mystery-model", "\n".join(logs.output))
        with mock.patch.object(settings, "MODEL", "deepseek-v4-pro"):
            with self.assertLogs("nanocode_core.pricing", level="WARNING"):
                unknown_cost = pricing.calculate_cost("mystery-model", *args)
            self.assertAlmostEqual(
                unknown_cost, pricing.calculate_cost("deepseek-v4-pro", *args), places=12
            )

    def test_pricing_env_override_and_invalid_json_degrade(self):
        custom = {
            "my-model": {
                "off_peak": {"cache_hit": 0.1, "cache_miss": 1.5, "output": 3.0},
                "peak": {"cache_hit": 0.2, "cache_miss": 3.0, "output": 6.0},
            },
            "deepseek-flash": {"peak": {"cache_miss": 2.5}},
        }
        with mock.patch.dict(os.environ, {"NANOCODE_PRICING_JSON": json.dumps(custom)}):
            stamp = "2026-03-04T10:00:00+08:00"
            self.assertAlmostEqual(
                pricing.calculate_cost("my-model", stamp, 1_000_000, 0, 0, 1_000_000),
                3.0,
                places=12,
            )
            flash_peak = pricing.calculate_cost(
                "deepseek-flash", stamp, 100_000, 10_000, 50_000, 50_000
            )
            self.assertAlmostEqual(
                flash_peak, (50_000 * 0.04 + 50_000 * 2.5 + 10_000 * 8.0) / 1_000_000
            )
        with mock.patch.dict(os.environ, {"NANOCODE_PRICING_JSON": "{bad json"}):
            with self.assertLogs("nanocode_core.pricing", level="WARNING"):
                table = pricing.pricing_table()
            self.assertAlmostEqual(table["deepseek-flash"]["peak"]["cache_miss"], 2.0)

    def test_holidays_env_override(self):
        stamp = "2026-03-04T10:00:00+08:00"
        self.assertTrue(pricing.is_peak(stamp))
        with mock.patch.dict(os.environ, {"NANOCODE_PRICING_HOLIDAYS": "2026-03-04"}):
            self.assertFalse(pricing.is_peak(stamp))
            # 覆盖后不再包含内置国庆假期,周四 10:00 恢复为高峰
            self.assertTrue(pricing.is_peak("2026-10-01T10:00:00+08:00"))

    def test_current_pricing_snapshot(self):
        snap = pricing.current_pricing("deepseek-v4-pro", "2026-03-08T10:00:00+08:00")
        self.assertEqual(snap["model"], "deepseek-v4-pro")
        self.assertEqual(snap["currency"], "CNY")
        self.assertEqual(snap["unit"], "per_million_tokens")
        self.assertEqual(snap["period"], "off_peak")
        self.assertEqual(snap["rates"]["off_peak"], {"cache_hit": 0.15, "cache_miss": 4.5, "output": 13.5})
        self.assertEqual(snap["rates"]["peak"], {"cache_hit": 0.30, "cache_miss": 9.0, "output": 27.0})
        self.assertFalse(snap["fallback"])

    def test_reasoning_tokens_included_and_separate_shapes(self):
        # DeepSeek 实际原始响应:completion_tokens=120 已包含嵌套 reasoning_tokens=101
        actual = usage.extract_usage(
            None,
            {
                "token_usage": {
                    "prompt_tokens": 36,
                    "completion_tokens": 120,
                    "total_tokens": 156,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 36,
                    "completion_tokens_details": {"reasoning_tokens": 101},
                }
            },
        )
        self.assertEqual(actual["output_tokens"], 120)
        self.assertEqual(actual["reasoning_tokens"], 101)
        self.assertEqual(actual["cache_miss_tokens"], 36)

        # 顶层独立 reasoning_tokens(未包含在 completion_tokens 中):合并计入输出
        separate = usage.extract_usage(
            None,
            {
                "token_usage": {
                    "prompt_tokens": 50,
                    "completion_tokens": 20,
                    "reasoning_tokens": 30,
                }
            },
        )
        self.assertEqual(separate["output_tokens"], 50)
        self.assertEqual(separate["reasoning_tokens"], 30)

        # 嵌套字段但 completion_tokens 明显小于 reasoning_tokens(供应商只报正文):
        # 同样合并,避免漏记
        under = usage.extract_usage(
            None,
            {
                "token_usage": {
                    "prompt_tokens": 50,
                    "completion_tokens": 19,
                    "completion_tokens_details": {"reasoning_tokens": 101},
                }
            },
        )
        self.assertEqual(under["output_tokens"], 120)
        self.assertEqual(under["reasoning_tokens"], 101)

        # LangChain usage_metadata.output_token_details.reasoning 口径
        included_meta = usage.extract_usage(
            {
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "output_token_details": {"reasoning": 20},
            },
            None,
        )
        self.assertEqual(included_meta["output_tokens"], 50)
        self.assertEqual(included_meta["reasoning_tokens"], 20)
        separate_meta = usage.extract_usage(
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "output_token_details": {"reasoning": 30},
            },
            None,
        )
        self.assertEqual(separate_meta["output_tokens"], 50)
        self.assertEqual(separate_meta["reasoning_tokens"], 30)
        top_meta = usage.extract_usage(
            {"input_tokens": 100, "output_tokens": 20, "reasoning_tokens": 15}, None
        )
        self.assertEqual(top_meta["output_tokens"], 35)
        self.assertEqual(top_meta["reasoning_tokens"], 15)


class UsagePersistenceTests(UsageDbTestBase):
    def test_token_usage_table_and_indexes_created_in_db_module(self):
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(token_usage)")}
        self.assertEqual(
            columns,
            {
                "id",
                "session_id",
                "created_at",
                "model",
                "prompt_tokens",
                "completion_tokens",
                "cache_hit_tokens",
                "cache_miss_tokens",
                "reasoning_tokens",
                "cost",
                "status",
                "call_type",
            },
        )
        source = Path(storage_db.__file__).read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS token_usage", source)
        self.assertIn("idx_token_usage_created_at", source)
        self.assertIn("idx_token_usage_session_created", source)
        self.assertIn("ALTER TABLE token_usage ADD COLUMN status", source)
        self.assertIn("ALTER TABLE token_usage ADD COLUMN reasoning_tokens", source)
        self.assertIn("ALTER TABLE token_usage ADD COLUMN call_type", source)

    def test_record_response_usage_persists_deepseek_fields_and_cost(self):
        response = AIMessage(
            content="ok",
            id="r1",
            response_metadata={
                "token_usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 200,
                    "prompt_cache_hit_tokens": 600,
                    "prompt_cache_miss_tokens": 400,
                }
            },
        )
        stamp = "2026-03-04T08:00:00+08:00"
        with mock.patch.object(settings, "MODEL", "deepseek-flash"):
            row_id = usage.record_response_usage(
                response, session_id="sess-persist", model="deepseek-flash", created_at=stamp
            )
        self.assertIsNotNone(row_id)
        row = self.rows()[0]
        self.assertEqual(row["id"], row_id)
        self.assertEqual(row["session_id"], "sess-persist")
        self.assertEqual(row["model"], "deepseek-flash")
        self.assertEqual(row["call_type"], "other")
        self.assertEqual(row["reasoning_tokens"], 0)
        self.assertEqual(row["prompt_tokens"], 1000)
        self.assertEqual(row["completion_tokens"], 200)
        self.assertEqual(row["cache_hit_tokens"], 600)
        self.assertEqual(row["cache_miss_tokens"], 400)
        self.assertEqual(row["status"], "complete")
        self.assertTrue(row["created_at"].startswith("2026-03-04T08:00:00"))
        expected = (600 * 0.02 + 400 * 1.0 + 200 * 4.0) / 1_000_000
        self.assertAlmostEqual(row["cost"], expected, places=12)

    def test_missing_cache_fields_recorded_as_zero_without_blocking(self):
        response = AIMessage(
            content="ok",
            id="r2",
            usage_metadata={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
        )
        row_id = usage.record_response_usage(
            response, session_id="s", model="deepseek-flash", created_at="2026-03-04T08:00:00+08:00"
        )
        self.assertIsNotNone(row_id)
        row = self.rows()[0]
        self.assertEqual(row["prompt_tokens"], 100)
        self.assertEqual(row["completion_tokens"], 5)
        self.assertEqual(row["cache_hit_tokens"], 0)
        self.assertEqual(row["cache_miss_tokens"], 0)
        self.assertEqual(row["status"], "complete")

    def test_response_without_usage_is_marked_unknown_not_estimated(self):
        # 正文很长但 API 没有返回 usage:禁止按字符估算,必须标记 unknown 并记 0
        response = AIMessage(content="long body " * 5000, id="r-no-usage")
        with self.assertLogs("nanocode_core.agent.usage", level="WARNING"):
            row_id = usage.record_response_usage(
                response,
                session_id="s-unknown",
                model="deepseek-flash",
                created_at="2026-03-04T08:00:00+08:00",
            )
        self.assertIsNotNone(row_id)
        row = self.rows()[0]
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["prompt_tokens"], 0)
        self.assertEqual(row["completion_tokens"], 0)
        self.assertEqual(row["cache_hit_tokens"], 0)
        self.assertEqual(row["cache_miss_tokens"], 0)
        self.assertEqual(row["cost"], 0.0)

    def test_partial_cache_fields_keep_prompt_conservation(self):
        response = AIMessage(
            content="ok",
            id="r3",
            usage_metadata={
                "input_tokens": 100,
                "output_tokens": 5,
                "total_tokens": 105,
                "input_token_details": {"cache_read": 80},
            },
        )
        usage.record_response_usage(
            response, session_id="s", model="deepseek-flash", created_at="2026-03-04T08:00:00+08:00"
        )
        row = self.rows()[0]
        self.assertEqual(row["cache_hit_tokens"], 80)
        self.assertEqual(row["cache_miss_tokens"], 20)
        self.assertEqual(row["prompt_tokens"], row["cache_hit_tokens"] + row["cache_miss_tokens"])
        self.assertEqual(row["status"], "complete")

    def test_llm_call_persists_one_row_per_call_and_survives_missing_usage(self):
        class FakeStream:
            def __init__(self, chunk):
                self.chunk = chunk

            def stream(self, prompt):
                yield self.chunk

        use_chunk = AIMessageChunk(
            content="ok",
            id="r-llm",
            usage_metadata={
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "input_token_details": {"cache_read": 80},
            },
        )
        no_usage_chunk = AIMessageChunk(content="plain", id="r-plain")
        session_token = set_session_id("sess-llm")
        self.addCleanup(reset_session_id, session_token)
        with mock.patch.object(settings, "MODEL", "deepseek-flash"):
            with mock.patch.object(
                llm, "model_for_effort", lambda effort: FakeStream(use_chunk)
            ):
                out1 = llm.llm_call({"messages": [HumanMessage(content="hi", id="u1")]})
                out2 = llm.llm_call({"messages": [HumanMessage(content="again", id="u2")]})
            with mock.patch.object(
                llm, "model_for_effort", lambda effort: FakeStream(no_usage_chunk)
            ):
                out3 = llm.llm_call({"messages": [HumanMessage(content="third", id="u3")]})
        self.assertTrue(any(isinstance(m, AIMessage) for m in out1["messages"]))
        self.assertTrue(any(isinstance(m, AIMessage) for m in out2["messages"]))
        self.assertTrue(any(isinstance(m, AIMessage) for m in out3["messages"]))
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        for row in rows[:2]:
            self.assertEqual(row["session_id"], "sess-llm")
            self.assertEqual(row["model"], "deepseek-flash")
            self.assertEqual(row["prompt_tokens"], 100)
            self.assertEqual(row["completion_tokens"], 20)
            self.assertEqual(row["cache_hit_tokens"], 80)
            self.assertEqual(row["cache_miss_tokens"], 20)
            self.assertEqual(row["status"], "complete")
            self.assertEqual(row["call_type"], "chat")
            self.assertAlmostEqual(
                row["cost"],
                pricing.calculate_cost(
                    "deepseek-flash", row["created_at"], 100, 20, 80, 20
                ),
                places=12,
            )
        self.assertEqual(rows[2]["status"], "unknown")
        self.assertEqual(rows[2]["prompt_tokens"], 0)
        self.assertEqual(rows[2]["completion_tokens"], 0)
        self.assertEqual(rows[2]["cache_hit_tokens"], 0)
        self.assertEqual(rows[2]["cache_miss_tokens"], 0)
        self.assertEqual(rows[2]["cost"], 0.0)

    def test_persistence_failure_does_not_break_llm_call_or_queries(self):
        class FakeStream:
            def stream(self, prompt):
                yield AIMessageChunk(
                    content="ok",
                    id="r-fail",
                    usage_metadata={
                        "input_tokens": 10,
                        "output_tokens": 2,
                        "total_tokens": 12,
                    },
                )

        with mock.patch.object(storage_db, "_conn", BrokenConn()):
            with mock.patch.object(llm, "model_for_effort", lambda effort: FakeStream()):
                out = llm.llm_call({"messages": [HumanMessage(content="hi", id="u1")]})
            self.assertTrue(any(isinstance(m, AIMessage) for m in out["messages"]))
            self.assertIsNone(
                usage.record_usage(
                    session_id="s", model="deepseek-flash", prompt_tokens=1, completion_tokens=1
                )
            )
            self.assertEqual(usage.usage_stats("day")["buckets"], [])
            summary = usage.usage_summary()
            self.assertEqual(summary["total_tokens"], 0)
            self.assertEqual(summary["cache_hit_rate"], 0.0)
            self.assertEqual(usage.usage_recent(), [])

    def test_compact_summarize_and_completion_record_usage(self):
        class SummaryStream:
            def stream(self, prompt):
                yield AIMessageChunk(
                    content="summary text",
                    id="r-sum",
                    usage_metadata={
                        "input_tokens": 50,
                        "output_tokens": 10,
                        "total_tokens": 60,
                        "input_token_details": {"cache_read": 30},
                    },
                )

        session_token = set_session_id("sess-summary")
        self.addCleanup(reset_session_id, session_token)
        with mock.patch.object(compact, "summary_model", lambda: SummaryStream()):
            text = compact.summarize([HumanMessage(content="old", id="u1")], "", "")
        self.assertEqual(text, "summary text")
        row = self.rows()[0]
        self.assertEqual(row["session_id"], "sess-summary")
        self.assertEqual(row["prompt_tokens"], 50)
        self.assertEqual(row["completion_tokens"], 10)
        self.assertEqual(row["cache_hit_tokens"], 30)
        self.assertEqual(row["cache_miss_tokens"], 20)
        self.assertEqual(row["status"], "complete")
        self.assertEqual(row["call_type"], "compact")

        class CompletionModel:
            def invoke(self, messages):
                return AIMessage(
                    content="hello there",
                    usage_metadata={
                        "input_tokens": 40,
                        "output_tokens": 6,
                        "total_tokens": 46,
                    },
                )

        with mock.patch.object(routes_chat.llm, "completion_model", lambda: CompletionModel()):
            res = self.client.post(
                "/api/completion", json={"input": "hello", "session_id": "sess-completion"}
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["completion"], " there")
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["session_id"], "sess-completion")
        self.assertEqual(rows[1]["prompt_tokens"], 40)
        self.assertEqual(rows[1]["completion_tokens"], 6)
        self.assertEqual(rows[1]["status"], "complete")
        self.assertEqual(rows[1]["call_type"], "input_completion")

    def test_reasoning_tokens_persisted_and_charged_as_output(self):
        deepseek_like = AIMessage(
            content="answer",
            id="r-reason",
            response_metadata={
                "token_usage": {
                    "prompt_tokens": 36,
                    "completion_tokens": 120,
                    "total_tokens": 156,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 36,
                    "completion_tokens_details": {"reasoning_tokens": 101},
                }
            },
        )
        usage.record_response_usage(
            deepseek_like,
            session_id="sess-reason",
            model="deepseek-flash",
            call_type="chat",
            created_at="2026-03-04T08:00:00+08:00",
        )
        row = self.rows()[0]
        self.assertEqual(row["reasoning_tokens"], 101)
        # completion_tokens 已包含思考,不能重复相加
        self.assertEqual(row["completion_tokens"], 120)
        self.assertEqual(row["call_type"], "chat")
        expected = (0 + 36 * 1.0 + 120 * 4.0) / 1_000_000
        self.assertAlmostEqual(row["cost"], expected, places=12)

        separate = AIMessage(
            content="answer",
            id="r-reason-sep",
            response_metadata={
                "token_usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "reasoning_tokens": 30,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 100,
                }
            },
        )
        usage.record_response_usage(
            separate,
            session_id="sess-reason",
            model="deepseek-flash",
            call_type="chat",
            created_at="2026-03-04T08:00:00+08:00",
        )
        rows = self.rows()
        sep_row = rows[1]
        self.assertEqual(sep_row["reasoning_tokens"], 30)
        # 独立 reasoning_tokens 合并进输出并按输出价格计费
        self.assertEqual(sep_row["completion_tokens"], 50)
        expected_sep = (0 + 100 * 1.0 + 50 * 4.0) / 1_000_000
        self.assertAlmostEqual(sep_row["cost"], expected_sep, places=12)

    def test_aborted_stream_is_marked_incomplete_with_partial_or_zero_not_silent(self):
        class PartialUsageThenDrop:
            def stream(self, prompt):
                yield AIMessageChunk(
                    content="partial",
                    id="r-partial",
                    usage_metadata={
                        "input_tokens": 40,
                        "output_tokens": 5,
                        "total_tokens": 45,
                    },
                )
                raise RuntimeError("connection dropped")

        class NoUsageThenDrop:
            def stream(self, prompt):
                yield AIMessageChunk(content="some text but no usage", id="r-drop")
                raise RuntimeError("broken pipe")

        session_token = set_session_id("sess-abort")
        self.addCleanup(reset_session_id, session_token)
        state = {"messages": [HumanMessage(content="hi", id="u1")]}
        with mock.patch.object(settings, "MODEL", "deepseek-flash"):
            with mock.patch.object(
                llm, "model_for_effort", lambda effort: PartialUsageThenDrop()
            ):
                with self.assertLogs("nanocode_core.agent.usage", level="WARNING"):
                    with self.assertRaises(RuntimeError):
                        llm.llm_call(state)
            rows = self.rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "incomplete")
            self.assertEqual(rows[0]["call_type"], "chat")
            self.assertEqual(rows[0]["prompt_tokens"], 40)
            self.assertEqual(rows[0]["completion_tokens"], 5)
            self.assertGreater(rows[0]["cost"], 0.0)
            with self.conn:
                self.conn.execute("DELETE FROM token_usage")

            with mock.patch.object(
                llm, "model_for_effort", lambda effort: NoUsageThenDrop()
            ):
                with self.assertLogs("nanocode_core.agent.usage", level="WARNING"):
                    with self.assertRaises(RuntimeError):
                        llm.llm_call(state)
            rows = self.rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "incomplete")
            # 未收到任何 usage 字段: 不按正文长度估算,数值为 0 但明确标记 incomplete
            self.assertEqual(rows[0]["prompt_tokens"], 0)
            self.assertEqual(rows[0]["completion_tokens"], 0)
            self.assertEqual(rows[0]["cost"], 0.0)

    def test_invoke_wrapper_records_failed_call_and_reraises(self):
        class BrokenModel:
            def invoke(self, messages):
                raise RuntimeError("api exploded")

        with self.assertLogs("nanocode_core.agent.usage", level="WARNING"):
            with self.assertRaises(RuntimeError):
                usage.invoke_with_usage(
                    BrokenModel(),
                    [HumanMessage(content="hi")],
                    session_id="sess-invoke-fail",
                    model_name="deepseek-flash",
                    call_type="subagent",
                )
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "incomplete")
        self.assertEqual(rows[0]["session_id"], "sess-invoke-fail")
        self.assertEqual(rows[0]["prompt_tokens"], 0)
        self.assertEqual(rows[0]["cost"], 0.0)
        self.assertEqual(rows[0]["call_type"], "subagent")

    def test_subagent_llm_call_goes_through_unified_usage_wrapper(self):
        class Bound:
            def invoke(self, messages):
                return AIMessage(
                    content="subagent done",
                    id="sub-resp",
                    usage_metadata={
                        "input_tokens": 120,
                        "output_tokens": 30,
                        "total_tokens": 150,
                        "input_token_details": {"cache_read": 80},
                    },
                )

        class Chat:
            def bind_tools(self, tool_list):
                return Bound()

        session_token = set_session_id("sess-subagent-usage")
        self.addCleanup(reset_session_id, session_token)
        with mock.patch.object(settings, "MODEL", "deepseek-flash"):
            with mock.patch.object(llm, "chat_model", lambda: Chat()):
                result = tools_by_name["subagent"].invoke(
                    {"task": "investigate", "mode": "readonly"}
                )
        self.assertIn("subagent ok", result)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["session_id"], "sess-subagent-usage")
        self.assertEqual(row["model"], "deepseek-flash")
        self.assertEqual(row["prompt_tokens"], 120)
        self.assertEqual(row["completion_tokens"], 30)
        self.assertEqual(row["cache_hit_tokens"], 80)
        self.assertEqual(row["cache_miss_tokens"], 40)
        self.assertEqual(row["status"], "complete")
        self.assertEqual(row["call_type"], "subagent")

    def test_chat_model_enables_stream_usage_for_final_usage_chunk(self):
        captured: list[dict] = []

        class FakeModel:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def bind_tools(self, tools):
                return self

        def fake_init(model, **kwargs):
            captured.append({"model": model, **kwargs})
            return FakeModel(**kwargs)

        with mock.patch.object(llm.config, "effective_api_key", lambda: "test-key"):
            with mock.patch.object(
                llm.config, "api_base", lambda: "https://api.example.test"
            ):
                with mock.patch.object(llm, "init_chat_model", fake_init):
                    llm._models.clear()
                    try:
                        model = llm.chat_model()
                        summary = llm.chat_model(max_tokens=123)
                    finally:
                        llm._models.clear()
        self.assertIsInstance(model, FakeModel)
        self.assertIsInstance(summary, FakeModel)
        self.assertEqual(len(captured), 2)
        for call in captured:
            self.assertIs(call["stream_usage"], True)
            self.assertEqual(call["api_base"], "https://api.example.test/v1")
        self.assertEqual(captured[1]["max_tokens"], 123)

        # 真实 ChatDeepSeek 实例:stream_usage=True 时流式请求带 include_usage,
        # 非流式 payload 不会混入 stream_options
        from langchain.chat_models import init_chat_model as real_init
        from langchain.messages import HumanMessage as LC_HumanMessage

        real = real_init(
            "deepseek-flash",
            api_key="test-key",
            api_base="https://api.example.test/v1",
            stream_usage=True,
        )
        self.assertTrue(real._should_stream_usage())
        payload = real._get_request_payload([LC_HumanMessage(content="hi")])
        self.assertNotIn("stream_options", payload)


class UsageApiTests(UsageDbTestBase):
    def test_empty_db_returns_empty_buckets_zeros_and_empty_recent(self):
        for granularity in ("day", "week", "month", "year"):
            res = self.client.get(f"/api/usage/stats?granularity={granularity}")
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["granularity"], granularity)
            self.assertEqual(body["buckets"], [])
        summary = self.client.get("/api/usage/summary")
        self.assertEqual(summary.status_code, 200)
        data = summary.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["total_tokens"], 0)
        self.assertEqual(data["cache_hit_rate"], 0.0)
        self.assertEqual(data["total_cost"], 0.0)
        self.assertEqual(data["call_count"], 0)
        self.assertEqual(data["incomplete_calls"], 0)
        self.assertEqual(data["unknown_calls"], 0)
        self.assertEqual(data["reasoning_tokens"], 0)
        self.assertEqual(data["main_calls"], 0)
        self.assertEqual(data["aux_calls"], 0)
        self.assertEqual(data["call_type_counts"]["chat"], 0)
        self.assertEqual(data["pricing"]["model"], pricing.resolve_model()[0])
        recent = self.client.get("/api/usage/recent")
        self.assertEqual(recent.status_code, 200)
        self.assertEqual(recent.json(), {"ok": True, "items": []})

    def test_stats_day_week_month_year_buckets_and_aggregates(self):
        self.insert_row("2026-01-05T10:00:00+08:00", prompt=100, completion=20, hit=60, miss=40, cost=0.1)
        self.insert_row("2026-01-05T15:00:00+08:00", prompt=200, completion=50, hit=100, miss=100, cost=0.2)
        self.insert_row("2026-01-06T09:00:00+08:00", prompt=300, completion=10, hit=0, miss=300, cost=0.3)
        self.insert_row("2026-02-10T09:00:00+08:00", prompt=400, completion=40, hit=200, miss=200, cost=0.4)
        self.insert_row("2025-12-31T09:00:00+08:00", prompt=500, completion=60, hit=500, miss=0, cost=0.5)
        query = "from=2026-01-01&to=2026-02-28"

        day = self.client.get(f"/api/usage/stats?granularity=day&{query}").json()
        self.assertTrue(day["ok"])
        self.assertEqual(day["from"], "2026-01-01")
        self.assertEqual(day["to"], "2026-02-28")
        self.assertEqual([b["bucket"] for b in day["buckets"]], ["2026-01-05", "2026-01-06", "2026-02-10"])
        self.assertEqual(
            day["buckets"][0],
            {
                "bucket": "2026-01-05",
                "prompt_tokens": 300,
                "completion_tokens": 70,
                "cache_hit_tokens": 160,
                "cache_miss_tokens": 140,
                "reasoning_tokens": 0,
                "total_tokens": 370,
                "cost": 0.3,
                "call_count": 2,
            },
        )
        self.assertEqual(day["buckets"][1]["prompt_tokens"], 300)
        self.assertEqual(day["buckets"][1]["completion_tokens"], 10)
        self.assertEqual(day["buckets"][1]["total_tokens"], 310)
        self.assertEqual(day["buckets"][1]["call_count"], 1)
        self.assertEqual(day["buckets"][2]["cache_hit_tokens"], 200)
        self.assertEqual(day["buckets"][2]["cache_miss_tokens"], 200)
        self.assertEqual(day["buckets"][2]["cost"], 0.4)

        week = self.client.get(f"/api/usage/stats?granularity=week&{query}").json()
        week_of = lambda stamp: datetime.fromisoformat(stamp).strftime("%Y-%W")
        expected_weeks: dict[str, dict] = {}
        source_rows = [
            ("2026-01-05T10:00:00+08:00", 100, 20, 60, 40, 0.1),
            ("2026-01-05T15:00:00+08:00", 200, 50, 100, 100, 0.2),
            ("2026-01-06T09:00:00+08:00", 300, 10, 0, 300, 0.3),
            ("2026-02-10T09:00:00+08:00", 400, 40, 200, 200, 0.4),
        ]
        for stamp, prompt, completion, hit, miss, cost in source_rows:
            bucket = week_of(stamp)
            item = expected_weeks.setdefault(
                bucket,
                {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cache_hit_tokens": 0,
                    "cache_miss_tokens": 0,
                    "total_tokens": 0,
                    "cost": 0.0,
                    "call_count": 0,
                },
            )
            item["prompt_tokens"] += prompt
            item["completion_tokens"] += completion
            item["cache_hit_tokens"] += hit
            item["cache_miss_tokens"] += miss
            item["total_tokens"] += prompt + completion
            item["cost"] = round(item["cost"] + cost, 8)
            item["call_count"] += 1
        self.assertEqual([b["bucket"] for b in week["buckets"]], sorted(expected_weeks))
        for bucket in week["buckets"]:
            expected = expected_weeks[bucket["bucket"]]
            for key, value in expected.items():
                self.assertEqual(bucket[key], value, key)

        month = self.client.get(f"/api/usage/stats?granularity=month&{query}").json()
        self.assertEqual([b["bucket"] for b in month["buckets"]], ["2026-01", "2026-02"])
        self.assertEqual(month["buckets"][0]["prompt_tokens"], 600)
        self.assertEqual(month["buckets"][0]["completion_tokens"], 80)
        self.assertEqual(month["buckets"][0]["cache_hit_tokens"], 160)
        self.assertEqual(month["buckets"][0]["cache_miss_tokens"], 440)
        self.assertEqual(month["buckets"][0]["total_tokens"], 680)
        self.assertEqual(month["buckets"][0]["cost"], 0.6)
        self.assertEqual(month["buckets"][0]["call_count"], 3)
        self.assertEqual(month["buckets"][1]["total_tokens"], 440)
        self.assertEqual(month["buckets"][1]["call_count"], 1)

        year = self.client.get("/api/usage/stats?granularity=year&from=2025-01-01&to=2026-12-31").json()
        self.assertEqual([b["bucket"] for b in year["buckets"]], ["2025", "2026"])
        self.assertEqual(year["buckets"][0]["prompt_tokens"], 500)
        self.assertEqual(year["buckets"][0]["cost"], 0.5)
        self.assertEqual(year["buckets"][1]["prompt_tokens"], 1000)
        self.assertEqual(year["buckets"][1]["completion_tokens"], 120)
        self.assertEqual(year["buckets"][1]["total_tokens"], 1120)
        self.assertEqual(year["buckets"][1]["call_count"], 4)
        self.assertAlmostEqual(year["buckets"][1]["cost"], 1.0)

    def test_default_ranges_day_week_month_year(self):
        today = pricing.parse_timestamp(None).date()
        today_noon = f"{today.isoformat()}T12:00:00+08:00"
        self.insert_row(today_noon, prompt=10, completion=2, hit=5, miss=5, cost=0.01)

        # day: 近 30 天
        old_day = (today - timedelta(days=35)).isoformat() + "T12:00:00+08:00"
        self.insert_row(old_day, prompt=99, completion=1, cost=9.0)
        day = self.client.get("/api/usage/stats?granularity=day").json()
        self.assertEqual(day["from"], (today - timedelta(days=29)).isoformat())
        self.assertEqual(day["to"], "")
        self.assertEqual([b["bucket"] for b in day["buckets"]], [today.isoformat()])
        self.assertEqual(day["buckets"][0]["call_count"], 1)

        # week: 近 12 周(从 11 周前的周一开始)
        week_from = today - timedelta(days=today.weekday() + 7 * 11)
        self.insert_row(
            (week_from - timedelta(days=3)).isoformat() + "T12:00:00+08:00",
            prompt=88,
            cost=8.0,
        )
        week = self.client.get("/api/usage/stats?granularity=week").json()
        self.assertEqual(week["from"], week_from.isoformat())
        self.assertEqual(week["buckets"][-1]["bucket"], today.strftime("%Y-%W"))
        self.assertNotIn(
            (week_from - timedelta(days=3)).strftime("%Y-%W"),
            [b["bucket"] for b in week["buckets"]],
        )

        # month: 近 12 个月(含当月)
        month_index = today.year * 12 + (today.month - 1) - 11
        month_from = date(*divmod(month_index, 12)[:1], divmod(month_index, 12)[1] + 1, 1)
        old_month_index = month_index - 1
        old_year, old_month = divmod(old_month_index, 12)
        old_month_stamp = f"{old_year:04d}-{old_month + 1:02d}-15T12:00:00+08:00"
        self.insert_row(old_month_stamp, prompt=77, cost=7.0)
        month = self.client.get("/api/usage/stats?granularity=month").json()
        self.assertEqual(month["from"], month_from.isoformat())
        self.assertEqual(month["buckets"][-1]["bucket"], today.strftime("%Y-%m"))
        self.assertNotIn(
            f"{old_year:04d}-{old_month + 1:02d}",
            [b["bucket"] for b in month["buckets"]],
        )

        # year: 全部
        self.insert_row("2020-06-01T12:00:00+08:00", prompt=66, cost=6.0)
        year = self.client.get("/api/usage/stats?granularity=year").json()
        self.assertEqual(year["from"], "")
        self.assertEqual(year["to"], "")
        year_buckets = [b["bucket"] for b in year["buckets"]]
        self.assertIn("2020", year_buckets)
        self.assertIn(today.isoformat()[:4], year_buckets)
        self.assertEqual(year_buckets, sorted(year_buckets))
        self.assertIn(old_month_stamp[:4], year_buckets)

    def test_from_to_filters_and_invalid_granularity(self):
        self.insert_row("2026-01-05T10:00:00+08:00", prompt=100, completion=20, hit=60, miss=40, cost=0.1)
        self.insert_row("2026-02-10T10:00:00+08:00", prompt=200, completion=40, hit=100, miss=100, cost=0.2)
        filtered = self.client.get("/api/usage/stats?granularity=day&from=2026-02-01&to=2026-02-28").json()
        self.assertEqual([b["bucket"] for b in filtered["buckets"]], ["2026-02-10"])
        self.assertEqual(filtered["buckets"][0]["cost"], 0.2)

        # 非法 from 不报错,按未提供处理(year 默认全部);合法 to 仍生效
        res = self.client.get("/api/usage/stats?granularity=year&from=bad&to=2026-12-31")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["from"], "")
        self.assertEqual(body["to"], "2026-12-31")
        self.assertEqual([b["bucket"] for b in body["buckets"]], ["2026"])

        bad = self.client.get("/api/usage/stats?granularity=hour")
        self.assertEqual(bad.status_code, 400)
        payload = bad.json()
        self.assertFalse(payload["ok"])
        self.assertIn("granularity", payload["error"])

    def test_pricing_applied_peak_and_off_peak_end_to_end_and_summary(self):
        with mock.patch.object(settings, "MODEL", "deepseek-flash"):
            usage.record_usage(
                session_id="s1",
                model="deepseek-flash",
                prompt_tokens=1_000_000,
                completion_tokens=50_000,
                cache_hit_tokens=800_000,
                cache_miss_tokens=200_000,
                call_type="chat",
                created_at="2026-03-04T08:00:00+08:00",
            )
            usage.record_usage(
                session_id="s1",
                model="deepseek-flash",
                prompt_tokens=1_000_000,
                completion_tokens=50_000,
                cache_hit_tokens=800_000,
                cache_miss_tokens=200_000,
                call_type="chat",
                created_at="2026-03-04T10:30:00+08:00",
            )
            # 峰值/空闲均按价格表:0.416 + 0.832
            stats = self.client.get(
                "/api/usage/stats?granularity=day&from=2026-03-04&to=2026-03-04"
            ).json()
            self.assertEqual(len(stats["buckets"]), 1)
            bucket = stats["buckets"][0]
            self.assertAlmostEqual(bucket["cost"], 1.248, places=9)
            self.assertEqual(bucket["prompt_tokens"], 2_000_000)
            self.assertEqual(bucket["completion_tokens"], 100_000)
            self.assertEqual(bucket["cache_hit_tokens"], 1_600_000)
            self.assertEqual(bucket["cache_miss_tokens"], 400_000)
            self.assertEqual(bucket["total_tokens"], 2_100_000)
            self.assertEqual(bucket["call_count"], 2)

            summary = self.client.get("/api/usage/summary").json()
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["model"], "deepseek-flash")
            self.assertEqual(summary["total_tokens"], 2_100_000)
            self.assertEqual(summary["cache_hit_rate"], 0.8)
            self.assertAlmostEqual(summary["total_cost"], 1.248, places=9)
            self.assertAlmostEqual(summary["cost"], 1.248, places=9)
            self.assertEqual(summary["call_count"], 2)
            self.assertEqual(summary["main_calls"], 2)
            self.assertEqual(summary["aux_calls"], 0)
            self.assertEqual(summary["call_type_counts"]["chat"], 2)
            self.assertEqual(summary["pricing"]["model"], "deepseek-flash")
            self.assertEqual(summary["pricing"]["currency"], "CNY")
            self.assertEqual(summary["pricing"]["unit"], "per_million_tokens")
            self.assertEqual(
                summary["pricing"]["rates"]["peak"],
                {"cache_hit": 0.04, "cache_miss": 2.0, "output": 8.0},
            )

    def test_call_type_counts_and_session_filtering(self):
        self.insert_row(
            "2026-01-05T10:00:00+08:00", prompt=100, completion=10, hit=60, miss=40,
            reasoning=5, cost=0.1, session_id="sess-a", call_type="chat",
        )
        self.insert_row(
            "2026-01-05T10:01:00+08:00", prompt=50, completion=5, cost=0.05,
            session_id="sess-a", call_type="input_completion",
        )
        self.insert_row(
            "2026-01-05T10:02:00+08:00", prompt=30, completion=3, cost=0.03,
            session_id="sess-a", call_type="compact",
        )
        self.insert_row(
            "2026-01-05T10:03:00+08:00", prompt=40, completion=4, reasoning=2, cost=0.04,
            session_id="sess-a", call_type="review",
        )
        self.insert_row(
            "2026-01-05T10:04:00+08:00", prompt=20, completion=2, cost=0.02,
            session_id="sess-a", call_type="verify",
        )
        self.insert_row(
            "2026-01-06T10:00:00+08:00", prompt=200, completion=20, reasoning=10, cost=0.2,
            session_id="sess-b", call_type="chat",
        )
        self.insert_row(
            "2026-01-06T10:01:00+08:00", prompt=70, completion=7, cost=0.07,
            session_id="sess-b", call_type="subagent",
        )
        self.insert_row(
            "2026-01-06T10:02:00+08:00", prompt=5, completion=1, cost=0.01,
            session_id="sess-b", call_type="title",
        )
        self.insert_row(
            "2026-01-06T10:03:00+08:00", prompt=6, completion=2, cost=0.02,
            session_id="sess-b", call_type="other",
        )

        summary_a = self.client.get("/api/usage/summary?session_id=sess-a").json()
        self.assertEqual(summary_a["session_id"], "sess-a")
        self.assertEqual(summary_a["call_count"], 5)
        self.assertEqual(summary_a["prompt_tokens"], 240)
        self.assertEqual(summary_a["completion_tokens"], 24)
        self.assertEqual(summary_a["reasoning_tokens"], 7)
        self.assertEqual(summary_a["total_tokens"], 264)
        self.assertAlmostEqual(summary_a["total_cost"], 0.24)
        self.assertEqual(summary_a["main_calls"], 3)  # chat + review + verify
        self.assertEqual(summary_a["aux_calls"], 2)  # input_completion + compact
        counts_a = summary_a["call_type_counts"]
        self.assertEqual(counts_a["chat"], 1)
        self.assertEqual(counts_a["input_completion"], 1)
        self.assertEqual(counts_a["compact"], 1)
        self.assertEqual(counts_a["review"], 1)
        self.assertEqual(counts_a["verify"], 1)
        self.assertEqual(counts_a["subagent"], 0)

        summary_all = self.client.get("/api/usage/summary").json()
        self.assertEqual(summary_all["call_count"], 9)
        self.assertEqual(summary_all["main_calls"], 4)
        self.assertEqual(summary_all["aux_calls"], 5)
        self.assertEqual(
            summary_all["call_type_counts"],
            {
                "chat": 2,
                "title": 1,
                "input_completion": 1,
                "compact": 1,
                "subagent": 1,
                "review": 1,
                "verify": 1,
                "other": 1,
            },
        )

        stats_a = self.client.get(
            "/api/usage/stats?granularity=day&session_id=sess-a"
            "&from=2026-01-01&to=2026-01-31"
        ).json()
        self.assertEqual(stats_a["session_id"], "sess-a")
        self.assertEqual(len(stats_a["buckets"]), 1)
        bucket_a = stats_a["buckets"][0]
        self.assertEqual(bucket_a["bucket"], "2026-01-05")
        self.assertEqual(bucket_a["prompt_tokens"], 240)
        self.assertEqual(bucket_a["completion_tokens"], 24)
        self.assertEqual(bucket_a["reasoning_tokens"], 7)
        self.assertEqual(bucket_a["total_tokens"], 264)
        self.assertAlmostEqual(bucket_a["cost"], 0.24)
        self.assertEqual(bucket_a["call_count"], 5)

        stats_b = self.client.get(
            "/api/usage/stats?granularity=day&session_id=sess-b"
            "&from=2026-01-01&to=2026-01-31"
        ).json()
        self.assertEqual(len(stats_b["buckets"]), 1)
        self.assertEqual(stats_b["buckets"][0]["prompt_tokens"], 281)
        self.assertEqual(stats_b["buckets"][0]["completion_tokens"], 30)
        self.assertEqual(stats_b["buckets"][0]["reasoning_tokens"], 10)
        self.assertEqual(stats_b["buckets"][0]["call_count"], 4)

        recent_a = self.client.get("/api/usage/recent?session_id=sess-a").json()["items"]
        self.assertEqual(len(recent_a), 5)
        self.assertTrue(all(item["session_id"] == "sess-a" for item in recent_a))
        self.assertEqual(
            [item["call_type"] for item in recent_a],
            ["verify", "review", "compact", "input_completion", "chat"],
        )
        self.assertEqual(recent_a[1]["reasoning_tokens"], 2)
        recent_b = self.client.get("/api/usage/recent?session_id=sess-b&limit=2").json()["items"]
        self.assertEqual(len(recent_b), 2)
        self.assertEqual([item["call_type"] for item in recent_b], ["other", "title"])

    def test_completion_skipped_before_model_call_is_not_recorded(self):
        res = self.client.post(
            "/api/completion", json={"input": "hi", "session_id": "sess-local-cancel"}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"completion": ""})
        self.assertEqual(self.rows(), [])

    def test_recent_ordering_and_limit(self):
        first = self.insert_row("2026-01-05T10:00:00+08:00", model="deepseek-flash", prompt=100, completion=10, hit=50, miss=50, cost=0.1)
        second = self.insert_row("2026-01-06T10:00:00+08:00", model="deepseek-v4-pro", prompt=200, completion=20, hit=100, miss=100, cost=0.2)
        third = self.insert_row("2026-01-06T10:00:00+08:00", model="deepseek-flash", prompt=300, completion=30, hit=150, miss=150, cost=0.3)
        res = self.client.get("/api/usage/recent?limit=2")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual([item["id"] for item in body["items"]], [third, second])
        item = body["items"][0]
        self.assertEqual(item["created_at"], "2026-01-06T10:00:00+08:00")
        self.assertEqual(item["model"], "deepseek-flash")
        self.assertEqual(item["prompt_tokens"], 300)
        self.assertEqual(item["completion_tokens"], 30)
        self.assertEqual(item["cache_hit_tokens"], 150)
        self.assertEqual(item["cache_miss_tokens"], 150)
        self.assertEqual(item["total_tokens"], 330)
        self.assertEqual(item["cost"], 0.3)
        self.assertEqual(item["session_id"], "sess-1")
        self.assertEqual(item["status"], "complete")
        self.assertEqual(item["call_type"], "chat")
        self.assertEqual(item["reasoning_tokens"], 0)

        all_items = self.client.get("/api/usage/recent").json()["items"]
        self.assertEqual([item["id"] for item in all_items], [third, second, first])

    def test_db_failure_degrades_stats_apis_to_empty_and_zeros(self):
        with mock.patch.object(storage_db, "_conn", BrokenConn()):
            for granularity in ("day", "week", "month", "year"):
                res = self.client.get(f"/api/usage/stats?granularity={granularity}")
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["buckets"], [])
            summary = self.client.get("/api/usage/summary")
            self.assertEqual(summary.status_code, 200)
            self.assertEqual(summary.json()["total_tokens"], 0)
            recent = self.client.get("/api/usage/recent")
            self.assertEqual(recent.status_code, 200)
            self.assertEqual(recent.json()["items"], [])


if __name__ == "__main__":
    unittest.main()
