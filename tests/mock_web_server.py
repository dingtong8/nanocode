"""测试专用 ASGI 入口:真实 FastAPI app + 确定性假模型(不联网、不需要 API Key)。

仅由 nanocode_core.agent.acceptance.run_mock_model_smoke() 通过
`uvicorn mock_web_server:app --app-dir tests` 启动,用于覆盖成功消息流、
审批/拒绝、停止/恢复等场景;不代表真实 DeepSeek 模型调用。
"""

import json
import sys
import uuid

from langchain.messages import AIMessageChunk, HumanMessage, ToolMessage

from nanocode_core.agent import llm
from nanocode_core.api.app import app  # noqa: F401 - uvicorn 加载本模块的 app

_SLEEP_SECONDS = 1.2

# 确定性 API usage 字段:让验收链路覆盖「流式最终 usage chunk -> token_usage 落库 -> 统计 API」
_MOCK_USAGE = {
    "input_tokens": 120,
    "output_tokens": 12,
    "total_tokens": 132,
    "input_token_details": {"cache_read": 100},
    "output_token_details": {"reasoning": 8},
}


class FakeModel:
    """按最后一条 Human/Tool 消息返回固定脚本的流式假模型。"""

    def bind_tools(self, tools):
        return self

    def bind(self, **kwargs):
        return self

    def invoke(self, messages):
        return next(self.stream(messages))

    def stream(self, prompt):
        last = None
        for message in reversed(prompt or []):
            if isinstance(message, (HumanMessage, ToolMessage)):
                last = message
                break
        if isinstance(last, ToolMessage):
            result = str(last.content)
            text = (
                "mock-final: rejected acknowledged"
                if "rejected" in result
                else f"mock-final: {result[:120]}"
            )
            yield AIMessageChunk(
                content=text,
                id=f"mock-{uuid.uuid4().hex[:8]}",
                usage_metadata=dict(_MOCK_USAGE),
            )
            return

        content = str(getattr(last, "content", "") or "")
        if "approval-test" in content:
            yield self._tool_chunk("echo approved-ok")
            return
        if "stop-test" in content:
            code = f"import time; time.sleep({_SLEEP_SECONDS}); print('resumed-ok')"
            yield self._tool_chunk(f'"{sys.executable}" -c "{code}"')
            return
        yield AIMessageChunk(
            content="Hello from mock model",
            id=f"mock-{uuid.uuid4().hex[:8]}",
            usage_metadata=dict(_MOCK_USAGE),
        )

    @staticmethod
    def _tool_chunk(cmd: str) -> AIMessageChunk:
        return AIMessageChunk(
            content="",
            id=f"mock-{uuid.uuid4().hex[:8]}",
            usage_metadata=dict(_MOCK_USAGE),
            tool_call_chunks=[
                {
                    "name": "bash",
                    "args": json.dumps({"cmd": cmd}),
                    "id": f"call-{uuid.uuid4().hex[:8]}",
                    "index": 0,
                    "type": "tool_call_chunk",
                }
            ],
        )


llm.model_for_effort = lambda effort: FakeModel()  # type: ignore[assignment]
