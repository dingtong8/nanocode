"""交付验收链路:后端 Web 冒烟(web_smoke) + 前端 UI 组件冒烟(ui_smoke)。

不引入新依赖:
- web_smoke:用当前 Python 启动 uvicorn 子进程(随机端口、隔离的临时 DB/配置),
  再用标准库 urllib 依次检查核心 API 与 CodeDock 列目录/流式对话。
- ui_smoke:复用已有的 Node + esbuild(随 Vite 安装)把组件渲染成 HTML 做静态冒烟,
  并检查前端构建产物;项目未安装 Playwright/Cypress/jsdom,因此不覆盖真实浏览器 E2E。

所有临时文件都创建在项目 data/ 目录内并在结束时清理。
手动运行:uv run python -m nanocode_core.agent.acceptance --with-ui --json
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from nanocode_core.config import DATA_DIR
from nanocode_core.safety import PROJECT_ROOT

HEALTH_TIMEOUT = 20.0  # 等待 uvicorn /api/health 就绪的上限(秒)
REQUEST_TIMEOUT = 10.0  # 单个 HTTP 请求超时(秒)
PROCESS_STOP_TIMEOUT = 5.0  # 子进程 graceful 结束等待(秒)
NPM_TIMEOUT = 180.0  # npm run build 超时(秒)
NODE_TIMEOUT = 120.0  # Node 冒烟脚本超时(秒)
DETAIL_MAX = 600  # 失败明细截断长度


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": str(detail)[:DETAIL_MAX]}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tail(path: Path, limit: int = DETAIL_MAX) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-limit:]


def _request(
    method: str, url: str, payload: dict | None = None, timeout: float = REQUEST_TIMEOUT
) -> tuple[int, bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as err:
        return int(err.code), err.read()


def _run(args: list[str], cwd: str, timeout: float) -> tuple[int, str]:
    """执行子进程并合并输出;超时/启动失败返回可读错误而不是抛异常。"""
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except OSError as err:
        return 127, f"{type(err).__name__}: {err}"


def _parse_json(raw: bytes) -> dict | None:
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _parse_ndjson(raw: bytes) -> tuple[list[dict], str]:
    """解析 NDJSON 响应体为事件列表;返回 (events, parse_error)。"""
    events: list[dict] = []
    parse_error = ""
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as err:
            parse_error = str(err)
            break
        if isinstance(item, dict):
            events.append(item)
    return events, parse_error


def _server_env(tmp: Path) -> dict:
    """隔离运行数据与密钥:不污染真实会话库,也不依赖外部 LLM 网络。"""
    env = os.environ.copy()
    env["NANOCODE_DB"] = str(tmp / "smoke.db")
    env["NANOCODE_CONFIG"] = str(tmp / "config.json")
    env["DEEPSEEK_API_KEY"] = ""
    env["PYTHONIOENCODING"] = "utf-8"
    env["NANOCODE_NO_BROWSER"] = "1"
    return env


def _cleanup_server(proc, log_handle, tmp: Path, tmp_root: Path) -> None:
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=PROCESS_STOP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=PROCESS_STOP_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        pass
        except Exception:
            pass
    if log_handle is not None:
        try:
            log_handle.close()
        except Exception:
            pass
    _remove_tree(tmp)
    for _ in range(5):
        try:
            tmp_root.rmdir()
            break
        except OSError:
            time.sleep(0.1)


def _remove_tree(path: Path) -> None:
    """删除临时目录;Windows 上子进程退出后文件句柄可能短暂残留,重试几次。"""
    for attempt in range(10):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.1 * (attempt + 1))
    shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------- web_smoke
def run_web_smoke(project_root: str = PROJECT_ROOT) -> dict:
    """启动 uvicorn 子进程并请求核心端点,返回 {ok, checks}。"""
    root = Path(project_root).resolve()
    checks: list[dict] = []
    tmp_root = Path(DATA_DIR, "_acceptance_tmp")
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="web-", dir=tmp_root))
    log_path = tmp / "server.log"
    proc = None
    log_handle = None
    try:
        port = _free_port()
        env = _server_env(tmp)
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "web_server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ]
        log_handle = open(log_path, "wb")
        popen_kwargs: dict = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
        base = f"http://127.0.0.1:{port}"

        ready = False
        deadline = time.monotonic() + HEALTH_TIMEOUT
        last_detail = "server did not become ready"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                last_detail = f"server exited early ({proc.returncode}): {_tail(log_path)}"
                break
            try:
                status, raw = _request("GET", f"{base}/api/health", timeout=2.0)
                data = _parse_json(raw)
                if status == 200 and data and data.get("ok") is True:
                    ready = True
                    checks.append(
                        _check(
                            "GET /api/health",
                            True,
                            f"200 ok model={data.get('model')} cwd={data.get('cwd')}",
                        )
                    )
                    break
                last_detail = f"status={status} body={raw[:200]!r}"
            except Exception as err:
                last_detail = f"{type(err).__name__}: {err}"
            time.sleep(0.2)
        if not ready:
            checks.append(_check("GET /api/health", False, last_detail))
            return {"ok": False, "checks": checks, "base_url": base}

        def get_json(name: str, path: str) -> dict | None:
            try:
                status, raw = _request("GET", f"{base}{path}")
            except Exception as err:
                checks.append(_check(name, False, f"{type(err).__name__}: {err}"))
                return None
            data = _parse_json(raw)
            if status != 200 or data is None:
                checks.append(
                    _check(name, False, f"status={status} body={raw[:200]!r}")
                )
                return None
            return data

        sessions = get_json("GET /api/sessions", "/api/sessions")
        if sessions is not None:
            checks.append(
                _check(
                    "GET /api/sessions",
                    isinstance(sessions.get("sessions"), list),
                    f"status=200 sessions={len(sessions.get('sessions') or [])}",
                )
            )

        config = get_json("GET /api/config", "/api/config")
        if config is not None:
            checks.append(
                _check(
                    "GET /api/config",
                    "api_key_set" in config and "config_path" in config,
                    f"status=200 keys={sorted(config)[:6]}",
                )
            )

        query = urllib.parse.urlencode({"workspace": str(root)})
        tree = get_json("GET /api/code/tree", f"/api/code/tree?{query}")
        if tree is not None:
            entries = tree.get("entries")
            names = (
                {str(item.get("name")) for item in entries if isinstance(item, dict)}
                if isinstance(entries, list)
                else set()
            )
            expected_hidden = [
                name
                for name in (".gitignore", ".env.example", ".git")
                if (root / name).exists()
            ]
            missing = [name for name in expected_hidden if name not in names]
            ok = tree.get("ok") is True and bool(expected_hidden) and not missing
            checks.append(
                _check(
                    "GET /api/code/tree (hidden files)",
                    ok,
                    f"status=200 entries={len(names)} hidden={sorted(names & set(expected_hidden))} missing={missing}",
                )
            )

        try:
            status, raw = _request("POST", f"{base}/api/chat", {"message": "ping"})
            events, parse_error = _parse_ndjson(raw)
            types = [event.get("type") for event in events]
            ok = (
                status == 200
                and not parse_error
                and "meta" in types
                and bool(types)
                and types[-1] == "done"
            )
            checks.append(
                _check(
                    "POST /api/chat (stream)",
                    ok,
                    f"status={status} events={types[:8]} parse_error={parse_error or '-'}",
                )
            )
        except Exception as err:
            checks.append(_check("POST /api/chat (stream)", False, f"{type(err).__name__}: {err}"))

        # CodeDock 保存冲突检测 + 原子保存(隔离临时工作区,不触碰项目真实文件)
        try:
            ws = tmp / "codews"
            ws.mkdir()
            target = ws / "note.txt"
            target.write_bytes(b"base\n")
            q = urllib.parse.urlencode({"workspace": str(ws), "path": "note.txt"})
            status, raw = _request("GET", f"{base}/api/code/file?{q}")
            opened = _parse_json(raw) or {}
            opened_hash = str(opened.get("hash") or "")
            target.write_bytes(b"external-change\n")
            status, raw = _request(
                "POST",
                f"{base}/api/code/file",
                {
                    "workspace": str(ws),
                    "path": "note.txt",
                    "content": "local-edit\n",
                    "base_hash": opened_hash,
                    "confirm_protected": True,
                },
            )
            conflict = _parse_json(raw) or {}
            ok = (
                bool(opened_hash)
                and status == 200
                and conflict.get("ok") is False
                and conflict.get("code") == "conflict"
                and conflict.get("current_content") == "external-change\n"
                and target.read_bytes() == b"external-change\n"
            )
            checks.append(
                _check(
                    "POST /api/code/file (conflict detection)",
                    ok,
                    f"status={status} code={conflict.get('code')} "
                    f"disk={target.read_bytes()!r}",
                )
            )
            status, raw = _request(
                "POST",
                f"{base}/api/code/file",
                {
                    "workspace": str(ws),
                    "path": "note.txt",
                    "content": "local-edit\n",
                    "base_hash": str(conflict.get("current_hash") or "missing"),
                    "confirm_protected": True,
                },
            )
            saved = _parse_json(raw) or {}
            ok = (
                status == 200
                and saved.get("ok") is True
                and target.read_bytes() == b"local-edit\n"
            )
            checks.append(
                _check(
                    "POST /api/code/file (atomic save)",
                    ok,
                    f"status={status} body={saved.get('error') or saved.get('hash', '')}",
                )
            )
        except Exception as err:
            checks.append(
                _check("POST /api/code/file (conflict detection)", False, f"{type(err).__name__}: {err}")
            )
    except Exception as err:
        checks.append(_check("web_smoke", False, f"{type(err).__name__}: {err}"))
    finally:
        _cleanup_server(proc, log_handle, tmp, tmp_root)
    return {"ok": all(check["ok"] for check in checks), "checks": checks}


# ---------------------------------------------------------------- mock LLM 场景冒烟
def run_mock_model_smoke(project_root: str = PROJECT_ROOT) -> dict:
    """用 test-only 模拟模型服务验证成功流、审批/拒绝、停止/恢复。

    仅使用 tests/mock_web_server.py(本地确定性假模型,无网络/无真实 API Key),
    不代表真实 DeepSeek 模型调用已验证。
    """
    root = Path(project_root).resolve()
    checks: list[dict] = []
    tmp_root = Path(DATA_DIR, "_acceptance_tmp")
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="mock-llm-", dir=tmp_root))
    log_path = tmp / "server.log"
    proc = None
    log_handle = None
    try:
        port = _free_port()
        env = _server_env(tmp)
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "mock_web_server:app",
            "--app-dir",
            str(root / "tests"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ]
        log_handle = open(log_path, "wb")
        popen_kwargs: dict = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
        base = f"http://127.0.0.1:{port}"
        ready = False
        deadline = time.monotonic() + HEALTH_TIMEOUT
        last_detail = "mock server did not become ready"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                last_detail = f"mock server exited early ({proc.returncode}): {_tail(log_path)}"
                break
            try:
                status, raw = _request("GET", f"{base}/api/health", timeout=2.0)
                data = _parse_json(raw)
                if status == 200 and data and data.get("ok") is True:
                    ready = True
                    break
                last_detail = f"status={status}"
            except Exception as err:
                last_detail = f"{type(err).__name__}: {err}"
            time.sleep(0.2)
        if not ready:
            checks.append(_check("mock LLM server ready", False, last_detail))
            return {"ok": False, "checks": checks}

        def post_stream(path: str, payload: dict) -> tuple[int, list[dict], str]:
            status, raw = _request("POST", f"{base}{path}", payload)
            events, parse_error = _parse_ndjson(raw)
            return status, events, parse_error

        # 1) 成功消息流
        status, events, parse_error = post_stream("/api/chat", {"message": "hello-mock"})
        types = [event.get("type") for event in events]
        tokens = "".join(
            str(event.get("content") or "") for event in events if event.get("type") == "token"
        )
        session_id = next(
            (str(event.get("session_id")) for event in events if event.get("type") == "meta"),
            "",
        )
        ok = (
            status == 200
            and not parse_error
            and bool(session_id)
            and "token" in types
            and "Hello from mock model" in tokens
            and types[-1] == "done"
            and "error" not in types
        )
        checks.append(
            _check(
                "mock LLM: success message stream",
                ok,
                f"status={status} events={types[:8]} tokens={tokens[:80]!r}",
            )
        )
        if not ok or not session_id:
            return {"ok": False, "checks": checks}

        # 1b) 用量链路:流式最终 usage -> token_usage -> 日/周/月/年统计非零
        usage_detail: dict[str, dict] = {}
        usage_ok = True
        for gran in ("day", "week", "month", "year"):
            st, raw = _request(
                "GET", f"{base}/api/usage/stats?granularity={gran}"
            )
            data = _parse_json(raw) or {}
            buckets = data.get("buckets") or []
            tokens_sum = sum(int(b.get("total_tokens") or 0) for b in buckets)
            calls_sum = sum(int(b.get("call_count") or 0) for b in buckets)
            usage_detail[gran] = {
                "status": st,
                "ok": data.get("ok"),
                "tokens": tokens_sum,
                "calls": calls_sum,
                "buckets": len(buckets),
            }
            usage_ok = usage_ok and st == 200 and data.get("ok") is True and tokens_sum > 0 and calls_sum > 0
        checks.append(
            _check(
                "mock LLM: token_usage persisted and stats buckets non-zero (day/week/month/year)",
                usage_ok,
                str(usage_detail),
            )
        )
        st, raw = _request("GET", f"{base}/api/usage/summary")
        summary = _parse_json(raw) or {}
        checks.append(
            _check(
                "mock LLM: usage summary reflects recorded call",
                st == 200
                and summary.get("ok") is True
                and int(summary.get("total_tokens") or 0) > 0
                and int(summary.get("call_count") or 0) >= 1
                and summary.get("incomplete_calls") == 0
                and summary.get("unknown_calls") == 0
                and int(summary.get("reasoning_tokens") or 0) > 0
                and summary.get("main_calls") == 1
                and summary.get("aux_calls") == 0
                and (summary.get("call_type_counts") or {}).get("chat") == 1
                and bool((summary.get("pricing") or {}).get("model")),
                f"status={st} total_tokens={summary.get('total_tokens')} "
                f"calls={summary.get('call_count')} main={summary.get('main_calls')} "
                f"aux={summary.get('aux_calls')} reasoning={summary.get('reasoning_tokens')} "
                f"model={(summary.get('pricing') or {}).get('model')}",
            )
        )

        # 2) 审批开关同步 + 拒绝 / 批准
        state_status, raw = _request(
            "POST",
            f"{base}/api/approval-mode",
            {"session_id": session_id, "enabled": True},
        )
        state = _parse_json(raw) or {}
        detail_status, raw = _request("GET", f"{base}/api/sessions/{session_id}")
        detail = _parse_json(raw) or {}
        checks.append(
            _check(
                "mock LLM: approval switch persisted and readable",
                state_status == 200
                and state.get("ok") is True
                and state.get("approval_required") is True
                and detail_status == 200
                and detail.get("approval_required") is True,
                f"post={state} detail_required={detail.get('approval_required')}",
            )
        )

        def wait_approval_request() -> tuple[dict, list[dict]]:
            status, events, parse_error = post_stream(
                "/api/chat", {"session_id": session_id, "message": "approval-test"}
            )
            request = next(
                (
                    event
                    for event in events
                    if event.get("type") == "approval_request" and event.get("name") == "bash"
                ),
                {},
            )
            if status != 200 or parse_error:
                request = {}
            return request, events

        first_request, first_events = wait_approval_request()
        reject_id = str(first_request.get("id") or "")
        reject_status = 0
        reject_events: list[dict] = []
        if reject_id:
            reject_status, reject_events, _ = post_stream(
                "/api/approve",
                {
                    "session_id": session_id,
                    "decision": "reject",
                    "tool_call_id": reject_id,
                },
            )
        reject_results = [
            str(event.get("result") or "")
            for event in reject_events
            if event.get("type") == "tool_end"
        ]
        reject_ok = (
            bool(reject_id)
            and reject_status == 200
            and any("rejected" in result for result in reject_results)
            and reject_events
            and reject_events[-1].get("type") == "done"
        )
        checks.append(
            _check(
                "mock LLM: approval reject flow",
                reject_ok,
                f"request_id={reject_id} results={reject_results[:1]}",
            )
        )

        second_request, _ = wait_approval_request()
        approve_id = str(second_request.get("id") or "")
        approve_status = 0
        approve_events: list[dict] = []
        if approve_id:
            approve_status, approve_events, _ = post_stream(
                "/api/approve",
                {
                    "session_id": session_id,
                    "decision": "approve",
                    "tool_call_id": approve_id,
                },
            )
        approve_results = [
            str(event.get("result") or "")
            for event in approve_events
            if event.get("type") == "tool_end"
        ]
        approve_tokens = "".join(
            str(event.get("content") or "")
            for event in approve_events
            if event.get("type") == "token"
        )
        approve_ok = (
            bool(approve_id)
            and approve_status == 200
            and any("approved-ok" in result for result in approve_results)
            and "approved-ok" in approve_tokens
            and approve_events
            and approve_events[-1].get("type") == "done"
        )
        checks.append(
            _check(
                "mock LLM: approval approve flow",
                approve_ok,
                f"request_id={approve_id} results={approve_results[:1]}",
            )
        )

        # 3) 停止 / 恢复
        _request(
            "POST",
            f"{base}/api/approval-mode",
            {"session_id": session_id, "enabled": False},
        )
        stop_events: list[dict] = []
        stop_sent = False
        stop_http = 0
        request = urllib.request.Request(
            f"{base}/api/chat",
            data=json.dumps(
                {"session_id": session_id, "message": "stop-test"}
            ).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    break
                if not isinstance(event, dict):
                    continue
                stop_events.append(event)
                if (
                    not stop_sent
                    and event.get("type") == "tool_start"
                    and event.get("name") == "bash"
                ):
                    stop_http, _ = _request(
                        "POST", f"{base}/api/stop", {"session_id": session_id}
                    )
                    stop_sent = True
        stopped = next(
            (event for event in stop_events if event.get("type") == "stopped"), {}
        )
        stop_ok = (
            stop_sent
            and stop_http == 200
            and bool(stopped.get("resumable"))
            and stop_events
            and stop_events[-1].get("type") == "done"
        )
        checks.append(
            _check(
                "mock LLM: stop running tool",
                stop_ok,
                f"stop_http={stop_http} stopped={stopped} types={[e.get('type') for e in stop_events][:8]}",
            )
        )

        resume_status, resume_events, resume_parse_error = post_stream(
            "/api/resume", {"session_id": session_id}
        )
        resume_results = [
            str(event.get("result") or "")
            for event in resume_events
            if event.get("type") == "tool_end"
        ]
        resume_tokens = "".join(
            str(event.get("content") or "")
            for event in resume_events
            if event.get("type") == "token"
        )
        resume_ok = (
            resume_status == 200
            and not resume_parse_error
            and any("resumed-ok" in result for result in resume_results)
            and "resumed-ok" in resume_tokens
            and resume_events
            and resume_events[-1].get("type") == "done"
        )
        checks.append(
            _check(
                "mock LLM: resume interrupted run",
                resume_ok,
                f"status={resume_status} results={resume_results[:1]} tokens={resume_tokens[:80]!r}",
            )
        )
    except Exception as err:
        checks.append(_check("mock LLM smoke", False, f"{type(err).__name__}: {err}"))
    finally:
        _cleanup_server(proc, log_handle, tmp, tmp_root)
    return {"ok": all(check["ok"] for check in checks), "checks": checks}


# ---------------------------------------------------------------- ui_smoke
def _npm_command() -> str:
    found = shutil.which("npm")
    if found:
        return found
    return "npm.cmd" if os.name == "nt" else "npm"


def _node_checks(output: str) -> list[dict]:
    """解析 Node 冒烟脚本输出的 JSON(容忍前后有杂项输出)。"""
    start, end = output.find("{"), output.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(output[start : end + 1])
    except ValueError:
        return []
    items = data.get("checks") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [
        _check(str(item.get("name") or "ui_check"), bool(item.get("ok")), str(item.get("detail") or ""))
        for item in items
        if isinstance(item, dict)
    ]


def run_ui_smoke(project_root: str = PROJECT_ROOT, skip_build: bool = False) -> dict:
    """npm run build + Node 组件 SSR 冒烟 + 构建产物检查(不依赖浏览器/jsdom)。

    skip_build=True 时复用调用方刚完成的构建产物(用于 verify 质量门禁已构建前端、
    避免同一次验收重复执行 npm run build)。
    """
    root = Path(project_root).resolve()
    frontend = root / "frontend"
    script = root / "tests" / "ui_smoke.mjs"
    checks: list[dict] = []
    try:
        if skip_build:
            if not (frontend / "dist" / "index.html").is_file():
                checks.append(
                    _check("npm run build", False, "skip_build requested but dist/index.html missing")
                )
                return {"ok": False, "checks": checks}
        else:
            code, output = _run([_npm_command(), "run", "build"], str(frontend), NPM_TIMEOUT)
            checks.append(_check("npm run build", code == 0, output[-DETAIL_MAX:] if code else "ok"))
            if code != 0:
                return {"ok": False, "checks": checks}

        node = shutil.which("node")
        if not node:
            checks.append(_check("node ui_smoke", False, "node not found in PATH"))
            return {"ok": False, "checks": checks}
        if not script.exists():
            checks.append(_check("node ui_smoke", False, f"missing {script}"))
            return {"ok": False, "checks": checks}
        code, output = _run([node, str(script)], str(root), NODE_TIMEOUT)
        node_checks = _node_checks(output)
        checks.extend(node_checks)
        if code != 0 or not node_checks:
            detail = output[-DETAIL_MAX:] if output else f"exit code {code}"
            if node_checks:
                failed = [c["name"] for c in node_checks if not c["ok"]]
                detail = f"failed: {', '.join(failed)}; {detail}"
            checks.append(_check("node ui_smoke", False, detail))
        else:
            checks.append(_check("node ui_smoke", True, f"{len(node_checks)} checks passed"))
    except Exception as err:
        checks.append(_check("ui_smoke", False, f"{type(err).__name__}: {err}"))
    return {"ok": all(check["ok"] for check in checks), "checks": checks}


# ---------------------------------------------------------------- 汇总 / CLI
def run_acceptance(
    with_ui: bool = False, project_root: str = PROJECT_ROOT, skip_build: bool = False
) -> dict:
    """运行验收:web_smoke 与 mock LLM 场景冒烟必跑,ui_smoke 仅在 with_ui=True 时运行。"""
    web = run_web_smoke(project_root)
    mock_model = run_mock_model_smoke(project_root)
    result: dict = {
        "ok": bool(web["ok"] and mock_model["ok"]),
        "web": web,
        "mock_model": mock_model,
        "ui": None,
        "checks": list(web["checks"]),
    }
    result["checks"].extend(mock_model["checks"])
    if with_ui:
        ui = run_ui_smoke(project_root, skip_build=skip_build)
        result["ui"] = ui
        result["checks"].extend(ui["checks"])
        result["ok"] = bool(result["ok"] and ui["ok"])
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="nanocode 交付验收(Web 冒烟 + 可选 UI 冒烟)")
    parser.add_argument(
        "--with-ui",
        action="store_true",
        help="同时执行 npm run build 与前端组件/产物冒烟(较慢)",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出完整结果")
    args = parser.parse_args(argv)

    result = run_acceptance(with_ui=args.with_ui)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for check in result["checks"]:
            status = "PASS" if check["ok"] else "FAIL"
            detail = f" - {check['detail']}" if check.get("detail") else ""
            print(f"{status} {check['name']}{detail}")
        print("acceptance:", "OK" if result["ok"] else "FAILED")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
