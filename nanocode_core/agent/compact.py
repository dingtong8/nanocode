"""上下文压缩:判断是否该压、调模型把旧消息压成摘要、把历史换成摘要 + 最近原文。

摘要提示词也放在这个文件里(纯文本常量),免得代码被长文本淹没。
"""

import json
import time
from typing import Any, Mapping

from langchain.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import interrupt

from nanocode_core.agent.history import microcompact_messages, split_history
from nanocode_core.agent.llm import summary_model
from nanocode_core.agent.usage import context_usage
from nanocode_core.common.runtime import current_session_id, is_cancelled
from nanocode_core.common.text import image_blocks, message_text, middle_truncate
from nanocode_core.settings import (
    AUTO_COMPACT_RATIO,
    CONTEXT_WINDOW,
    KEEP_RECENT_MANUAL_MESSAGES,
    KEEP_RECENT_MANUAL_TOKENS,
    KEEP_RECENT_MESSAGES,
    KEEP_RECENT_TOKENS,
    MAX_INPUT_TOKENS,
    SUMMARY_INPUT_MAX_CHARS,
    SUMMARY_MSG_MAX_CHARS,
)

# ---------------------------------------------------------------- 摘要提示词
SUMMARY_PROMPT = """You are compacting the context of a long coding-agent session.

The messages below will be REPLACED by the summary you write. After compaction you will
only have this summary and the most recent messages, so the summary must carry everything
needed to continue the work without the original messages. Be specific: exact file paths,
command lines, symbol names, error messages, and decisions with their reasons. Do not
invent anything that is not in the conversation.

Write the summary in the same language the user writes in. Use exactly these sections:

## SESSION INTENT
What the user is trying to accomplish overall, plus any constraints or preferences stated.

## DECISIONS & FINDINGS
Key choices made and why; root causes found; approaches rejected and why.

## FILES & ARTIFACTS
Completed file modifications (exact paths and what changed), files read, commands run and
their key results.

## CURRENT STATE
Where things stand right now: what works, what is broken, what is in progress, and any
unresolved problems or open questions.

## NEXT STEPS
Concrete remaining steps / todo items to finish the task.

Important:
- Preserve every externalized tool-output reference (`data/scratch/...`) and tool call ID
  mentioned in the messages below, so the model can re-read the full output later if needed.
- Do not invent anything that is not in the conversation.

Output only the summary, with no preamble or closing remarks."""

# 已有摘要时的合并要求(增量压缩:旧摘要的信息要保留)
MERGE_NOTE = (
    "## Earlier summary (history already compacted before this)\n\n"
    "{summary}\n\n"
    "Write one updated summary that covers BOTH the earlier summary above and\n"
    "the new messages below. The earlier summary is the only record of that part\n"
    "of the session, so carry over every still-relevant detail from it — file\n"
    "paths, decisions, commands, findings — instead of shortening or dropping it.\n"
    "Only remove something when the new messages clearly make it obsolete."
)

# 用户指定压缩重点时的追加要求
FOCUS_NOTE = (
    "## Focus requested by the user\n\n"
    "{focus}\n\n"
    "Pay particular attention to this when writing the summary (but do not drop\n"
    "other important facts just because they are not in the focus)."
)


# ---------------------------------------------------------------- 调模型写摘要
def render_for_summary(messages: list[AnyMessage]) -> str:
    """把要压缩的消息渲染成给摘要模型看的文本(每条按 SUMMARY_MSG_MAX_CHARS 截断)"""
    chunks: list[str] = []
    for msg in messages:
        text = message_text(msg.content)
        images = len(image_blocks(msg.content))
        if images:
            # 图片本身进不了摘要文本,留个占位让摘要知道这里有过图
            note = f"[{images} 张图片]"
            text = f"{text} {note}".strip() if text else note
        if isinstance(msg, HumanMessage):
            role = "User"
        elif isinstance(msg, AIMessage):
            role = "Assistant"
            if msg.tool_calls:
                calls = "\n".join(
                    f"- {call['name']}({json.dumps(call['args'], ensure_ascii=False)})"
                    for call in msg.tool_calls
                )
                text = f"{text}\n[tool calls]\n{calls}" if text else f"[tool calls]\n{calls}"
        elif isinstance(msg, ToolMessage):
            role = f"Tool result ({msg.name or 'tool'})"
        else:
            role = "Message"
        body = middle_truncate(text.strip(), SUMMARY_MSG_MAX_CHARS) or "(empty)"
        chunks.append(f"### {role}\n{body}")
    return middle_truncate("\n\n".join(chunks), SUMMARY_INPUT_MAX_CHARS)


def summarize(messages: list[AnyMessage], existing_summary: str, focus: str) -> str:
    """调用模型把旧消息压成摘要;已有的摘要会被合并进来(增量压缩)"""
    parts: list[str] = []
    if existing_summary:
        parts.append(MERGE_NOTE.format(summary=existing_summary))
    if focus:
        parts.append(FOCUS_NOTE.format(focus=focus))
    parts.append("## Messages to summarize\n\n" + render_for_summary(messages))
    prompt = [SystemMessage(content=SUMMARY_PROMPT), HumanMessage(content="\n\n".join(parts))]

    # 摘要是一次较长的模型调用:自己消费流式 chunk 以便随时响应停止;
    # 统一经 stream_with_usage 记录 API usage(中止/断流标记 incomplete)
    from nanocode_core.agent.usage import stream_with_usage

    def _check_cancel(_chunk=None) -> None:
        if is_cancelled():
            interrupt({"reason": "stopped by user", "node": "compact_node"})

    full = stream_with_usage(
        summary_model(),
        prompt,
        session_id=current_session_id(),
        call_type="compact",
        on_chunk=_check_cancel,
        before_finalize=_check_cancel,
    )
    return message_text(full.content if full is not None else "").strip()


# ---------------------------------------------------------------- 压缩节点
def needs_compaction(state: Mapping[str, Any]) -> bool:
    """是否需要压缩:手动请求一定有;自动压缩要求有可压缩的历史且超过预算阈值。

    先估算微压缩(把旧的大工具结果一行化,不调用 LLM)后的用量,避免过早触发
    昂贵的完整摘要;完整压缩阈值取窗口 75% 与单轮最大输入 Token 预算的较小值。
    """
    if state.get("compact_request") is not None:
        return True
    messages = state["messages"]
    compacted, _ = microcompact_messages(messages, persist=False)
    to_summarize, _ = split_history(compacted)
    if not to_summarize:
        return False
    summary = state.get("summary") or ""
    usage = context_usage(compacted, summary, state.get("compaction"))
    limit = min(CONTEXT_WINDOW * AUTO_COMPACT_RATIO, MAX_INPUT_TOKENS)
    return usage["tokens"] >= limit


def compact_node(state: dict, config: RunnableConfig | None = None) -> dict:
    """压缩历史:旧消息交给模型生成摘要,只保留最近若干条原文。

    - 进入完整压缩前先做本地微压缩:旧的大工具结果替换为一行 stub(保留外部化路径)
    - 自动压缩:用量达到阈值时由路由进入,压缩完继续本轮(llm_call)
    - 手动压缩:compact_request 来自 /api/compact(可带 focus),压缩完直接结束
    """
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "compact_node"})

    request = state.get("compact_request")
    manual = request is not None
    focus = str((request or {}).get("focus") or "").strip()
    messages = state["messages"]
    summary = state.get("summary") or ""
    before = context_usage(messages, summary, state.get("compaction"))
    thread_id = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
    session_id = thread_id or current_session_id()
    compacted_messages, _changed = microcompact_messages(
        messages, session_id, persist=True
    )

    to_summarize, kept = split_history(
        compacted_messages,
        keep_messages=KEEP_RECENT_MANUAL_MESSAGES if manual else KEEP_RECENT_MESSAGES,
        keep_tokens=KEEP_RECENT_MANUAL_TOKENS if manual else KEEP_RECENT_TOKENS,
    )
    if not to_summarize:
        # 历史还太短,全部都在保留窗口里:不改消息,只记一笔供 UI 提示
        return {
            "compact_request": None,
            "compaction": {
                **(state.get("compaction") or {}),
                "manual": manual,
                "skipped": True,
                "at": time.time(),
            },
        }

    new_summary = summarize(to_summarize, summary, focus)
    if not new_summary:
        raise RuntimeError("摘要生成失败:模型返回空内容")

    after = context_usage(kept, new_summary, {"messages_after": len(kept)})
    compaction = {
        "manual": manual,
        "skipped": False,
        "summarized": len(to_summarize),
        "kept": len(kept),
        "tokens_before": before["tokens"],
        "tokens_after": after["tokens"],
        "messages_after": len(kept),  # 压缩后保留的消息数:更早的 usage 锚点作废
        "focus": focus,
        "at": time.time(),
    }
    return {
        "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept],
        "summary": new_summary,
        "compact_request": None,
        "compaction": compaction,
    }
