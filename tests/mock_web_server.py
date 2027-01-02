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
            yield AIMessageChunk(content=text, id=f"mock-{uuid.uuid4().hex[:8]}")
            return

        content = str(getattr(last, "content", "") or "")
        if "approval-test" in content:
            yield self._tool_chunk("echo approved-ok")
            return
        if "stop-test" in content:
            code = f"import time; time.sleep({_SLEEP_SECONDS}); print('resumed-ok')"
            yield self._tool_chunk(f'"{sys.executable}" -c "{code}"')
            return
        yield AIMessageChunk(content="Hello from mock model", id=f"mock-{uuid.uuid4().hex[:8]}")

    @staticmethod
    def _tool_chunk(cmd: str) -> AIMessageChunk:
        return AIMessageChunk(
            content="",
            id=f"mock-{uuid.uuid4().hex[:8]}",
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
