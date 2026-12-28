#!/usr/bin/env python3
"""FastAPI web UI for nanocode. Run: uvicorn web_server:app --reload"""

import json
import os
import queue
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

import nanocode

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="nanocode Web")


@dataclass
class Session:
    messages: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


SESSIONS = {}
SESSIONS_LOCK = threading.Lock()


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    session_id: str = Field(default="", max_length=100)


class ResetRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)


def get_session(session_id):
    session_id = session_id or str(uuid.uuid4())
    with SESSIONS_LOCK:
        if session_id not in SESSIONS:
            SESSIONS[session_id] = Session()
        return session_id, SESSIONS[session_id]


def agent_worker(message, session, events):
    """Run one turn through the LangGraph agent, forwarding hooks as UI events."""
    hooks = {
        "on_assistant": lambda text: events.put({"type": "assistant", "content": text}),
        "on_node": lambda node, payload: events.put(
            {"type": "node", "node": node, "step": payload.get("steps")}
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
        "on_notice": lambda text: events.put({"type": "notice", "content": text}),
    }
    try:
        with session.lock:
            session.messages = nanocode.run_turn_stream(
                [*session.messages, HumanMessage(message)], hooks
            )
    except Exception as err:
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
    finally:
        events.put({"type": "done"})
        events.put(None)



@app.get("/")
def index():
    return FileResponse(BASE_DIR / "templates" / "index.html")


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "model": nanocode.MODEL,
        "cwd": os.getcwd(),
        "has_api_key": bool(nanocode.API_KEY),
        "max_steps": nanocode.MAX_AGENT_STEPS,
    }


@app.get("/api/graph")
def graph():
    """Expose the compiled LangGraph topology for the UI panel."""
    return nanocode.graph_spec()



@app.post("/api/reset")
def reset(req: ResetRequest):
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id)
    if session:
        with session.lock:
            session.messages.clear()
    return {"ok": True}


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    if not message:
        return StreamingResponse(
            iter(["{\"type\":\"error\",\"content\":\"消息不能为空\"}\n", "{\"type\":\"done\"}\n"]),
            media_type="application/x-ndjson",
        )

    events = queue.Queue()
    thread = threading.Thread(target=agent_worker, args=(message, session, events), daemon=True)
    thread.start()

    def stream():
        yield json.dumps({"type": "meta", "session_id": session_id}, ensure_ascii=False) + "\n"
        while True:
            event = events.get()
            if event is None:
                break
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")

