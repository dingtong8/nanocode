#!/usr/bin/env python3
"""nanocode - minimal coding agent orchestrated as a LangGraph state graph."""

import json
import os
import re
import subprocess
import sys
import urllib.request
from typing import Annotated, TypedDict

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    convert_to_openai_messages,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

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


# --- Tools ----------------------------------------------------------------
def bash(args, on_output=None):
    """Run a shell command, streaming stdout through on_output when given."""
    proc = subprocess.Popen(
        args["cmd"],
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    lines = []
    try:
        for line in proc.stdout:
            if on_output:
                on_output(line)
            else:
                print(f"  {DIM}│ {line.rstrip()}{RESET}", flush=True)
            lines.append(line)
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        lines.append("\n(timed out after 30s)")
    return "".join(lines).strip() or "(empty)"


def read(args):
    path = os.path.expanduser(args["path"])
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


TOOLS = {
    "bash": ("Run shell command", {"cmd": "string"}, bash),
    "read": (
        "Read a file; returns line-numbered content",
        {"path": "string", "offset": "number?", "limit": "number?"},
        read,
    ),
}


def run_tool(name, args, on_output=None):
    try:
        if name == "bash":
            return TOOLS[name][2](args, on_output=on_output)
        return TOOLS[name][2](args)
    except Exception as err:
        return f"error: {err}"


def make_schema():
    """Build an OpenAI-compatible tools list from TOOLS.

    Param types may end with a question mark to mark them optional,
    e.g. {"path": "string?"}.
    """
    schema = []
    for name, (description, params, _) in TOOLS.items():
        properties = {}
        required = []
        for param_name, param_type in params.items():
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
            "User-Agent": "nanocode/1.0",
        },
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


# --- LangGraph state graph ------------------------------------------------
#
#   START -] agent --(tool calls)---] tools --] agent
#                \--(no tool calls)--] END
#                \--(step limit)-----] limit --] END
#
# Nodes report progress through callbacks passed in config["configurable"]:
#   on_assistant(text)
#   on_tool_start(name, args, call_id)
#   on_tool_output(call_id, line)
#   on_tool_end(call_id, result)
#   on_notice(text)


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]
    steps: int


def default_system_prompt():
    return f"Concise coding assistant. cwd: {os.getcwd()}"


def emit(config, hook, *args):
    fn = ((config or {}).get("configurable") or {}).get(hook)
    if fn is not None:
        fn(*args)


def system_prompt_of(config):
    configurable = (config or {}).get("configurable") or {}
    return configurable.get("system_prompt") or default_system_prompt()


def to_tool_calls(message):
    """Convert an OpenAI tool_calls payload into LangChain tool calls."""
    calls = []
    for index, call in enumerate(message.get("tool_calls") or []):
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
                "id": call.get("id") or f"call_{index}",
                "type": "tool_call",
            }
        )
    return calls


def agent_node(state, config: RunnableConfig):
    """Ask the model for the next step and append its reply to the state."""
    payload = convert_to_openai_messages(state["messages"])
    message = call_api(payload, system_prompt_of(config))["choices"][0]["message"]
    text = message.get("content") or ""
    if text:
        emit(config, "on_assistant", text)
    return {
        "messages": [AIMessage(content=text, tool_calls=to_tool_calls(message))],
        "steps": state.get("steps", 0) + 1,
    }


def tools_node(state, config: RunnableConfig):
    """Execute every tool call requested by the last assistant message."""
    results = []
    for call in state["messages"][-1].tool_calls:
        call_id = call["id"]
        emit(config, "on_tool_start", call["name"], call["args"], call_id)
        result = run_tool(
            call["name"],
            call["args"],
            on_output=lambda line, cid=call_id: emit(
                config, "on_tool_output", cid, line
            ),
        )
        emit(config, "on_tool_end", call_id, result)
        results.append(ToolMessage(content=result, tool_call_id=call_id))
    return {"messages": results}


def limit_node(state, config: RunnableConfig):
    """Close dangling tool calls so the history stays API-valid, then stop."""
    emit(config, "on_notice", f"Step limit reached ({MAX_AGENT_STEPS}), stopping.")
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
    last = state["messages"][-1] if state["messages"] else None
    if not (isinstance(last, AIMessage) and last.tool_calls):
        return END
    if state.get("steps", 0) == MAX_AGENT_STEPS:
        return "limit"
    return "tools"


def build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_node("limit", limit_node)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges(
        "agent", route, {"tools": "tools", "limit": "limit", END: END}
    )
    graph.add_edge("tools", "agent")
    graph.add_edge("limit", END)
    return graph.compile()


GRAPH = build_graph()


def run_turn(messages, hooks=None, system_prompt=None):
    """Run one user turn through the graph and return the full history."""
    config = {
        "configurable": {
            **(hooks or {}),
            "system_prompt": system_prompt or default_system_prompt(),
        }
    }
    return GRAPH.invoke({"messages": list(messages), "steps": 0}, config)["messages"]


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


def run_turn_stream(messages, hooks=None, system_prompt=None):
    """Same as run_turn, but reports every finished node through on_node."""
    config = {
        "configurable": {
            **(hooks or {}),
            "system_prompt": system_prompt or default_system_prompt(),
        }
    }
    history = list(messages)
    stream = GRAPH.stream(
        {"messages": list(messages), "steps": 0}, config, stream_mode="updates"
    )
    for update in stream:
        for node, payload in update.items():
            emit(config, "on_node", node, payload)
            if payload and payload.get("messages"):
                history = add_messages(history, payload["messages"])
    return history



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

    def on_notice(text):
        print(f"\n{YELLOW}{BULLET} {text}{RESET}")

    return {
        "on_assistant": on_assistant,
        "on_tool_start": on_tool_start,
        "on_tool_output": on_tool_output,
        "on_tool_end": on_tool_end,
        "on_notice": on_notice,
    }


def main():
    print(f"{BOLD}nanocode{RESET} {DIM}- {MODEL} (DeepSeek) - {os.getcwd()}{RESET}\n")
    messages = []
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
                messages = []
                print(f"{GREEN}{BULLET} Cleared conversation{RESET}")
                continue

            try:
                messages = run_turn([*messages, HumanMessage(user_input)], hooks)
            except Exception as err:
                print(f"{RED}{BULLET} Error: {err}{RESET}")
                continue

            print()
        except (KeyboardInterrupt, EOFError):
            break


if __name__ == "__main__":
    main()
