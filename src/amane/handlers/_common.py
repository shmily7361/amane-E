from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING

from ..db import Library, MediaFileStatus
from ..library import TRASH_DIRNAME, LibraryHit, LibraryScan, has_companion_subtitle
from ..library.rules import media_file_size
from ..utils.oshash import compute_oshash
from ..utils.threads import existing_disk_path, in_thread

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repository import Repository


class LibraryTaskLocks:
    """同库 ORGANIZE 与 DELETE 共用, 执行期串行."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    async def get(self, library_id: int) -> asyncio.Lock:
        async with self._guard:
            lock = self._locks.get(library_id)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[library_id] = lock
            return lock


def _maybe_file(f: Path) -> bool:
    """常规文件或符号链接 (含断链) 视为文件入口; 目录不产出."""
    return f.is_file() or f.is_symlink()


@in_thread
def scan_library(scan_dir: Path, *, recursive: bool, scan: LibraryScan) -> list[LibraryHit]:
    """目录本身、回收目录与排除子树不产出任何命中; 排除目录不遍历."""
    if scan.is_excluded_dir(scan_dir):
        return []
    hits: list[LibraryHit] = []

    def collect(file_path: Path) -> None:
        if not _maybe_file(file_path):
            return
        kind = scan.classify(file_path, excluded=False)
        if kind is None:
            return
        hits.append(LibraryHit(file_path, kind))

    if not recursive:
        for file_path in scan_dir.iterdir():
            if not file_path.is_dir():
                collect(file_path)
        return hits

    for root, dirnames, filenames in os.walk(scan_dir):
        # 原地裁剪才能阻止 os.walk 继续下降; clouddrive 网络挂载尤其需要省掉这部分 IO.
        dirnames[:] = [
            name for name in dirnames if name != TRASH_DIRNAME and not scan.is_excluded_dir(Path(root) / name)
        ]
        for filename in filenames:
            collect(Path(root) / filename)
    return hits


async def register_media_file(
    repo: Repository, library_id: int, path: Path, *, library: Library | None = None, scan_hit: LibraryHit | None = None
) -> MediaFile:
    """登记不读取视频内容, 指纹由刮削按需计算."""
    if scan_hit is not None:
        size = scan_hit.size
        has_external_subtitle = scan_hit.has_companion_subtitle
    else:
        size = await media_file_size(path)
        has_external_subtitle = await has_companion_subtitle(path, library.subtitle_extensions) if library else False
    return await repo.create_media_file(
        library_id=library_id,
        path=str(path),
        size=size,
        has_external_subtitle=has_external_subtitle,
    )


async def refresh_external_subtitle(repo: Repository, media: MediaFile, library: Library) -> None:
    """按视频当前所在目录检查一次外挂字幕, 写回 ``MediaFile.has_external_subtitle``.

    库 ``subtitle_extensions`` 为空表示关闭发现, 此时写入假值, 早先命中的角标随之熄灭.
    """
    extensions = library.subtitle_extensions or []
    found = await has_companion_subtitle(Path(media.path), extensions)
    if media.id is None:
        return
    media.has_external_subtitle = found
    await repo.update_media_file(media.id, has_external_subtitle=found)


async def ensure_oshash(repo: Repository, media: MediaFile) -> str | None:
    """已有指纹直接返回; 计算失败留 None, 不阻断刮削."""
    if media.oshash is not None:
        return media.oshash
    disk = await existing_disk_path(Path(media.path))
    if disk is None:
        return None
    media_hash = await compute_oshash(disk)
    if media_hash is None or media.id is None:
        return None
    updated = await repo.update_media_file(media.id, oshash=media_hash)
    return updated.oshash if updated is not None else media_hash


async def finalize_media_file(repo: Repository, media_file_id: int | None, metadata_id: int | None) -> None:
    """media_file_id 为 None 时静默跳过."""
    if media_file_id is None:
        return
    await repo.update_media_file(media_file_id, status=MediaFileStatus.SCRAPED, metadata_id=metadata_id)
