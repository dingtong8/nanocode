"""会话专属外部化输出存储:项目内 data/scratch/<session_id>/<name>。

所有大工具输出、质量门禁日志与子代理截断产物都落在这里,只写项目目录内,
不触碰用户主目录;会话删除时清理整个会话目录,并限制单会话文件数/总字节数避免无限累积。
"""

import hashlib
import re
import shutil
from pathlib import Path

from nanocode_core import config
from nanocode_core.settings import TOOL_OFFLOAD_MAX_BYTES, TOOL_OFFLOAD_MAX_FILES

_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def scratch_root() -> Path:
    """项目内 scratch 根目录(data/scratch);测试可 patch config.DATA_DIR 隔离。"""
    return Path(config.DATA_DIR, "scratch").resolve()


def _component(raw: str, default: str) -> str:
    text = str(raw or "").strip()
    if text and _SAFE_RE.match(text):
        return text
    cleaned = _SANITIZE_RE.sub("_", text).strip("_")[:80]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned or default}_{digest}"


def session_dir(session_id: str) -> Path:
    root = scratch_root()
    target = (root / _component(session_id, "local")).resolve()
    # 双重保障:组件已清洗,仍确认解析结果在 scratch 根内
    try:
        target.relative_to(root)
    except ValueError:
        target = (root / "local").resolve()
    return target


def display_path(path: Path) -> str:
    """给模型/日志展示的路径:优先项目内相对 posix 路径(如 data/scratch/...)。"""
    try:
        return path.resolve().relative_to(Path(config.PROJECT_ROOT).resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def write_scratch(session_id: str, filename: str, text: str) -> tuple[str, Path]:
    """写入会话 scratch 文件,返回 (项目相对展示路径, 绝对 Path)。失败会抛出 OSError。"""
    directory = session_dir(session_id)
    directory.mkdir(parents=True, exist_ok=True)
    name = _component(filename, "output")
    if not name.endswith(".txt"):
        name += ".txt"
    target = (directory / name).resolve()
    try:
        target.relative_to(directory)
    except ValueError as err:
        raise OSError(f"invalid scratch filename: {filename}") from err
    target.write_text(text, encoding="utf-8")
    prune_session(session_id)
    return display_path(target), target


def resolve_scratch_path(raw: str) -> str:
    """解析模型/工具传入的 scratch 路径(仅允许 scratch 根内已存在文件),否则返回空串。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    root = scratch_root()
    raw_path = Path(text)
    candidates = [raw_path] if raw_path.is_absolute() else [Path(config.PROJECT_ROOT) / raw_path]
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved.is_file():
            return str(resolved)
    return ""


def prune_session(session_id: str, max_files: int | None = None, max_bytes: int | None = None) -> None:
    """淘汰会话目录里最旧的文件,保持在数量/总字节上限内。"""
    limit_files = TOOL_OFFLOAD_MAX_FILES if max_files is None else max(1, int(max_files))
    limit_bytes = TOOL_OFFLOAD_MAX_BYTES if max_bytes is None else max(0, int(max_bytes))
    directory = session_dir(session_id)
    try:
        entries = [p for p in directory.iterdir() if p.is_file()]
    except OSError:
        return
    rows: list[tuple[float, int, Path]] = []
    for path in entries:
        try:
            stat = path.stat()
        except OSError:
            continue
        rows.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in rows)
    rows.sort(key=lambda row: row[0])  # 最旧在前
    while rows and (len(rows) > limit_files or total > limit_bytes):
        _, size, path = rows.pop(0)
        try:
            path.unlink()
            total -= size
        except OSError:
            pass


def cleanup_session(session_id: str) -> None:
    """删除某个会话的外部化文件目录(会话删除/测试 cleanup 用)。"""
    if not str(session_id or "").strip():
        return
    directory = session_dir(session_id)
    root = scratch_root()
    try:
        directory.relative_to(root)
    except ValueError:
        return
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)


def remove_all_scratch() -> None:
    """测试辅助:清理整个 scratch 根目录(仅删除项目 data/scratch)。"""
    root = scratch_root()
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
