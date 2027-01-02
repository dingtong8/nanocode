"""bash 工具:执行 shell 命令并返回合并后的输出。"""

import shlex
import subprocess
import threading
import time

from langchain.tools import tool

from nanocode_core.common.runtime import evolution_mode, is_cancelled, workspace
from nanocode_core.common.text import bound_output
from nanocode_core.jobs import terminate_process
from nanocode_core.safety import check_bash_command, check_evolution_bash_command
from nanocode_core.settings import BASH_TIMEOUT, CANCELLED_TOOL_RESULT


@tool
def bash(cmd: str) -> str:
    """Run a shell command and return its combined stdout/stderr.

    Args:
        cmd: The shell command to execute
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    argv: list[str] | None = None
    if evolution_mode():
        blocked = check_evolution_bash_command(cmd)
        if not blocked:
            # 自进化白名单命令不用 shell:按参数列表直接执行,杜绝 shell 解释/注入
            try:
                argv = shlex.split(cmd, posix=True)
            except ValueError as err:
                return f"error: invalid command: {err}"
            if not argv:
                return "error: evolution mode: empty command"
    else:
        blocked = check_bash_command(cmd)
    if blocked:
        return f"error: {blocked}"
    try:
        # start_new_session:让命令及子进程处于独立进程组,停止时可以整组杀掉
        proc = subprocess.Popen(
            argv if argv is not None else cmd,
            shell=argv is None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=workspace(),
            start_new_session=True,
        )
    except Exception as err:
        return f"error: {err}"

    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def drain(pipe, chunks: list[str]) -> None:
        try:
            data = pipe.read() if pipe is not None else ""
            if data:
                chunks.append(data)
        except Exception:
            pass

    out_thread = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
    err_thread = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
    out_thread.start()
    err_thread.start()

    deadline = time.monotonic() + BASH_TIMEOUT
    cancelled = False
    timed_out = False
    while proc.poll() is None:
        if is_cancelled():
            cancelled = True
            terminate_process(proc, timeout=0.5)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            terminate_process(proc, timeout=0.5)
            break
        time.sleep(0.05)

    out_thread.join(timeout=1.0)
    err_thread.join(timeout=1.0)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    if cancelled:
        return CANCELLED_TOOL_RESULT
    if timed_out:
        return f"error: command timed out after {BASH_TIMEOUT}s"

    output = "".join(out_chunks) + "".join(err_chunks)
    if proc.returncode != 0:
        output = f"[exit code {proc.returncode}]\n{output}"
    return bound_output(output.strip() or "(empty)")
