"""Skills:发现、解析、加载 SKILL.md,以及构造注入系统提示词的 Skills 区块。

技能是 `<技能目录>/SKILL.md`:YAML frontmatter 至少包含 name 与 description,正文是
给模型的完整指令。只扫描项目内的两个目录(优先级从高到低,不回退到用户主目录):

  1. 工作区级 <workspace>/.nanocode/skills/  (工作区复用 common.runtime.workspace())
  2. 项目级   <项目根>/data/skills/         (与 data/ 约定一致)

系统提示词只注入每个技能的 name + description(有字节上限),模型需要时通过
load_skill 工具按需读取正文。frontmatter 用轻量解析,不引入 YAML 依赖。
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from nanocode_core.common.runtime import workspace
from nanocode_core.settings import (
    PROJECT_SKILLS_DIR,
    SKILL_BODY_MAX_BYTES,
    SKILL_FILE_NAME,
    SKILLS_PROMPT_MAX_BYTES,
    WORKSPACE_SKILLS_DIR,
)

log = logging.getLogger(__name__)

SKILLS_INSTRUCTION = (
    "当任务与某个技能的 `description` 匹配时，必须先调用 `load_skill` 获取完整指令，"
    "不得仅凭名称和描述推断技能内容后再行动。"
)


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: str  # SKILL.md 的绝对路径


# ---------------------------------------------------------------- frontmatter 解析
def _unquote(value: str) -> str:
    """去掉 YAML 标量外层的成对单/双引号。"""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == '"':
            return inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner.replace("''", "'")
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, str], str] | None:
    """拆分 SKILL.md 的 frontmatter 与正文;没有或格式损坏时返回 None。

    只解析顶层 `key: value` 标量(name / description 足够用),不引入 YAML 依赖。
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        return None

    meta: dict[str, str] = {}
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        if key:
            meta[key] = _unquote(value)
    body = "\n".join(lines[end + 1 :]).strip()
    return meta, body


def _truncate_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节数截断文本,不切坏多字节字符。"""
    if limit <= 0:
        return ""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    suffix = "\n... [truncated]"
    suffix_bytes = suffix.encode("utf-8")
    if limit <= len(suffix_bytes):
        return raw[:limit].decode("utf-8", errors="ignore")
    head = raw[: limit - len(suffix_bytes)].decode("utf-8", errors="ignore")
    return head + suffix


# ---------------------------------------------------------------- 发现
def _read_skill(skill_file: Path) -> Skill | None:
    """读取并校验一个 SKILL.md;任何格式问题只记 warning 并跳过。"""
    try:
        text = skill_file.read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        log.warning("skip skill %s: %s", skill_file, err)
        return None
    parsed = parse_frontmatter(text)
    if parsed is None:
        log.warning("skip skill %s: missing or malformed frontmatter", skill_file)
        return None
    meta, _body = parsed
    name = meta.get("name", "").strip()
    description = " ".join(meta.get("description", "").split())
    if not name or not description:
        log.warning("skip skill %s: frontmatter requires name and description", skill_file)
        return None
    directory = skill_file.parent.name
    if name != directory:
        log.warning(
            "skill %s: frontmatter name %r differs from directory name %r; using %r",
            skill_file,
            name,
            directory,
            name,
        )
    return Skill(name=name, description=description, path=str(skill_file.resolve()))


def _scan_dir(directory: Path) -> list[Skill]:
    """扫描一个技能目录下的一级子目录(每个子目录一个技能)。"""
    if not directory.is_dir():
        return []
    try:
        children = sorted(directory.iterdir(), key=lambda item: item.name.lower())
    except OSError as err:
        log.warning("skip skills dir %s: %s", directory, err)
        return []
    skills: list[Skill] = []
    for child in children:
        if not child.is_dir():
            continue
        skill_file = child / SKILL_FILE_NAME
        if not skill_file.is_file():
            continue
        skill = _read_skill(skill_file)
        if skill is not None:
            skills.append(skill)
    return skills


def skill_dirs(
    workspace_dir: str | None = None, project_dir: str | None = None
) -> list[Path]:
    """按优先级返回技能目录:工作区级在前,项目级在后;重复的目录只留一个。"""
    ws = Path(workspace_dir) if workspace_dir is not None else Path(workspace())
    project = Path(project_dir) if project_dir is not None else Path(PROJECT_SKILLS_DIR)
    candidates = [ws / WORKSPACE_SKILLS_DIR, project]
    unique: list[Path] = []
    seen: set[str] = set()
    for directory in candidates:
        key = str(directory.resolve()) if directory.exists() else str(directory)
        if key not in seen:
            seen.add(key)
            unique.append(directory)
    return unique


def discover_skills(
    workspace_dir: str | None = None, project_dir: str | None = None
) -> list[Skill]:
    """发现全部有效技能;同名技能按优先级取第一个(工作区级覆盖项目级)。"""
    found: list[Skill] = []
    seen: set[str] = set()
    for directory in skill_dirs(workspace_dir, project_dir):
        for skill in _scan_dir(directory):
            if skill.name in seen:
                log.warning("skip duplicate skill %r in %s", skill.name, directory)
                continue
            seen.add(skill.name)
            found.append(skill)
    return found


def find_skill(
    name: str, workspace_dir: str | None = None, project_dir: str | None = None
) -> Skill | None:
    """按名称查找技能;不存在返回 None。"""
    target = (name or "").strip()
    if not target:
        return None
    for skill in discover_skills(workspace_dir, project_dir):
        if skill.name == target:
            return skill
    return None


# ---------------------------------------------------------------- 加载
def load_skill_body(skill: Skill, max_bytes: int = SKILL_BODY_MAX_BYTES) -> str:
    """读取技能 SKILL.md 正文(frontmatter 之后的部分),超过上限按字节截断。"""
    text = Path(skill.path).read_text(encoding="utf-8", errors="replace")
    parsed = parse_frontmatter(text)
    body = parsed[1] if parsed is not None else text.strip()
    return _truncate_bytes(body, max_bytes)


def list_skill_files(skill: Skill) -> list[str]:
    """技能目录下除 SKILL.md 外的文件列表(相对路径,posix 分隔,排序)。"""
    directory = Path(skill.path).parent
    try:
        files = [
            path.relative_to(directory).as_posix()
            for path in directory.rglob("*")
            if path.is_file()
            and path.relative_to(directory).as_posix() != SKILL_FILE_NAME
        ]
    except OSError as err:
        log.warning("cannot list files of skill %r: %s", skill.name, err)
        return []
    return sorted(files)


# ---------------------------------------------------------------- 提示词
def build_skills_prompt(
    workspace_dir: str | None = None,
    project_dir: str | None = None,
    max_bytes: int = SKILLS_PROMPT_MAX_BYTES,
) -> str:
    """构造注入系统提示词的 Skills 区块;没有技能时返回空串。

    只包含 name 与 description,总大小不超过 max_bytes(UTF-8 字节):超出时按顺序
    保留前面的技能,末尾始终保留「必须先调用 load_skill」的指令。
    """
    skills = discover_skills(workspace_dir, project_dir)
    if not skills:
        return ""
    prefix = "## Skills\nAvailable skills (name: description):\n"
    footer = "\n" + SKILLS_INSTRUCTION
    budget = max_bytes - len(prefix.encode("utf-8")) - len(footer.encode("utf-8"))
    if budget < 0:
        return _truncate_bytes(prefix + SKILLS_INSTRUCTION, max_bytes)

    lines: list[str] = []
    used = 0
    for skill in skills:
        line = f"- {skill.name}: {skill.description}\n"
        size = len(line.encode("utf-8"))
        if used + size <= budget:
            lines.append(line)
            used += size
            continue
        if not lines and budget > 0:
            # 第一个技能本身就超限:按剩余预算截断它,保证至少有一个条目
            lines.append(_truncate_bytes(line.rstrip("\n"), budget))
        break
    return prefix + "".join(lines) + footer
