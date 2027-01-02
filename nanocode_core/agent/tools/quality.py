"""质量门禁工具:verify(运行项目配置的测试/构建/类型检查并返回结构化摘要)。"""

from langchain.tools import tool

from nanocode_core.common.runtime import evolution_mode, is_cancelled, workspace
from nanocode_core.settings import CANCELLED_TOOL_RESULT


@tool
def verify() -> str:
    """Run the project's quality gate (configured tests / build / type checks).

    Reads verify.toml or pyproject.toml [tool.nanocode.verify]; when no commands are
    configured it auto-discovers pytest/ruff (if installed) and frontend package
    build/test scripts. Returns a structured summary with failed commands and key
    error lines. Missing commands are skipped; timeouts and huge output are bounded.
    In evolution mode the built-in verify chain is used instead.
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    if evolution_mode():
        return (
            "verify: 自进化模式由内置 verify 链路执行 compileall / evals / npm build，"
            "不重复运行自定义质量门禁。"
        )
    import nanocode_core.agent.quality_gate as quality_gate

    try:
        result = quality_gate.run_quality_gate(workspace(), source="tool")
        return str(result.get("summary") or "[verify] no result")
    except Exception as err:
        return f"[verify] ERROR: {type(err).__name__}: {err}"
