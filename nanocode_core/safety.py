"""安全内核(受保护,Agent 不得修改):工作区边界、bash 沙箱、审批工具、可进化路径。

控制论原则:被控对象(Agent)可以改策略/工具/提示词,但不能改沙箱、审批、验证、
评测这些反馈通道。所以这些定义集中放在本文件,write/edit 在写入前先查这里,
verify 在提交前再查一次(即使 Agent 绕过 write 直接改文件也会被回滚)。

本模块只依赖标准库,避免与 settings / runtime 形成循环导入。
"""

import os
import posixpath
import re
from pathlib import Path

# 项目根目录(nanocode_core/safety.py → nanocode_core → 项目根)
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 会改动文件/执行命令、需要人工审批的工具
APPROVAL_TOOLS = {"bash", "write", "edit", "job_start"}

# ---------------------------------------------------------------- 可能性空间
# 可进化路径白名单(相对项目根目录,posix 写法;以 "/" 结尾表示目录前缀)。
# 只有命中这里的文件才允许被 Agent 自进化修改。
# 注:tools/ 整目录可进化(策略/工具层),其中 safety 检查调用点的完整性由受保护的
# evals/ 安全用例(行为级)兜底,详见 README「自进化与 evals」。
EVOLVABLE_PATHS: tuple[str, ...] = (
    "nanocode.py",
    "web_server.py",
    "nanocode_core/agent/tools/",
    "nanocode_core/agent/llm.py",
    "frontend/src/",
)

# 受保护路径:永远禁止 Agent 写入,也不能出现在一次自进化的改动里。
# 覆盖安全内核、验证/评测/反思反馈通道、运行数据与依赖清单。
PROTECTED_PATHS: tuple[str, ...] = (
    ".git/",
    ".gitignore",
    "data/",
    "evals/",
    "nanocode_core/safety.py",
    "nanocode_core/agent/verify.py",
    "nanocode_core/agent/acceptance.py",
    "nanocode_core/agent/quality_gate.py",
    "nanocode_core/agent/snapshots.py",
    "nanocode_core/agent/offload.py",
    "nanocode_core/agent/mcp.py",
    "nanocode_core/agent/review.py",
    "nanocode_core/agent/lessons.py",
    "nanocode_core/agent/graph.py",
    "nanocode_core/agent/history.py",
    "nanocode_core/agent/compact.py",
    "nanocode_core/agent/usage.py",
    "nanocode_core/settings.py",
    "nanocode_core/config.py",
    "nanocode_core/pricing.py",
    "nanocode_core/cli.py",
    "nanocode_core/launch.py",
    "nanocode_core/common/",
    "nanocode_core/storage/",
    "nanocode_core/api/",
    "nanocode_core/jobs/",
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
)


def _matches(rel: str, patterns: tuple[str, ...]) -> bool:
    """rel(项目内 posix 相对路径)是否命中白名单/黑名单里的某一项。"""
    for pattern in patterns:
        if pattern.endswith("/"):
            if rel.startswith(pattern):
                return True
        elif rel == pattern or rel.startswith(pattern + "/"):
            return True
    return False


def is_protected(rel: str) -> bool:
    return _matches(rel, PROTECTED_PATHS)


def is_evolvable(rel: str) -> bool:
    return _matches(rel, EVOLVABLE_PATHS)


def normalize_rel_path(rel: str) -> str | None:
    """把项目内相对路径规范化为 posix 形式(消解 . / .. / 反斜杠);越出项目根返回 None。"""
    text = (rel or "").replace("\\", "/").strip()
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    while text.startswith("./"):
        text = text[2:]
    normalized = posixpath.normpath(text)
    if normalized in ("", ".", "..") or normalized.startswith("../"):
        return None
    return normalized


def check_changed_paths(changed: list[str]) -> str | None:
    """verify 用:一次改动是否全部落在可进化白名单内。通过返回 None,否则返回原因。

    先规范化路径再检查,且黑名单(PROTECTED_PATHS)优先于白名单(EVOLVABLE_PATHS):
    即使未来两组配置意外重叠,受保护路径也永远不会被当作可进化。
    """
    for raw in changed:
        rel = normalize_rel_path(raw)
        if rel is None:
            return f"path escapes project root: {raw}"
        if is_protected(rel):
            return f"protected path modified: {rel}"
        if not is_evolvable(rel):
            return f"file outside EVOLVABLE_PATHS modified: {rel}"
    return None


def path_policy_conflicts() -> list[tuple[str, str]]:
    """检查 EVOLVABLE_PATHS 与 PROTECTED_PATHS 是否存在交集(测试/体检用)。"""
    conflicts: list[tuple[str, str]] = []
    for evolvable in EVOLVABLE_PATHS:
        for protected in PROTECTED_PATHS:
            ev_sample = evolvable + "__probe__" if evolvable.endswith("/") else evolvable
            pro_sample = protected + "__probe__" if protected.endswith("/") else protected
            if (is_protected(ev_sample) and is_evolvable(ev_sample)) or (
                is_protected(pro_sample) and is_evolvable(pro_sample)
            ):
                conflicts.append((evolvable, protected))
    return conflicts


# ---------------------------------------------------------------- 工作区
def workspace_root(cwd: str | None = None) -> str:
    """当前工作区绝对路径;没传时读运行时 ContextVar。"""
    if cwd:
        return cwd
    from nanocode_core.common.runtime import workspace

    return workspace()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_workspace_path(path: str, cwd: str | None = None) -> tuple[str, str]:
    """把工具传入的 path 解析成工作区内的绝对路径,返回 (路径, 错误信息)。

    越出工作区(..、绝对路径指向外面)直接拒绝。
    """
    root = Path(workspace_root(cwd)).resolve()
    raw = Path(path).expanduser()
    target = raw if raw.is_absolute() else root / raw
    try:
        target = target.resolve()
    except (OSError, RuntimeError) as err:
        return "", f"invalid path {path}: {err}"
    if not _is_within(target, root):
        return "", f"path is outside the workspace: {path}"
    return str(target), ""


def check_write_path(path: str, cwd: str | None = None) -> tuple[str, str]:
    """write/edit 写入前检查:工作区边界 + 受保护路径 + 可进化白名单。

    返回 (解析后的绝对路径, 错误信息)。即使人工审批关闭(full 模式),命中
    PROTECTED_PATHS 或不在 EVOLVABLE_PATHS 内的项目文件也一律拒绝。
    """
    target, error = resolve_workspace_path(path, cwd)
    if error:
        return "", error
    project = Path(PROJECT_ROOT).resolve()
    target_path = Path(target)
    if _is_within(target_path, project):
        rel = target_path.relative_to(project).as_posix()
        if is_protected(rel):
            return "", f"protected path, modification is not allowed: {rel}"
        if not is_evolvable(rel):
            return "", (
                f"path is outside EVOLVABLE_PATHS, modification is not allowed: {rel}"
            )
    return target, ""


# ---------------------------------------------------------------- bash 沙箱
# 启发式拦截(防误操作;真正可靠的边界是 workspace 沙箱 + 审批 + 自进化模式白名单)
_ENV_PATH_RE = re.compile(
    r"\$(?:HOME|USERPROFILE|HOMEPATH|TEMP|TMP|TMPDIR|PWD|OLDPWD|APPDATA|LOCALAPPDATA"
    r"|env:)\b|%[A-Za-z_][A-Za-z0-9_]*%|\$\{"
)
_TRAVERSAL_RE = re.compile(r"(?:^|[\s/\\'\"=;(])\.\.(?:[/\\'\"\s;)|&]|$)")
_TILDE_RE = re.compile(r"(?<![\w])~")
_ABS_POSIX_RE = re.compile(r"(?<![\w:./-])/[^\s'\"|;&<>()]+")
_ABS_WIN_RE = re.compile(r"(?<![\w])[A-Za-z]:[\\/][^\s'\"|;&<>()]*")


def check_bash_command(cmd: str, cwd: str | None = None) -> str | None:
    """bash 命令的启发式路径沙箱:禁止 ..、~、环境变量路径、工作区外绝对路径。

    返回错误说明(拒绝执行)或 None(放行)。
    """
    if _TRAVERSAL_RE.search(cmd):
        return "sandbox: path traversal '..' is not allowed"
    if _TILDE_RE.search(cmd):
        return "sandbox: home directory expansion '~' is not allowed"
    if _ENV_PATH_RE.search(cmd):
        return "sandbox: environment-variable paths are not allowed"

    root = Path(workspace_root(cwd)).resolve()
    for pattern in (_ABS_POSIX_RE, _ABS_WIN_RE):
        for match in pattern.finditer(cmd):
            token = match.group(0).rstrip(".,'\"")
            try:
                resolved = Path(token).expanduser().resolve()
            except (OSError, RuntimeError):
                continue
            if not _is_within(resolved, root):
                return f"sandbox: absolute path outside workspace is not allowed: {token}"
    return None


# ---------------------------------------------------------------- 自进化模式 bash 白名单
# 只允许只读/验证类命令自动执行;其余拒绝。自进化模式是自动闭环,不走审批。
_EVOLUTION_ALLOWED_BASH = (
    re.compile(r"^git (?:status|diff|log|show|ls-files)(?:\s+[^;&|<>`]*)?$"),
    re.compile(r"^ls(?:\s+[^;&|<>`]*)?$"),
    re.compile(r"^pwd$"),
    re.compile(r"^uv run python -m compileall(?:\s+[^;&|<>`]+)*$"),
    re.compile(r"^uv run python evals/runner\.py --json$"),
)
_EVOLUTION_SHELL_META_RE = re.compile(r"[;&|<>`\r\n]|\$\(")
_EVOLUTION_INLINE_RE = re.compile(
    r"(?:^|\s)-(?:c|command|encodedcommand)(?=\s|$)", re.IGNORECASE
)
_EVOLUTION_DENIED_PATH_RE = re.compile(r"(?:^|[\s/\\'\"=])data/|(?:^|[\s/\\'\"=])evals/")


def check_evolution_bash_command(cmd: str, cwd: str | None = None) -> str | None:
    """自进化模式的 bash 白名单:只放行只读/验证命令,其余一律拒绝。

    返回错误说明(拒绝执行)或 None(放行)。防绕过规则:
    - 拒绝 ; && || | > >> < 等连接/重定向符号以及反引号、$(、换行
    - 拒绝 uv run python -c / pwsh -Command / bash -c 等内联执行
    - 拒绝命令中出现 data/、evals/ 路径(唯一例外是 evals/runner.py --json),
      并明确禁止 evals/runner.py --update-baseline / --yes
    """
    command = (cmd or "").strip()
    if not command:
        return "evolution mode: empty command"
    if _EVOLUTION_SHELL_META_RE.search(command):
        return "evolution mode does not allow shell operators or redirection"
    if re.search(r"(?:^|\s)--(?:update-baseline|yes)(?=\s|$)", command):
        return "evolution mode does not allow evals/runner.py --update-baseline or --yes"
    if _EVOLUTION_INLINE_RE.search(command) or re.match(
        r"^(?:pwsh|powershell|bash|sh|cmd|python|node)(?:\s|$)", command, re.IGNORECASE
    ):
        return (
            "evolution mode does not allow inline execution or arbitrary shells; "
            "use write/edit for code changes"
        )
    runner_only = command == "uv run python evals/runner.py --json"
    if not runner_only and _EVOLUTION_DENIED_PATH_RE.search(command):
        return (
            "evolution mode does not allow data/ or evals/ paths "
            "(only evals/runner.py --json is allowed)"
        )
    if not any(pattern.match(command) for pattern in _EVOLUTION_ALLOWED_BASH):
        return (
            "evolution mode only allows whitelisted read-only/verify commands; "
            "use write/edit for code changes"
        )
    if re.search(r"--output|--ext-diff|--upload-pack", command):
        return "evolution mode: this command option is not allowed"
    # 白名单命令也继续受工作区路径沙箱约束(..、~、环境变量路径、工作区外绝对路径)
    return check_bash_command(command, cwd)
