"""清理时的附属资源预演: 用媒体库的模板反推哪些文件是有效的.

规则是「整理后反选」: 对同级每个视频, 按库配置的 NFO / 缩略图 / 海报 / 剧照 / 字幕模板
预演它会生成的路径; 同目录里的同类文件命中任一预演结果才保留, 否则进入清理清单.
勾选「整理时复制」只影响整理时的写盘行为, 不参与这里的有效性判定.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ...organize.path_templates import (
    FANART_TEMPLATE_DEFAULT,
    NFO_TEMPLATE_DEFAULT,
    POSTER_TEMPLATE_DEFAULT,
    SUBTITLE_TEMPLATE_DEFAULT,
    THUMB_TEMPLATE_DEFAULT,
)
from ...organize.template import PathEngine, TemplateContext
from ...parsing.file_info import parse_file_info
from ...utils.path import path_key
from ..rules import DEFAULT_SUBTITLE_EXTENSIONS, SIDECAR_IMAGE_EXTENSIONS

if TYPE_CHECKING:
    from ...db.models import Library


@dataclass(frozen=True, slots=True)
class SidecarTemplateSet:
    """库级附属资源模板; 缺省值与 `organize/path_templates.py` 保持一致."""

    nfo: str = NFO_TEMPLATE_DEFAULT
    thumb: str = THUMB_TEMPLATE_DEFAULT
    poster: str = POSTER_TEMPLATE_DEFAULT
    fanart: str = FANART_TEMPLATE_DEFAULT
    subtitle: str = SUBTITLE_TEMPLATE_DEFAULT
    subtitle_extensions: tuple[str, ...] = DEFAULT_SUBTITLE_EXTENSIONS

    @classmethod
    def from_library(cls, library: Library) -> SidecarTemplateSet:
        return cls(
            nfo=library.nfo_template or NFO_TEMPLATE_DEFAULT,
            thumb=library.thumb_template or THUMB_TEMPLATE_DEFAULT,
            poster=library.poster_template or POSTER_TEMPLATE_DEFAULT,
            fanart=library.fanart_template or FANART_TEMPLATE_DEFAULT,
            subtitle=library.subtitle_template or SUBTITLE_TEMPLATE_DEFAULT,
            subtitle_extensions=tuple(library.subtitle_extensions or DEFAULT_SUBTITLE_EXTENSIONS),
        )

    def expected_paths(self, video: Path, library_root: Path) -> frozenset[Path]:
        """预演这个视频整理到当前目录时会产生的附属文件路径 (只收同目录的)."""
        from ...db.models import Metadata

        info = parse_file_info(video)
        metadata = Metadata(number=info.number or video.stem, title=video.stem, content_type=info.content_type)
        ctx = TemplateContext.from_metadata(
            metadata,
            ext=video.suffix.lstrip(".").lower(),
            source_path=video,
            file_info=info,
            library_root=library_root,
        )
        # 视频就在当前目录: 用实际位置覆盖 {video_*} / {link_*}, 而不是重新跑视频模板.
        ctx.apply_video(video, library_root)
        ctx.apply_link(None)

        expected: set[Path] = set()
        for template in (self.nfo, self.thumb, self.poster, self.fanart):
            rendered = _resolve(template, ctx, library_root)
            if rendered is not None and rendered.parent == video.parent:
                expected.add(rendered)
        for ext in self.subtitle_extensions:
            variables = {**ctx.variables, "ext": ext.lstrip(".").lower(), "raw_srt_name": video.stem}
            rendered = _resolve(self.subtitle, TemplateContext.from_mapping(variables), library_root)
            if rendered is not None and rendered.parent == video.parent:
                expected.add(rendered)
        return frozenset(expected)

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


def _resolve(template: str, ctx: TemplateContext, library_root: Path) -> Path | None:
    # 模板来自库设置, 可能带未填占位符或指向边界外; 清理流程保守跳过, 不因此中断扫描.
    try:
        return PathEngine(template).resolve(ctx, library_root, None)
    except ValueError, OSError:
        return None
