"""Agent 的图:状态定义、节点(tool_node / verify_node / limit_node)、条件路由与编译。

    START → route_entry ─┬─ compact_node ─(手动→END / 自动→llm_call)
                         └─ llm_call ─┬─ tool_node ─(还有调用→tool_node / 否则→verify_node)
                                      ├─ verify_node ─(压缩→compact_node / 否则→llm_call)
                                      ├─ limit_node → END
                                      └─ END
"""

from typing import Annotated, Literal, TypedDict

from langchain.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from nanocode_core.agent import lessons, mcp, offload, quality_gate, snapshots
from nanocode_core.agent.compact import compact_node, needs_compaction
from nanocode_core.agent.history import pending_tool_call
from nanocode_core.agent.llm import llm_call
from nanocode_core.agent.tools import tools, tools_by_name
from nanocode_core.common.runtime import (
    begin_approval_interrupt,
    current_session_id,
    end_approval_interrupt,
    evolution_mode,
    is_cancelled,
    review_mode,
    workspace,
)
from nanocode_core.safety import check_evolution_bash_command
from nanocode_core.settings import (
    CANCELLED_TOOL_RESULT,
    MCP_APPROVAL_PREFIX,
    MAX_LLM_CALLS,
    REJECTED_TOOL_RESULT,
    REVIEW_ALLOWED_TOOLS,
)
from nanocode_core.storage import checkpointer

# 与 api.runtime.RECURSION_LIMIT 同源的兜底上限:主控制是 MAX_LLM_CALLS,这里只是保险
RECURSION_LIMIT = MAX_LLM_CALLS * (len(tools) + 2) + 100


# ---------------------------------------------------------------- 状态
class MessagesState(TypedDict):
    # 用 add_messages 而不是 operator.add:它支持 RemoveMessage(压缩历史时删消息),
    # 并给缺少 id 的消息(如 tool_node 产出的 ToolMessage)补上 id,便于精确替换/删除
    messages: Annotated[list[AnyMessage], add_messages]
    llm_calls: int
    summary: str  # 压缩后的历史摘要(空串 = 还没压缩过)
    compact_request: dict | None  # 手动压缩请求,{"focus": str};None 表示没有
    compaction: dict | None  # 最近一次压缩的信息(tokens/条数/是否手动),给 UI 用
    base_commit: str  # 本轮开始前的 git HEAD(verify 回滚的基点)
    base_status: str  # 本轮开始前的工作区 git status(判断本轮是否从 clean 开始)
    verify: dict | None  # 最近一次 verify_node 的结果(status/changed/reason...)


SKIPPED_TOOL_RESULT = "error: tool call skipped (step limit reached)"
STEP_LIMIT_NOTICE = (
    f"已达到工具调用步数上限({MAX_LLM_CALLS} 次),本轮自动执行已停止。"
    "请把任务拆小一些,或发送新消息继续处理。"
)


# ---------------------------------------------------------------- 节点
def _issuing_message_id(messages: list[AnyMessage], tool_call_id: str) -> str:
    """找到发起该 tool_call 的 AIMessage id(用于把文件快照归属到助手消息)。"""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls:
                if call.get("id") == tool_call_id:
                    return str(getattr(msg, "id", None) or "")
    return ""


def _batch_tool_names(state: dict) -> set[str]:
    """最近一批 tool_calls 的工具名(供后置质量门禁判断是否发生写/改)。"""
    for msg in reversed(state.get("messages") or []):
        if isinstance(msg, HumanMessage):
            return set()
        if isinstance(msg, AIMessage) and msg.tool_calls:
            return {str(call.get("name") or "") for call in msg.tool_calls}
    return set()


def tool_node(state: dict, config: RunnableConfig | None = None):
    """执行下一个尚未完成的工具调用;每个 superstep 只执行一个,便于暂停/续跑不重复已完成项。"""

    # 已请求暂停:在执行工具前 interrupt,保证不会产生副作用,resume 后从这里继续
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "tool_node"})

    tool_call = pending_tool_call(state["messages"])
    if tool_call is None:
        return {"messages": []}

    name = tool_call["name"]

    # Review 模式:强制只读白名单,即使模型尝试调用写/执行工具也直接拒绝
    if review_mode() and name not in REVIEW_ALLOWED_TOOLS:
        return {
            "messages": [
                ToolMessage(
                    content=f"error: review mode is read-only; tool not allowed: {name}",
                    tool_call_id=tool_call["id"],
                )
            ]
        }

    # 自进化模式:白名单外的 bash 与后台任务/MCP/子代理直接拒绝(不进入审批流程;
    # 即使工具实现被改掉,这里仍会兜底拦截)。
    if evolution_mode():
        if name == "bash":
            blocked = check_evolution_bash_command(str(tool_call["args"].get("cmd") or ""))
            if blocked:
                return {
                    "messages": [
                        ToolMessage(content=f"error: {blocked}", tool_call_id=tool_call["id"])
                    ]
                }
        elif name == "job_start":
            return {
                "messages": [
                    ToolMessage(
                        content="error: evolution mode does not allow background jobs",
                        tool_call_id=tool_call["id"],
                    )
                ]
            }
        elif name == "subagent":
            return {
                "messages": [
                    ToolMessage(
                        content="error: evolution mode does not allow subagent tool calls",
                        tool_call_id=tool_call["id"],
                    )
                ]
            }
        elif mcp.is_mcp_tool(name) or name.startswith(MCP_APPROVAL_PREFIX):
            return {
                "messages": [
                    ToolMessage(
                        content="error: evolution mode does not allow MCP tools",
                        tool_call_id=tool_call["id"],
                    )
                ]
            }

    # 人工审批闸门:开关打开时,bash / write / edit / job_start 以及 MCP 动态工具
    # 必须经用户批准才执行。
    # 这个 interrupt 调用位置固定,只有「本次运行是否开启审批」决定要不要弹窗
    # (开关在运行期不变时配对稳定——LangGraph 按调用顺序把 resume 值配给
    # interrupt(),恢复时该调用直接拿到 approve/reject,不会重复弹窗)。
    # 注意:如果 checkpoint 里已经有待审批的挂起,恢复运行必须保持闸门开启,
    # 否则那个 resume 值没有 interrupt() 去消费(见 api/worker.py)。
    needs_approval, approval_switch = begin_approval_interrupt(name)
    if needs_approval:
        # 与 pending_intent 配对:暂停时 interrupt 抛出 GraphInterrupt,不会走到 end;
        # 恢复时 interrupt 返回决定后才清除意图标记。
        decision = interrupt(
            {
                "reason": "approval",
                "node": "tool_node",
                "tool_call_id": tool_call["id"],
                "name": name,
                "args": tool_call["args"],
            }
        )
        end_approval_interrupt(approval_switch)
        if decision != "approve":
            # 拒绝也要回一条 ToolMessage:AI 的每个 tool_call 都必须有配对结果,
            # 否则下一轮请求模型 API 会返回 400
            return {
                "messages": [
                    ToolMessage(content=REJECTED_TOOL_RESULT, tool_call_id=tool_call["id"])
                ]
            }

    # 写入/编辑前记录文件快照(用于按助手消息一键回滚;失败静默跳过)
    thread_id = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
    pending_snapshot = None
    if thread_id and name in ("write", "edit"):
        message_id = _issuing_message_id(state["messages"], str(tool_call["id"]))
        if message_id:
            pending_snapshot = snapshots.begin_record(
                thread_id, message_id, name, tool_call["args"]
            )

    tool = tools_by_name.get(name)
    if tool is None:
        observation = f"error: unknown tool: {name}"
    else:
        try:
            observation = tool.invoke(tool_call["args"])
        except Exception as err:
            # 单个工具失败也必须返回 ToolMessage,否则历史会缺少配对结果
            observation = f"error: tool {name} failed: {type(err).__name__}: {err}"
    snapshots.finish_record(pending_snapshot, observation)

    # 工具执行期间用户按了暂停(例如 bash 进程组已被中止):结果作废,在这里 interrupt,
    # 恢复时会重新执行同一个 tool_call,而不是把它当成已取消的工具结果。
    # 只在"工具确实被中止"时作废:如果工具已经跑完(暂停信号只是迟到,例如命令刚结束
    # 用户才点停止),就提交这个真实结果,避免恢复后把已经生效的操作再执行一次;
    # 暂停挂起点留到下一个节点入口(tool_node/llm_call 的入口 interrupt)去建立。
    if is_cancelled() and observation == CANCELLED_TOOL_RESULT:
        interrupt(
            {"reason": "stopped by user", "node": "tool_node", "tool_call_id": tool_call["id"]}
        )

    # 大工具输出外部化到 data/scratch/<session>/<tool_call_id>.txt;历史只留摘要+路径,
    # 模型需要完整内容时可用 read 按路径回读。写入失败时降级为有限截断并附原因。
    if observation != CANCELLED_TOOL_RESULT:
        try:
            observation = offload.maybe_offload(
                name,
                observation,
                session_id=thread_id or current_session_id(),
                tool_call_id=str(tool_call.get("id") or ""),
            )
        except Exception as err:
            from nanocode_core.common.text import middle_truncate

            observation = (
                middle_truncate(str(observation), 4000)
                + f"\n[Output offload failed: {type(err).__name__}: {err}]"
            )

    return {
        "messages": [
            ToolMessage(content=observation, tool_call_id=tool_call["id"], name=name)
        ]
    }


def verify_node(state: dict):
    """负反馈闭环:本轮工具执行完后检查工作区改动。

    无改动直接回模型;有改动则 compileall + evals + 条件式前端 build,通过自动
    commit,失败回滚到 base_commit 并把失败原因写入 lessons.md。base_commit /
    base_status 由受保护的入口层(worker/cli)在新一轮开始时记录;验证逻辑本身
    在受保护的 verify.py 里。
    """
    from nanocode_core.agent import verify

    result = verify.run_verify(
        state.get("base_commit") or "",
        workspace(),
        base_status=state.get("base_status") or "",
        strict=evolution_mode(),
    )
    # 同一轮里重复的 skipped/blocked(例如非项目工作区每次工具后都跳过)只提示一次
    previous = state.get("verify")
    if (
        isinstance(previous, dict)
        and result.get("status") in ("skipped", "blocked")
        and previous.get("status") == result.get("status")
        and previous.get("reason") == result.get("reason")
    ):
        result["silent"] = True

    update: dict = {"verify": result}
    notes: list[SystemMessage] = []
    quality_note = ""
    if (
        not evolution_mode()
        and not review_mode()
        and result.get("status") not in ("rolled_back", "blocked")
    ):
        batch_names = _batch_tool_names(state)
        if (batch_names & {"write", "edit"}) and "verify" not in batch_names:
            gate = quality_gate.run_quality_gate(
                workspace(), source="auto", auto_only=True
            )
            if not gate.get("skipped") and not gate.get("ok"):
                quality_note = str(gate.get("summary") or "[verify] failed")
    if result.get("status") == "rolled_back":
        lessons.record_failure(result)
    # evolution failure ends the turn; user decides next step.
    # 自进化模式是一次单闭环:verify 失败回滚(或被阻断)后直接给出一条不带
    # tool_calls 的 AIMessage,after_verify 检测到后自然走 END,本轮不再回到
    # 模型自动重试;非自进化模式仍回 agent,由模型决定下一步。
    if evolution_mode() and result.get("status") in ("rolled_back", "blocked"):
        update["messages"] = [AIMessage(content=_evolution_failure_text(result))]
        return update
    if quality_note:
        notes.append(SystemMessage(content=f"[quality-gate] FAILED\n{quality_note}"))
    note = verify.feedback(result)
    if note and not result.get("silent"):
        # SystemMessage:模型能看到验证结论,前端历史还原不会把它当成助手发言
        notes.append(SystemMessage(content=note))
    if notes:
        update["messages"] = notes
    return update


def _evolution_failure_text(result: dict) -> str:
    """自进化失败时直接结束本轮给用户看的最终消息(含原因与回滚说明)。"""
    status = result.get("status")
    if status == "rolled_back":
        commit = str(result.get("base") or "HEAD")[:7]
        text = (
            f"自进化验证失败，本轮修改已全部回滚到 {commit}。\n"
            f"原因：{result.get('reason') or 'unknown'}"
        )
        detail = str(result.get("detail") or "").strip()
        if detail:
            text += f"\n{detail}"
        return text + "\n本轮已结束，未保留任何修改。如需继续，请由你决定是否重新发起进化需求。"
    return (
        f"自进化验证被阻断：{result.get('reason') or 'unknown'}。\n"
        "本轮未提交也未回滚任何修改，本轮已结束。请先清理工作区，再由你决定是否重新发起进化需求。"
    )


def limit_node(state: dict):
    """步数预算用尽时收尾:为未执行的工具调用补上结果,再追加一条说明。

    补 ToolMessage 是为了保持历史合法(AIMessage 的每个 tool_call 都必须有配对结果),
    否则下一轮请求模型 API 会返回 400。
    """
    last_message = state["messages"][-1]
    results = [
        ToolMessage(content=SKIPPED_TOOL_RESULT, tool_call_id=call["id"])
        for call in last_message.tool_calls
    ]
    return {"messages": [*results, AIMessage(content=STEP_LIMIT_NOTICE)]}


# ---------------------------------------------------------------- 路由
def should_continue(state: MessagesState) -> Literal["tool_node", "limit_node", "__end__"]:
    """Decide if we should continue the loop or stop based upon whether the LLM made a tool call"""

    messages = state["messages"]
    last_message = messages[-1]

    # If the LLM makes a tool call, then perform an action
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        # 已请求暂停:交给 tool_node 入口 interrupt,保住这个挂起点
        if is_cancelled():
            return "tool_node"
        # 步数预算按本轮计数(state.llm_calls 在收到 HumanMessage 时重置为 1);
        # 用状态里的计数而不是数消息,压缩历史删掉消息也不会把预算清零
        if state.get("llm_calls", 0) >= MAX_LLM_CALLS:
            return "limit_node"
        return "tool_node"

    # Otherwise, we stop (reply to the user); END 的值即 "__end__"
    return "__end__"


def route_entry(state: MessagesState) -> Literal["compact_node", "llm_call"]:
    """图入口:需要压缩(手动请求或用量超阈值)就先压缩,否则直接调用模型"""
    return "compact_node" if needs_compaction(state) else "llm_call"


def after_compact(state: MessagesState) -> Literal["llm_call", "__end__"]:
    """手动压缩是一次性操作,压完就结束;自动压缩则继续本轮对话"""
    compaction = state.get("compaction") or {}
    return "__end__" if compaction.get("manual") else "llm_call"


def after_tool_node(
    state: MessagesState,
) -> Literal["tool_node", "verify_node"]:
    """还有未执行的 tool_call 就继续下一个;一批工具执行完进入 verify"""
    if pending_tool_call(state["messages"]) is not None:
        return "tool_node"
    return "verify_node"


def after_verify(state: MessagesState) -> Literal["compact_node", "llm_call", "__end__"]:
    """验证完:若 verify 直接给出最终 AIMessage(自进化失败即结束)则走 END,
    否则视上下文用量决定压缩或回到模型"""
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and not last.tool_calls:
        # evolution failure ends the turn; user decides next step.
        return "__end__"
    # 工具输出往往一次就顶掉几万 token,所以每轮工具执行完都检查一次用量
    if needs_compaction(state):
        return "compact_node"
    return "llm_call"


# ---------------------------------------------------------------- 组图
def build_graph():
    # 注：下行 ignore 为 ty 误报——typing.TypedDict 运行时具备
    # __required_keys__/__optional_keys__，满足 StateGraph 的 StateLike bound
    builder = StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]

    builder.add_node("llm_call", llm_call)
    builder.add_node("tool_node", tool_node)
    builder.add_node("verify_node", verify_node)
    builder.add_node("limit_node", limit_node)
    builder.add_node("compact_node", compact_node)

    builder.add_conditional_edges(START, route_entry, ["compact_node", "llm_call"])
    builder.add_conditional_edges("compact_node", after_compact, ["llm_call", END])
    builder.add_conditional_edges(
        "llm_call", should_continue, ["tool_node", "limit_node", END]
    )
    builder.add_conditional_edges(
        "tool_node", after_tool_node, ["tool_node", "verify_node"]
    )
    builder.add_conditional_edges(
        "verify_node", after_verify, ["compact_node", "llm_call", END]
    )
    builder.add_edge("limit_node", END)
    return builder


# checkpointer 来自 storage:SqliteSaver,按 thread_id 把每步状态写入
# SQLite(项目根目录 data/nanocode.db),进程重启后历史与中断点仍在,支持中断后续跑
agent = build_graph().compile(checkpointer=checkpointer)
