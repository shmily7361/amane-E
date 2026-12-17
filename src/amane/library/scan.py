from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from .rules import (
    DEFAULT_EXCLUDED_FOLDER_NAMES,
    MEDIA_EXTENSIONS,
    compile_skip_patterns,
    excluded_folder_keys,
    has_excluded_folder,
    is_in_trash,
    is_trailer_path,
    is_undersized_video,
    normalize_excluded_folder_names,
)

if TYPE_CHECKING:
    from re import Pattern


class LibraryFileKind(StrEnum):
    """归类结果: 媒体入库; 无效文件进清理清单; 跳过既不入库也不进清单."""

    SKIP = "skip"
    UNWANTED = "unwanted"
    MEDIA = "media"


class UnwantedKind(StrEnum):
    """无效文件的命中规则. 预告片是预期文件, 不算无效."""

    BLACKLIST = "blacklist"
    UNDERSIZED = "undersized"


@dataclass(frozen=True, slots=True)
class LibraryHit:
    """一次遍历命中的文件.

    ``has_companion_subtitle`` 在本次遍历里按 ``parsing.file_info.has_subtitle_in_dir`` 判定,
    与 `rules.has_companion_subtitle` 同口径, 区别只在悬空链接按文件计. 不经遍历构造命中
    (云盘事件) 的调用方保持假值.
    """

    path: Path
    kind: LibraryFileKind
    has_companion_subtitle: bool = False
    size: int | None = None


class LibraryScan:
    def __init__(
        self,
        *,
        patterns: list[str] | None = None,
        trailer_pattern: str | None = None,
        blacklist_patterns: Sequence[str] | None = None,
        min_file_size: int = 0,
        media_extensions: frozenset[str] | None = None,
        subtitle_extensions: Sequence[str] | None = None,
        excluded_folder_names: Sequence[str] | str | None = None,
        library_root: Path | None = None,
    ) -> None:
        self.patterns = patterns
        self.trailer_pattern = trailer_pattern
        self.blacklist_patterns = list(blacklist_patterns or [])
        self.min_file_size = min_file_size
        self.media_extensions = MEDIA_EXTENSIONS if media_extensions is None else media_extensions
        self.subtitle_extensions = frozenset(ext.lower() for ext in (subtitle_extensions or ()))
        names = excluded_folder_names if excluded_folder_names is not None else DEFAULT_EXCLUDED_FOLDER_NAMES
        # 裸字符串是 Sequence[str], 不拆开会遍历字符并静默排除 o/u/t/p.
        if isinstance(names, str):
            names = [names]
        # 库里落的是历史脏值时只跳过非法项, 不让整次扫描失败.
        cleaned: list[str] = []
        for name in names:
            try:
                cleaned.extend(normalize_excluded_folder_names([str(name)]))
            except ValueError:
                continue
        self.excluded_folder_names = tuple(dict.fromkeys(cleaned))
        self._excluded_keys = excluded_folder_keys(self.excluded_folder_names)
        self.library_root = library_root
        trailer = compile_skip_patterns([trailer_pattern])
        self._trailer: Pattern[str] | None = trailer[0] if trailer else None
        self._blacklist: list[Pattern[str]] | None = compile_skip_patterns(self.blacklist_patterns)

    def is_excluded_dir(self, path: Path) -> bool:
        return has_excluded_folder(path, self._excluded_keys, root=self.library_root, include_self=True)

    def is_excluded_file(self, path: Path) -> bool:
        return has_excluded_folder(path, self._excluded_keys, root=self.library_root)

    def _unwanted_kind(self, path: Path, excluded: bool) -> UnwantedKind | None:
        if is_in_trash(path) or excluded:
            return None
        name = path.name
        if self._matches(self._blacklist, name):
            return UnwantedKind.BLACKLIST
        if is_trailer_path(path, self._trailer):
            return None
        if is_undersized_video(path, self.min_file_size, media_extensions=self.media_extensions):
            return UnwantedKind.UNDERSIZED
        return None

    def unwanted_kind(self, path: Path, excluded: bool | None = None) -> UnwantedKind | None:
        """无效文件的命中规则; 未命中返回 None.

        文件黑名单先于预告片与大小判定; 预告片不算无效, 否则低码率预告片会被判成小于最小视频大小.
        stat 失败 (含悬空链接) 不判大小, 见 `is_undersized_video`.
        """
        if excluded is None:
            excluded = self.is_excluded_file(path)
        return self._unwanted_kind(path, excluded)

    def classify(self, path: Path, *, excluded: bool | None = None) -> LibraryFileKind | None:
        """回收目录与无规则命中的其它文件返回 None."""
        if is_in_trash(path):
            return None
        if excluded is None:
            excluded = self.is_excluded_file(path)
        if excluded:
            return LibraryFileKind.SKIP
        if self._unwanted_kind(path, excluded) is not None:
            return LibraryFileKind.UNWANTED
        # 预告片 → 跳过 (文件名或父目录名命中, 与清理侧同口径).
        if is_trailer_path(path, self._trailer):
            return LibraryFileKind.SKIP
        # glob 或扩展名命中 → 媒体; 其余不产出.
        if self.patterns:
            if any(path.match(p) for p in self.patterns):
                return LibraryFileKind.MEDIA
            return None
        if path.suffix.lower() in self.media_extensions:
            return LibraryFileKind.MEDIA
        return None

    @staticmethod
    def _matches(patterns: list[Pattern[str]] | None, name: str) -> bool:
        return patterns is not None and any(r.search(name) for r in patterns)
