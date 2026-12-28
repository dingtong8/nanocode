#!/usr/bin/env python3
"""FastAPI web UI for loopwrightLGH. Run: uvicorn web_server:app --reload"""

import json
import os
import queue
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

import nanocode

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="loopwrightLGH Web")


@dataclass
class Session:
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_event: threading.Event = field(default_factory=threading.Event)
    running: bool = False
    permission_mode: str = "interactive"
    workspace: str = field(
        default_factory=lambda: os.path.realpath(os.path.expanduser(os.getcwd()))
    )


SESSIONS = {}
SESSIONS_LOCK = threading.Lock()


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    session_id: str = Field(default="", max_length=100)


class SessionRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)


class ApprovalRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    approved: bool


class PermissionRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    mode: Literal["interactive", "full"]


class WorkspaceRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    path: str = Field(min_length=1, max_length=2000)


def get_session(session_id):
    session_id = session_id or str(uuid.uuid4())
    with SESSIONS_LOCK:
        if session_id not in SESSIONS:
            SESSIONS[session_id] = Session()
        return session_id, SESSIONS[session_id]


def _ndjson_response(lines):
    return StreamingResponse(iter(lines), media_type="application/x-ndjson")


def _event_line(event):
    return json.dumps(event, ensure_ascii=False) + "\n"


def _error_stream(content):
    return _ndjson_response(
        [_event_line({"type": "error", "content": content}), _event_line({"type": "done"})]
    )


def agent_worker(message, session_id, session, events, action="chat", decision=None):
    """Run one turn through the LangGraph agent, forwarding hooks as UI events."""

    def on_interrupt(value):
        payload = value if isinstance(value, dict) else {"value": value}
        events.put({"type": "approval_request", **payload})

    hooks = {
        "on_assistant": lambda text: events.put({"type": "assistant", "content": text}),
        "on_node": lambda node, payload: events.put(
            {"type": "node", "node": node, "step": (payload or {}).get("steps")}
        ),
        "on_tool_start": lambda name, args, call_id: events.put(
            {"type": "tool_start", "id": call_id, "name": name, "args": args}
        ),
        "on_tool_output": lambda call_id, line: events.put(
            {"type": "tool_output", "id": call_id, "data": line}
        ),
        "on_tool_end": lambda call_id, result: events.put(
            {"type": "tool_end", "id": call_id, "result": result}
        ),
        "on_tool_rejected": lambda name, args, call_id: events.put(
            {"type": "tool_rejected", "id": call_id, "name": name, "args": args}
        ),
        "on_todos": lambda todos: events.put({"type": "todos", "todos": todos}),
        "on_notice": lambda text: events.put({"type": "notice", "content": text}),
        "on_interrupt": on_interrupt,
        "on_stopped": lambda paused: events.put({"type": "stopped", "paused": paused}),
        "should_stop": session.stop_event.is_set,
        "approval_mode": lambda: session.permission_mode,
        "workspace": lambda: session.workspace,
    }
    try:
        with session.lock:
            if action == "approve":
                nanocode.approve_turn_stream(
                    decision, hooks, thread_id=session_id
                )
            elif action == "resume":
                nanocode.resume_turn_stream(hooks, thread_id=session_id)
            else:
                nanocode.run_turn_stream(
                    [HumanMessage(message)], hooks, thread_id=session_id
                )
    except Exception as err:
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
        try:
            intr = nanocode.pending_interrupt(session_id)
            if intr is not None:
                payload = intr if isinstance(intr, dict) else {"value": intr}
                events.put({"type": "approval_request", **payload})
            elif nanocode.is_paused(session_id):
                events.put({"type": "stopped", "paused": True})
        except Exception:
            pass
    finally:
        with SESSIONS_LOCK:
            session.running = False
        events.put({"type": "done"})
        events.put(None)


def _start_turn(session_id, session, message, action="chat", decision=None):
    pending = nanocode.pending_interrupt(session_id)
    if action == "approve":
        if pending is None:
            return _error_stream("没有待审批的工具调用")
    elif action == "resume":
        if pending is not None:
            return _error_stream("存在待审批的工具调用，请先审批或拒绝")
        if not nanocode.is_paused(session_id):
            return _error_stream("没有可恢复的任务")
    else:
        if pending is not None:
            return _error_stream("存在待审批的工具调用，请先审批或拒绝")
        if nanocode.is_paused(session_id):
            return _error_stream("存在已暂停的任务，请先继续或清空会话")

    with SESSIONS_LOCK:
        if session.running:
            return _error_stream("当前会话仍在运行，请先停止或等待完成")
        session.running = True
        session.stop_event.clear()

    events = queue.Queue()
    thread = threading.Thread(
        target=agent_worker,
        args=(message, session_id, session, events, action, decision),
        daemon=True,
    )
    thread.start()

    def stream():
        yield _event_line(
            {
                "type": "meta",
                "session_id": session_id,
                "permission_mode": session.permission_mode,
                "workspace": session.workspace,
            }
        )
        while True:
            event = events.get()
            if event is None:
                break
            yield _event_line(event)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "templates" / "index.html")


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "model": nanocode.MODEL,
        "cwd": nanocode.workspace_root(os.getcwd()),
        "has_api_key": bool(nanocode.API_KEY),
        "max_steps": nanocode.MAX_AGENT_STEPS,
    }


@app.get("/api/workspace/list")
def list_workspace(path: str = ""):
    """Browse directories so the UI can offer a folder picker."""
    raw = path.strip() or os.getcwd()
    resolved = os.path.realpath(os.path.expanduser(raw))
    if not os.path.isdir(resolved):
        return JSONResponse(
            {"ok": False, "error": f"目录不存在: {raw}"}, status_code=400
        )
    dirs = []
    try:
        with os.scandir(resolved) as entries:
            for entry in entries:
                try:
                    if entry.is_dir():
                        dirs.append({"name": entry.name, "path": entry.path})
                except OSError:
                    continue
    except OSError as err:
        return JSONResponse(
            {"ok": False, "error": f"无法读取目录: {err}"}, status_code=400
        )
    dirs.sort(key=lambda item: item["name"].lower())
    parent = os.path.dirname(resolved)
    if not parent or parent == resolved:
        parent = None
    return {"ok": True, "path": resolved, "parent": parent, "dirs": dirs[:500]}


@app.post("/api/workspace")
def set_workspace(req: WorkspaceRequest):
    session_id, session = get_session(req.session_id.strip())
    if (
        session.running
        or nanocode.is_paused(session_id)
        or nanocode.pending_interrupt(session_id) is not None
    ):
        return JSONResponse(
            {
                "ok": False,
                "error": "当前会话有进行中或暂停的任务，请先完成或清空会话后再切换工作目录",
            },
            status_code=409,
        )
    raw = req.path.strip()
    if not raw:
        return JSONResponse({"ok": False, "error": "路径不能为空"}, status_code=400)
    candidate = os.path.expanduser(raw)
    if not os.path.isabs(candidate):
        candidate = os.path.join(session.workspace, candidate)
    resolved = os.path.realpath(candidate)
    if not os.path.isdir(resolved):
        return JSONResponse(
            {"ok": False, "error": f"目录不存在: {raw}"}, status_code=400
        )
    session.workspace = resolved
    return {"ok": True, "session_id": session_id, "workspace": resolved}


@app.get("/api/graph")
def graph():
    """Expose the compiled LangGraph topology for the UI."""
    return nanocode.graph_spec()


@app.post("/api/reset")
def reset(req: SessionRequest):
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id)
    if session:
        session.stop_event.set()
        with session.lock:
            nanocode.reset_thread(req.session_id)
        session.stop_event.clear()
    else:
        nanocode.reset_thread(req.session_id)
    return {"ok": True}


@app.post("/api/stop")
def stop(req: SessionRequest):
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id)
        stopping = bool(session and session.running)
    if session:
        session.stop_event.set()
    return {"ok": True, "stopping": stopping}


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    if not message:
        return _error_stream("消息不能为空")
    return _start_turn(session_id, session, message, action="chat")


@app.post("/api/resume")
def resume(req: SessionRequest):
    session_id, session = get_session(req.session_id.strip())
    return _start_turn(session_id, session, "", action="resume")


@app.post("/api/approve")
def approve(req: ApprovalRequest):
    session_id, session = get_session(req.session_id.strip())
    return _start_turn(
        session_id,
        session,
        "",
        action="approve",
        decision={"approved": req.approved},
    )


@app.post("/api/permission")
def set_permission(req: PermissionRequest):
    session_id, session = get_session(req.session_id.strip())
    session.permission_mode = req.mode
    return {"ok": True, "session_id": session_id, "mode": session.permission_mode}
