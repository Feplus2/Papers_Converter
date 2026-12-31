"""论文目录和 OCR 缓存的安全落盘。只更新转换器管理的文件。"""

import filecmp
import hashlib
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path

import yaml

from slug import safe_slug
from conversion_audit import AUDIT_FILE

logger = logging.getLogger(__name__)
PAPER_FILES = ("images", "source.pdf", "source.xml", "references.json", AUDIT_FILE, "paper.md")

# MinerU 将表格中的结构式、图例等保存为单元格内的本地 HTML 图片。
HTML_IMAGE_RE = re.compile(
    r"""(<img\b[^>]*?\s+src\s*=\s*["'])(images/[^"'<>\r\n]+)(["'])""", re.I)


def _ordinary_dir(path: Path) -> bool:
    # 也排除 Windows junction。不能通过已有目录跳转到别处写文件。
    return not path.is_symlink() and path.resolve() == path.parent.resolve() / path.name


def _same_paper(path: Path, key: str, source: Path | None) -> bool:
    """只有明确相同的 Zotero key 或无 key 且源文件相同才复用。"""
    try:
        with (path / "paper.md").open(encoding="utf-8") as f:
            head = f.read(65536)
        if not head.startswith("---\n") or "\n---\n" not in head:
            return False
        meta = yaml.safe_load(head[4:].split("\n---\n", 1)[0])
        if not isinstance(meta, dict):
            return False
        if key or meta.get("zotero_key"):
            return bool(key) and key == meta.get("zotero_key")
        if source:
            old = path / ("source" + source.suffix.lower())
            return old.is_file() and filecmp.cmp(old, source, shallow=False)
    except (OSError, UnicodeError, yaml.YAMLError):
        pass
    return False


def dedup_slug(slug: str, metadata: dict, output_dir: Path, source: Path | None = None) -> str:
    """消歧后再检查归属，避免同名论文覆盖其他条目或已有的非论文目录。"""
    if not slug or slug != safe_slug(slug):
        raise ValueError(f"无效论文目录名: {slug!r}")
    key = metadata.get("zotero_key") or ""
    suffix = safe_slug(key).lower() or hashlib.md5(
        (metadata.get("title") or slug).encode("utf-8")).hexdigest()[:6]
    candidate = slug
    i = 1
    while True:
        path = output_dir / candidate
        if _ordinary_dir(path) and (not path.exists() or _same_paper(path, key, source)):
            if candidate != slug:
                logger.warning(f"  slug 碰撞: {slug} 已占用，改用 {candidate}")
            return candidate
        candidate = safe_slug(f"{slug}-{suffix}" + (f"-{i}" if i > 1 else ""))
        i += 1


def _rename(source: Path, destination: Path) -> None:
    """Windows 偶有短时占用，限时重试同一操作。其他错误立即交给回滚。"""
    for delay in (0.04, 0.12, 0.32, 0.64, None):
        try:
            source.rename(destination)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            logger.info("  路径暂不可用，%.2f 秒后重试改名: %s", delay, destination.name)
            time.sleep(delay)


def publish(candidate: Path, dest: Path, names=PAPER_FILES) -> None:
    """同卷发布。新目录整体改名，重转时按清单替换，异常回滚，保留额外文件。"""
    if not _ordinary_dir(dest):
        raise ValueError(f"输出路径不能是目录链接: {dest}")
    if not dest.exists():
        _rename(candidate, dest)
        return

    backup = Path(tempfile.mkdtemp(prefix=".prev-", dir=dest))
    moves = []
    # 纯缓存重跑时可能只有 content_list 和图片。没有新的来源文件就保留
    # 同一 Zotero 条目的旧来源，使读者仍可打开原文。换格式时移除旧入口。
    no_source = not any((candidate / n).exists() for n in ("source.pdf", "source.xml"))
    try:
        for name in names:
            if no_source and name in ("source.pdf", "source.xml"):
                continue
            if name in ("", ".", "..") or name != Path(name).name:
                raise ValueError(f"意外的产物名: {name!r}")
            old, new = dest / name, candidate / name
            if old.is_symlink() or (old.is_dir() and (name != "images" or not _ordinary_dir(old))):
                raise ValueError(f"拒绝覆盖异常的产物路径: {old}")
            if old.exists():
                _rename(old, backup / name)
                moves.append((backup / name, old))
            if new.exists():
                _rename(new, old)
                moves.append((old, new))
    except BaseException:
        # 回滚本身失败时保留备份以供恢复。
        for current, original in reversed(moves):
            _rename(current, original)
        backup.rmdir()
        raise
    if backup.resolve().parent == dest.resolve():
        try:
            shutil.rmtree(backup)
        except OSError as e:
            logger.warning(f"  旧版备份未清理: {backup}: {e}")
