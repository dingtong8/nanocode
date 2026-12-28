#!/usr/bin/env python3
"""loopwrightLGH - minimal coding agent harness orchestrated as a LangGraph state graph."""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from typing import Annotated, TypedDict

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    convert_to_openai_messages,
)
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
API_URL = "https://api.deepseek.com/chat/completions"
MODEL = os.environ.get("MODEL", "deepseek-flash")

# ANSI colors
RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
BLUE, CYAN, GREEN, RED, YELLOW = (
    "\033[34m",
    "\033[36m",
    "\033[32m",
    "\033[31m",
    "\033[33m",
)

MAX_AGENT_STEPS = 20


class AgentStopped(Exception):
    """Abort the current node because a stop was requested.

    LangGraph keeps the checkpoint of the last completed super-step, so the
    turn can be resumed later with ``resume_turn`` / ``resume_turn_stream``.
    """


# --- Workspace sandbox ----------------------------------------------------
def workspace_root(workspace=None):
    """Return the normalized absolute workspace directory."""
    value = str(workspace) if workspace else os.getcwd()
    return os.path.realpath(os.path.expanduser(value))


def resolve_workspace_path(path, workspace=None):
    """Resolve a tool path against the workspace and reject paths outside it."""
    root = workspace_root(workspace)
    if path is None:
        raise ValueError("path is required")
    raw = os.path.expanduser(str(path))
    if not raw.strip():
        raise ValueError("path is required")
    candidate = raw if os.path.isabs(raw) else os.path.join(root, raw)
    resolved = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([root, resolved])
    except ValueError:
        common = None
    if common is None or os.path.normcase(common) != os.path.normcase(root):
        raise ValueError(f"path '{path}' is outside the workspace '{root}'")
    return resolved


_DOTDOT_SEGMENT = re.compile(r"(^|[\\/\s\"'=:(])\.\.([\\/\s\"';|&)]|$)")
_TILDE_PATH = re.compile(r"(^|[\\/\s\"'=:(])~([\\/\s\"';|&)]|$)")
_WIN_DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/]")
_UNC_PATH = re.compile(r"(^|[\\/\s\"'=:(])[\\/]{2}[^\\/\s\"']")
_ENV_PATH_VAR = re.compile(r"(?i)(?:\$env:(\w+)|\$\{?(\w+)\}?|%(\w+)%)")
_ESCAPE_ENV_VARS = {
    "HOME",
    "USERPROFILE",
    "HOMEPATH",
    "HOMEDRIVE",
    "TEMP",
    "TMP",
    "TMPDIR",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "SYSTEMROOT",
    "WINDIR",
    "OLDPWD",
}


def check_bash_command(cmd, workspace=None):
    """Best-effort guard preventing shell commands from escaping the workspace."""
    root = workspace_root(workspace)
    text = str(cmd or "")
    if _DOTDOT_SEGMENT.search(text):
        raise ValueError(
            "command blocked: parent-directory traversal ('..') is not allowed"
        )
    if _TILDE_PATH.search(text):
        raise ValueError("command blocked: home-relative ('~') paths are not allowed")
    for match in _ENV_PATH_VAR.finditer(text):
        name = (match.group(1) or match.group(2) or match.group(3) or "").upper()
        if name in _ESCAPE_ENV_VARS:
            raise ValueError(
                f"command blocked: environment variable '{name}' points outside the workspace"
            )
    # Allow explicit references to the workspace itself (even with spaces).
    variants = {root, root.replace("\\", "/"), root.replace("/", "\\")}
    scrubbed = text
    for variant in sorted(variants, key=len, reverse=True):
        scrubbed = re.sub(
            re.escape(variant), "<workspace>", scrubbed, flags=re.IGNORECASE
        )
    if _WIN_DRIVE_PATH.search(scrubbed):
        raise ValueError(
            f"command blocked: absolute path outside workspace '{root}' is not allowed"
        )
    if _UNC_PATH.search(scrubbed):
        raise ValueError(
            f"command blocked: UNC path outside workspace '{root}' is not allowed"
        )
    if os.name != "nt":
        for match in re.finditer(
            r"(?:^|[\s\"'=:(<>|&;])(/[^\s\"'<>|&;]*)", scrubbed
        ):
            candidate = match.group(1)
            resolved = os.path.realpath(candidate)
            try:
                common = os.path.commonpath([root, resolved])
            except ValueError:
                common = None
            if common is None or os.path.normcase(common) != os.path.normcase(root):
                raise ValueError(
                    f"command blocked: absolute path '{candidate}' is outside workspace '{root}'"
                )


# --- Tools ----------------------------------------------------------------
def bash(args, on_output=None, should_stop=None, workspace=None):
    """Run a shell command inside the workspace, streaming output when asked.

    Output is read on a background thread so ``should_stop`` can be polled and
    long-running commands can be killed promptly when the user stops the turn.
    Commands that reference paths outside the workspace are rejected up front.
    """
    root = workspace_root(workspace)
    cmd = args["cmd"]
    check_bash_command(cmd, root)
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    lines = []
    output = queue.Queue()

    def drain():
        try:
            for line in proc.stdout:
                output.put(line)
        finally:
            output.put(None)

    threading.Thread(target=drain, daemon=True).start()
    deadline = time.monotonic() + 30
    finished = timed_out = False
    try:
        while not finished:
            if should_stop and should_stop():
                proc.kill()
                raise AgentStopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                timed_out = True
                break
            try:
                line = output.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                finished = True
                break
            if on_output:
                on_output(line)
            else:
                print(f"  {DIM}│ {line.rstrip()}{RESET}", flush=True)
            lines.append(line)
    finally:
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
    if timed_out:
        lines.append("\n(timed out after 30s)")
    return "".join(lines).strip() or "(empty)"


def read(args, workspace=None):
    path = resolve_workspace_path(args["path"], workspace)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    offset = args.get("offset")
    limit = args.get("limit")
    start = max(int(offset) - 1, 0) if offset is not None else 0
    selected = lines[start:]
    if limit is not None:
        selected = selected[: int(limit)]
    numbered = [f"{start + i + 1}: {line.rstrip()}" for i, line in enumerate(selected)]
    return "\n".join(numbered) or "(empty)"


def write(args, workspace=None):
    path = resolve_workspace_path(args["path"], workspace)
    content = args.get("content", "")
    if not isinstance(content, str):
        content = str(content)
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return f"Wrote {len(content)} chars to {path}"


TODO_STATUSES = ("pending", "in_progress", "completed")


def normalize_todos(raw):
    """Validate and normalize a todo list passed to the todo tool."""
    if not isinstance(raw, list):
        raise ValueError("todos must be a list")
    todos = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"todo #{index} must be an object")
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"todo #{index} needs non-empty content")
        status = item.get("status", "pending")
        if status not in TODO_STATUSES:
            raise ValueError(
                f"todo #{index} status must be one of {', '.join(TODO_STATUSES)}"
            )
        todos.append({"content": content.strip(), "status": status})
    return todos


def format_todos(todos):
    if not todos:
        return "Todo list cleared (no tasks)."
    marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
    lines = [f"{marks[item['status']]} {item['content']}" for item in todos]
    done = sum(1 for item in todos if item["status"] == "completed")
    lines.append(f"({done}/{len(todos)} completed)")
    return "\n".join(lines)


def todo(args):
    return format_todos(normalize_todos(args.get("todos")))


TOOLS = {
    "bash": ("Run shell command", {"cmd": "string"}, bash),
    "read": (
        "Read a file; returns line-numbered content",
        {"path": "string", "offset": "number?", "limit": "number?"},
        read,
    ),
    "write": (
        "Write content to a file (creates or overwrites)",
        {"path": "string", "content": "string"},
        write,
    ),
    "todo": (
        "Update the session task list; pass the full list of todos "
        "with status pending/in_progress/completed",
        {
            "todos": {
                "type": "array",
                "description": "Full replacement task list",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": list(TODO_STATUSES),
                        },
                    },
                    "required": ["content", "status"],
                },
            }
        },
        todo,
    ),
}

# Tools that require explicit human approval before they are executed.
APPROVAL_TOOLS = {"bash", "write"}


def run_tool(name, args, on_output=None, should_stop=None, workspace=None):
    try:
        if should_stop and should_stop():
            raise AgentStopped()
        func = TOOLS[name][2]
        if name == "bash":
            return func(
                args,
                on_output=on_output,
                should_stop=should_stop,
                workspace=workspace,
            )
        if name in ("read", "write"):
            return func(args, workspace=workspace)
        return func(args)
    except AgentStopped:
        raise
    except Exception as err:
        return f"error: {err}"


def make_schema():
    """Build OpenAI-compatible tools list from TOOLS.

    Param types may end with '?' to mark optional fields, e.g. {"path": "string?"}.
    """
    schema = []
    for name, (description, params, _) in TOOLS.items():
        properties = {}
        required = []
        for param_name, param_type in params.items():
            if isinstance(param_type, dict):
                properties[param_name] = param_type
                required.append(param_name)
                continue
            optional = param_type.endswith("?")
            properties[param_name] = {"type": param_type.rstrip("?")}
            if not optional:
                required.append(param_name)
        schema.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            }
        )
    return schema


def call_api(messages, system_prompt):
    """Send one chat completion request and return the raw response."""
    body = {
        "model": MODEL,
        "max_tokens": 8192,
        "messages": [{"role": "system", "content": system_prompt}, *messages],
        "tools": make_schema(),
        "tool_choice": "auto",
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "loopwrightLGH/1.0",
        },
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


# --- LangGraph state graph ------------------------------------------------
#
#   START --> agent --(risky tools)--> approve --(interrupt/resume)--> tools --> agent
#                \--(safe tools)---> tools
#                \--(no tool calls)--> END
#                \--(step limit)-----> limit --> END
#
# Nodes report progress through callbacks passed in config["configurable"]:
#   on_assistant(text)
#   on_tool_start(name, args, call_id)
#   on_tool_output(call_id, line)
#   on_tool_end(call_id, result)
#   on_tool_rejected(name, args, call_id)
#   on_todos(todos)
#   on_notice(text)
#   on_node(node, payload)          # only from run_turn_stream
#   on_interrupt(payload)           # approval requested through interrupt()
#   on_stopped(paused)              # a stop request ended the turn early
#   should_stop()                   # True when the caller wants to pause/stop
#   approval_mode                   # "interactive" (default) or "full" (or a
#                                   # callable returning one of them)
#   workspace                       # workspace root directory (or a callable
#                                   # returning it); tools are confined to it
#
# The graph is compiled with an InMemorySaver checkpointer. Every session is a
# thread identified by thread_id in config["configurable"]; stopping leaves the
# checkpoint at the last completed super-step, and resuming continues from it.
# Tools in APPROVAL_TOOLS interrupt the graph in the approve node; the caller
# resumes the same thread with approve_turn(decision, thread_id=...) which sends
# Command(resume=decision) back into interrupt(). In "full" mode the approve
# node marks every risky call approved without interrupting.


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]
    steps: int
    approvals: dict
    todos: list


def default_system_prompt(workspace=None):
    return (
        "Concise coding assistant. "
        "Use the todo tool to plan and track multi-step work. "
        f"cwd: {workspace_root(workspace)}"
    )


def emit(config, hook, *args):
    fn = ((config or {}).get("configurable") or {}).get(hook)
    if fn is not None:
        fn(*args)


def system_prompt_of(config):
    configurable = (config or {}).get("configurable") or {}
    return configurable.get("system_prompt") or default_system_prompt(
        workspace_of(config)
    )


def should_stop_of(config):
    fn = ((config or {}).get("configurable") or {}).get("should_stop")
    return bool(fn()) if fn is not None else False


def approval_mode_of(config):
    """Return "full" (auto-approve risky tools) or "interactive" (default)."""
    mode = ((config or {}).get("configurable") or {}).get("approval_mode")
    if callable(mode):
        try:
            mode = mode()
        except Exception:
            mode = "interactive"
    return "full" if mode == "full" else "interactive"


def workspace_of(config):
    """Return the workspace root configured for this run (defaults to cwd)."""
    workspace = ((config or {}).get("configurable") or {}).get("workspace")
    if callable(workspace):
        try:
            workspace = workspace()
        except Exception:
            workspace = None
    return workspace_root(workspace)


def to_tool_calls(message):
    """Convert an OpenAI tool_calls payload into LangChain tool calls."""
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        raw = function.get("arguments") or "{}"
        try:
            args = json.loads(raw)
        except json.JSONDecodeError:
            args = {"raw": raw}
        if not isinstance(args, dict):
            args = {"raw": args}
        calls.append(
            {
                "name": function.get("name") or "",
                "args": args,
                "id": call.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                "type": "tool_call",
            }
        )
    return calls


def agent_node(state, config: RunnableConfig):
    """Ask the model for the next step and append its reply to the state."""
    if should_stop_of(config):
        raise AgentStopped()
    payload = convert_to_openai_messages(state["messages"])
    message = call_api(payload, system_prompt_of(config))["choices"][0]["message"]
    text = message.get("content") or ""
    if text:
        emit(config, "on_assistant", text)
    return {
        "messages": [AIMessage(content=text, tool_calls=to_tool_calls(message))],
        "steps": state.get("steps", 0) + 1,
    }


def approve_node(state, config: RunnableConfig):
    """Ask for human approval of risky tool calls using interrupt()/Command(resume)."""
    last = state["messages"][-1]
    mode = approval_mode_of(config)
    approvals = {}
    for call in getattr(last, "tool_calls", None) or []:
        name = call["name"]
        if name not in APPROVAL_TOOLS:
            continue
        if mode == "full":
            approvals[call["id"]] = True
            continue
        decision = interrupt(
            {"id": call["id"], "name": name, "args": call["args"]}
        )
        if isinstance(decision, dict):
            approved = bool(decision.get("approved"))
        else:
            approved = bool(decision)
        approvals[call["id"]] = approved
    return {"approvals": approvals}


def tools_node(state, config: RunnableConfig):
    """Execute every tool call requested by the last assistant message."""
    last = state["messages"][-1]
    should_stop = ((config or {}).get("configurable") or {}).get("should_stop")
    workspace = workspace_of(config)
    approvals = state.get("approvals") or {}
    todos = state.get("todos") or []
    todos_changed = False
    results = []
    for call in getattr(last, "tool_calls", None) or []:
        if should_stop and should_stop():
            raise AgentStopped()
        call_id = call["id"]
        name = call["name"]
        args = call["args"]
        if name in APPROVAL_TOOLS and not approvals.get(call_id, False):
            emit(config, "on_tool_rejected", name, args, call_id)
            result = f"error: user denied permission to run {name}"
            results.append(ToolMessage(content=result, tool_call_id=call_id))
            continue
        emit(config, "on_tool_start", name, args, call_id)
        result = run_tool(
            name,
            args,
            on_output=lambda line, cid=call_id: emit(
                config, "on_tool_output", cid, line
            ),
            should_stop=should_stop,
            workspace=workspace,
        )
        if name == "todo" and not result.startswith("error:"):
            todos = normalize_todos(args.get("todos"))
            todos_changed = True
            emit(config, "on_todos", todos)
        emit(config, "on_tool_end", call_id, result)
        results.append(ToolMessage(content=result, tool_call_id=call_id))
    update = {"messages": results}
    if todos_changed:
        update["todos"] = todos
    return update


def limit_node(state, config: RunnableConfig):
    """Close dangling tool calls so the history stays API-valid, then stop."""
    emit(config, "on_notice", f"已达到最大工具调用轮数（{MAX_AGENT_STEPS}），已停止")
    pending = getattr(state["messages"][-1], "tool_calls", None) or []
    return {
        "messages": [
            ToolMessage(
                content="(skipped: step limit reached)", tool_call_id=call["id"]
            )
            for call in pending
        ]
    }


def route(state):
    last = state["messages"][-1] if state.get("messages") else None
    if not (isinstance(last, AIMessage) and last.tool_calls):
        return END
    if state.get("steps", 0) >= MAX_AGENT_STEPS:
        return "limit"
    if any(call["name"] in APPROVAL_TOOLS for call in last.tool_calls):
        return "approve"
    return "tools"


CHECKPOINTER = InMemorySaver()


def build_graph(checkpointer=CHECKPOINTER):
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("approve", approve_node)
    graph.add_node("tools", tools_node)
    graph.add_node("limit", limit_node)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges(
        "agent",
        route,
        {"approve": "approve", "tools": "tools", "limit": "limit", END: END},
    )
    graph.add_edge("approve", "tools")
    graph.add_edge("tools", "agent")
    graph.add_edge("limit", END)
    return graph.compile(checkpointer=checkpointer)


GRAPH = build_graph()


def _thread_config(thread_id):
    return {"configurable": {"thread_id": thread_id}}


def _config(hooks=None, system_prompt=None, thread_id=None):
    configurable = {
        **(hooks or {}),
        "thread_id": thread_id or f"ephemeral-{uuid.uuid4().hex}",
    }
    if system_prompt:
        configurable["system_prompt"] = system_prompt
    return {"configurable": configurable}


def run_turn(messages, hooks=None, system_prompt=None, thread_id=None):
    """Run one user turn through the graph and return the full thread history.

    With a thread_id the conversation state lives in the checkpointer, so
    callers normally pass only the new input messages for that turn.
    """
    config = _config(hooks, system_prompt, thread_id)
    result = GRAPH.invoke(
        {"messages": list(messages), "steps": 0, "approvals": {}}, config
    )
    return result["messages"]


def _stream_graph(graph_input, hooks=None, system_prompt=None, thread_id=None):
    """Stream updates of one graph run, honouring stop requests and interrupts."""
    config = _config(hooks, system_prompt, thread_id)
    should_stop = ((config.get("configurable") or {}).get("should_stop"))
    stopped = False
    interrupted = False
    stream = GRAPH.stream(graph_input, config, stream_mode="updates")
    try:
        for update in stream:
            interrupted = False
            for node, payload in update.items():
                if node == "__interrupt__":
                    interrupted = True
                    for intr in payload:
                        emit(config, "on_interrupt", getattr(intr, "value", intr))
                    continue
                emit(config, "on_node", node, payload)
            if (
                not interrupted
                and should_stop is not None
                and should_stop()
            ):
                stopped = True
                break
    except AgentStopped:
        stopped = True
    finally:
        stream.close()
    state = GRAPH.get_state(config)
    messages = (state.values or {}).get("messages", []) if state else []
    paused = bool(state.next) if state else False
    if stopped:
        emit(config, "on_stopped", paused)
    return messages


def run_turn_stream(messages, hooks=None, system_prompt=None, thread_id=None):
    """Same as run_turn, but reports every finished node through on_node."""
    return _stream_graph(
        {"messages": list(messages), "steps": 0, "approvals": {}},
        hooks,
        system_prompt,
        thread_id,
    )


def pending_interrupt(thread_id):
    """Return the payload of a pending interrupt() (approval request), if any."""
    if not thread_id:
        return None
    state = GRAPH.get_state(_thread_config(thread_id))
    interrupts = getattr(state, "interrupts", ()) if state else ()
    if not interrupts:
        return None
    first = interrupts[0]
    return getattr(first, "value", first)


def resume_turn(hooks=None, system_prompt=None, thread_id=None):
    """Continue a paused thread from its last checkpoint (stop-pause resume)."""
    if not thread_id:
        raise ValueError("thread_id is required to resume a checkpoint")
    if pending_interrupt(thread_id) is not None:
        raise RuntimeError(
            "thread is waiting for tool approval; use approve_turn instead"
        )
    config = _config(hooks, system_prompt, thread_id)
    result = GRAPH.invoke(None, config)
    return result["messages"]


def resume_turn_stream(hooks=None, system_prompt=None, thread_id=None):
    """Same as resume_turn, but streams node updates like run_turn_stream."""
    if not thread_id:
        raise ValueError("thread_id is required to resume a checkpoint")
    if pending_interrupt(thread_id) is not None:
        raise RuntimeError(
            "thread is waiting for tool approval; use approve_turn_stream instead"
        )
    return _stream_graph(None, hooks, system_prompt, thread_id)


def approve_turn(decision, hooks=None, system_prompt=None, thread_id=None):
    """Resume an interrupt() approval request with a boolean/dict decision."""
    if not thread_id:
        raise ValueError("thread_id is required to approve a checkpoint")
    if pending_interrupt(thread_id) is None:
        raise ValueError("no pending approval for this thread")
    config = _config(hooks, system_prompt, thread_id)
    result = GRAPH.invoke(Command(resume=decision), config)
    return result["messages"]


def approve_turn_stream(decision, hooks=None, system_prompt=None, thread_id=None):
    """Same as approve_turn, but streams node updates like run_turn_stream."""
    if not thread_id:
        raise ValueError("thread_id is required to approve a checkpoint")
    if pending_interrupt(thread_id) is None:
        raise ValueError("no pending approval for this thread")
    return _stream_graph(
        Command(resume=decision), hooks, system_prompt, thread_id
    )


def is_paused(thread_id):
    """True when the thread has pending nodes to run from a checkpoint."""
    if not thread_id:
        return False
    state = GRAPH.get_state(_thread_config(thread_id))
    return bool(state and state.next)


def reset_thread(thread_id):
    """Drop all checkpoints stored for a thread."""
    if not thread_id:
        return
    delete = getattr(CHECKPOINTER, "delete_thread", None)
    if delete is not None:
        delete(thread_id)


def graph_spec():
    """Describe the compiled graph so a UI can draw it."""
    graph = GRAPH.get_graph()
    return {
        "nodes": [{"id": node_id} for node_id in graph.nodes],
        "edges": [
            {
                "source": edge.source,
                "target": edge.target,
                "conditional": bool(getattr(edge, "conditional", False)),
            }
            for edge in graph.edges
        ],
    }


# --- CLI ------------------------------------------------------------------
def _glyph(symbol, fallback):
    """Fall back to ASCII when the console encoding cannot render the symbol."""
    encoding = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        symbol.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return fallback
    return symbol


RULE = _glyph("─", "-")
BULLET = _glyph("⏺", "*")
PIPE = _glyph("│", " ")
ELBOW = _glyph("⎿", "`-")
PROMPT = _glyph("❯", chr(62))


def separator():
    try:
        width = min(os.get_terminal_size().columns, 80)
    except OSError:
        width = 80
    return f"{DIM}{RULE * width}{RESET}"


def render_markdown(text):
    return re.sub(r"\*\*(.+?)\*\*", f"{BOLD}\\1{RESET}", text)


def preview_result(result):
    result_lines = result.split("\n")
    first = result_lines[0]
    preview = first[:60]
    if len(result_lines) - 1:
        preview += f" ... +{len(result_lines) - 1} lines"
    elif first[60:]:
        preview += "..."
    return preview


def cli_hooks():
    def on_assistant(text):
        print(f"\n{CYAN}{BULLET}{RESET} {render_markdown(text)}")

    def on_tool_start(name, args, call_id):
        preview = str(next(iter(args.values()), ""))[:50]
        print(f"\n{GREEN}{BULLET} {name.capitalize()}{RESET}({DIM}{preview}{RESET})")

    def on_tool_output(call_id, line):
        print(f"  {DIM}{PIPE} {line.rstrip()}{RESET}", flush=True)

    def on_tool_end(call_id, result):
        print(f"  {DIM}{ELBOW}  {preview_result(result)}{RESET}")

    def on_tool_rejected(name, args, call_id):
        preview = str(next(iter(args.values()), ""))[:50]
        print(f"\n{RED}{BULLET} Rejected{RESET}({DIM}{name}: {preview}{RESET})")

    def on_todos(todos):
        if not todos:
            print(f"  {DIM}Todo list cleared{RESET}")
            return
        marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
        print(f"  {DIM}Todo:{RESET}")
        for item in todos:
            print(f"  {DIM}{marks[item['status']]} {item['content']}{RESET}")

    def on_notice(text):
        print(f"\n{YELLOW}{BULLET} {text}{RESET}")

    return {
        "on_assistant": on_assistant,
        "on_tool_start": on_tool_start,
        "on_tool_output": on_tool_output,
        "on_tool_end": on_tool_end,
        "on_tool_rejected": on_tool_rejected,
        "on_todos": on_todos,
        "on_notice": on_notice,
    }


def ask_approval(request):
    """Prompt the CLI user to approve or deny one risky tool call."""
    name = request.get("name", "tool")
    args = request.get("args") or {}
    print(f"\n{YELLOW}{BULLET} Approval required: {name}{RESET}")
    if name == "bash":
        print(f"  {DIM}cmd: {args.get('cmd', '')}{RESET}")
    elif name == "write":
        path = args.get("path", "")
        content = str(args.get("content", ""))
        lines = content.splitlines()
        print(f"  {DIM}path: {path} ({len(content)} chars){RESET}")
        if lines:
            print(f"  {DIM}{chr(10).join(lines[:10])}{RESET}")
            if len(lines) > 10:
                print(f"  {DIM}... (+{len(lines) - 10} lines){RESET}")
    else:
        print(f"  {DIM}{json.dumps(args, ensure_ascii=False)}{RESET}")
    while True:
        answer = input(f"{BOLD}{YELLOW}Allow this call? [y/N] {RESET}").strip().lower()
        if answer in ("y", "yes", "allow"):
            return True
        if answer in ("", "n", "no", "deny"):
            return False
        print(f"{DIM}Please answer y or n{RESET}")


def settle_approvals(thread_id, hooks):
    """Walk pending interrupt() approval requests until the graph settles."""
    while True:
        request = pending_interrupt(thread_id)
        if request is None:
            return "paused" if is_paused(thread_id) else "done"
        decision = ask_approval(request)
        approve_turn({"approved": decision}, hooks, thread_id=thread_id)


def main():
    print(
        f"{BOLD}loopwrightLGH{RESET} {DIM}- {MODEL} (DeepSeek) - {os.getcwd()}{RESET}\n"
    )
    thread_id = f"cli-{uuid.uuid4().hex[:8]}"
    hooks = cli_hooks()

    while True:
        try:
            print(separator())
            user_input = input(f"{BOLD}{BLUE}{PROMPT}{RESET} ").strip()
            print(separator())
            if not user_input:
                continue
            if user_input in ("/q", "exit"):
                break
            if user_input == "/c":
                reset_thread(thread_id)
                thread_id = f"cli-{uuid.uuid4().hex[:8]}"
                print(f"{GREEN}{BULLET} Cleared conversation{RESET}")
                continue
            if user_input == "/resume":
                if pending_interrupt(thread_id) is not None:
                    try:
                        settle_approvals(thread_id, hooks)
                    except KeyboardInterrupt:
                        print(
                            f"\n{YELLOW}{BULLET} Paused (checkpoint saved). "
                            f"Type /resume to review the approval again.{RESET}"
                        )
                        continue
                    except Exception as err:
                        print(f"{RED}{BULLET} Error: {err}{RESET}")
                        continue
                    print()
                    continue
                if not is_paused(thread_id):
                    print(f"{YELLOW}{BULLET} Nothing to resume{RESET}")
                    continue
                try:
                    resume_turn(hooks, thread_id=thread_id)
                    settle_approvals(thread_id, hooks)
                except KeyboardInterrupt:
                    print(
                        f"\n{YELLOW}{BULLET} Paused (checkpoint saved). "
                        f"Type /resume to continue.{RESET}"
                    )
                    continue
                except Exception as err:
                    print(f"{RED}{BULLET} Error: {err}{RESET}")
                    continue
                print()
                continue
            if pending_interrupt(thread_id) is not None:
                print(
                    f"{YELLOW}{BULLET} A tool call is awaiting approval. "
                    f"Type /resume to review it or /c to clear.{RESET}"
                )
                continue
            if is_paused(thread_id):
                print(
                    f"{YELLOW}{BULLET} A turn is paused. "
                    f"Type /resume to continue or /c to clear.{RESET}"
                )
                continue

            try:
                run_turn([HumanMessage(user_input)], hooks, thread_id=thread_id)
                settle_approvals(thread_id, hooks)
            except KeyboardInterrupt:
                print(
                    f"\n{YELLOW}{BULLET} Paused (checkpoint saved). "
                    f"Type /resume to continue, /c to clear.{RESET}"
                )
                continue
            except Exception as err:
                print(f"{RED}{BULLET} Error: {err}{RESET}")
                if is_paused(thread_id):
                    print(
                        f"{YELLOW}{BULLET} Type /resume to retry the paused step{RESET}"
                    )
                continue

            print()
        except (KeyboardInterrupt, EOFError):
            break


if __name__ == "__main__":
    main()
