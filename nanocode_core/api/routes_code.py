"""CodeDock 接口:工作区文件树、读取/编辑保存,以及 Python 符号(ast)轻量补全。

文件读写限制在会话工作区(或请求指定的工作区)内,复用 safety.resolve_workspace_path
做路径边界校验;大文件(> CODE_MAX_FILE_BYTES)与二进制文件拒绝整份加载,避免卡顿。
"""

import ast
from pathlib import Path

from fastapi import APIRouter

from nanocode_core.api.schemas import CodeSymbolsRequest, CodeWriteRequest
from nanocode_core.common.runtime import resolve_workspace
from nanocode_core.safety import resolve_workspace_path
from nanocode_core.settings import (
    CODE_MAX_FILE_BYTES,
    CODE_MAX_SAVE_BYTES,
    CODE_SYMBOL_LIMIT,
    CODE_TREE_MAX_ENTRIES,
    DEFAULT_CWD,
)

router = APIRouter()


def _resolve_workspace(raw: str) -> tuple[str, str]:
    """解析请求里的工作区参数;空值用默认工作区,非法路径返回错误。"""
    resolved, error = resolve_workspace((raw or "").strip())
    if error:
        return "", error
    return resolved or DEFAULT_CWD, ""


def _relative(target: Path, workspace: str) -> str:
    """工作区内相对路径(posix);不在工作区时退回原路径。"""
    try:
        return target.relative_to(Path(workspace).resolve()).as_posix()
    except ValueError:
        try:
            return target.relative_to(Path(workspace)).as_posix()
        except ValueError:
            return target.as_posix()


# ---------------------------------------------------------------- 文件树
@router.get("/api/code/tree")
def code_tree(workspace: str = "", path: str = ""):
    """列出一个目录下的全部子目录与文件(含 .env/.gitignore 等点文件),给 CodeDock 文件树用。

    后端不做隐藏项过滤,由前端决定显示/隐藏;条目过多时只返回前 CODE_TREE_MAX_ENTRIES 项
    并带 truncated 标记,避免超大目录一次返回上万条路径卡死前端。
    """
    ws, error = _resolve_workspace(workspace)
    if error:
        return {"ok": False, "error": error}
    target, error = resolve_workspace_path(path or ".", ws)
    if error:
        return {"ok": False, "error": error}
    root = Path(target)
    if not root.is_dir():
        return {"ok": False, "error": f"不是目录: {path}"}
    try:
        children = list(root.iterdir())
    except OSError as err:
        return {"ok": False, "error": f"读取目录失败: {err}"}

    entries = []
    for child in children:
        try:
            is_dir = child.is_dir()
            size = None if is_dir else child.stat().st_size
        except OSError:
            continue
        entry: dict = {
            "name": child.name,
            "path": _relative(child, ws),
            "type": "dir" if is_dir else "file",
        }
        if size is not None:
            entry["size"] = size
        entries.append(entry)
    entries.sort(key=lambda item: (item["type"] != "dir", item["name"].lower()))
    total = len(entries)
    truncated = total > CODE_TREE_MAX_ENTRIES
    if truncated:
        entries = entries[:CODE_TREE_MAX_ENTRIES]
    return {
        "ok": True,
        "workspace": ws,
        "path": _relative(root, ws),
        "entries": entries,
        "truncated": truncated,
        "total": total,
    }


# ---------------------------------------------------------------- 读 / 写
@router.get("/api/code/file")
def read_code_file(workspace: str = "", path: str = ""):
    """读取工作区内的文本文件;过大或二进制文件返回可读错误(不整份注入编辑器)。"""
    ws, error = _resolve_workspace(workspace)
    if error:
        return {"ok": False, "error": error}
    if not path.strip():
        return {"ok": False, "error": "缺少文件路径"}
    target, error = resolve_workspace_path(path, ws)
    if error:
        return {"ok": False, "error": error}
    file = Path(target)
    if not file.exists():
        return {"ok": False, "error": f"文件不存在: {path}"}
    if not file.is_file():
        return {"ok": False, "error": f"不是文件: {path}"}
    try:
        size = file.stat().st_size
        if size > CODE_MAX_FILE_BYTES:
            limit_mb = CODE_MAX_FILE_BYTES // (1024 * 1024)
            return {
                "ok": False,
                "error": f"文件过大({size} bytes > {limit_mb} MiB),暂不在编辑器中打开",
            }
        raw = file.read_bytes()
    except OSError as err:
        return {"ok": False, "error": f"读取文件失败: {err}"}
    if b"\x00" in raw[:4096]:
        return {"ok": False, "error": "二进制文件,暂不支持在编辑器中打开"}
    return {
        "ok": True,
        "path": _relative(file, ws),
        "size": len(raw),
        "content": raw.decode("utf-8", errors="replace"),
    }


@router.post("/api/code/file")
def write_code_file(req: CodeWriteRequest):
    """保存 CodeDock 里编辑后的文件内容(仅限工作区内已存在的文件)。"""
    ws, error = _resolve_workspace(req.workspace)
    if error:
        return {"ok": False, "error": error}
    if len(req.content.encode("utf-8")) > CODE_MAX_SAVE_BYTES:
        return {"ok": False, "error": "文件内容过大,无法保存"}
    target, error = resolve_workspace_path(req.path, ws)
    if error:
        return {"ok": False, "error": error}
    file = Path(target)
    if not file.is_file():
        return {"ok": False, "error": f"文件不存在: {req.path}"}
    try:
        data = req.content.encode("utf-8")
        file.write_bytes(data)
    except OSError as err:
        return {"ok": False, "error": f"保存失败: {err}"}
    return {"ok": True, "path": _relative(file, ws), "size": len(data)}


# ---------------------------------------------------------------- Python 符号补全
def extract_python_symbols(content: str) -> list[str]:
    """用标准库 ast 提取当前文件的函数名/类名/变量名/参数名/导入名。"""
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return []
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.alias):
            root = node.name.split(".")[0]
            names.add(node.asname or root)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
    return sorted(name for name in names if name.isidentifier())[:CODE_SYMBOL_LIMIT]


@router.post("/api/code/symbols")
def code_symbols(req: CodeSymbolsRequest):
    """返回当前 Python 文件内容里的符号列表(给前端轻量补全用);解析失败返回空列表。"""
    try:
        return {"ok": True, "symbols": extract_python_symbols(req.content)}
    except Exception:
        return {"ok": True, "symbols": []}
