from collections.abc import AsyncIterator, Iterable, Sequence
from typing import NamedTuple, Unpack

from sqlalchemy import delete as sqla_delete
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.functions import count
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ...parsing import ContentType, FilePhase, FilePhaseSummary, Mosaic, file_phase_from_path, summarize_file_phases
from ...utils.collections import unique_ids
from ...utils.path import nfc_path
from ..models import MediaFile, MediaFileStatus, MediaSortField, Metadata, SortOrder
from ..repo_types import _MEDIA_SORT_COLUMNS, MediaFileUpdates, _apply_media_phase_filters, _order_clause, _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks


def _apply_path_phase(media: MediaFile) -> None:
    """path 是真值, 相位列是投影; 创建与改 path 时必须回填.

    只回填 path 能推出的相位. 同目录字幕不是 path 的投影, 由调用方另经
    ``handlers._common.refresh_external_subtitle`` 写入.
    """
    phase = file_phase_from_path(media.path)
    media.mosaic = phase["mosaic"]
    media.has_subtitle_in_name = phase["has_subtitle"]
    media.definition = phase["definition"]


_MEDIA_UPDATE_FIELDS = frozenset(
    (
        "path",
        "number",
        "oshash",
        "size",
        "duration",
        "codec",
        "status",
        "metadata_id",
        "definition",
        "has_external_subtitle",
    )
)


def _apply_media_file_updates(media: MediaFile, updates: MediaFileUpdates) -> None:
    """显式写入更新列; 未知键报错, 禁止 setattr 误改主键或外键.

    `path` 由调用方处理 (改 path 时须同时回填相位列), 这里只写其余列.
    用 TypedDict 键收窄赋值而非 ``.items()`` 解包: 后者把值宽化成 object, 每个赋值
    都会触发 reportAttributeAccessIssue.
    """
    unknown = set(updates) - _MEDIA_UPDATE_FIELDS
    if unknown:
        raise ValueError(f"unsupported media file update field: {sorted(unknown)}")
    if "number" in updates:
        media.number = updates["number"]
    if "oshash" in updates:
        media.oshash = updates["oshash"]
    if "size" in updates:
        media.size = updates["size"]
    if "duration" in updates:
        media.duration = updates["duration"]
    if "codec" in updates:
        media.codec = updates["codec"]
    if "status" in updates:
        media.status = updates["status"]
    if "metadata_id" in updates:
        media.metadata_id = updates["metadata_id"]
    if "definition" in updates:
        media.definition = updates["definition"]
    if "has_external_subtitle" in updates:
        media.has_external_subtitle = updates["has_external_subtitle"]


def file_phase_of(media: MediaFile) -> FilePhase:
    """从已落库列组装, 不再解析 path. 中字取文件名标记与同目录字幕的并集."""
    return FilePhase(
        mosaic=media.mosaic,
        has_subtitle=media.has_subtitle,
        definition=media.definition,
    )


class MetadataFilesSummary(NamedTuple):
    file_count: int
    phase: FilePhaseSummary


class MediaFilePathWrite(NamedTuple):
    """改 path 的结果: 写入成功给出 updated, 目标被别的行占用则给出 occupant."""

    updated: MediaFile | None
    occupant: MediaFile | None


class MediaRepoMixin(RepositoryMixinBase):
    async def create_media_file(self, library_id: int, **updates: Unpack[MediaFileUpdates]) -> MediaFile:
        """按路径幂等入库: 已存在时返回既有行, 不改写其字段.

        调用方常见的「先查再建」发生在会话外, 两个 REFRESH 并发时会同时判定缺失; 这里把
        查重与插入放进同一写事务, 并把唯一约束冲突收敛为幂等成功.
        """
        path = updates.get("path")
        if path is not None:
            path = nfc_path(path)
            updates["path"] = path
        async with self._write_session() as session:
            if path is not None:
                existing = await self._find_media_file_by_path(session, path)
                if existing is not None:
                    return existing
            media = MediaFile(library_id=library_id, **updates)
            _apply_path_phase(media)
            session.add(media)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if path is None:
                    raise
                existing = await self._find_media_file_by_path(session, path)
                if existing is None:
                    raise
                return existing
            await session.refresh(media)
            return media

    @staticmethod
    async def _find_media_file_by_path(session: AsyncSession, path: str) -> MediaFile | None:
        stmt = select(MediaFile).where(MediaFile.path == path)
        result = await session.exec(stmt)
        return result.first()

    async def get_media_file(self, media_id: int) -> MediaFile | None:
        async with self._session() as session:
            return await session.get(MediaFile, media_id)

    async def get_media_file_by_path(self, path: str) -> MediaFile | None:
        async with self._session() as session:
            return await self._find_media_file_by_path(session, nfc_path(path))

    async def get_valid(self, disk_paths: Iterable[str]) -> Sequence[MediaFile]:
        """路径按 ``chunks`` 分批 IN, 避开绑定变量上限. 比较前统一 NFC."""
        paths = [nfc_path(p) for p in disk_paths]
        if not paths:
            return []
        found: list[MediaFile] = []
        async with self._session() as session:
            for chunk in chunks(paths):
                stmt = select(MediaFile).where(col(MediaFile.path).in_(chunk))
                result = await session.exec(stmt)
                found.extend(result.all())
        return found

    async def get_invalid(self, disk_paths: Iterable[str], library_id: int | None = None) -> Sequence[MediaFile]:
        """library_id 须收窄到单库, 否则扫描 A 会误删 B.
        在 Python 做集合差, 禁止 SQL NOT IN: 分批 NOT IN 会把其它批里真实存在的路径误判为失效.
        """
        paths = [nfc_path(p) for p in disk_paths]
        if library_id is None and not paths:
            return []
        files = await self.list_media_files(library_id=library_id, limit=None)
        disk = frozenset(paths)
        if not disk:
            return files
        return [f for f in files if nfc_path(f.path) not in disk]

    async def list_media_files(
        self,
        status: Iterable[MediaFileStatus] | None = None,
        limit: int | None = 50,
        offset: int = 0,
        search: str | None = None,
        library_id: int | None = None,
        sort_by: MediaSortField = MediaSortField.UPDATED_AT,
        order: SortOrder = SortOrder.DESC,
        metadata_ids: Sequence[int] | None = None,
        ids: Sequence[int] | None = None,
        *,
        has_subtitle: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
    ) -> list[MediaFile]:
        """limit None 不分页, ids 分批 IN; 分页时不分批 (offset 与 limit 会按批重新计算). ids 为空列表时直接返回空."""
        id_list = unique_ids(ids) if ids is not None else None
        if id_list is not None and not id_list:
            return []
        async with self._session() as session:

            def apply_filters(stmt: SelectOfScalar[MediaFile], chunk: list[int] | None) -> SelectOfScalar[MediaFile]:
                if status is not None:
                    stmt = stmt.where(col(MediaFile.status).in_(status))
                if library_id is not None:
                    stmt = stmt.where(col(MediaFile.library_id) == library_id)
                if chunk is not None:
                    stmt = stmt.where(col(MediaFile.id).in_(chunk))
                if metadata_ids is not None:
                    stmt = stmt.where(col(MediaFile.metadata_id).in_(metadata_ids))
                if search:
                    pattern = f"%{search}%"
                    stmt = stmt.where(or_(col(MediaFile.path).ilike(pattern), col(MediaFile.number).ilike(pattern)))
                return _apply_media_phase_filters(
                    stmt,
                    has_subtitle=has_subtitle,
                    mosaic=mosaic,
                    content_type=content_type,
                    uncensored=uncensored,
                    definition=definition,
                )

            if id_list is not None and limit is None:
                found: list[MediaFile] = []
                for chunk in chunks(id_list):
                    stmt = apply_filters(select(MediaFile), chunk)
                    result = await session.exec(stmt)
                    found.extend(result.all())
                return found

            stmt = apply_filters(select(MediaFile), id_list)
            stmt = (
                stmt.order_by(_order_clause(_MEDIA_SORT_COLUMNS[sort_by], order), col(MediaFile.id).asc())
                .offset(offset)
                .limit(limit)
            )
            result = await session.exec(stmt)
            return list(result.all())

    async def list_media_files_page(
        self,
        *,
        library_id: int,
        after_id: int = 0,
        limit: int,
        statuses: Iterable[MediaFileStatus] | None = None,
    ) -> list[MediaFile]:
        """按 id 游标返回一页索引, 供大库扫描流式处理.

        游标只向前推进, 页内删除不会影响后续页; 与 ``OFFSET`` 不同, 深翻页成本恒定.
        """
        stmt = (
            select(MediaFile)
            .where(col(MediaFile.library_id) == library_id, col(MediaFile.id) > after_id)
            .order_by(col(MediaFile.id).asc())
            .limit(limit)
        )
        if statuses is not None:
            stmt = stmt.where(col(MediaFile.status).in_(list(statuses)))
        async with self._session() as session:
            result = await session.exec(stmt)
            return list(result.all())

    async def iter_media_files_page(
        self,
        library_id: int,
        *,
        statuses: Iterable[MediaFileStatus] | None = None,
        page_size: int = 500,
    ) -> AsyncIterator[MediaFile]:
        """逐页遍历库内索引; 每页单独开会话, 调用方不持有整库 ORM 列表."""
        # statuses 可能是生成器: 只物化一次, 否则第一页之后 IN () 恒假, 会静默漏掉后续页.
        status_tuple = tuple(statuses) if statuses is not None else None
        after_id = 0
        while True:
            page = await self.list_media_files_page(
                library_id=library_id, after_id=after_id, limit=page_size, statuses=status_tuple
            )
            if not page:
                return
            for media in page:
                if media.id is not None:
                    after_id = media.id
                yield media

    async def count_media_files(
        self,
        status: Iterable[MediaFileStatus] | None = None,
        search: str | None = None,
        library_id: int | None = None,
        *,
        has_subtitle: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
        ids: Sequence[int] | None = None,
    ) -> int:
        id_list = unique_ids(ids) if ids is not None else None
        if id_list is not None and not id_list:
            return 0
        id_chunks: Iterable[list[int] | None] = chunks(id_list) if id_list is not None else [None]
        total = 0
        async with self._session() as session:
            for id_chunk in id_chunks:
                base = select(MediaFile)
                if id_chunk is not None:
                    base = base.where(col(MediaFile.id).in_(id_chunk))
                if status is not None:
                    base = base.where(col(MediaFile.status).in_(status))
                if library_id is not None:
                    base = base.where(col(MediaFile.library_id) == library_id)
                if search:
                    pattern = f"%{search}%"
                    base = base.where(or_(col(MediaFile.path).ilike(pattern), col(MediaFile.number).ilike(pattern)))
                base = _apply_media_phase_filters(
                    base,
                    has_subtitle=has_subtitle,
                    mosaic=mosaic,
                    uncensored=uncensored,
                    definition=definition,
                    content_type=content_type,
                )
                stmt = select(count()).select_from(base.subquery())
                result = await session.exec(stmt)
                total += result.one() or 0
        return total

    async def update_media_file(self, media_id: int, **updates: Unpack[MediaFileUpdates]) -> MediaFile | None:
        async with self._write_session() as session:
            media = await session.get(MediaFile, media_id)
            if media is None:
                return None
            if "path" in updates:
                media.path = nfc_path(updates["path"])
                _apply_path_phase(media)
            _apply_media_file_updates(media, updates)
            media.updated_at = _utcnow()
            session.add(media)
            await session.commit()
            await session.refresh(media)
            return media

    async def update_media_file_path(
        self, media_id: int, path: str, *, updates: MediaFileUpdates | None = None
    ) -> MediaFilePathWrite:
        """占用判定与改 path 同处一个事务, 目标已被另一行占用时不写并交回那一行.

        调用方先查后写会让两个会话都看到路径空闲, 后提交者撞上 media_files.path 的 UNIQUE,
        整个整理因此失败. 见 docs/dev/database.md. `updates` 用于在同一事务内附带写入
        由目标路径决定的其它列 (如 `.strm` 指针把 size 置空).
        """
        target = nfc_path(path)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            result = await session.exec(select(MediaFile).where(col(MediaFile.path) == target))
            existing = result.first()
            if existing is not None and existing.id != media_id:
                return MediaFilePathWrite(updated=None, occupant=existing)
            media = await session.get(MediaFile, media_id)
            if media is None:
                return MediaFilePathWrite(updated=None, occupant=None)
            media.path = target
            _apply_path_phase(media)
            if updates is not None:
                _apply_media_file_updates(media, updates)
            media.updated_at = _utcnow()
            session.add(media)
            await session.commit()
            await session.refresh(media)
            return MediaFilePathWrite(updated=media, occupant=None)

    async def delete_media_file(self, media_id: int) -> bool:
        async with self._write_session() as session:
            media = await session.get(MediaFile, media_id)
            if media is None:
                return False
            await session.delete(media)
            await session.commit()
            return True

    async def batch_delete_media_files(
        self, media_ids: Sequence[int], *, commit_per_chunk: bool = False
    ) -> tuple[int, int]:
        """按 id 批量删除记录, 返回 ``(删除数, 不存在的 id 数)``.

        默认整批一次提交, 供必须原子删除的调用方使用. ``commit_per_chunk=True`` 每批提交,
        适合大目录删除: 避免一个长事务把 SQLite 单写者锁住几十秒, 拖到别的任务 busy_timeout.
        """
        ids = unique_ids(media_ids)
        if not ids:
            return 0, 0
        deleted = 0
        async with self._write_session() as session:
            for chunk in chunks(ids):
                result = await session.exec(sqla_delete(MediaFile).where(col(MediaFile.id).in_(chunk)))
                deleted += result.rowcount or 0
                if commit_per_chunk:
                    await session.commit()
            if not commit_per_chunk:
                await session.commit()
        return deleted, len(ids) - deleted

    async def count_media_by_metadata_ids(self, metadata_ids: Sequence[int]) -> dict[int, int]:
        """无关联的 id 不出现在结果中."""
        ids = [i for i in metadata_ids if i]
        if not ids:
            return {}
        async with self._session() as session:
            stmt = (
                select(col(MediaFile.metadata_id), func.count())
                .where(col(MediaFile.metadata_id).in_(ids))
                .group_by(col(MediaFile.metadata_id))
            )
            result = await session.exec(stmt)
            return {mid: n for mid, n in result.all() if mid is not None}

    async def summarize_media_by_metadata(self, metadata: Sequence[Metadata]) -> dict[int, MetadataFilesSummary]:
        """每个入参条目都有结果: 相位由条目类型与挂载文件合成, 没有文件的条目 file_count 为 0."""
        entry_types = {m.id: m.content_type for m in metadata if m.id is not None}
        if not entry_types:
            return {}
        async with self._session() as session:
            stmt = select(MediaFile).where(col(MediaFile.metadata_id).in_(list(entry_types)))
            result = await session.exec(stmt)
            grouped: dict[int, list[FilePhase]] = {}
            for media in result.all():
                if media.metadata_id is None:
                    continue
                grouped.setdefault(media.metadata_id, []).append(file_phase_of(media))
        return {
            mid: MetadataFilesSummary(
                file_count=len(grouped.get(mid, [])),
                phase=summarize_file_phases(grouped.get(mid, []), content_type),
            )
            for mid, content_type in entry_types.items()
        }

    async def get_media_by_metadata_id(self, metadata_id: int) -> list[MediaFile]:
        """按入库顺序 (id 升序) 返回条目的文件.

        顺序是契约的一部分: 组装给播放源的快照按这个顺序排列, 来源据此决定列表顺序与默认选中的
        那一条. 不排序时得到的是 SQLite 的扫描顺序, 同一个条目可能换一条默认流.
        """
        async with self._session() as session:
            stmt = select(MediaFile).where(MediaFile.metadata_id == metadata_id).order_by(col(MediaFile.id))
            result = await session.exec(stmt)
            return list(result.all())
