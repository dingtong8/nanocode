"""项目质量门禁:读取 verify.toml / pyproject.toml 命令列表并执行测试/构建/类型检查。

- 配置位置:工作区根目录 verify.toml(顶层) 或 pyproject.toml 的 [tool.nanocode.verify]
- 未配置 commands 时自动发现:pytest / ruff(存在 pyproject.toml 且已安装)、
  frontend/package.json 的 build / test 脚本;命令不存在则跳过不报错。
- 每条命令有超时(默认 120s)与输出上限(32KiB 截断);失败时生成结构化摘要,
  通过 verify_result 事件推给前端,并由 verify 工具回传给模型。
- 自进化模式下不执行自定义命令(由受保护的 verify.py 链路负责,避免重复与绕过)。
"""

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from nanocode_core.common.runtime import (
    current_session_id,
    emit_event,
    is_cancelled,
    workspace,
)
from nanocode_core.settings import (
    VERIFY_CMD_TIMEOUT,
    VERIFY_KEY_LINES,
    VERIFY_OUTPUT_MAX_BYTES,
    VERIFY_OUTPUT_PREVIEW_CHARS,
    VERIFY_SUMMARY_MAX_CHARS,
)

_ERROR_RE = re.compile(
    r"(FAILED|FAIL|ERROR|Error|AssertionError|Traceback|Exception|"
    r"error\s*[:\[]|TS\d{4}:|✗|✘|E\s{2,}|^\s*E\s)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GateCommand:
    label: str
    argv: list[str]
    cwd: str
    source: str = "config"


# ---------------------------------------------------------------- 配置加载
def _resolve_cwd(root: Path, raw: str | None) -> str | None:
    if not raw or not str(raw).strip():
        return str(root)
    candidate = Path(str(raw).strip())
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None
    return str(resolved) if resolved.is_dir() else None


def _expand_argv(argv: list[str]) -> list[str]:
    """展开配置里的跨平台占位符:当前解释器 {python} 与 npm 可执行文件 {npm}。"""
    npm = shutil.which("npm") or ("npm.cmd" if os.name == "nt" else "npm")
    return [
        sys.executable
        if part == "{python}"
        else npm
        if part == "{npm}"
        else part
        for part in argv
    ]


def _parse_command_item(item, root: Path) -> GateCommand | None:
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        try:
            raw_argv = shlex.split(text, posix=True)
        except ValueError:
            return None
        return GateCommand(label=text, argv=_expand_argv(raw_argv), cwd=str(root)) if raw_argv else None
    if isinstance(item, dict):
        raw_argv = item.get("argv")
        if isinstance(raw_argv, list) and raw_argv:
            raw_argv = [str(part) for part in raw_argv]
            label = str(item.get("label") or " ".join(raw_argv))
        else:
            text = str(item.get("cmd") or item.get("command") or "").strip()
            if not text:
                return None
            try:
                raw_argv = shlex.split(text, posix=True)
            except ValueError:
                return None
            if not raw_argv:
                return None
            label = str(item.get("label") or text)
        cwd = _resolve_cwd(root, item.get("cwd"))
        if cwd is None:
            return None
        return GateCommand(label=label, argv=_expand_argv(raw_argv), cwd=cwd)
    return None


def _config_table(root: Path) -> tuple[dict, str | None, str]:
    """返回 (verify 配置表, 配置路径, 错误信息)。"""
    vt = root / "verify.toml"
    if vt.is_file():
        try:
            data = tomllib.loads(vt.read_text(encoding="utf-8"))
        except (OSError, ValueError, tomllib.TOMLDecodeError) as err:
            return {}, str(vt), f"verify.toml 解析失败: {err}"
        table = data.get("verify") if isinstance(data.get("verify"), dict) else data
        return (table if isinstance(table, dict) else {}), str(vt), ""
    py = root / "pyproject.toml"
    if py.is_file():
        try:
            data = tomllib.loads(py.read_text(encoding="utf-8"))
        except (OSError, ValueError, tomllib.TOMLDecodeError) as err:
            return {}, str(py), f"pyproject.toml 解析失败: {err}"
        table = (
            ((data.get("tool") or {}).get("nanocode") or {}).get("verify")
            if isinstance(data.get("tool"), dict)
            else None
        )
        return (table if isinstance(table, dict) else {}), str(py), ""
    return {}, "", ""


def _auto_commands(root: Path) -> list[GateCommand]:
    """自动发现可用检查命令;命令不存在/脚本缺失就跳过,不报错。"""
    commands: list[GateCommand] = []
    if (root / "pyproject.toml").is_file():
        for module, label, extra in (
            ("pytest", "pytest", ["-q"]),
            ("ruff", "ruff", ["check", "."]),
        ):
            if importlib.util.find_spec(module) is not None:
                commands.append(
                    GateCommand(
                        label=label,
                        argv=[sys.executable, "-m", module, *extra],
                        cwd=str(root),
                        source="auto",
                    )
                )
    package = root / "frontend" / "package.json"
    if package.is_file():
        try:
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError):
            scripts = {}
        npm = shutil.which("npm") or ("npm.cmd" if os.name == "nt" else "npm")
        if isinstance(scripts, dict) and "build" in scripts:
            commands.append(
                GateCommand(
                    label="npm run build",
                    argv=[npm, "run", "build"],
                    cwd=str(package.parent),
                    source="auto",
                )
            )
        test_script = str(scripts.get("test") or "")
        if test_script and "no test specified" not in test_script:
            commands.append(
                GateCommand(
                    label="npm test",
                    argv=[npm, "test"],
                    cwd=str(package.parent),
                    source="auto",
                )
            )
    return commands


def load_config(root: str | Path | None = None) -> tuple[dict, str]:
    """读取质量门禁配置;返回 (配置字典, 错误信息)。"""
    ws = Path(root or workspace()).resolve()
    table, config_path, error = _config_table(ws)
    if error:
        return {}, error
    enabled = bool(table.get("enabled", True))
    auto = bool(table.get("auto", True))
    timeout = table.get("timeout", VERIFY_CMD_TIMEOUT)
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        timeout = VERIFY_CMD_TIMEOUT
    timeout = max(1, min(600, timeout))

    raw_commands = table.get("commands")
    commands: list[GateCommand] = []
    if isinstance(raw_commands, list):
        for item in raw_commands:
            spec = _parse_command_item(item, ws)
            if spec is not None:
                commands.append(spec)
    elif raw_commands is None:
        commands = _auto_commands(ws)
    return {
        "enabled": enabled,
        "auto": auto,
        "timeout": timeout,
        "commands": commands,
        "config_path": config_path,
    }, ""


# ---------------------------------------------------------------- 执行
def _truncate_bytes(text: str, limit: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, False
    mark = "\n... [output truncated]"
    mark_bytes = mark.encode("utf-8")
    if limit <= len(mark_bytes):
        return raw[:limit].decode("utf-8", errors="ignore"), True
    head = raw[: limit - len(mark_bytes)].decode("utf-8", errors="ignore")
    return head + mark, True


def _key_lines(output: str) -> list[str]:
    seen: set[str] = set()
    picked: list[str] = []
    for line in output.splitlines():
        text = line.strip()
        if not text or len(text) > 400:
            continue
        if _ERROR_RE.search(text) and text not in seen:
            seen.add(text)
            picked.append(text)
            if len(picked) >= VERIFY_KEY_LINES:
                break
    return picked


def _missing_executable(argv: list[str]) -> bool:
    if not argv:
        return True
    executable = argv[0]
    if os.path.isabs(executable) or os.sep in executable or "/" in executable:
        return not Path(executable).is_file()
    return shutil.which(executable) is None


def _offload_log(output: str, label: str, session_id: str) -> str:
    """把完整命令输出写入会话 scratch,返回可读路径;没有会话上下文或失败时返回空串。"""
    if not session_id or not output:
        return ""
    try:
        from nanocode_core.common import scratch

        name = f"quality_{int(time.time() * 1000)}_{abs(hash(label)) % 100000}.txt"
        path, _ = scratch.write_scratch(session_id, name, output)
        return path
    except Exception:
        return ""


def _run_one(spec: GateCommand, timeout: int, session_id: str = "") -> dict:
    base = {
        "command": spec.label,
        "cwd": spec.cwd,
        "source": spec.source,
        "ok": False,
        "status": "failed",
        "exit_code": None,
        "key_lines": [],
        "output_preview": "",
        "truncated": False,
        "log_path": "",
    }
    if _missing_executable(spec.argv):
        if spec.source == "auto":
            # 自动发现的工具(如 pytest/ruff)不存在时按约定跳过
            return {
                **base,
                "ok": True,
                "status": "missing",
                "output_preview": "command not found (auto-discovered, skipped)",
            }
        # 显式配置的必需命令缺失必须失败并给出可读原因,不能显示 missing 还 PASS
        reason = f"required command not found: {spec.argv[0]}"
        return {
            **base,
            "ok": False,
            "status": "missing",
            "output_preview": reason,
            "key_lines": [reason],
        }
    try:
        proc = subprocess.run(
            spec.argv,
            cwd=spec.cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = proc.stdout or ""
        exit_code = proc.returncode
        status = "ok" if exit_code == 0 else "failed"
    except subprocess.TimeoutExpired as err:
        raw = err.output or ""
        output = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        output += f"\n... timed out after {timeout}s"
        exit_code = -1
        status = "timeout"
    except OSError as err:
        return {**base, "status": "error", "output_preview": f"{type(err).__name__}: {err}"}

    bounded, truncated = _truncate_bytes(output, VERIFY_OUTPUT_MAX_BYTES)
    preview, _ = _truncate_bytes(bounded, VERIFY_OUTPUT_PREVIEW_CHARS)
    log_path = ""
    if exit_code != 0 or len(output) > VERIFY_OUTPUT_PREVIEW_CHARS:
        log_path = _offload_log(output, spec.label, session_id)
    return {
        **base,
        "ok": exit_code == 0,
        "status": status,
        "exit_code": exit_code,
        "key_lines": _key_lines(bounded),
        "output_preview": preview.strip(),
        "truncated": truncated,
        "log_path": log_path,
    }


def _format_summary(result: dict) -> str:
    if result.get("error"):
        return f"[verify] ERROR: {result['error']}"[:VERIFY_SUMMARY_MAX_CHARS]
    if result.get("skipped"):
        return f"[verify] SKIPPED: {result.get('reason') or 'no checks'}"
    commands = result.get("commands") or []
    failed = [cmd for cmd in commands if not cmd.get("ok")]
    status = "FAIL" if failed else "PASS"
    lines = [f"[verify] {status} ({len(commands) - len(failed)}/{len(commands)} passed)"]
    for cmd in commands:
        state = cmd.get("status")
        code = cmd.get("exit_code")
        tag = "ok" if cmd.get("ok") else "FAIL"
        suffix = f", exit {code}" if code is not None else ""
        extra = f" ({state})" if state != "ok" and state != "failed" else ""
        lines.append(f"- [{tag}] {cmd.get('command')}{suffix}{extra}")
        if not cmd.get("ok"):
            for line in cmd.get("key_lines") or []:
                lines.append(f"    {line}")
            preview = str(cmd.get("output_preview") or "").strip()
            if preview and not cmd.get("key_lines"):
                for line in preview.splitlines()[-VERIFY_KEY_LINES:]:
                    lines.append(f"    {line}")
            elif preview:
                lines.append("    ... output excerpt ...")
                for line in preview.splitlines()[-4:]:
                    lines.append(f"    {line}")
            if cmd.get("truncated"):
                lines.append("    (output truncated)")
            if cmd.get("log_path"):
                lines.append(f"    full log: {cmd['log_path']}")
    text = "\n".join(lines)
    if len(text) > VERIFY_SUMMARY_MAX_CHARS:
        text = text[: VERIFY_SUMMARY_MAX_CHARS - 32].rstrip() + "\n... [summary truncated]"
    return text


def _skipped(reason: str, *, source: str = "tool", **extra) -> dict:
    return {
        "ok": True,
        "skipped": True,
        "source": source,
        "reason": reason,
        "commands": [],
        "summary": f"[verify] SKIPPED: {reason}",
        **extra,
    }


def _emit_result(result: dict) -> None:
    emit_event(
        {
            "type": "verify_result",
            "source": result.get("source") or "tool",
            "ok": bool(result.get("ok")),
            "skipped": bool(result.get("skipped")),
            "summary": str(result.get("summary") or "")[:VERIFY_SUMMARY_MAX_CHARS],
            "commands": [
                {
                    "command": cmd.get("command"),
                    "ok": bool(cmd.get("ok")),
                    "status": cmd.get("status"),
                    "exit_code": cmd.get("exit_code"),
                    "key_lines": list(cmd.get("key_lines") or [])[:VERIFY_KEY_LINES],
                }
                for cmd in (result.get("commands") or [])
            ],
        }
    )


def run_quality_gate(
    root: str | Path | None = None,
    *,
    source: str = "tool",
    auto_only: bool = False,
    emit: bool = True,
) -> dict:
    """执行质量门禁;失败/超时/输出过大都不抛异常,返回结构化结果并推送 verify_result 事件。"""
    if is_cancelled():
        return _skipped("cancelled by user", source=source)
    ws = Path(root or workspace()).resolve()
    config, error = load_config(ws)
    if error:
        if auto_only:
            return _skipped(f"config error: {error}", source=source, error=error)
        result = {
            "ok": False,
            "skipped": False,
            "source": source,
            "error": error,
            "commands": [],
            "summary": _format_summary({"error": error}),
        }
        if emit:
            _emit_result(result)
        return result
    if not config.get("enabled"):
        result = _skipped("disabled by verify config", source=source)
        if not auto_only and emit:
            _emit_result(result)
        return result
    if auto_only and not config.get("auto"):
        return _skipped("auto verify disabled", source=source)
    commands: list[GateCommand] = config.get("commands") or []
    if not commands:
        result = _skipped("no verify commands configured or discovered", source=source)
        if not auto_only and emit:
            _emit_result(result)
        return result

    timeout = int(config.get("timeout") or VERIFY_CMD_TIMEOUT)
    session_id = current_session_id()
    results: list[dict] = []
    for spec in commands:
        if is_cancelled():
            break
        results.append(_run_one(spec, timeout, session_id))
    failed = [cmd for cmd in results if not cmd.get("ok")]
    result = {
        "ok": not failed,
        "skipped": not results,
        "source": source,
        "config_path": config.get("config_path") or "",
        "commands": results,
    }
    result["summary"] = _format_summary(result)
    if not results:
        result["reason"] = "cancelled by user"
    if emit:
        _emit_result(result)
    return result
