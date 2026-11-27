"""清理时的附属资源预演: 用媒体库的模板反推哪些文件是有效的.

规则是「整理后反选」: 对同级每个视频, 按库配置的视频模板算出整理后的落盘名,
再按 NFO / 缩略图 / 海报 / 剧照 / 字幕模板预演它会生成的路径; 同目录里的同类文件
命中任一预演结果才保留, 否则进入清理清单. 勾选「整理时复制」只影响整理时的写盘行为,
不参与这里的有效性判定.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...organize.path_templates import (
    FANART_TEMPLATE_DEFAULT,
    NFO_TEMPLATE_DEFAULT,
    POSTER_TEMPLATE_DEFAULT,
    SUBTITLE_TEMPLATE_DEFAULT,
    THUMB_TEMPLATE_DEFAULT,
    VIDEO_TEMPLATE_DEFAULT,
)
from ...organize.template import PathEngine, TemplateContext
from ...parsing import split_number
from ...parsing.file_info import FileInfo, parse_file_info
from ...utils.path import path_key
from ..rules import DEFAULT_SUBTITLE_EXTENSIONS, SIDECAR_IMAGE_EXTENSIONS

if TYPE_CHECKING:
    from ...db.models import Library

logger = structlog.get_logger()

_UNKNOWN = "未知"


@dataclass(frozen=True, slots=True)
class SidecarTemplateSet:
    """库级模板; 缺省值与 `organize/path_templates.py` 保持一致."""

    video_template: str = VIDEO_TEMPLATE_DEFAULT
    nfo: str = NFO_TEMPLATE_DEFAULT
    thumb: str = THUMB_TEMPLATE_DEFAULT
    poster: str = POSTER_TEMPLATE_DEFAULT
    fanart: str = FANART_TEMPLATE_DEFAULT
    subtitle: str = SUBTITLE_TEMPLATE_DEFAULT
    subtitle_extensions: tuple[str, ...] = DEFAULT_SUBTITLE_EXTENSIONS

    @classmethod
    def from_library(cls, library: Library) -> SidecarTemplateSet:
        return cls(
            video_template=library.video_template,
            nfo=library.nfo_template or NFO_TEMPLATE_DEFAULT,
            thumb=library.thumb_template or THUMB_TEMPLATE_DEFAULT,
            poster=library.poster_template or POSTER_TEMPLATE_DEFAULT,
            fanart=library.fanart_template or FANART_TEMPLATE_DEFAULT,
            subtitle=library.subtitle_template or SUBTITLE_TEMPLATE_DEFAULT,
            subtitle_extensions=tuple(library.subtitle_extensions or DEFAULT_SUBTITLE_EXTENSIONS),
        )

    def expected_paths(self, video: Path, library_root: Path) -> frozenset[Path] | None:
        """预演整理后应落盘的附属文件; None 表示无法预演, 调用方应保守保留.

        目录仍取视频当前所在目录 (保持「同层判定」), 只把 `{video_name}` 换成视频模板
        渲染出的落盘名 — 待整理目录的旧命名才是应该被清掉的那一批.
        """
        try:
            info = parse_file_info(video)
            ctx = TemplateContext.from_mapping(self._variables(video, info))
            landing = _engine(self.video_template).resolve(ctx, library_root, None)
            # dest 可能落在别处; 这里只取名字, 位置继续用当前目录.
            landed_video = video.with_name(landing.name)
            ctx.apply_video(landed_video, library_root)
            ctx.apply_link(None)

            expected: set[Path] = set()
            for name, template in (
                ("nfo", self.nfo),
                ("thumb", self.thumb),
                ("poster", self.poster),
                ("fanart", self.fanart),
            ):
                rendered = _engine(template).resolve(ctx, library_root, None)
                if rendered is None:
                    return None
                if rendered.parent == video.parent:
                    expected.add(rendered)
            for ext in self.subtitle_extensions:
                variables = {**ctx.variables, "ext": ext.lstrip(".").lower(), "raw_srt_name": landed_video.stem}
                rendered = _engine(self.subtitle).resolve(TemplateContext.from_mapping(variables), library_root, None)
                if rendered is None:
                    return None
                if rendered.parent == video.parent:
                    expected.add(rendered)
            return frozenset(expected)
        except Exception as exc:  # 解析 / 模板 / 路径任一步失败都不能让整次扫描失败
            logger.warning("sidecar preview failed", video=str(video), error=str(exc))
            return None

    @staticmethod
    def _variables(video: Path, info: FileInfo) -> dict[str, str]:
        """轻量占位符取值; 不构造 Metadata ORM, 避免大库逐视频的 pydantic/SQLAlchemy 开销."""
        number = info.number or video.stem
        prefix, suffix = split_number(number)
        return {
            "number": number,
            "prefix": prefix,
            "suffix": suffix,
            "title": number,
            "actor": _UNKNOWN,
            "actors": _UNKNOWN,
            "actress": _UNKNOWN,
            "actresses": _UNKNOWN,
            "studio": _UNKNOWN,
            "publisher": _UNKNOWN,
            "series": _UNKNOWN,
            "year": _UNKNOWN,
            "release": _UNKNOWN,
            "ext": video.suffix.lstrip(".").lower(),
            "raw_dir": video.parent.name,
            "raw_name": video.stem,
            "raw_relpath": "",
            "dir": video.parent.name,
            "cd?": str(info.cd) if info.cd is not None else "",
            "sub?": "C" if info.has_subtitle else "",
            "content_type": str(info.content_type),
            "mosaic?": info.mosaic.value if info.mosaic else "",
            "def?": info.definition or "",
            "video_dir": str(video.parent),
            "video_name": video.stem,
            "video_relpath": "",
            "link_dir": str(video.parent),
            "link_name": video.stem,
            "raw_srt_name": video.stem,
            "index": _UNKNOWN,
            "index_padded": _UNKNOWN,
        }

    def matches_expected(self, path: Path, expected: frozenset[Path]) -> bool:
        """路径命中预演结果才有效; 字幕额外允许 `视频名.语言.srt` 形式."""
        expected_keys = {path_key(item) for item in expected}
        if path_key(path) in expected_keys:
            return True
        if path.suffix.lower() not in {ext.lower() for ext in self.subtitle_extensions}:
            return False
        stem = path.stem.casefold()
        return any(
            item.suffix.lower() == path.suffix.lower() and stem.startswith(f"{item.stem.casefold()}.")
            for item in expected
        )

    def is_candidate(self, path: Path) -> bool:
        """只检查 NFO / 图片 / 字幕三类; 预告片、.bif 等仍走原规则."""
        suffix = path.suffix.lower()
        return (
            suffix == ".nfo"
            or suffix in SIDECAR_IMAGE_EXTENSIONS
            or suffix in {ext.lower() for ext in self.subtitle_extensions}
        )


@lru_cache(maxsize=256)
def _engine(template: str) -> PathEngine:
    return PathEngine(template)
