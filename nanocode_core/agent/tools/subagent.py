"""极简子代理工具:在隔离上下文/消息历史里运行有界子任务,只返回摘要与变更提案。

- readonly:只能使用 read/grep/glob/load_skill;
- readwrite:额外允许 write/edit,但写操作只记录为 proposed patch(不落盘),
  由主 Agent 决定是否应用到工作区(继续走主 Agent 的 write/edit 与审批/安全边界);
- 禁止递归创建 subagent(最大深度 1);
- 超时/异常/无 API Key 都返回可读错误,不中断主 Agent loop。
"""

import contextvars
import difflib
import threading
import time
import uuid
from pathlib import Path

from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain.tools import tool

from nanocode_core.common.runtime import (
    current_session_id,
    emit_event,
    evolution_mode,
    is_cancelled,
    reset_subagent_depth,
    set_subagent_depth,
    subagent_depth,
    tool_requires_approval,
    workspace,
)
from nanocode_core.common.text import message_text, middle_truncate
from nanocode_core.safety import check_write_path
from nanocode_core.settings import (
    CANCELLED_TOOL_RESULT,
    SUBAGENT_DEFAULT_STEPS,
    SUBAGENT_DEFAULT_TIMEOUT,
    SUBAGENT_FULL_RESULT_MAX_CHARS,
    SUBAGENT_MAX_STEPS,
    SUBAGENT_MAX_TIMEOUT,
    SUBAGENT_RESULT_MAX_CHARS,
    SUBAGENT_TOOL_RESULT_MAX_CHARS,
)

READONLY_TOOLS = ("read", "grep", "glob", "load_skill")
READWRITE_TOOLS = (*READONLY_TOOLS, "write", "edit")
PROPOSAL_PREVIEW_CHARS = 2500


def _format_numbered(content: str, limit: int = 2000) -> str:
    lines = content.splitlines()
    selected = lines[:limit]
    numbered = [f"{i + 1}: {line}" for i, line in enumerate(selected)]
    if len(lines) > limit:
        numbered.append(f"... [{len(lines) - limit} more lines]")
    return "\n".join(numbered) or "(empty)"


class _ProposalStore:
    """记录 readwrite 子代理的 write/edit 提案(不写磁盘)。"""

    def __init__(self) -> None:
        self.originals: dict[str, str | None] = {}
        self.proposed: dict[str, str] = {}

    def current(self, rel: str, target: Path) -> str | None:
        if rel in self.proposed:
            return self.proposed[rel]
        if rel in self.originals:
            return self.originals[rel]
        try:
            original = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            original = None
        self.originals[rel] = original
        return original

    def write(self, rel: str, target: Path, content: str) -> str:
        if rel not in self.originals:
            self.current(rel, target)
        self.proposed[rel] = content
        return f"proposed write to {rel} ({len(content)} chars); NOT applied yet"

    def edit(self, rel: str, target: Path, old_text: str, new_text: str, replace_all: bool) -> str:
        current = self.current(rel, target)
        if current is None:
            return f"error: file not found: {rel}"
        count = current.count(old_text)
        if count == 0:
            return f"error: old_text not found in {rel}"
        if count > 1 and not replace_all:
            return f"error: old_text matches {count} times in {rel}; make it unique or set replace_all=True"
        updated = current.replace(old_text, new_text) if replace_all else current.replace(old_text, new_text, 1)
        self.proposed[rel] = updated
        return f"proposed edit to {rel} ({count if replace_all else 1} replacement{'s' if replace_all and count > 1 else ''}); NOT applied yet"

    def patches(self) -> str:
        chunks: list[str] = []
        for rel, content in sorted(self.proposed.items()):
            original = self.originals.get(rel)
            before = (original or "").splitlines()
            after = content.splitlines()
            diff = list(
                difflib.unified_diff(
                    before,
                    after,
                    fromfile=rel if original is not None else f"/dev/null ({rel})",
                    tofile=rel,
                    lineterm="",
                    n=2,
                )
            )
            text = "\n".join(diff) if diff else "(no textual difference)"
            if len(text) > PROPOSAL_PREVIEW_CHARS:
                text = text[:PROPOSAL_PREVIEW_CHARS] + "\n... [patch truncated]"
            chunks.append(text)
        return "\n\n".join(chunks)


def _relative_target(path: str) -> tuple[str, Path, str]:
    target, error = check_write_path(path)
    if error:
        return "", Path(), error
    root = Path(workspace()).resolve()
    try:
        rel = Path(target).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return "", Path(), f"path is outside the workspace: {path}"
    return rel, Path(target), ""


def _dispatch_tool(name: str, args: dict, allowed: dict, store: _ProposalStore | None):
    """在子代理内执行一次工具调用;返回 (结果文本, 访问过的文件路径)。"""
    if name not in allowed:
        return f"error: tool not available to subagent: {name}", None
    # fail-closed:审批工具绝不能在子代理内直接执行。readwrite 的 write/edit 仅记录
    # 不落盘提案,真正应用必须回到主 Agent 的统一审批闸门;其余审批工具一律拒绝。
    if tool_requires_approval(name) and not (
        store is not None and name in ("write", "edit")
    ):
        return f"error: approval-required tool cannot execute inside subagent: {name}", None
    if name == "read" and store is not None:
        path = str(args.get("path") or "")
        if path and path in store.proposed:
            return _format_numbered(store.proposed[path]), path
    if name == "write" and store is not None:
        path = str(args.get("path") or "")
        content = args.get("content")
        if not path or not isinstance(content, str):
            return "error: write requires path and content", None
        rel, target, error = _relative_target(path)
        if error:
            return f"error: {error}", None
        return store.write(rel, target, content), rel
    if name == "edit" and store is not None:
        path = str(args.get("path") or "")
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        if not path or not isinstance(old_text, str) or not isinstance(new_text, str):
            return "error: edit requires path, old_text and new_text", None
        rel, target, error = _relative_target(path)
        if error:
            return f"error: {error}", None
        result = store.edit(
            rel, target, old_text, new_text, bool(args.get("replace_all"))
        )
        return result, rel
    try:
        result = allowed[name].invoke(args)
    except Exception as err:
        return f"error: tool {name} failed: {type(err).__name__}: {err}", None
    result_text = str(result)
    artifact = None
    if name == "read":
        path = args.get("path")
        artifact = path if isinstance(path, str) else None
    elif name in ("grep", "glob"):
        path = args.get("path")
        artifact = path if isinstance(path, str) and path != "." else None
    return result_text, artifact


def _run_loop(
    task: str,
    mode: str,
    max_steps: int,
    timeout: float,
    store: _ProposalStore | None,
    state: dict,
) -> None:
    depth_token = set_subagent_depth(subagent_depth() + 1)
    try:
        from nanocode_core.agent import llm
        from nanocode_core.agent.tools import tools_by_name

        names = READWRITE_TOOLS if mode == "readwrite" else READONLY_TOOLS
        allowed = {name: tools_by_name[name] for name in names if name in tools_by_name}
        model = llm.chat_model().bind_tools(list(allowed.values()))
        guidance = (
            "You are a bounded subagent working on ONE delegated task. Use only the "
            "provided tools, never create nested subagents, and keep your final answer "
            "concise: a short summary, key files/lines, and findings.\n"
            f"Mode: {mode}. "
        )
        if mode == "readonly":
            guidance += "Read-only investigation: do not attempt to modify files."
        else:
            guidance += (
                "Read-write proposals: write/edit calls are captured as proposed patches "
                "and are NOT applied to disk. Make minimal edits and summarize the patch."
            )
        messages: list = [
            SystemMessage(content=guidance),
            HumanMessage(content=f"Subagent task ({max_steps} steps max):\n{task}"),
        ]
        artifacts: list[str] = []
        deadline = time.monotonic() + timeout
        final_text = ""
        steps = 0
        error = ""
        for step in range(max_steps):
            if is_cancelled():
                error = "cancelled by user"
                break
            if time.monotonic() >= deadline:
                error = f"subagent timed out after {timeout:.1f}s"
                break
            steps = step + 1
            from nanocode_core.agent.usage import invoke_with_usage

            response = invoke_with_usage(
                model,
                messages,
                session_id=current_session_id(),
                call_type="subagent",
            )
            messages.append(response)
            calls = response.tool_calls if isinstance(response, AIMessage) else []
            if not calls:
                final_text = message_text(response.content).strip()
                break
            for index, call in enumerate(calls):
                name = str(call.get("name") or "")
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                result, artifact = _dispatch_tool(name, args, allowed, store)
                if artifact and artifact not in artifacts and len(artifacts) < 20:
                    artifacts.append(artifact)
                result = middle_truncate(str(result), SUBAGENT_TOOL_RESULT_MAX_CHARS)
                messages.append(
                    ToolMessage(
                        content=result,
                        tool_call_id=str(call.get("id") or f"subagent-{step}-{index}"),
                        name=name,
                    )
                )
        else:
            error = f"reached max_steps ({max_steps}) before finishing"
        if not final_text and not error:
            last = messages[-1] if messages else None
            if isinstance(last, AIMessage):
                final_text = message_text(last.content).strip()
            error = "subagent returned no final answer"
        state.update(
            {
                "ok": not error,
                "summary": final_text[:SUBAGENT_FULL_RESULT_MAX_CHARS],
                "error": error,
                "steps": steps,
                "artifacts": artifacts,
            }
        )
    except Exception as err:
        state.update(
            {
                "ok": False,
                "summary": "",
                "error": f"{type(err).__name__}: {err}",
                "steps": state.get("steps", 0),
                "artifacts": state.get("artifacts", []),
            }
        )
    finally:
        reset_subagent_depth(depth_token)


@tool
def subagent(
    task: str,
    mode: str = "readonly",
    max_steps: int = SUBAGENT_DEFAULT_STEPS,
    timeout: float = SUBAGENT_DEFAULT_TIMEOUT,
) -> str:
    """Delegate a bounded subtask to an isolated subagent and get back a summary.

    The subagent runs its own message loop and never pollutes the main conversation.
    mode="readonly" (default) can only read/search; mode="readwrite" additionally
    allows write/edit but returns them as proposed patches instead of applying them.
    Recursive subagents are rejected.

    Args:
        task: Concrete, self-contained subtask description
        mode: "readonly" (default) or "readwrite" (proposes patches, does not apply)
        max_steps: Maximum model/tool steps (default 8, capped at 20)
        timeout: Wall-clock timeout in seconds (default 60, capped at 300)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    if evolution_mode():
        return "error: evolution mode does not allow subagent tool calls"
    if subagent_depth() >= 1:
        return "error: subagent recursion is not allowed (max depth 1)"
    task = (task or "").strip()
    if not task:
        return "error: subagent task must not be empty"
    mode = "readwrite" if str(mode).strip().lower() == "readwrite" else "readonly"
    try:
        max_steps = int(max_steps)
    except (TypeError, ValueError):
        max_steps = SUBAGENT_DEFAULT_STEPS
    max_steps = max(1, min(SUBAGENT_MAX_STEPS, max_steps))
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = SUBAGENT_DEFAULT_TIMEOUT
    timeout = max(1.0, min(SUBAGENT_MAX_TIMEOUT, timeout))

    sub_id = uuid.uuid4().hex[:8]
    emit_event(
        {
            "type": "subagent_start",
            "id": sub_id,
            "task": task[:500],
            "mode": mode,
        }
    )
    started = time.monotonic()
    store = _ProposalStore() if mode == "readwrite" else None
    state: dict = {"ok": False, "summary": "", "error": "", "steps": 0, "artifacts": []}
    ctx = contextvars.copy_context()
    worker = threading.Thread(
        target=ctx.run,
        args=(_run_loop, task, mode, max_steps, timeout, store, state),
        daemon=True,
    )
    worker.start()
    worker.join(timeout + 2.0)
    if worker.is_alive():
        state.update(
            {"ok": False, "error": f"subagent timed out after {timeout:.1f}s", "summary": ""}
        )
    elapsed = round(time.monotonic() - started, 2)
    ok = bool(state.get("ok"))
    error = str(state.get("error") or "")
    summary = str(state.get("summary") or "")
    artifacts = list(state.get("artifacts") or [])
    patches = store.patches() if (store is not None and store.proposed) else ""

    emit_event(
        {
            "type": "subagent_end",
            "id": sub_id,
            "ok": ok,
            "mode": mode,
            "summary": summary[:2000],
            "elapsed": elapsed,
            "artifacts": artifacts[:20],
            "error": error[:500],
        }
    )

    lines = [
        f"[subagent {'ok' if ok else 'failed'} mode={mode} elapsed={elapsed}s steps={state.get('steps', 0)}]",
        f"task: {task[:500]}",
    ]
    if error:
        lines.append(f"error: {error}")
    if summary:
        lines.append(f"summary:\n{summary}")
    if artifacts:
        lines.append("artifacts: " + ", ".join(artifacts[:20]))
    if patches:
        lines.append(f"proposed patches (NOT applied):\n{patches}")
    full_result = "\n".join(lines)
    limit = SUBAGENT_RESULT_MAX_CHARS
    if len(full_result) <= limit:
        return full_result
    # 摘要硬上限 ~2000 字符;超出部分外部化到项目 data/scratch,主 Agent 可用 read 回查
    try:
        from nanocode_core.common import scratch

        path, _ = scratch.write_scratch(
            current_session_id() or "subagent", f"subagent_{sub_id}.txt", full_result
        )
        note = (
            f"\n[Subagent output truncated: {len(full_result)} chars → {path}; "
            "use read to load the full output]"
        )
    except Exception as err:
        note = f"\n[Subagent output truncated; offload failed: {type(err).__name__}: {err}]"
    budget = max(0, limit - len(note))
    if budget <= 0:
        return note[:limit]
    head = full_result[: budget * 2 // 3]
    tail = full_result[-(budget - len(head)) :] if budget > len(head) else ""
    return head + tail + note
