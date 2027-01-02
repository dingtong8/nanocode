"""模型客户端、系统提示词与 llm_call 节点。"""

import logging
import threading
from typing import Any, cast

from langchain.chat_models import init_chat_model
from langchain.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.messages import AIMessageChunk
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from nanocode_core import config, storage
from nanocode_core.agent import review
from nanocode_core.agent.history import ensure_tool_results, microcompact_messages
from nanocode_core.agent.lessons import build_lessons_prompt
from nanocode_core.agent.skills import build_skills_prompt
from nanocode_core.agent.tools import tools
from nanocode_core.common.runtime import (
    current_reasoning_effort,
    current_session_id,
    evolution_mode,
    is_cancelled,
    review_mode,
    verify_command_mode,
    workspace,
)
from nanocode_core.settings import (
    BASH_TIMEOUT,
    COMPLETION_MAX_TOKENS,
    CONTEXT_WINDOW,
    DEFAULT_REASONING_EFFORT,
    MAX_INPUT_TOKENS,
    MODEL,
    REASONING_EFFORTS,
    REVIEW_ALLOWED_TOOLS,
    SOFT_COMPACT_RATIO,
    SUMMARY_MAX_TOKENS,
)

log = logging.getLogger(__name__)

# 模型客户端按「当前生效的 API Key」延迟构造并缓存:key 来自 config.effective_api_key()
# (网页端配置面板保存的值优先,其次环境变量 DEEPSEEK_API_KEY)。这样在网页端换 key
# 立刻生效,不用重启服务;同一个 key 仍然复用同一个客户端实例。
_models: dict[tuple[str, str, int | None], Any] = {}
_models_lock = threading.Lock()


def chat_model(max_tokens: int | None = None):
    """按当前生效的 API Key 取聊天模型(同 key/base 复用缓存)"""
    key = config.effective_api_key()
    if not key:
        raise RuntimeError(
            "未配置 DeepSeek API Key:请在左侧「配置」面板填写,"
            f"或设置环境变量 {config.ENV_KEY}"
        )
    cache_key = (key, config.api_base(), max_tokens)
    with _models_lock:
        cached = _models.get(cache_key)
        if cached is None:
            kwargs: dict[str, Any] = {
                "api_key": key,
                "api_base": f"{config.api_base()}/v1",
                # 流式调用必须拿到最终 usage chunk(LangChain 会据此发
                # stream_options={"include_usage": True});非流式请求不受影响
                "stream_usage": True,
            }
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            cached = init_chat_model(MODEL, **kwargs)
            # key 变了以后旧实例不会被命中,这里顺手清掉,免得缓存无限增长
            for stale in [k for k in _models if k[0] != key]:
                _models.pop(stale, None)
            _models[cache_key] = cached
        return cached


def active_tools():
    """当前模式可用的工具列表:Review 模式只暴露只读白名单。"""
    if review_mode():
        return [tool for tool in tools if tool.name in REVIEW_ALLOWED_TOOLS]
    return tools


def model_with_tools():
    """当前生效 key 对应的、已绑定工具集的模型(每次运行取一次,换 key 即可生效)"""
    from nanocode_core.agent import mcp

    mcp.refresh_if_changed()  # 配置文件变化时重载 MCP 动态工具
    return chat_model().bind_tools(active_tools())


def model_for_effort(effort: str):
    """按思考强度取要用的模型。

    默认强度直接用 model_with_tools(不传 reasoning_effort 就是 DeepSeek 的默认行为,
    和显式传 high 等价);其余强度临时绑定 reasoning_effort 参数。
    """
    bound = model_with_tools()
    if effort in REASONING_EFFORTS and effort != DEFAULT_REASONING_EFFORT:
        return bound.bind(reasoning_effort=effort)
    return bound


def summary_model():
    """摘要用的模型(独立 max_tokens;同样跟随当前生效的 API Key)"""
    return chat_model(max_tokens=SUMMARY_MAX_TOKENS)


def completion_model():
    """输入框补全用的轻量模型(独立 max_tokens、关闭思考降低延迟;同 key 复用缓存)"""
    return chat_model(max_tokens=COMPLETION_MAX_TOKENS).bind(reasoning_effort="none")


def prune_own_checkpoints(run_config: RunnableConfig | None) -> None:
    """顺手清掉本会话较早的 checkpoint(每步都存整份状态,一轮 200 步能写出几百 MB)。

    放在 llm_call 里做:一轮里每一步都会经过这里,所以运行中途也不会堆起来。
    只保留最近若干个,当前正在用的那个是最新的,不会被删掉。
    """
    try:
        thread_id = ((run_config or {}).get("configurable") or {}).get("thread_id")
        if thread_id:
            storage.prune_checkpoints(str(thread_id))
    except Exception:
        pass  # 清理只是省空间,失败不影响对话


def llm_call(state: dict, config: RunnableConfig | None = None):
    """LLM decides whether to call a tool or not"""

    last = state["messages"][-1]
    new_round = isinstance(last, HumanMessage)
    llm_calls = 1 if new_round else state.get("llm_calls", 0) + 1
    prune_own_checkpoints(config)

    # 已请求暂停:在此 interrupt,当前节点不产生结果;resume 时从这里重新调用模型
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "llm_call"})

    # Review 模式先检查 git 状态:无 git / 无未提交改动时不调用模型,直接给出清晰提示
    if new_round and review_mode():
        can_review, notice = review.precheck(workspace())
        if not can_review:
            return {"messages": [AIMessage(content=notice)], "llm_calls": llm_calls}

    # /verify 斜杠命令:运行普通模式独立验收(不回滚/不提交);通过则直接返回摘要,
    # 失败则把结构化摘要作为 SystemMessage 放进 prompt,让模型在同一轮继续修复。
    verify_summary = ""
    if new_round:
        verify_requested, verify_with_ui = verify_command_mode()
        if verify_requested:
            from nanocode_core.agent import verify as verify_checks

            check_result = verify_checks.run_project_checks(
                workspace(), with_ui=verify_with_ui, web=verify_with_ui
            )
            summary = str(
                check_result.get("summary")
                or ("[verify] PASS" if check_result.get("ok") else "[verify] FAILED")
            )
            if check_result.get("ok"):
                return {"messages": [AIMessage(content=summary)], "llm_calls": llm_calls}
            verify_summary = summary

    # 微压缩:保留最近 N 条工具结果完整,旧的大结果一行化(保留外部化路径);
    # 接近软预算/最大输入预算时更激进(只保留最近 2 条)。
    from nanocode_core.agent.usage import (
        context_usage,
        extract_usage,
        stream_with_usage,
    )

    summary_text = str(state.get("summary") or "")
    usage_before = context_usage(
        state["messages"], summary_text, state.get("compaction")
    )
    soft_limit = min(CONTEXT_WINDOW * SOFT_COMPACT_RATIO, MAX_INPUT_TOKENS)
    if usage_before["tokens"] >= MAX_INPUT_TOKENS:
        keep_tools = 0  # 已超单轮输入预算:所有旧工具结果一行化
    elif usage_before["tokens"] >= soft_limit:
        keep_tools = 2
    else:
        keep_tools = None
    thread_id = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
    current_messages, compacted_changes = microcompact_messages(
        state["messages"],
        thread_id or current_session_id(),
        keep_tool_results=keep_tools,
        persist=True,
    )

    # Prompt 缓存友好:第一条 SystemMessage 是字节稳定的固定前缀(系统提示词+工具定义);
    # 摘要/验证等动态内容放在其后的独立消息里,不污染稳定前缀。
    prompt = [SystemMessage(content=build_system_prompt())]
    if summary_text:
        prompt.append(SystemMessage(content=build_summary_prompt(summary_text)))
    if verify_summary:
        prompt.append(SystemMessage(content=verify_summary))
    prompt += ensure_tool_results(current_messages)

    # 自己消费流式 chunk:每个 chunk 之间检查停止信号,用户暂停时立即关闭流并 interrupt,
    # 不会继续跑完整个模型输出;累积出的消息保留流式 chunk 的 id,避免重复发送 token。
    # 思考强度按本次运行设置取(默认不传 reasoning_effort,即 DeepSeek 的默认 high)。
    # 所有流式调用统一经 stream_with_usage 包装:正常结束记录 API usage,
    # 用户中止/断流记录 incomplete + 已获取部分,不使用本地字符估算。
    def _check_cancel(_chunk=None) -> None:
        if is_cancelled():
            interrupt({"reason": "stopped by user", "node": "llm_call"})

    call_type = (
        "verify" if verify_summary else ("review" if review_mode() else "chat")
    )
    full = stream_with_usage(
        model_for_effort(current_reasoning_effort()),
        prompt,
        session_id=thread_id or current_session_id(),
        model_name=MODEL,
        call_type=call_type,
        on_chunk=_check_cancel,
        before_finalize=_check_cancel,
    )

    if full is None:
        response = AIMessage(content="")
    else:
        acc = cast(AIMessageChunk, full)
        response = AIMessage(
            content=acc.content,
            tool_calls=acc.tool_calls,
            invalid_tool_calls=acc.invalid_tool_calls,
            id=acc.id,
            additional_kwargs=acc.additional_kwargs,
            response_metadata=acc.response_metadata,
            # usage 必须带上:上下文占用用它作锚点(真实的提示词 token 数)
            usage_metadata=acc.usage_metadata,
        )

    # Token 用量/缓存命中日志(持久化已由 stream_with_usage 统一完成)
    usage = extract_usage(
        getattr(response, "usage_metadata", None),
        getattr(response, "response_metadata", None),
    )
    log.info(
        "llm_call tokens: input=%d output=%d cache_read=%d cache_creation=%d cache_hit=%.1f%%",
        usage["input_tokens"],
        usage["output_tokens"],
        usage["cache_read"],
        usage["cache_creation"],
        usage["cache_hit_rate"],
    )

    updates = []
    if verify_summary:
        updates.append(SystemMessage(content=verify_summary))
    updates.extend(compacted_changes)
    updates.append(response)
    return {"messages": updates, "llm_calls": llm_calls}


EVOLUTION_PROMPT = (
    "\n\n## Self-evolution mode\n"
    "You are in SELF-EVOLUTION MODE. The user's message is a feature request for this "
    "project itself. Your goal is to modify this project's EVOLVABLE_PATHS "
    "(nanocode.py, web_server.py, nanocode_core/agent/tools/, nanocode_core/agent/llm.py, "
    "frontend/src/) to satisfy the request.\n"
    "- First use read / grep / glob to understand the existing implementation, then make "
    "the smallest patch with edit / write.\n"
    "- Do NOT run git add / commit / reset yourself: verify_node automatically runs "
    "compileall + evals (and npm run build when frontend/ changed), commits on success, "
    "or rolls everything back to the round's base commit on failure.\n"
    "- If verification fails, all changes of this round are rolled back and the turn ends "
    "immediately with the failure reason; the user decides whether to start another "
    "evolution. Do not retry in the same turn.\n"
    "- Only edit files inside EVOLVABLE_PATHS. Never attempt to modify protected paths "
    "(safety.py, verify.py, acceptance.py, quality_gate.py, lessons.py, graph.py, "
    "settings.py, api/, storage/, common/, evals/, data/, pyproject.toml, uv.lock, .git/ ...): "
    "write/edit rejects them.\n"
    "- MCP tools (mcp__*), subagent and background jobs are disabled in evolution mode; "
    "custom verify.toml commands are not run here — the built-in verify chain covers "
    "compileall + evals + frontend build.\n"
    "- bash in this mode only allows a small read-only/verify whitelist (git status/diff/"
    "log/show/ls-files, ls, pwd, uv run python -m compileall ..., "
    "uv run python evals/runner.py --json). No shell redirection or arbitrary commands; "
    "use write/edit to change files. Other shell commands are rejected, not approved.\n"
    "- If the user's request is only a question or discussion and needs no code change, "
    "answer normally without modifying any file."
)


def build_summary_prompt(summary: str) -> str:
    """压缩摘要消息(独立于稳定系统前缀,压缩后才变化,避免破坏前缀缓存)。"""
    return (
        "## Summary of earlier conversation\n"
        "The messages below are the recent part of the session. Earlier history was\n"
        "compacted into this summary — treat it as established context:\n\n"
        f"{summary}"
    )


def build_system_prompt(summary: str = "") -> str:
    """稳定系统提示词前缀;动态摘要默认由独立的 summary SystemMessage 携带。

    保留 summary 参数仅用于向后兼容直接调用方;llm_call 不把 summary 放进系统前缀。
    """
    prompt = (
        "You are a coding agent. You help the user read, write and refactor code.\n"
        f"Working directory: {workspace()}\n"
        "Prefer read/grep/glob to understand code before editing. For large files use\n"
        "read with offset/limit to page through line ranges instead of loading everything.\n"
        "Use the todo tool to plan and track multi-step work.\n"
        "Use edit for precise changes (prefer minimal edit over rewriting whole files);\n"
        "verify with bash (e.g. run tests) when useful. Large tool outputs are offloaded to\n"
        "data/scratch and summarized with a path you can re-read using read when needed.\n"
        "Use web_search for up-to-date or external information (library docs, releases, error\n"
        "messages, API references) and web_fetch to read a specific page in full. Cite the\n"
        "URLs you used. Do not use web tools when local files already answer the question.\n"
        "After changing code, call verify to run the project's test/build quality gate and fix\n"
        "failures before finishing. Use subagent for bounded isolated subtasks or patch proposals\n"
        "instead of bloating this conversation.\n"
        "For long-running processes (dev servers, watchers: npm run dev, vite, uvicorn, ...)\n"
        "use job_start instead of bash — bash waits for the command and times out after\n"
        f"{BASH_TIMEOUT}s. Manage them with job_list / job_logs / job_stop."
    )
    if evolution_mode():
        prompt += EVOLUTION_PROMPT
    if review_mode():
        prompt += review.REVIEW_PROMPT
    lessons = build_lessons_prompt()
    if lessons:
        prompt += "\n\n" + lessons
    skills_prompt = build_skills_prompt()
    if skills_prompt:
        prompt += "\n\n" + skills_prompt
    if summary:
        prompt += "\n\n" + build_summary_prompt(summary)
    return prompt
