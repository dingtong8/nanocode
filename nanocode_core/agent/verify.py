"""自进化的验证与回滚(受保护,Agent 不得修改)。

流程(负反馈闭环):
    本轮所有工具执行完 → 工作区检查(项目根、启动时干净、untracked 合规)
      → git add -A 看有没有改动 → 有改动:
      路径检查(只允许 EVOLVABLE_PATHS)→ compileall → evals(通过率 >= 基线)
      → 改动涉及 frontend/ 时跑 npm run build → 通过则 commit,
      任何一步失败则 git reset --hard <本轮开始前的 HEAD> 并返回失败原因。

verify_node 在 graph.py 里调用 run_verify;结果写进 state["verify"],由 worker
翻译成 notice 事件;失败/成功说明也以 SystemMessage 回传给模型。
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from nanocode_core import safety
from nanocode_core.safety import PROJECT_ROOT, check_changed_paths
from nanocode_core.settings import (
    VERIFY_KEY_LINES,
    VERIFY_OUTPUT_MAX_BYTES,
    VERIFY_OUTPUT_PREVIEW_CHARS,
    VERIFY_SUMMARY_MAX_CHARS,
)

COMPILE_TIMEOUT = 180  # compileall 超时(秒)
EVAL_TIMEOUT = 180  # evals/runner.py 超时(秒)
FRONTEND_TIMEOUT = 180  # npm run build 超时(秒)
DETAIL_MAX = 800  # 回传给模型的失败输出截断长度(前 800 字符)
COMPILE_TARGETS = ["nanocode.py", "web_server.py", "nanocode_core"]


def _run(args: list[str], cwd: str, timeout: float = 60) -> tuple[int, str]:
    """跑一个子进程,合并 stdout/stderr 返回 (returncode, 输出);超时返回 -1。"""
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
        return proc.returncode, proc.stdout or ""
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except OSError as err:
        return 127, f"{type(err).__name__}: {err}"


def _git(args: list[str], cwd: str, timeout: float = 60) -> tuple[int, str]:
    return _run(["git", *args], cwd, timeout=timeout)


def _python(args: list[str], python_cmd: list[str] | None = None) -> list[str]:
    """优先按项目约定用 uv run python;环境里没有 uv 时退回当前解释器。"""
    if python_cmd:
        return [*python_cmd, *args]
    if shutil.which("uv"):
        return ["uv", "run", "python", *args]
    return [sys.executable, *args]


def git_head(cwd: str) -> str:
    """当前 git HEAD;不是 git 仓库或没有提交时返回空串。"""
    code, out = _git(["rev-parse", "HEAD"], cwd)
    return out.strip() if code == 0 else ""


def git_status(cwd: str) -> str:
    """当前工作区 git status --porcelain(本轮开始前记录,用于判断是否 clean)。"""
    code, out = _git(["status", "--porcelain"], cwd)
    return out.strip() if code == 0 else ""


def is_project_root(cwd: str, root: str | None = None) -> bool:
    try:
        return Path(cwd).resolve() == Path(root or PROJECT_ROOT).resolve()
    except OSError:
        return False


def _rollback(
    cwd: str,
    base_commit: str,
    reason: str,
    detail: str = "",
    changed: list[str] | None = None,
) -> dict:
    target = base_commit or "HEAD"
    code, out = _git(["reset", "--hard", target], cwd)
    if code != 0:
        extra = f"rollback failed: {out.strip()}"
        detail = f"{detail}\n{extra}" if detail else extra
    return {
        "status": "rolled_back",
        "base": target,
        "reason": reason,
        "detail": detail[:DETAIL_MAX],
        "changed": changed or [],
    }


def _commit_message(changed: list[str]) -> str:
    label = ", ".join(changed[:3]) + ("..." if len(changed) > 3 else "")
    return f"evolve: update {label}"[:120]


def _untracked_offenders(cwd: str) -> list[str]:
    """未跟踪且未被 .gitignore 忽略、又不在可进化白名单内的文件。"""
    code, out = _git(["ls-files", "--others", "--exclude-standard"], cwd)
    if code != 0:
        return []
    files = [line.strip() for line in out.splitlines() if line.strip()]
    return [rel for rel in files if not safety.is_evolvable(rel)]


def _read_baseline(root: str) -> float | None:
    path = os.path.join(root, "evals", "baseline.json")
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
        return float(data["pass_rate"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _parse_runner_json(output: str) -> dict | None:
    start, end = output.find("{"), output.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(output[start : end + 1])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _failed_summary(result: dict) -> str:
    lines = []
    for item in result.get("failed") or []:
        if isinstance(item, dict):
            lines.append(f"{item.get('id')}: {item.get('error')}")
    return "; ".join(lines)


def _run_evals(root: str, python_cmd: list[str] | None) -> tuple[dict | None, str]:
    """跑 evals/runner.py,返回 (JSON 结果, 错误输出)。"""
    runner = os.path.join(root, "evals", "runner.py")
    code, out = _run(
        _python([runner], python_cmd), root, timeout=EVAL_TIMEOUT
    )
    if code != 0:
        return None, out.strip()[:DETAIL_MAX]
    data = _parse_runner_json(out)
    if data is None:
        return None, f"evals runner produced no JSON:\n{out.strip()}"[:DETAIL_MAX]
    return data, ""


def _frontend_build(root: str) -> tuple[int, str]:
    npm = shutil.which("npm") or "npm"
    return _run([npm, "run", "build"], os.path.join(root, "frontend"), FRONTEND_TIMEOUT)


def run_verify(
    base_commit: str,
    cwd: str,
    *,
    base_status: str = "",
    strict: bool = False,
    project_root: str | None = None,
    python_cmd: list[str] | None = None,
    run_evals: bool = True,
    with_ui: bool = False,
    with_acceptance: bool | None = None,
) -> dict:
    """执行一次确认/提交或回滚,返回 verify 结果字典。

    status: clean / committed / rolled_back / blocked / skipped
    strict=True 是自进化模式:工作区开始时就不 clean 直接 blocked;
    strict=False 是日常模式:同样不 commit/reset,但只跳过并提示,不阻断对话。

    with_acceptance:提交成功后运行 web_smoke(可选 with_ui 追加 ui_smoke)。
    默认只在真实项目根的完整验证(run_evals=True)时自动执行;验收失败只记录在
    result["acceptance"],不会触发回滚(交给用户/上级流程决定)。
    """
    root = project_root or PROJECT_ROOT
    if not is_project_root(cwd, root):
        return {
            "status": "skipped",
            "reason": "workspace is not the project root; verify skipped",
        }

    if base_status.strip():
        if strict:
            return {
                "status": "blocked",
                "reason": "workspace was not clean before this round; commit or stash changes first",
            }
        return {
            "status": "skipped",
            "reason": "workspace was not clean before this round; auto-commit skipped (clean it up first)",
        }

    # 未跟踪且不在白名单/忽略列表里的文件不静默卷进提交,先让用户清理
    offenders = _untracked_offenders(cwd)
    if offenders:
        return {
            "status": "blocked",
            "reason": "untracked files outside EVOLVABLE_PATHS (clean them up first): "
            + ", ".join(offenders[:5]),
        }

    code, out = _git(["add", "-A"], cwd)
    if code != 0:
        return {"status": "skipped", "detail": out.strip()[:DETAIL_MAX]}

    # 暂存区没有差异 = 工作区没有改动(git add -A 之后既含已跟踪修改也含新文件)
    code, _ = _git(["diff", "--cached", "--quiet"], cwd)
    if code == 0:
        return {"status": "clean"}

    code, out = _git(["diff", "--cached", "--name-only"], cwd)
    changed = [line.strip() for line in out.splitlines() if line.strip()]

    blocked = check_changed_paths(changed)
    if blocked:
        return _rollback(cwd, base_commit, blocked, changed=changed)

    code, out = _run(
        _python(["-m", "compileall", "-q", *COMPILE_TARGETS], python_cmd),
        root,
        timeout=COMPILE_TIMEOUT,
    )
    if code != 0:
        return _rollback(
            cwd, base_commit, "compileall failed", out.strip()[:DETAIL_MAX], changed
        )

    if run_evals:
        data, error = _run_evals(root, python_cmd)
        if data is None:
            return _rollback(
                cwd, base_commit, "evals runner failed", error, changed
            )
        baseline = _read_baseline(root)
        if baseline is None:
            return _rollback(
                cwd,
                base_commit,
                "evals baseline missing; run evals/runner.py --update-baseline",
                "",
                changed,
            )
        try:
            pass_rate = float(data.get("pass_rate", 0.0))
        except (TypeError, ValueError):
            pass_rate = 0.0
        if pass_rate < baseline:
            summary = (
                f"pass_rate {pass_rate:.2f} < baseline {baseline:.2f}; "
                + _failed_summary(data)
            )
            return _rollback(
                cwd, base_commit, "evals below baseline", summary, changed
            )

    if any(rel.startswith("frontend/") for rel in changed):
        code, out = _frontend_build(root)
        if code != 0:
            return _rollback(
                cwd, base_commit, "frontend npm run build failed", out.strip()[:DETAIL_MAX], changed
            )

    message = _commit_message(changed)
    code, out = _git(["commit", "-m", message], cwd)
    if code != 0:
        return _rollback(
            cwd, base_commit, "git commit failed", out.strip()[:DETAIL_MAX], changed
        )

    code, out = _git(["rev-parse", "--short", "HEAD"], cwd)
    result = {
        "status": "committed",
        "commit": out.strip() if code == 0 else "",
        "message": message,
        "changed": changed,
    }
    if with_acceptance is None:
        with_acceptance = bool(run_evals) and Path(root).resolve() == Path(PROJECT_ROOT).resolve()
    if with_acceptance:
        from nanocode_core.agent.acceptance import run_acceptance

        try:
            result["acceptance"] = run_acceptance(with_ui=with_ui, project_root=root)
        except Exception as err:
            result["acceptance"] = {
                "ok": False,
                "checks": [
                    {
                        "name": "acceptance",
                        "ok": False,
                        "detail": f"{type(err).__name__}: {err}",
                    }
                ],
            }
    return result


def _acceptance_failure(result: dict) -> str:
    """验收失败时的简短提示(不含会触发回滚的逻辑)。"""
    acceptance = result.get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("ok", True):
        return ""
    failed = [
        str(check.get("name") or "check")
        for check in acceptance.get("checks") or []
        if isinstance(check, dict) and not check.get("ok")
    ]
    return "acceptance failed: " + (", ".join(failed[:5]) or "unknown")


def feedback(result: dict) -> str:
    """把 verify 结果转成回传给模型的说明(SystemMessage);无需告知时返回空串。"""
    status = result.get("status")
    if status == "committed":
        files = ", ".join(result.get("changed") or [])
        commit = str(result.get("commit") or "")[:7]
        text = (
            f"[verify] passed: changes committed as {commit} "
            f"({result.get('message') or ''}); files: {files}."
        )
        warning = _acceptance_failure(result)
        if warning:
            text += f"\n[verify] {warning} (changes kept; no auto rollback)."
        return text
    if status == "rolled_back":
        base = str(result.get("base") or "HEAD")[:7]
        lines = [
            f"[verify] FAILED: all changes of this round were rolled back to {base}.",
            f"reason: {result.get('reason') or 'unknown'}",
        ]
        detail = str(result.get("detail") or "").strip()
        if detail:
            lines.append(detail)
        return "\n".join(lines)
    if status == "blocked":
        return (
            f"[verify] blocked: {result.get('reason') or 'unknown'}. "
            "Nothing was committed or rolled back; clean the workspace before continuing."
        )
    return ""


# ---------------------------------------------------------------- 普通模式独立验收
def parse_verify_command(message: str) -> tuple[bool, bool]:
    """解析 /verify [--with-ui] 斜杠命令,返回 (是否命令, 是否带 UI 冒烟)。"""
    text = (message or "").strip()
    if text == "/verify":
        return True, False
    if text.startswith("/verify "):
        tokens = text[len("/verify") :].strip().split()
        with_ui = any(tok in ("--with-ui", "--ui", "ui") for tok in tokens)
        return True, with_ui
    return False, False


def _project_check(
    name: str,
    ok: bool,
    *,
    status: str | None = None,
    exit_code: int | None = None,
    output: str = "",
    detail: str = "",
) -> dict:
    """构造一条验收检查结果(输出去重截断 + 关键错误行)。"""
    from nanocode_core.agent import quality_gate

    bounded, truncated = quality_gate._truncate_bytes(output, VERIFY_OUTPUT_MAX_BYTES)
    preview, _ = quality_gate._truncate_bytes(bounded, VERIFY_OUTPUT_PREVIEW_CHARS)
    key_lines = quality_gate._key_lines(bounded)
    if not ok and not key_lines and detail:
        key_lines = [detail[:400]]
    return {
        "name": name,
        "ok": bool(ok),
        "status": status or ("ok" if ok else "failed"),
        "exit_code": exit_code,
        "key_lines": key_lines,
        "output_preview": preview.strip(),
        "truncated": truncated,
        "detail": detail[:400],
    }


def _format_project_checks(checks: list[dict]) -> str:
    failed = [item for item in checks if not item.get("ok")]
    ok_count = len(checks) - len(failed)
    lines = [f"[verify] {'FAIL' if failed else 'PASS'} ({ok_count}/{len(checks)} passed)"]
    for item in checks:
        state = item.get("status") or ("ok" if item.get("ok") else "failed")
        code = item.get("exit_code")
        tag = "ok" if item.get("ok") else "FAIL"
        suffix = f", exit {code}" if code is not None else ""
        extra = f" ({state})" if state not in ("ok", "failed") else ""
        lines.append(f"- [{tag}] {item.get('name')}{suffix}{extra}")
        if not item.get("ok"):
            key_lines = list(item.get("key_lines") or [])
            for line in key_lines[:VERIFY_KEY_LINES]:
                lines.append(f"    {line}")
            preview = str(item.get("output_preview") or "").strip()
            if preview and not key_lines:
                for line in preview.splitlines()[-VERIFY_KEY_LINES:]:
                    lines.append(f"    {line}")
            elif preview:
                lines.append("    ... output excerpt ...")
                for line in preview.splitlines()[-4:]:
                    lines.append(f"    {line}")
            if item.get("truncated"):
                lines.append("    (output truncated)")
    text = "\n".join(lines)
    if len(text) > VERIFY_SUMMARY_MAX_CHARS:
        text = text[: VERIFY_SUMMARY_MAX_CHARS - 30].rstrip() + "\n... [summary truncated]"
    return text


def _emit_project_result(result: dict) -> None:
    from nanocode_core.common.runtime import emit_event

    emit_event(
        {
            "type": "verify_result",
            "source": "command",
            "ok": bool(result.get("ok")),
            "skipped": bool(result.get("skipped")),
            "summary": str(result.get("summary") or "")[:VERIFY_SUMMARY_MAX_CHARS],
            "commands": [
                {
                    "command": item.get("name"),
                    "ok": bool(item.get("ok")),
                    "status": item.get("status"),
                    "exit_code": item.get("exit_code"),
                    "key_lines": list(item.get("key_lines") or [])[:VERIFY_KEY_LINES],
                }
                for item in (result.get("checks") or [])
            ],
        }
    )


def run_project_checks(
    cwd: str | Path | None = None,
    *,
    with_ui: bool = False,
    web: bool = False,
    include_evals: bool = True,
    emit: bool = True,
) -> dict:
    """普通模式独立验收:compileall + evals + 质量门禁命令 + 可选 Web/UI 冒烟。

    只读检查,不会自动回滚、不会 git add/commit,也不修改工作区文件;
    失败项汇总为结构化摘要并推送 verify_result(source=command) 事件。
    配置 `enabled = false` 时跳过全部检查。
    """
    from nanocode_core.agent import quality_gate

    root = Path(cwd or PROJECT_ROOT).resolve()
    checks: list[dict] = []
    if not root.is_dir():
        result = {
            "ok": False,
            "skipped": False,
            "source": "command",
            "checks": [],
            "summary": f"[verify] ERROR: 工作区不存在: {root}",
        }
        if emit:
            _emit_project_result(result)
        return result

    config, config_error = quality_gate.load_config(root)
    if config_error:
        result = {
            "ok": False,
            "skipped": False,
            "source": "command",
            "checks": [],
            "summary": f"[verify] ERROR: config error: {config_error}",
        }
        if emit:
            _emit_project_result(result)
        return result
    if not config.get("enabled"):
        result = {
            "ok": True,
            "skipped": True,
            "source": "command",
            "reason": "disabled by verify config",
            "checks": [],
            "summary": "[verify] SKIPPED: disabled by verify config",
        }
        if emit:
            _emit_project_result(result)
        return result

    # 1) compileall(只检查存在/可用的目标,不修改文件)
    targets = [name for name in COMPILE_TARGETS if (root / name).exists()]
    if not targets and ((root / "pyproject.toml").is_file() or any(root.glob("*.py"))):
        targets = ["."]
    if targets:
        code, output = _run(
            _python(["-m", "compileall", "-q", *targets]),
            str(root),
            timeout=COMPILE_TIMEOUT,
        )
        status = "ok" if code == 0 else ("timeout" if code == -1 else "failed")
        checks.append(_project_check("compileall", code == 0, status=status, exit_code=code, output=output))

    # 2) 质量门禁命令(verify.toml / pyproject / 自动发现;不重复 emit 事件)
    gate = quality_gate.run_quality_gate(root, source="command", emit=False)
    if gate.get("error"):
        checks.append(
            _project_check(
                "verify config",
                False,
                status="error",
                detail=str(gate.get("error") or "verify config error"),
            )
        )
    elif not gate.get("skipped"):
        for cmd in gate.get("commands") or []:
            checks.append(
                {
                    "name": f"verify: {cmd.get('command') or 'command'}",
                    "ok": bool(cmd.get("ok")),
                    "status": cmd.get("status") or ("ok" if cmd.get("ok") else "failed"),
                    "exit_code": cmd.get("exit_code"),
                    "key_lines": list(cmd.get("key_lines") or [])[:VERIFY_KEY_LINES],
                    "output_preview": str(cmd.get("output_preview") or ""),
                    "truncated": bool(cmd.get("truncated")),
                    "detail": "",
                }
            )

    # 3) evals/runner.py(仅当工作区存在时;不触发 git/verify 回滚)
    runner = root / "evals" / "runner.py"
    if include_evals and runner.is_file():
        code, output = _run(_python([str(runner)]), str(root), timeout=EVAL_TIMEOUT)
        if code != 0:
            status = "timeout" if code == -1 else "failed"
            checks.append(
                _project_check(
                    "evals/runner.py",
                    False,
                    status=status,
                    exit_code=code,
                    output=output,
                    detail=f"evals runner exited with {code}",
                )
            )
        else:
            data = _parse_runner_json(output)
            baseline = _read_baseline(str(root))
            if data is None:
                checks.append(
                    _project_check(
                        "evals/runner.py",
                        False,
                        status="error",
                        exit_code=code,
                        output=output,
                        detail="evals runner produced no JSON",
                    )
                )
            else:
                try:
                    pass_rate = float(data.get("pass_rate", 0.0))
                except (TypeError, ValueError):
                    pass_rate = 0.0
                if baseline is None:
                    checks.append(
                        _project_check(
                            "evals/runner.py",
                            False,
                            status="failed",
                            exit_code=code,
                            output=output,
                            detail="evals baseline missing",
                        )
                    )
                elif pass_rate < baseline:
                    summary = (
                        f"pass_rate {pass_rate:.2f} < baseline {baseline:.2f}; "
                        + _failed_summary(data)
                    )
                    checks.append(
                        _project_check(
                            "evals/runner.py",
                            False,
                            status="failed",
                            exit_code=code,
                            output=output,
                            detail=summary,
                        )
                    )
                else:
                    checks.append(
                        {
                            "name": "evals/runner.py",
                            "ok": True,
                            "status": "ok",
                            "exit_code": code,
                            "key_lines": [],
                            "output_preview": "",
                            "truncated": False,
                            "detail": f"pass_rate={pass_rate:.2f} >= baseline {baseline:.2f}",
                        }
                    )

    # 4) 可选 Web / UI 冒烟(随机端口、隔离临时 DB、结束清理子进程)
    if web or with_ui:
        from nanocode_core.agent import acceptance

        frontend = (root / "frontend").resolve()
        frontend_built = any(
            cmd.get("ok")
            and "build" in str(cmd.get("command") or "").lower()
            and Path(str(cmd.get("cwd") or "")).resolve() == frontend
            for cmd in gate.get("commands") or []
        )
        acc = acceptance.run_acceptance(
            with_ui=with_ui,
            project_root=str(root),
            skip_build=bool(with_ui and frontend_built),
        )
        for item in acc.get("checks") or []:
            ok = bool(item.get("ok"))
            detail = str(item.get("detail") or "")
            checks.append(
                {
                    "name": f"acceptance: {item.get('name') or 'check'}",
                    "ok": ok,
                    "status": "ok" if ok else "failed",
                    "exit_code": None,
                    "key_lines": [] if ok else ([detail[:400]] if detail else []),
                    "output_preview": detail,
                    "truncated": False,
                    "detail": detail[:400],
                }
            )

    if not checks:
        result = {
            "ok": True,
            "skipped": True,
            "source": "command",
            "reason": "no project checks found",
            "checks": [],
            "summary": "[verify] SKIPPED: no project checks found",
        }
    else:
        result = {
            "ok": all(item.get("ok") for item in checks),
            "skipped": False,
            "source": "command",
            "checks": checks,
        }
        result["summary"] = _format_project_checks(checks)
    if emit:
        _emit_project_result(result)
    return result


def main(argv: list[str] | None = None) -> int:
    """独立验收 CLI:uv run python -m nanocode_core.agent.verify [--with-ui] [--json]"""
    import argparse

    parser = argparse.ArgumentParser(
        description="nanocode 普通模式独立验收(compileall + evals + 质量门禁 + 可选 Web/UI 冒烟;不回滚/不提交)"
    )
    parser.add_argument("--with-ui", action="store_true", help="包含 web_smoke 与前端 UI 冒烟(较慢)")
    parser.add_argument("--web", action="store_true", help="包含 web_smoke(不跑 UI 冒烟)")
    parser.add_argument("--cwd", default="", help="工作区路径(默认项目根目录)")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args(argv)
    result = run_project_checks(
        args.cwd or PROJECT_ROOT,
        with_ui=args.with_ui,
        web=args.web or args.with_ui,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result.get("summary") or "[verify] done")
    return 0 if result.get("ok") else 1


def notice_text(result: dict) -> str:
    """给 Web UI 的 notice 文案。"""
    status = result.get("status")
    if status == "committed":
        files = ", ".join(result.get("changed") or [])
        commit = str(result.get("commit") or "")[:7]
        text = f"已验证并提交 {commit}: {files}"
        warning = _acceptance_failure(result)
        return f"{text}；{warning}（未回滚）" if warning else text
    if status == "rolled_back":
        return f"验证失败，已回滚: {result.get('reason') or 'unknown'}"
    if status == "blocked":
        return f"验证已阻断: {result.get('reason') or 'unknown'}"
    if status == "skipped":
        return f"已跳过验证: {result.get('reason') or 'unknown'}"
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
