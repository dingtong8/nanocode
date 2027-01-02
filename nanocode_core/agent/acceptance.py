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
        env = os.environ.copy()
        # 隔离运行数据与密钥:不污染真实会话库,也不依赖外部 LLM 网络
        env["NANOCODE_DB"] = str(tmp / "smoke.db")
        env["NANOCODE_CONFIG"] = str(tmp / "config.json")
        env["DEEPSEEK_API_KEY"] = ""
        env["PYTHONIOENCODING"] = "utf-8"
        env["NANOCODE_NO_BROWSER"] = "1"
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
            text = raw.decode("utf-8", errors="replace")
            events = []
            parse_error = ""
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError as err:
                    parse_error = str(err)
                    break
            types = [event.get("type") for event in events if isinstance(event, dict)]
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
    except Exception as err:
        checks.append(_check("web_smoke", False, f"{type(err).__name__}: {err}"))
    finally:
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


def run_ui_smoke(project_root: str = PROJECT_ROOT) -> dict:
    """npm run build + Node 组件 SSR 冒烟 + 构建产物检查(不依赖浏览器/jsdom)。"""
    root = Path(project_root).resolve()
    frontend = root / "frontend"
    script = root / "tests" / "ui_smoke.mjs"
    checks: list[dict] = []
    try:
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
def run_acceptance(with_ui: bool = False, project_root: str = PROJECT_ROOT) -> dict:
    """运行验收:web_smoke 必跑,ui_smoke 仅在 with_ui=True 时运行。"""
    web = run_web_smoke(project_root)
    result: dict = {
        "ok": web["ok"],
        "web": web,
        "ui": None,
        "checks": list(web["checks"]),
    }
    if with_ui:
        ui = run_ui_smoke(project_root)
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
