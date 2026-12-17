from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db import TaskType
from ..library import (
    MEDIA_EXTENSIONS,
    InventoryStore,
    LibraryHit,
    LibraryScan,
    OrphanScan,
    SidecarTemplateSet,
    scan_inventory,
)
from ..library.rules import POINTER_EXTENSIONS
from ..parsing import infer_content_type, parse_file_info
from ..utils.path import nfc_path, path_is_under, path_key
from ..utils.threads import path_exists, path_is_dir
from ._common import register_media_file
from .models import RefreshPayload, RefreshResult, ScanMode, ScrapePayload
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repo_types import MediaFileUpdates
    from ..db.repository import Repository

logger = structlog.get_logger()

_WALK_LOG_EVERY = 500


class RefreshHandler(TaskHandler[RefreshPayload, RefreshResult]):
    """扫描增删 MediaFile; 整库范围时顺带把清理清单写入清单存放."""

    def __init__(
        self,
        repo: Repository,
        media_extensions: Sequence[str] | None = None,
        inventory_store: InventoryStore | None = None,
    ):
        super().__init__(payload_t=RefreshPayload, result_t=RefreshResult)
        self._repo = repo
        self._media_extensions = frozenset(media_extensions) if media_extensions else MEDIA_EXTENSIONS
        self._inventory_store = inventory_store

    async def handle(self, payload: RefreshPayload) -> TaskResult[RefreshResult]:
        scan_dir = Path(payload.path)
        if not await path_is_dir(scan_dir):
            return TaskResult(success=False, error=f"不是目录: {payload.path}")

        library = await self._repo.get_library(payload.library_id)
        library_root = Path(library.path) if library is not None else scan_dir
        scan = LibraryScan(
            patterns=payload.patterns,
            trailer_pattern=library.trailer_pattern if library is not None else None,
            blacklist_patterns=library.blacklist_patterns if library is not None else None,
            min_file_size=library.min_file_size if library is not None else 0,
            media_extensions=self._media_extensions,
            subtitle_extensions=library.subtitle_extensions if library is not None else None,
            excluded_folder_names=library.exclude_folder_names if library is not None else None,
            library_root=library_root,
        )

        added = removed = scrape = subtitles = 0

        existing_by_path: dict[str, MediaFile] = {}
        async for f in self._repo.iter_media_files_page(payload.library_id):
            existing_by_path[nfc_path(f.path)] = f
        existing = list(existing_by_path.values())
        recursive = payload.recursive is not False
        scope_key = path_key(scan_dir)

        if payload.scan:
            want_add = ScanMode.add in payload.scan
            want_remove = ScanMode.remove in payload.scan
            # 仅 remove 时逐条检查库内记录, 不遍历磁盘树.
            seen: set[str] | None = set() if want_add and want_remove else None

            # 扫描磁盘并注册未见过的媒体.
            if want_add:
                logger.info("scan walking started", path=payload.path)
                walked = 0
                # 与清理清单共用一趟遍历: 媒体命中用于增删, 无效文件与空目录顺手进清单.
                inventory = await scan_inventory(
                    scan_dir,
                    library_id=payload.library_id,
                    library_root=library_root,
                    recursive=recursive,
                    patterns=payload.patterns or [],
                    scan=scan,
                    subtitle_extensions=library.subtitle_extensions if library is not None else (),
                    collect_media=True,
                    orphan_scan=(
                        OrphanScan.from_library(
                            library_root=library_root,
                            scope_dir=scan_dir,
                            subtitle_extensions=library.subtitle_extensions,
                            trailer_pattern=library.trailer_pattern,
                            patterns=payload.patterns or [],
                            media_extensions=self._media_extensions,
                            allow_metadata_trailer_only=library.allow_metadata_trailer_only,
                            min_file_size=library.min_file_size,
                            blacklist_patterns=library.blacklist_patterns,
                            root_media_protects_subdirs=library.root_media_protects_subdirs,
                            sidecar_templates=SidecarTemplateSet.from_library(library),
                        )
                        if library is not None
                        else None
                    ),
                )
                if library is not None and self._inventory_store is not None and inventory.scope_path is None:
                    # 子目录范围的巡检不代表整库, 因此不覆盖面板用的清单.
                    self._inventory_store.put(inventory)
                for hit in inventory.media_hits:
                    file_path = hit.path
                    file_key = nfc_path(str(file_path))
                    walked += 1
                    if seen is not None:
                        seen.add(file_key)
                    if walked % _WALK_LOG_EVERY == 0:
                        logger.info("scan walking", path=payload.path, seen=walked, added=added)
                    if file_key not in existing_by_path:
                        media = await register_media_file(self._repo, payload.library_id, file_path, scan_hit=hit)
                        existing_by_path[file_key] = media
                        added += 1
                    else:
                        subtitles += await self._sync_media_file(existing_by_path[file_key], hit)
                if added:
                    logger.info("new files discovered", path=payload.path, count=added)

            if want_remove:
                if seen is not None:
                    # 遍历只覆盖指定范围, 范围外未命中的记录不参与差集.
                    missing = [
                        f
                        for f in existing
                        if nfc_path(f.path) not in seen
                        and path_is_under(f.path, scan_dir)
                        and (recursive or path_key(Path(f.path).parent) == scope_key)
                    ]
                else:
                    missing = []
                    for f in existing:
                        still_there = await path_exists(Path(f.path))
                        if not still_there:
                            missing.append(f)
                if missing:
                    ids = [media.id for media in missing if media.id is not None]
                    logger.info("remove invalid db entries", count=len(ids))
                    deleted, _ = await self._repo.batch_delete_media_files(ids, commit_per_chunk=True)
                    removed += deleted

        scrape_statuses = payload.scrape
        media_files = [
            f
            async for f in self._repo.iter_media_files_page(payload.library_id, statuses=scrape_statuses)
            if path_is_under(f.path, scan_dir) and (recursive or path_key(Path(f.path).parent) == scope_key)
        ]

        # 扇出 SCRAPE; 只描述后继, 由完成事务创建.
        followups = []
        name_mappings = await self._repo.list_name_mappings() if media_files else {}
        for f in media_files:
            assert f.id is not None
            mapped = name_mappings.get(path_key(Path(f.path).name))
            if mapped:
                number = mapped
                content_type = infer_content_type(number)
                if f.number != number:
                    await self._repo.update_media_file(f.id, number=number)
            else:
                parsed = parse_file_info(f.path)
                assert parsed.number is not None
                number = parsed.number
                content_type = parsed.content_type
            followups.append(
                FollowupTask(
                    key=f"scrape:{f.id}",
                    task_type=TaskType.SCRAPE,
                    payload=ScrapePayload(
                        media_file_id=f.id,
                        number=number,
                        content_type=content_type,
                        use_cache=payload.use_cache,
                    ).model_dump(mode="json"),
                )
            )
            scrape += 1

        logger.info(
            "scan completed", path=payload.path, added=added, removed=removed, scrape=scrape, subtitles=subtitles
        )

        return TaskResult(True, result=RefreshResult(added=added, removed=removed, scrape=scrape), followups=followups)

    async def _sync_media_file(self, media: MediaFile, hit: LibraryHit) -> int:
        updates: MediaFileUpdates = {}
        if media.has_external_subtitle != hit.has_companion_subtitle:
            updates["has_external_subtitle"] = hit.has_companion_subtitle
        if media.size != hit.size and (hit.size is not None or hit.path.suffix.lower() in POINTER_EXTENSIONS):
            updates["size"] = hit.size
        if media.definition is not None:
            definition = parse_file_info(hit.path).definition
            if definition != media.definition:
                updates["definition"] = definition
        if not updates:
            return 0
        assert media.id is not None
        updated = await self._repo.update_media_file(media.id, **updates)
        return int(updated is not None and "has_external_subtitle" in updates)
