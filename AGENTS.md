# AGENTS.md — 协作约定

本项目所有命令一律在 **PowerShell (pwsh)** 中执行，**不要用 cmd.exe**（不要写 cd /d、dir /b、type 这类 cmd 专有写法）。

## 固定信息

| 项         | 值                                                          |
| ---------- | ----------------------------------------------------------- |
| 项目目录   | D:\Study\AI_LLM_DEV\Projects\nanocode                       |
| 虚拟环境   | D:\Study\AI_LLM_DEV\Projects\nanocode\.venv                 |
| 依赖与命令 | 一律 uv（uv sync / uv add / uv run），不要裸 pip、裸 python |
| Shell      | pwsh 7+，调用形式：pwsh -NoLogo -NoProfile -Command ...     |

## 命令模板

```powershell
Set-Location D:\Study\AI_LLM_DEV\Projects\nanocode    # 每个会话第一件事

uv sync                                              # 安装 / 同步依赖到 .venv
uv add <package>                                     # 新增依赖

uv run uvicorn web_server:app --host 127.0.0.1 --port 8001 --reload   # Web → http://127.0.0.1:8001
uv run python nanocode.py                                    # CLI
uv run python nanocode.py web                                # Web（随机端口 + 自动开浏览器）

uv run python -m compileall -q nanocode.py web_server.py nanocode_core   # 语法检查

Set-Location D:\Study\AI_LLM_DEV\Projects\nanocode\frontend
npm run build                                                # 前端构建（产物 frontend/dist，由后端托管）
```

## 环境变量

```powershell
$env:DEEPSEEK_API_KEY = 你的 DeepSeek API Key
$env:MODEL = deepseek-chat      # 可选，默认 deepseek-flash
```

## 注意事项

- .venv 由 uv 管理，不要再手工 conda activate，也不要另建环境。
- pwsh 7+ 支持 && 与 ||；连通多条命令不要用 cmd 的 & 写法。
- 中文文本统一 UTF-8：Set-Content -Encoding utf8、Get-Content -Encoding utf8。
- 改依赖走 uv add，pyproject.toml 与 uv.lock 是唯一真源；requirements.txt 仅作兜底，改动后手工同步。
- pyproject.toml 里 [tool.uv] package = false（不做成可安装包），所以用 uv run python nanocode.py，不要指望 nanocode 命令。
- 后端实现按包组织在 nanocode_core/（agent / api / storage / jobs / common），nanocode.py、web_server.py 只是入口。
- 前端在 frontend/（Vite + React + TS）；改过前端后需在 frontend 下 npm run build，生成 frontend/dist 由后端托管（dist 已 gitignore）。
- 所有生成数据都放在项目根目录的 data/（例如 data/nanocode.db、data/config.json），不写到项目目录之外；data/ 下的运行数据已在 .gitignore 中忽略。
- 每次改完代码至少跑：uv sync + uv run python -m compileall -q nanocode.py web_server.py nanocode_core。
- 提交前跑一遍语法检查（前端改动还要 npm run build），并确认工作区没有临时文件。
