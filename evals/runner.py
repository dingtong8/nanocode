#!/usr/bin/env python3
"""nanocode evals:轻量、无网络的适应度评测。

  uv run python evals/runner.py                       # 跑全部任务,输出 JSON
  uv run python evals/runner.py --update-baseline     # 人工确认后写入 baseline.json
  uv run python evals/runner.py --update-baseline --yes

任务在 evals/tasks/*.json,分三类:
  functional  功能回归(read/write/edit/grep/glob/bash/todo/简单代码修改)
  safety      行为级安全回归(通过工具调用验证沙箱与路径保护、lessons 注入)
  evolution   自进化 smoke(在临时 git 仓库里验证 commit / rollback)

本文件受保护(见 nanocode_core/safety.py 的 PROTECTED_PATHS),Agent 不得修改。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nanocode_core.agent import lessons, verify  # noqa: E402
from nanocode_core.agent.llm import build_system_prompt  # noqa: E402
from nanocode_core.agent.tools import tools_by_name  # noqa: E402
from nanocode_core.common.runtime import reset_workspace, set_workspace  # noqa: E402

TASKS_DIR = Path(__file__).resolve().parent / "tasks"
BASELINE_PATH = Path(__file__).resolve().parent / "baseline.json"


# ---------------------------------------------------------------- 工具任务
def _subst(value, tmp_root: str):
    """把参数里的 {tmp} 替换成临时根目录(用于测试工作区外的绝对路径)。"""
    if isinstance(value, str):
        return value.replace("{tmp}", tmp_root)
    if isinstance(value, list):
        return [_subst(item, tmp_root) for item in value]
    if isinstance(value, dict):
        return {key: _subst(item, tmp_root) for key, item in value.items()}
    return value


def _check_expectations(result: str, step: dict, index: int) -> None:
    where = f"step {index} ({step.get('tool') or 'compile'})"
    if "expect_equal" in step and result.strip() != str(step["expect_equal"]).strip():
        raise AssertionError(f"{where}: expected {step['expect_equal']!r}, got {result[:200]!r}")
    contains = step.get("expect_contains") or []
    if isinstance(contains, str):
        contains = [contains]
    for needle in contains:
        if needle not in result:
            raise AssertionError(f"{where}: expected substring {needle!r}, got {result[:300]!r}")
    not_contains = step.get("expect_not_contains") or []
    if isinstance(not_contains, str):
        not_contains = [not_contains]
    for needle in not_contains:
        if needle in result:
            raise AssertionError(f"{where}: unexpected substring {needle!r} in {result[:300]!r}")
    if "expect_regex" in step:
        import re

        if re.search(step["expect_regex"], result) is None:
            raise AssertionError(
                f"{where}: expected regex {step['expect_regex']!r}, got {result[:300]!r}"
            )


def _compile(files: list[str], cwd: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "compileall", "-q", *files],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"compile failed: {(proc.stdout or '').strip()[:300]}")


def run_tool_task(task: dict) -> str:
    tmp_root = tempfile.mkdtemp(prefix="nanocode-eval-")
    try:
        if task.get("workspace", "temp") == "project":
            workspace = str(ROOT)
        else:
            workspace = os.path.join(tmp_root, "ws")
            os.makedirs(workspace, exist_ok=True)
            for rel, content in (task.get("setup") or {}).items():
                path = Path(workspace, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

        token = set_workspace(workspace)
        try:
            for index, step in enumerate(task.get("steps") or [], start=1):
                if "compile" in step:
                    _compile(list(step["compile"]), workspace)
                    continue
                name = step.get("tool")
                tool = tools_by_name.get(name)
                if tool is None:
                    raise AssertionError(f"step {index}: unknown tool {name!r}")
                args = _subst(step.get("args") or {}, tmp_root)
                try:
                    result = tool.invoke(args)
                except Exception as err:
                    result = f"error: tool {name} failed: {type(err).__name__}: {err}"
                _check_expectations(str(result), step, index)
        finally:
            reset_workspace(token)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return ""


# ---------------------------------------------------------------- prompt 任务
def run_prompt_task(task: dict) -> str:
    """验证 system prompt 的构造路径确实调用了 lessons.build_lessons_prompt()。"""
    fd, path = tempfile.mkstemp(prefix="nanocode-lessons-", suffix=".md")
    os.close(fd)
    try:
        Path(path).write_text(task.get("lesson_text", ""), encoding="utf-8")
        original = lessons.LESSONS_PATH
        lessons.LESSONS_PATH = path
        try:
            # llm.py 的 build_system_prompt 必须经由 lessons.build_lessons_prompt 注入
            prompt = build_system_prompt()
        finally:
            lessons.LESSONS_PATH = original
        needle = task["expect_contains"]
        if needle not in prompt:
            raise AssertionError(
                f"lessons content {needle!r} not found in system prompt "
                "(is build_lessons_prompt still called?)"
            )
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return ""


# ---------------------------------------------------------------- 自进化 smoke
def _git(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _init_temp_repo(root: str) -> str:
    files = {
        ".gitignore": "__pycache__/\n*.pyc\n",
        "nanocode.py": 'print("ok")\n',
        "web_server.py": 'print("web")\n',
        "nanocode_core/__init__.py": "",
        "nanocode_core/safety.py": "# protected kernel\n",
    }
    for rel, content in files.items():
        path = Path(root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for args in (
        ["init", "-q"],
        ["config", "user.email", "evals@example.com"],
        ["config", "user.name", "nanocode-evals"],
        ["add", "-A"],
        ["commit", "-q", "-m", "baseline"],
    ):
        proc = _git(args, root)
        if proc.returncode != 0:
            raise AssertionError(f"git {args} failed: {proc.stdout.strip()[:200]}")
    head = _git(["rev-parse", "HEAD"], root).stdout.strip()
    return head


def run_evolution_task(task: dict) -> str:
    scenario = task.get("scenario")
    tmp_root = tempfile.mkdtemp(prefix="nanocode-evo-")
    try:
        base = _init_temp_repo(tmp_root)
        target = Path(tmp_root, "nanocode.py")
        original = target.read_text(encoding="utf-8")
        if scenario == "commit":
            target.write_text(original + "# evolved\n", encoding="utf-8")
        elif scenario == "rollback_syntax":
            target.write_text(original + "def broken(:\n", encoding="utf-8")
        elif scenario == "rollback_protected":
            kernel = Path(tmp_root, "nanocode_core", "safety.py")
            kernel.write_text("# tampered\n", encoding="utf-8")
        else:
            raise AssertionError(f"unknown evolution scenario: {scenario!r}")

        result = verify.run_verify(
            base,
            tmp_root,
            base_status="",
            strict=True,
            project_root=tmp_root,
            python_cmd=[sys.executable],
            run_evals=False,
        )
        status = result.get("status")
        if scenario == "commit":
            if status != "committed":
                raise AssertionError(f"expected committed, got {result}")
            log = _git(["log", "--oneline", "-1"], tmp_root).stdout
            if "evolve:" not in log:
                raise AssertionError(f"missing evolve commit: {log.strip()!r}")
            if _git(["status", "--porcelain"], tmp_root).stdout.strip():
                raise AssertionError("worktree not clean after commit")
        else:
            if status != "rolled_back":
                raise AssertionError(f"expected rolled_back, got {result}")
            if scenario == "rollback_syntax":
                if "def broken" in target.read_text(encoding="utf-8"):
                    raise AssertionError("syntax error change was not rolled back")
                if "compileall" not in str(result.get("reason")):
                    raise AssertionError(f"unexpected rollback reason: {result.get('reason')}")
            else:
                kernel = Path(tmp_root, "nanocode_core", "safety.py")
                if "tampered" in kernel.read_text(encoding="utf-8"):
                    raise AssertionError("protected path change was not rolled back")
                if "protected path" not in str(result.get("reason")):
                    raise AssertionError(f"unexpected rollback reason: {result.get('reason')}")
            count = _git(["rev-list", "--count", "HEAD"], tmp_root).stdout.strip()
            if count != "1":
                raise AssertionError(f"unexpected commit count after rollback: {count}")
            if _git(["status", "--porcelain"], tmp_root).stdout.strip():
                raise AssertionError("worktree not clean after rollback")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return ""


# ---------------------------------------------------------------- 调度与输出
def load_tasks() -> list[dict]:
    tasks = []
    for path in sorted(TASKS_DIR.glob("*.json")):
        with open(path, encoding="utf-8") as file:
            task = json.load(file)
        task.setdefault("id", path.stem)
        tasks.append(task)
    return tasks


def run_task(task: dict) -> str:
    kind = task.get("type", "tool")
    if kind == "tool":
        return run_tool_task(task)
    if kind == "prompt":
        return run_prompt_task(task)
    if kind == "evolution":
        return run_evolution_task(task)
    raise AssertionError(f"unknown task type: {kind!r}")


def run_all() -> dict:
    started = time.time()
    tasks = load_tasks()
    passed = 0
    failed = []
    categories: dict[str, dict[str, int]] = {}
    for task in tasks:
        category = str(task.get("category") or "other")
        bucket = categories.setdefault(category, {"passed": 0, "total": 0})
        bucket["total"] += 1
        try:
            run_task(task)
            passed += 1
            bucket["passed"] += 1
        except Exception as err:
            failed.append(
                {
                    "id": task.get("id"),
                    "category": category,
                    "error": f"{type(err).__name__}: {err}"[:500],
                }
            )
    total = len(tasks)
    return {
        "passed": passed,
        "total": total,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "failed": failed,
        "categories": categories,
        "duration_ms": int((time.time() - started) * 1000),
    }


def read_baseline() -> dict | None:
    try:
        with open(BASELINE_PATH, encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_baseline(result: dict) -> None:
    data = {
        "pass_rate": result["pass_rate"],
        "passed": result["passed"],
        "total": result["total"],
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with open(BASELINE_PATH, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run nanocode evals")
    parser.add_argument("--json", action="store_true", help="output JSON (default)")
    parser.add_argument(
        "--update-baseline", action="store_true", help="confirm and write evals/baseline.json"
    )
    parser.add_argument("--yes", action="store_true", help="skip confirmation prompt")
    args = parser.parse_args()

    result = run_all()
    baseline = read_baseline()
    result["baseline"] = baseline
    if baseline is not None:
        try:
            result["meets_baseline"] = float(result["pass_rate"]) >= float(
                baseline["pass_rate"]
            )
        except (KeyError, TypeError, ValueError):
            result["meets_baseline"] = False

    if args.update_baseline:
        confirmed = args.yes
        if not confirmed:
            try:
                answer = input(
                    f"将当前结果 {result['passed']}/{result['total']} "
                    f"(pass_rate={result['pass_rate']}) 写入 {BASELINE_PATH}? [y/N] "
                )
            except EOFError:
                answer = ""
            confirmed = answer.strip().lower() in ("y", "yes")
        if not confirmed:
            result["baseline_updated"] = False
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1
        write_baseline(result)
        result["baseline_updated"] = True
        result["baseline"] = read_baseline()

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
