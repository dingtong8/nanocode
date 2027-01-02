"""技能工具:load_skill(按需加载 SKILL.md 正文、所在目录与附带文件列表)。"""

from pathlib import Path

from langchain.tools import tool

from nanocode_core.agent import skills
from nanocode_core.common.runtime import is_cancelled
from nanocode_core.settings import CANCELLED_TOOL_RESULT


@tool
def load_skill(name: str) -> str:
    """Load a skill's full SKILL.md instructions, its directory, and bundled files.

    Call this before acting when a task matches a skill listed in the system prompt;
    use read to open files in the skill directory when needed.

    Args:
        name: Skill name as listed in the Skills section
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    skill = skills.find_skill(name)
    if skill is None:
        available = ", ".join(each.name for each in skills.discover_skills())
        hint = f"available skills: {available}" if available else "no skills are installed"
        return f"error: skill not found: {name} ({hint})"
    try:
        body = skills.load_skill_body(skill)
    except OSError as err:
        return f"error: cannot read skill {skill.name}: {err}"

    directory = Path(skill.path).parent
    files = skills.list_skill_files(skill)
    file_lines = "\n".join(f"  - {item}" for item in files) if files else "  (none)"
    return (
        f"# Skill: {skill.name}\n"
        f"Directory: {directory}\n"
        f"Files (relative to the skill directory, excluding SKILL.md):\n{file_lines}\n\n"
        f"---\n{body}"
    )
