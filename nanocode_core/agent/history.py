"""消息历史的切分与修复:压缩边界、工具配对、挂起调用查找。"""

from langchain.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from nanocode_core.agent import offload
from nanocode_core.common.text import estimate_message_tokens, message_text
from nanocode_core.settings import (
    INTERRUPTED_TOOL_RESULT,
    KEEP_RECENT_MESSAGES,
    KEEP_RECENT_TOKENS,
    KEEP_RECENT_TURNS,
    MICROCOMPACT_KEEP_TOOL_RESULTS,
    MICROCOMPACT_MIN_CHARS,
)


def ensure_tool_results(messages: list[AnyMessage]) -> list[AnyMessage]:
    """修复不完整的历史:每个带 tool_calls 的 AIMessage 后面必须紧跟对应的 ToolMessage。

    运行在 tool_node 执行中途被停止或抛错时,checkpoint 里可能只留下
    AIMessage(tool_calls) 而没有对应的 ToolMessage;下一次请求若直接追加
    HumanMessage,模型 API 会返回 400。这里为缺失的调用补上中断结果,并丢弃
    没有对应调用的孤立 ToolMessage。返回新列表,不修改原消息对象。
    """
    repaired: list[AnyMessage] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if isinstance(msg, AIMessage) and msg.tool_calls:
            repaired.append(msg)
            # 收集紧跟其后的工具结果(正常情况下每个 tool_call 恰好一个)
            tool_results: dict[str, ToolMessage] = {}
            j = i + 1
            while j < len(messages):
                candidate = messages[j]
                if not isinstance(candidate, ToolMessage):
                    break
                if candidate.tool_call_id not in tool_results:
                    tool_results[candidate.tool_call_id] = candidate
                j += 1
            for call in msg.tool_calls:
                result = tool_results.get(call["id"])
                if result is None:
                    result = ToolMessage(
                        content=INTERRUPTED_TOOL_RESULT, tool_call_id=call["id"]
                    )
                repaired.append(result)
            i = j
            continue
        if isinstance(msg, ToolMessage):
            # 孤立的工具结果,没有对应的 tool_call,同样会触发 400
            i += 1
            continue
        repaired.append(msg)
        i += 1
    return repaired


def pending_tool_call(messages: list[AnyMessage]):
    """返回最近一条 AI 消息中尚未有 ToolMessage 结果的第一个 tool_call。"""
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, HumanMessage):
            return None
        if isinstance(msg, AIMessage) and msg.tool_calls:
            answered: set[str] = set()
            j = idx + 1
            while j < len(messages):
                nxt = messages[j]
                if not isinstance(nxt, ToolMessage):
                    break
                answered.add(nxt.tool_call_id)
                j += 1
            for call in msg.tool_calls:
                if call["id"] not in answered:
                    return call
            return None
    return None


def group_messages(messages: list[AnyMessage]) -> list[list[AnyMessage]]:
    """把消息切成不可拆分的最小单元。

    带 tool_calls 的 AIMessage 与其全部 ToolMessage 结果必须在一起:压缩时在组边界
    切分,才不会出现「有 tool_call 没有结果」的历史(模型 API 会返回 400)。
    """
    groups: list[list[AnyMessage]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        group = [msg]
        if isinstance(msg, AIMessage) and msg.tool_calls:
            while i + 1 < len(messages) and isinstance(messages[i + 1], ToolMessage):
                i += 1
                group.append(messages[i])
        groups.append(group)
        i += 1
    return groups


def _tool_name_for(messages: list[AnyMessage], index: int, msg: ToolMessage) -> str:
    if getattr(msg, "name", None):
        return str(msg.name)
    call_id = str(getattr(msg, "tool_call_id", "") or "")
    for j in range(index - 1, -1, -1):
        prev = messages[j]
        if isinstance(prev, AIMessage) and prev.tool_calls:
            for call in prev.tool_calls:
                if str(call.get("id") or "") == call_id:
                    return str(call.get("name") or "tool")
    return "tool"


def microcompact_messages(
    messages: list[AnyMessage],
    session_id: str = "",
    *,
    keep_tool_results: int | None = None,
    persist: bool = True,
) -> tuple[list[AnyMessage], list[ToolMessage]]:
    """微压缩:保留最近 N 条工具结果完整,更早的大结果替换为一行 stub(不调用 LLM)。

    返回 (替换后的消息列表, 被替换的新 ToolMessage 列表)。stub 保留工具名、调用 ID、
    原始字符数与外部化路径;旧的大结果若尚未外部化会先写入 scratch 再替换,保证可回查。
    persist=False 时只做已外部化 stub 的一行化(用于只读估算),不写盘。
    """
    keep = MICROCOMPACT_KEEP_TOOL_RESULTS if keep_tool_results is None else max(0, int(keep_tool_results))
    tool_indices = [i for i, msg in enumerate(messages) if isinstance(msg, ToolMessage)]
    keep_indices = set(tool_indices[-keep:]) if keep else set()
    compacted: list[AnyMessage] = list(messages)
    changed: list[ToolMessage] = []
    for index in tool_indices:
        if index in keep_indices:
            continue
        msg = compacted[index]
        if not isinstance(msg, ToolMessage):
            continue
        content = message_text(msg.content)
        if content.startswith(offload.COMPACT_PREFIX):
            continue
        call_id = str(getattr(msg, "tool_call_id", "") or getattr(msg, "id", "") or "unknown")
        parsed = offload.parse_offload_stub(content)
        tool_name = _tool_name_for(messages, index, msg)
        if parsed is not None:
            chars = parsed["chars"]
            path = parsed["path"]
            tool_name = getattr(msg, "name", None) or parsed["tool"] or tool_name
        elif len(content) > MICROCOMPACT_MIN_CHARS and persist:
            try:
                chars, path = offload.offload_for_compact(content, session_id, call_id)
            except Exception:
                continue  # 无法外部化就不替换,避免不可恢复的信息丢失
        else:
            continue
        stub = offload.compact_stub_line(tool_name, call_id, chars, path)
        if hasattr(msg, "model_copy"):
            updated = msg.model_copy(update={"content": stub, "name": tool_name})
        else:  # pragma: no cover - 兼容旧版消息对象
            updated = ToolMessage(
                content=stub,
                tool_call_id=msg.tool_call_id,
                name=tool_name,
                id=msg.id,
            )
        compacted[index] = updated
        changed.append(updated)
    return compacted, changed


def split_history(
    messages: list[AnyMessage],
    keep_messages: int | None = None,
    keep_tokens: int | None = None,
) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """返回 (待压缩的旧消息, 原样保留的最近消息)。

    从后往前保留最近的若干组,直到同时满足「至少 keep_messages 条」和
    「至少 keep_tokens 个 token 的近期上下文」——两个条件都要满足,所以保留段
    取两者中较长的那一段。只在完整组边界上切;若整段历史都落在保留窗口内,
    则没有可压缩的内容(返回空列表)。
    """
    keep_messages = KEEP_RECENT_MESSAGES if keep_messages is None else keep_messages
    keep_tokens = KEEP_RECENT_TOKENS if keep_tokens is None else keep_tokens
    groups = group_messages(messages)
    keep_from = len(groups)
    kept_count = 0
    kept_tokens = 0
    while keep_from > 0 and (kept_count < keep_messages or kept_tokens < keep_tokens):
        keep_from -= 1
        group = groups[keep_from]
        kept_count += len(group)
        kept_tokens += sum(estimate_message_tokens(msg) for msg in group)
    if keep_from == 0:
        return [], messages
    # 至少保留最近 KEEP_RECENT_TURNS 个完整用户轮次(从 HumanMessage 起算的完整 turn)
    turn_starts = [
        idx for idx, group in enumerate(groups) if isinstance(group[0], HumanMessage)
    ]
    if len(turn_starts) > KEEP_RECENT_TURNS:
        keep_from = min(keep_from, turn_starts[-KEEP_RECENT_TURNS])
    # 让保留段从一条用户消息开始(别把某一轮从中间劈开),必要时往前多留几条;
    # 若整个历史就是同一个用户回合(长 agent loop),退回原边界——否则永远压不动
    boundary = keep_from
    while keep_from > 0 and not isinstance(groups[keep_from][0], HumanMessage):
        keep_from -= 1
    if keep_from == 0:
        keep_from = boundary
    cut = sum(len(group) for group in groups[:keep_from])
    return messages[:cut], messages[cut:]
