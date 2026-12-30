"""Agent 可调用的工具集。

  files.py       read / grep / glob(只读)与 write / edit
  shell.py       bash(有 30s 超时,适合一次性命令)
  todo.py        todo(多步任务清单)
  web.py         web_search / web_fetch(走 DeepSeek 工具 API)
  background.py  job_start / job_list / job_logs / job_stop(常驻进程)
"""

from nanocode_core.agent.tools.background import job_list, job_logs, job_start, job_stop
from nanocode_core.agent.tools.files import edit, glob, grep, read, write
from nanocode_core.agent.tools.shell import bash
from nanocode_core.agent.tools.todo import todo
from nanocode_core.agent.tools.web import web_fetch, web_search

tools = [
    bash,
    read,
    write,
    edit,
    grep,
    glob,
    todo,
    web_search,
    web_fetch,
    job_start,
    job_list,
    job_logs,
    job_stop,
]
tools_by_name = {each.name: each for each in tools}
