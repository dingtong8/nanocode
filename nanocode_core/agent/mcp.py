"""MCP 客户端接入(仅 stdio):读取项目内 .nanocode/mcp.json,把远端工具动态注册进本地工具集。

- 只用标准库实现最小 JSON-RPC 2.0 客户端(initialize / tools/list / tools/call);
- 工具命名为 mcp__<server>__<tool>,注册到现有 tools / tools_by_name,复用模型绑定/分发;
- 审批由 graph.tool_node 复用现有人工审批闸门(不修改 safety.py 的静态 APPROVAL_TOOLS);
- 单个 server 配置错误/启动失败/超时只记 warning 并跳过,不影响主服务/Agent loop;
- 进程在配置刷新或进程退出(atexit)时终止,避免僵尸进程。
"""

import atexit
import collections
import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from langchain_core.tools import StructuredTool
from pydantic import Field, create_model

from nanocode_core.config import PROJECT_ROOT
from nanocode_core.settings import (
    MCP_ARGS_MAX_CHARS,
    MCP_CALL_TIMEOUT,
    MCP_CONFIG_PATH,
    MCP_INIT_TIMEOUT,
    MCP_MAX_TOOLS_PER_SERVER,
    MCP_RESULT_MAX_CHARS,
)

log = logging.getLogger(__name__)

CONFIG_PATH = MCP_CONFIG_PATH  # 测试可 patch;固定位于项目根目录内
_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
_JSON_TYPES = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}

_lock = threading.RLock()
_registry: tuple[list, dict] | None = None
_clients: dict[str, "McpClient"] = {}
_dynamic_names: set[str] = set()
_loaded_sig: object = object()
_atexit_registered = False


def _safe_part(value: str) -> str:
    cleaned = _NAME_RE.sub("_", value).strip("_")
    return cleaned or "tool"


# ---------------------------------------------------------------- stdio JSON-RPC client
class McpClient:
    """单个 MCP stdio server 的最小 JSON-RPC 2.0 客户端。"""

    def __init__(self, name: str, config: dict) -> None:
        self.name = name
        self.command = str(config.get("command") or "").strip()
        raw_args = config.get("args") or []
        self.args = [str(item) for item in raw_args] if isinstance(raw_args, list) else []
        raw_env = config.get("env") or {}
        self.env = (
            {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        )
        self.proc: subprocess.Popen | None = None
        self._next_id = 1
        self._responses: dict[int, dict] = {}
        self._cond = threading.Condition()
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=20)
        self._closed = False
        self._write_lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    # ---- 生命周期
    def start(self) -> list[dict]:
        if not self.command:
            raise RuntimeError("missing command")
        env = os.environ.copy()
        env.update(self.env)
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [self.command, *self.args],
            cwd=PROJECT_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **kwargs,
        )
        for target in (self._read_stdout, self._read_stderr):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "nanocode", "version": "0.1.0"},
            },
            MCP_INIT_TIMEOUT,
        )
        self._notify("notifications/initialized", {})
        return self._list_tools()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        except Exception:
            pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        self.proc = None

    def _diagnostic(self) -> str:
        tail = " | ".join(line.strip() for line in self._stderr_lines if line.strip())
        if tail:
            return tail[-400:]
        if self.proc is not None and self.proc.poll() is not None:
            return f"process exited with code {self.proc.returncode}"
        return "connection closed"

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                text = line.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    continue  # 非 JSON 日志行忽略
                if isinstance(message, dict) and "id" in message:
                    with self._cond:
                        self._responses[message["id"]] = message
                        self._cond.notify_all()
        except Exception:
            pass
        finally:
            with self._cond:
                self._closed = True
                self._cond.notify_all()

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                if line.strip():
                    self._stderr_lines.append(line)
        except Exception:
            pass

    # ---- JSON-RPC
    def _send(self, payload: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("MCP server is not running")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (OSError, ValueError) as err:
                raise RuntimeError(f"failed to write to MCP server: {err}") from err

    def _notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict, timeout: float) -> Any:
        with self._cond:
            request_id = self._next_id
            self._next_id += 1
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + timeout
        with self._cond:
            while request_id not in self._responses and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._responses.pop(request_id, None)
                    raise TimeoutError(f"MCP {method} timed out after {timeout:.1f}s")
                self._cond.wait(remaining)
            response = self._responses.pop(request_id, None)
            closed = self._closed and response is None
        if closed:
            raise RuntimeError(self._diagnostic())
        if not isinstance(response, dict):
            raise RuntimeError("empty MCP response")
        error = response.get("error")
        if error is not None:
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise RuntimeError(f"MCP error: {message}")
        return response.get("result")

    def _list_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(5):
            params = {"cursor": cursor} if cursor else {}
            result = self._request("tools/list", params, MCP_INIT_TIMEOUT)
            if not isinstance(result, dict):
                break
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools[:MCP_MAX_TOOLS_PER_SERVER]

    def call_tool(self, tool_name: str, arguments: dict) -> str:
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            encoded = json.dumps(arguments, ensure_ascii=False)
        except (TypeError, ValueError) as err:
            return f"error: MCP {self.name}/{tool_name} invalid arguments: {err}"
        if len(encoded) > MCP_ARGS_MAX_CHARS:
            return (
                f"error: MCP {self.name}/{tool_name} arguments too large "
                f"({len(encoded)} chars > {MCP_ARGS_MAX_CHARS})"
            )
        try:
            result = self._request(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
                MCP_CALL_TIMEOUT,
            )
        except Exception as err:
            return f"error: MCP {self.name}/{tool_name} failed: {str(err)[:500]}"
        content = result.get("content") if isinstance(result, dict) else None
        parts: list[str] = []
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        elif content is not None:
            parts.append(str(content))
        else:
            parts.append(json.dumps(result, ensure_ascii=False))
        text = "\n".join(part for part in parts if part).strip() or "(empty)"
        if isinstance(result, dict) and (result.get("isError") or result.get("is_error")):
            return f"error: MCP {self.name}/{tool_name}: {text[:MCP_RESULT_MAX_CHARS]}"
        if len(text) > MCP_RESULT_MAX_CHARS:
            text = text[:MCP_RESULT_MAX_CHARS] + "\n... [MCP result truncated]"
        return text


# ---------------------------------------------------------------- 动态工具注册
def _args_schema(server: str, tool_name: str, schema: Any):
    model_name = f"MCP_{_safe_part(server)}_{_safe_part(tool_name)}_Args"
    properties = schema.get("properties") if isinstance(schema, dict) else None
    required = set(schema.get("required") or []) if isinstance(schema, dict) else set()
    if not isinstance(properties, dict) or not properties:
        return create_model(model_name)
    fallback = not all(str(key).isidentifier() for key in properties)
    if fallback:
        return create_model(
            model_name,
            arguments=(
                dict,
                Field(
                    default_factory=dict,
                    description="JSON arguments object matching the MCP tool input schema",
                ),
            ),
        )
    fields: dict[str, Any] = {}
    for key, spec in properties.items():
        spec = spec if isinstance(spec, dict) else {}
        py_type = _JSON_TYPES.get(str(spec.get("type") or ""), Any)
        description = str(spec.get("description") or "")[:500]
        if key in required:
            fields[str(key)] = (py_type, Field(..., description=description))
        else:
            fields[str(key)] = (Optional[py_type], Field(None, description=description))
    return create_model(model_name, **fields)


def _make_mcp_tool(
    server: str, raw_name: str, registered_name: str, description: str, schema: Any
) -> StructuredTool:
    fallback = not (
        isinstance(schema, dict)
        and isinstance(schema.get("properties"), dict)
        and all(str(key).isidentifier() for key in schema["properties"])
    )

    def _invoke(**kwargs) -> str:
        if fallback:
            raw_args = kwargs.get("arguments")
            arguments = raw_args if isinstance(raw_args, dict) else {}
        else:
            # 未提供的可选参数不要以 null 发给 MCP server
            arguments = {key: value for key, value in kwargs.items() if value is not None}
        return call_tool(server, raw_name, arguments)

    return StructuredTool.from_function(
        func=_invoke,
        name=registered_name,
        description=description[:1000] or f"MCP tool {server}/{raw_name}",
        args_schema=_args_schema(server, raw_name, schema),
    )


def configure_registry(tools_list: list, tools_by_name: dict) -> None:
    """由 tools/__init__.py 调用,保存可动态增删的工具注册表引用。"""
    global _registry, _atexit_registered
    _registry = (tools_list, tools_by_name)
    if not _atexit_registered:
        atexit.register(shutdown)
        _atexit_registered = True


def _unregister_dynamic_tools() -> None:
    if _registry is None:
        return
    tools_list, tools_by_name = _registry
    if not _dynamic_names:
        return
    for name in list(_dynamic_names):
        tools_by_name.pop(name, None)
    tools_list[:] = [tool for tool in tools_list if tool.name not in _dynamic_names]
    _dynamic_names.clear()


def _stop_clients() -> None:
    for client in list(_clients.values()):
        try:
            client.close()
        except Exception:
            pass
    _clients.clear()


def _reload_config() -> None:
    _unregister_dynamic_tools()
    _stop_clients()
    if _registry is None:
        return
    path = Path(CONFIG_PATH)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as err:
        log.warning("skip MCP config %s: %s", path, err)
        return
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        log.warning("skip MCP config %s: missing mcpServers object", path)
        return
    tools_list, tools_by_name = _registry
    for server_name, config in servers.items():
        name = str(server_name).strip()
        if not name or not isinstance(config, dict):
            log.warning("skip MCP server %r: invalid config", server_name)
            continue
        client = McpClient(name, config)
        try:
            remote_tools = client.start()
        except Exception as err:
            log.warning("skip MCP server %s: %s", name, err)
            client.close()
            continue
        _clients[name] = client
        safe_server = _safe_part(name)
        for item in remote_tools:
            if not isinstance(item, dict):
                continue
            raw_tool = str(item.get("name") or "").strip()
            if not raw_tool:
                continue
            registered = f"mcp__{safe_server}__{_safe_part(raw_tool)}"
            if registered in tools_by_name:
                log.warning("skip duplicate MCP tool name %s", registered)
                continue
            description = str(item.get("description") or f"MCP tool {name}/{raw_tool}")
            try:
                tool = _make_mcp_tool(name, raw_tool, registered, description, item.get("inputSchema"))
            except Exception as err:
                log.warning("skip MCP tool %s/%s: %s", name, raw_tool, err)
                continue
            tools_list.append(tool)
            tools_by_name[registered] = tool
            _dynamic_names.add(registered)


def _config_signature():
    try:
        stat = Path(CONFIG_PATH).stat()
    except OSError:
        return None
    return (str(CONFIG_PATH), stat.st_mtime_ns, stat.st_size)


def refresh_if_changed(force: bool = False) -> None:
    """配置文件变化(或首次加载)时重载 MCP servers;失败只 warning 不抛出。"""
    global _loaded_sig
    with _lock:
        sig = _config_signature()
        if not force and sig == _loaded_sig:
            return
        _loaded_sig = sig
        if sig is None:
            _unregister_dynamic_tools()
            _stop_clients()
            return
        try:
            _reload_config()
        except Exception as err:
            log.warning("MCP refresh failed: %s", err)


def refresh(force: bool = True) -> None:
    refresh_if_changed(force=force)


def shutdown() -> None:
    """关闭所有 MCP 子进程并移除动态工具(atexit/测试清理用)。"""
    global _loaded_sig
    with _lock:
        _unregister_dynamic_tools()
        _stop_clients()
        _loaded_sig = object()


def is_mcp_tool(name: str) -> bool:
    return str(name) in _dynamic_names


def call_tool(server: str, tool_name: str, arguments: dict) -> str:
    with _lock:
        client = _clients.get(server)
    if client is None:
        return f"error: MCP server unavailable: {server}"
    try:
        return client.call_tool(tool_name, arguments if isinstance(arguments, dict) else {})
    except Exception as err:
        return f"error: MCP {server}/{tool_name} failed: {type(err).__name__}: {err}"
