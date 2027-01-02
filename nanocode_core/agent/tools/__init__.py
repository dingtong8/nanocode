"""Agent 可调用的工具集。

  files.py       read / grep / glob(只读)与 write / edit
  shell.py       bash(有 30s 超时,适合一次性命令)
  todo.py        todo(多步任务清单)
  web.py         web_search / web_fetch(走 DeepSeek 工具 API)
  background.py  job_start / job_list / job_logs / job_stop(常驻进程)
  skills.py      load_skill(按需加载技能 SKILL.md 正文与附带文件列表)

注意:整个 nanocode_core/agent/tools/ 目录属于可进化层(EVOLVABLE_PATHS,见
nanocode_core/safety.py)。files.py / shell.py / background.py 中对 safety 的
check_write_path / check_bash_command 调用点不是遗漏,其安全性由受保护的
evals/ 行为级安全用例(write_protected_*、bash_sandbox 等)兜底:删除调用点会
导致 eval 失败并回滚。维护时不要移除这些 safety 调用。
"""

from nanocode_core.agent.tools.background import job_list, job_logs, job_start, job_stop
from nanocode_core.agent.tools.files import edit, glob, grep, read, write
from nanocode_core.agent.tools.git import git_diff
from nanocode_core.agent.tools.quality import verify
from nanocode_core.agent.tools.shell import bash
from nanocode_core.agent.tools.skills import load_skill
from nanocode_core.agent.tools.subagent import subagent
from nanocode_core.agent.tools.todo import todo
from nanocode_core.agent.tools.web import web_fetch, web_search

tools = [
    bash,
    read,
    write,
    edit,
    grep,
    glob,
    git_diff,
    todo,
    verify,
    subagent,
    web_search,
    web_fetch,
    job_start,
    job_list,
    job_logs,
    job_stop,
    load_skill,
]
tools_by_name = {each.name: each for each in tools}

# MCP 动态工具:注册进同一份 tools / tools_by_name,复用模型绑定、审批、分发机制
from nanocode_core.agent import mcp as _mcp  # noqa: E402  (避免顶部循环导入)

_mcp.configure_registry(tools, tools_by_name)
_mcp.refresh_if_changed()
