"""Skills 系统单元测试:发现、frontmatter 解析、加载与提示词注入。

运行:uv run python -m unittest discover -s tests -v
所有临时技能目录都建在项目内的 data/ 下(测试结束清理),不触碰用户主目录。
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nanocode_core import config
from nanocode_core.agent import llm, skills
from nanocode_core.agent.tools import tools_by_name
from nanocode_core.common.runtime import reset_workspace, set_workspace
from nanocode_core.settings import (
    PROJECT_SKILLS_DIR,
    SKILL_BODY_MAX_BYTES,
    SKILLS_PROMPT_MAX_BYTES,
)

TMP_ROOT = Path(config.DATA_DIR, "_test_skills_tmp")


def write_skill(root: Path, dirname: str, content: str, extra: dict | None = None) -> Path:
    directory = root / dirname
    directory.mkdir(parents=True, exist_ok=True)
    skill_file = directory / "SKILL.md"
    skill_file.write_text(content, encoding="utf-8")
    for rel, text in (extra or {}).items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return skill_file


class SkillsTestBase(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="skills-", dir=TMP_ROOT))
        self.workspace = self.tmp / "ws"
        self.project = self.tmp / "project_skills"
        os.makedirs(self.workspace, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        try:
            TMP_ROOT.rmdir()  # 目录为空时顺手清掉,不在项目里留临时目录
        except OSError:
            pass


class ParseFrontmatterTests(unittest.TestCase):
    def test_plain_values_and_body(self):
        text = "---\nname: demo\ndescription: Does demo things\n---\n\n# Body\nstep 1\n"
        meta, body = skills.parse_frontmatter(text)
        self.assertEqual(meta["name"], "demo")
        self.assertEqual(meta["description"], "Does demo things")
        self.assertEqual(body, "# Body\nstep 1")

    def test_quoted_values_are_unquoted(self):
        text = (
            '---\nname: "demo"\ndescription: \'Single quoted: with colon\'\n---\nbody\n'
        )
        meta, body = skills.parse_frontmatter(text)
        self.assertEqual(meta["name"], "demo")
        self.assertEqual(meta["description"], "Single quoted: with colon")
        self.assertEqual(body, "body")

    def test_escaped_quotes(self):
        text = '---\nname: demo\ndescription: "say \\"hi\\""\n---\nbody\n'
        meta, _ = skills.parse_frontmatter(text)
        self.assertEqual(meta["description"], 'say "hi"')

    def test_missing_opening_marker_returns_none(self):
        self.assertIsNone(skills.parse_frontmatter("name: demo\ndescription: x\n"))

    def test_unclosed_frontmatter_returns_none(self):
        self.assertIsNone(skills.parse_frontmatter("---\nname: demo\nbody\n"))

    def test_utf8_bom_is_tolerated(self):
        text = "\ufeff---\nname: demo\ndescription: d\n---\nbody"
        meta, body = skills.parse_frontmatter(text)
        self.assertEqual(meta["name"], "demo")
        self.assertEqual(body, "body")


class DiscoverTests(SkillsTestBase):
    def test_missing_dirs_return_empty(self):
        self.assertEqual(skills.discover_skills(str(self.tmp / "nope"), str(self.tmp / "no")), [])

    def test_discovers_workspace_and_project_with_workspace_priority(self):
        write_skill(
            self.workspace / ".nanocode" / "skills",
            "demo",
            "---\nname: demo\ndescription: workspace version\n---\nws body\n",
        )
        write_skill(
            self.project,
            "demo",
            "---\nname: demo\ndescription: project version\n---\nproject body\n",
        )
        write_skill(
            self.project,
            "other",
            "---\nname: other\ndescription: another skill\n---\nother body\n",
        )
        found = skills.discover_skills(str(self.workspace), str(self.project))
        self.assertEqual([s.name for s in found], ["demo", "other"])
        self.assertEqual(found[0].description, "workspace version")
        self.assertTrue(Path(found[0].path).is_absolute())

    def test_missing_name_or_description_skipped_with_warning(self):
        write_skill(self.project, "no-desc", "---\nname: no-desc\n---\nbody\n")
        write_skill(self.project, "no-name", "---\ndescription: d\n---\nbody\n")
        write_skill(
            self.project,
            "good",
            "---\nname: good\ndescription: ok\n---\ngood body\n",
        )
        with self.assertLogs("nanocode_core.agent.skills", level="WARNING"):
            found = skills.discover_skills(str(self.workspace), str(self.project))
        self.assertEqual([s.name for s in found], ["good"])

    def test_name_directory_mismatch_uses_frontmatter_and_warns(self):
        write_skill(
            self.project,
            "folder-name",
            "---\nname: front-name\ndescription: ok\n---\nbody\n",
        )
        with self.assertLogs("nanocode_core.agent.skills", level="WARNING") as logs:
            found = skills.discover_skills(str(self.workspace), str(self.project))
        self.assertEqual([s.name for s in found], ["front-name"])
        self.assertIn("differs from directory name", "\n".join(logs.output))

    def test_file_without_frontmatter_is_skipped(self):
        write_skill(self.project, "plain", "# Just markdown\nno frontmatter\n")
        write_skill(
            self.project,
            "good",
            "---\nname: good\ndescription: ok\n---\nbody\n",
        )
        with self.assertLogs("nanocode_core.agent.skills", level="WARNING"):
            found = skills.discover_skills(str(self.workspace), str(self.project))
        self.assertEqual([s.name for s in found], ["good"])

    def test_malformed_frontmatter_does_not_break_other_skills(self):
        write_skill(self.project, "broken", "---\nname: broken\nnot closed\n")
        write_skill(
            self.project,
            "good",
            "---\nname: good\ndescription: ok\n---\nbody\n",
        )
        with self.assertLogs("nanocode_core.agent.skills", level="WARNING"):
            found = skills.discover_skills(str(self.workspace), str(self.project))
        self.assertEqual([s.name for s in found], ["good"])

    def test_non_skill_dirs_and_files_ignored(self):
        (self.project / "not-a-skill").mkdir(parents=True)
        (self.project / "stray.md").write_text("x", encoding="utf-8")
        self.assertEqual(skills.discover_skills(str(self.workspace), str(self.project)), [])


class LoadTests(SkillsTestBase):
    def test_load_body_and_bundled_files(self):
        write_skill(
            self.project,
            "demo",
            '---\nname: "demo"\ndescription: "demo skill"\n---\nDo the thing.\n',
            extra={"scripts/run.py": "print(1)\n", "docs/guide.md": "# guide\n"},
        )
        skill = skills.find_skill(
            "demo", str(self.workspace), str(self.project)
        )
        self.assertIsNotNone(skill)
        self.assertEqual(skills.load_skill_body(skill), "Do the thing.")
        self.assertEqual(
            skills.list_skill_files(skill), ["docs/guide.md", "scripts/run.py"]
        )

    def test_load_body_truncates_at_byte_limit(self):
        huge = "中" * 100  # 300 bytes in UTF-8
        write_skill(
            self.project,
            "big",
            f"---\nname: big\ndescription: big\n---\n{huge}\n",
        )
        skill = skills.find_skill("big", str(self.workspace), str(self.project))
        body = skills.load_skill_body(skill, max_bytes=100)
        self.assertLessEqual(len(body.encode("utf-8")), 100)
        self.assertTrue(body.endswith("\n... [truncated]"))

    def test_default_body_limit_is_32k(self):
        self.assertEqual(SKILL_BODY_MAX_BYTES, 32 * 1024)


class PromptTests(SkillsTestBase):
    def test_empty_when_no_skills(self):
        self.assertEqual(skills.build_skills_prompt(str(self.workspace), str(self.project)), "")

    def test_prompt_contains_name_description_and_instruction(self):
        write_skill(
            self.project,
            "demo",
            "---\nname: demo\ndescription: Does demo things\n---\nsecret body text\n",
        )
        prompt = skills.build_skills_prompt(str(self.workspace), str(self.project))
        self.assertIn("## Skills", prompt)
        self.assertIn("demo", prompt)
        self.assertIn("Does demo things", prompt)
        self.assertIn("必须先调用 `load_skill` 获取完整指令", prompt)
        self.assertNotIn("secret body text", prompt)

    def test_prompt_over_limit_truncates_keeping_earlier_skills(self):
        for index in range(250):
            name = f"skill-{index:03d}"
            write_skill(
                self.project,
                name,
                f"---\nname: {name}\ndescription: {'x' * 60}\n---\nbody\n",
            )
        prompt = skills.build_skills_prompt(str(self.workspace), str(self.project))
        self.assertLessEqual(len(prompt.encode("utf-8")), SKILLS_PROMPT_MAX_BYTES)
        self.assertIn("skill-000", prompt)
        self.assertIn("skill-001", prompt)
        self.assertNotIn("skill-249", prompt)
        self.assertIn("必须先调用 `load_skill` 获取完整指令", prompt)

    def test_single_oversized_skill_still_fits(self):
        write_skill(
            self.project,
            "huge",
            f"---\nname: huge\ndescription: {'y' * 20000}\n---\nbody\n",
        )
        prompt = skills.build_skills_prompt(str(self.workspace), str(self.project))
        self.assertLessEqual(len(prompt.encode("utf-8")), SKILLS_PROMPT_MAX_BYTES)
        self.assertIn("huge", prompt)
        self.assertIn("必须先调用 `load_skill` 获取完整指令", prompt)


class SystemPromptAndToolTests(SkillsTestBase):
    def setUp(self):
        super().setUp()
        self.patcher = mock.patch.object(skills, "PROJECT_SKILLS_DIR", str(self.project))
        self.patcher.start()
        self.token = set_workspace(str(self.workspace))

    def tearDown(self):
        reset_workspace(self.token)
        self.patcher.stop()
        super().tearDown()

    def test_system_prompt_includes_skill_section(self):
        write_skill(
            self.project,
            "demo",
            "---\nname: demo\ndescription: demo capability\n---\ndemo body\n",
        )
        prompt = llm.build_system_prompt()
        self.assertIn("demo: demo capability", prompt)
        self.assertIn("必须先调用 `load_skill` 获取完整指令", prompt)

    def test_system_prompt_has_no_skill_section_when_empty(self):
        prompt = llm.build_system_prompt()
        self.assertNotIn("## Skills", prompt)
        self.assertNotIn("load_skill", prompt)

    def test_load_skill_tool_returns_body_dir_and_files(self):
        write_skill(
            self.project,
            "demo",
            "---\nname: demo\ndescription: demo capability\n---\nUse it like this.\n",
            extra={"scripts/helper.py": "print(1)\n"},
        )
        result = tools_by_name["load_skill"].invoke({"name": "demo"})
        self.assertIn("Use it like this.", result)
        self.assertIn(str((self.project / "demo").resolve()), result)
        self.assertIn("scripts/helper.py", result)
        self.assertNotIn("  - SKILL.md", result)

    def test_load_skill_tool_missing_skill_returns_error(self):
        result = tools_by_name["load_skill"].invoke({"name": "missing"})
        self.assertTrue(result.startswith("error: skill not found"))
        self.assertIn("missing", result)

    def test_load_skill_registered_with_existing_mechanism(self):
        self.assertIn("load_skill", tools_by_name)
        self.assertEqual(set(tools_by_name["load_skill"].args), {"name"})


if __name__ == "__main__":
    unittest.main()
