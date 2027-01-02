"""命令行交互入口:python -m nanocode_core.cli(或根目录 nanocode.py / agent.py)。

支持 /q 退出、/c 清空会话、/resume 从检查点继续、/compact [重点] 主动压缩、
/review [重点] 只读审查当前 git diff、/verify [--with-ui] 普通模式独立验收;
需要人工审批时在终端里询问。
"""

import uuid
from typing import Any, Mapping

from langchain.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from nanocode_core.agent import RECURSION_LIMIT, agent, review, verify
from nanocode_core.common.runtime import (
    reset_review_mode,
    reset_session_id,
    reset_verify_command,
    set_review_mode,
    set_session_id,
    set_verify_command,
    workspace,
)
from nanocode_core.settings import MODEL


def cli_config(thread_id: str) -> RunnableConfig:
    return {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": RECURSION_LIMIT,
    }


def pending_approval_of(result: Mapping[str, Any]) -> dict | None:
    """从 invoke 的返回结果里取出待审批的请求(没有则返回 None)。"""
    for intr in result.get("__interrupt__") or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            return value
    return None


def describe_approval(request: dict) -> str:
    """把待审批的工具调用渲染成终端可读的形式。"""
    name = str(request.get("name") or "")
    args = request.get("args") or {}
    if name == "bash":
        return f"命令: {args.get('cmd', '')}"
    if name == "job_start":
        return f"后台启动: {args.get('cmd', '')}"
    path = args.get("path", "")
    if name == "write":
        content = str(args.get("content", ""))
        preview = (
            content if len(content) <= 800 else content[:800] + f"…(共 {len(content)} 字符)"
        )
        return f"写入文件: {path}\n{preview}"
    if name == "edit":
        return (
            f"编辑文件: {path}\n"
            f"- {args.get('old_text', '')}\n"
            f"+ {args.get('new_text', '')}"
        )
    return f"{name}({args})"


def ask_approval(request: dict) -> str:
    """命令行下询问是否批准;返回 approve / reject。"""
    print(f"\n⏺ 需要人工审批: {request.get('name')}")
    print(f"  {describe_approval(request)}")
    try:
        answer = input("  批准执行? [y/N] ").strip().lower()
    except (KeyboardInterrupt, EOFError):
        return "reject"
    return "approve" if answer in ("y", "yes") else "reject"


def run_compact(config: RunnableConfig, focus: str) -> None:
    """主动压缩:/compact [重点提示],与网页端的「压缩上下文」按钮等价"""
    result = agent.invoke({"compact_request": {"focus": focus}}, config=config)
    compaction = result.get("compaction") or {}
    if compaction.get("skipped"):
        print("⏺ 历史太短,没有可压缩的内容")
    else:
        print(
            f"⏺ 已压缩 {compaction.get('summarized', 0)} 条旧消息"
            f",上下文 {compaction.get('tokens_before', 0)} → "
            f"{compaction.get('tokens_after', 0)} tokens"
        )


def new_thread() -> tuple[str, RunnableConfig]:
    thread_id = f"cli-{uuid.uuid4().hex[:8]}"
    return thread_id, cli_config(thread_id)


def run_once(input_state: Any, config: RunnableConfig) -> dict | None:
    """跑一轮并逐个处理人工审批;Ctrl+C 时保留 checkpoint 并返回 None。"""
    thread_id = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
    token = set_session_id(thread_id)
    try:
        result = agent.invoke(input_state, config=config)
        while (request := pending_approval_of(result)) is not None:
            result = agent.invoke(
                Command(resume=ask_approval(request)), config=config
            )
        return result
    except KeyboardInterrupt:
        print("\n⏸ 已暂停(检查点已保存)。输入 /resume 继续,/c 清空,/q 退出。")
        return None
    finally:
        reset_session_id(token)


def main() -> None:
    print(f"nanocode | {MODEL} | {workspace()}")
    # 历史由 checkpointer 管理,每轮只传新增的用户消息;每次启动用新 thread_id,
    # /c 也换一个 thread_id 开启全新会话(并清掉旧会话的 checkpoint)
    thread_id, config = new_thread()
    while True:
        try:
            user_input = input("\n❯ ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not user_input:
            continue
        if user_input in ("/q", "exit"):
            break
        if user_input == "/c":
            try:
                agent.checkpointer.delete_thread(thread_id)
            except Exception:
                pass
            thread_id, config = new_thread()
            print("⏺ 已清空会话")
            continue
        if user_input == "/compact" or user_input.startswith("/compact "):
            try:
                run_compact(config, user_input[len("/compact") :].strip())
            except KeyboardInterrupt:
                print("\n⏸ 已暂停(检查点已保存)。输入 /resume 继续。")
            except Exception as err:
                print(f"⏺ 错误: {type(err).__name__}: {err}")
            continue

        if user_input == "/resume":
            state = agent.get_state(config)
            if not (state and state.next):
                print("⏺ 没有可恢复的中断点")
                continue
            result = run_once(None, config)
        else:
            # 新一轮:记录 git 基点与初始 dirty 状态,供 verify 回滚/干净度检查;
            # /review 进入只读 Review 模式;/verify 运行普通模式独立验收
            cwd = workspace()
            is_review, _ = review.parse_review_command(user_input)
            is_verify, verify_ui = verify.parse_verify_command(user_input)
            token = set_review_mode(True) if is_review else None
            verify_token = (
                set_verify_command(True, verify_ui) if is_verify else None
            )
            try:
                result = run_once(
                    {
                        "messages": [HumanMessage(content=user_input)],
                        "base_commit": verify.git_head(cwd),
                        "base_status": verify.git_status(cwd),
                        "verify": None,
                    },
                    config,
                )
            finally:
                if token is not None:
                    reset_review_mode(token)
                if verify_token is not None:
                    reset_verify_command(verify_token)
        if result is None:
            continue
        messages = result.get("messages") or []
        if not messages:
            continue

        # 只回显最终回复(无 tool_calls 的最后一条 AI 消息)
        final = messages[-1]
        if getattr(final, "content", None):
            print(f"\n⏺ {final.content}")


if __name__ == "__main__":
    main()
