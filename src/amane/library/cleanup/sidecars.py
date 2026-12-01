"""清理时的附属资源预演: 用媒体库的模板反推哪些文件是有效的.

规则是「整理后反选」: 对同级每个视频, 按库配置的视频模板算出整理后的落盘名,
再按 NFO / 缩略图 / 海报 / 剧照 / 字幕模板预演它会生成的路径; 同目录里的同类文件
命中任一预演结果才保留, 否则进入清理清单. 勾选「整理时复制」只影响整理时的写盘行为,
不参与这里的有效性判定.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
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
from ...organize.subtitles import belongs
from ...organize.template import PathEngine, TemplateContext
from ...parsing import split_number
from ...parsing.file_info import FileInfo, parse_file_info
from ...utils.path import path_key
from ..rules import (
    DEFAULT_SUBTITLE_EXTENSIONS,
    SIDECAR_IMAGE_EXTENSIONS,
    compile_skip_patterns,
    is_in_trash,
    is_trailer_path,
    is_undersized_video,
)

if TYPE_CHECKING:
    from re import Pattern

    from ...db.models import Library
    from ..scan import LibraryScan
    from .orphan import OrphanScan

logger = structlog.get_logger()

_UNKNOWN = "未知"

# 视频模板的文件名段引用这些变量时, 清理阶段没有刮削元数据, 预演结果不可信.
_UNSTABLE_VIDEO_NAME_PLACEHOLDERS = frozenset(
    {
        "title",
        "actor",
        "actors",
        "actress",
        "actresses",
        "studio",
        "publisher",
        "series",
        "year",
        "release",
        "raw_relpath",
        "video_dir",
        "video_name",
        "video_relpath",
        "link_dir",
        "link_name",
        "raw_srt_name",
        "index",
        "index_padded",
        "mosaic?",
    }
)
# 附属资源模板里这些变量在清理阶段拿不到刮削结果; 目录段也要查, 否则渲染到别的目录时
# 期望项会被 parent 检查整个丢掉, 同层的有效文件反而被判成孤立.
_UNSTABLE_SIDECAR_PLACEHOLDERS = frozenset(
    {
        "title",
        "actor",
        "actors",
        "actress",
        "actresses",
        "studio",
        "publisher",
        "series",
        "year",
        "release",
        "index",
        "index_padded",
    }
)
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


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

    def expected_paths(
        self,
        video: Path,
        library_root: Path,
        *,
        has_external_subtitle: bool = False,
        subtitle_sources: Sequence[tuple[Path, FileInfo]] = (),
        video_info: FileInfo | None = None,
    ) -> frozenset[Path] | None:
        """预演整理后应落盘的附属文件; None 表示无法预演, 调用方应保守保留.

        目录仍取视频当前所在目录 (保持「同层判定」), 只把 `{video_name}` 换成视频模板
        渲染出的落盘名 — 待整理目录的旧命名才是应该被清掉的那一批. 字幕模板使用
        `{raw_srt_name}` 时, 用同目录真实字幕源 stem 预演, 不拿落盘视频名冒充源名.
        """
        unstable = _unstable_video_name_placeholder(self.video_template)
        if unstable is not None:
            _warn_unstable_once(self.video_template, unstable, "video")
            return None
        for template in (self.nfo, self.thumb, self.poster, self.fanart, self.subtitle):
            unstable = _unstable_sidecar_placeholder(template)
            if unstable is not None:
                _warn_unstable_once(template, unstable, "sidecar")
                return None
        try:
            # 整理侧从库记录拿 `has_external_subtitle`; 清理阶段用同目录是否有字幕等价推导.
            info = (
                video_info
                if video_info is not None
                else parse_file_info(video, has_external_subtitle=has_external_subtitle)
            )
            ctx = TemplateContext.from_mapping(self._variables(video, library_root, info))
            landing = _engine(self.video_template).resolve(ctx, library_root, None)
            # 整理侧对空模板同样报错: 渲染成库根时 landing.name 是目录名, 不能拿它当视频名.
            if path_key(landing) == path_key(library_root):
                return None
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
            # {video_name} 模板只渲染一次; {raw_srt_name} 模板才按真实字幕源 stem 逐个渲染.
            # 字幕源已由调用方按番号建索引并用 belongs 精筛, 这里只取属于本视频的候选.
            needs_src = "{raw_srt_name}" in self.subtitle
            stems = [landed_video.stem]
            if needs_src:
                stems.extend(source.stem for source, sub_info in subtitle_sources if belongs(info, sub_info))
            subtitle_stems = dict.fromkeys(stems)
            for ext in self.subtitle_extensions:
                for stem in subtitle_stems:
                    variables = {**ctx.variables, "ext": ext.lstrip(".").lower(), "raw_srt_name": stem}
                    rendered = _engine(self.subtitle).resolve(
                        TemplateContext.from_mapping(variables), library_root, None
                    )
                    if rendered is None:
                        return None
                    if rendered.parent == video.parent:
                        expected.add(rendered)
            return frozenset(expected)
        except Exception as exc:  # 解析 / 模板 / 路径任一步失败都不能让整次扫描失败
            logger.warning("sidecar preview failed", video=str(video), error=str(exc))
            return None

    @staticmethod
    def _variables(video: Path, library_root: Path, info: FileInfo) -> dict[str, str]:
        """轻量占位符取值; 不构造 Metadata ORM, 避免大库逐视频的 pydantic/SQLAlchemy 开销."""
        number = info.number or video.stem
        prefix, suffix = split_number(number)
        try:
            raw_relpath = video.relative_to(library_root).as_posix()
        except ValueError:
            raw_relpath = ""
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
            "raw_relpath": raw_relpath,
            "dir": video.parent.name,
            "cd?": str(info.cd) if info.cd is not None else "",
            "sub?": "C" if info.has_subtitle else "",
            "content_type": str(info.content_type),
            "mosaic?": info.mosaic.value if info.mosaic else "",
            "def?": info.definition or "",
            # video_name / link_* 在整理侧渲染视频模板时还是「未知」, apply_video 之后才注入;
            # 这里给磁盘值只为让目录段模板可用, 文件名段若引用它们会被判为不可预演.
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


@dataclass(frozen=True, slots=True)
class SidecarPreviewFilter:
    """扫描与删除前复验共用的「哪些视频参与附属资源预演」口径."""

    media_extensions: frozenset[str]
    patterns: tuple[str, ...] = ()
    min_file_size: int = 0
    blacklist_patterns: tuple[str, ...] = ()
    trailer_pattern: str | None = None
    _blacklist: tuple[Pattern, ...] = field(init=False, repr=False)
    _trailer: Pattern | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_blacklist", tuple(compile_skip_patterns(list(self.blacklist_patterns)) or ()))
        compiled = compile_skip_patterns([self.trailer_pattern]) if self.trailer_pattern else None
        object.__setattr__(self, "_trailer", compiled[0] if compiled else None)

    @classmethod
    def from_scan(cls, scan: LibraryScan) -> SidecarPreviewFilter:
        return cls(
            media_extensions=scan.media_extensions,
            patterns=tuple(scan.patterns or ()),
            min_file_size=scan.min_file_size,
            blacklist_patterns=tuple(scan.blacklist_patterns or ()),
            trailer_pattern=scan.trailer_pattern,
        )

    @classmethod
    def from_orphan(cls, orphan_scan: OrphanScan) -> SidecarPreviewFilter:
        return cls(
            media_extensions=orphan_scan.media_extensions,
            patterns=tuple(orphan_scan.patterns),
            min_file_size=orphan_scan.min_file_size,
            blacklist_patterns=tuple(orphan_scan.blacklist_patterns),
            trailer_pattern=orphan_scan.trailer_pattern,
        )

    def accepts(self, path: Path) -> bool:
        """与 `LibraryScan.classify` 同口径: 无效文件、预告片都不参与预演."""
        if is_in_trash(path):
            return False
        if any(pattern.search(path.name) for pattern in self._blacklist):
            return False
        if is_trailer_path(path, self._trailer):
            return False
        if is_undersized_video(path, self.min_file_size, self.media_extensions):
            return False
        if self.patterns:
            return any(path.match(pattern) for pattern in self.patterns)
        return path.suffix.lower() in self.media_extensions


@lru_cache(maxsize=256)
def _unstable_video_name_placeholder(template: str) -> str | None:
    """只看模板最后一段; 目录段里的元数据变量不影响落盘文件名."""
    filename = template.replace("\\", "/").rsplit("/", 1)[-1]
    for body in _PLACEHOLDER_RE.findall(filename):
        name = body.partition("|")[0].partition(":")[0].strip()
        if name in _UNSTABLE_VIDEO_NAME_PLACEHOLDERS:
            return name
    return None


def _unstable_sidecar_placeholder(template: str) -> str | None:
    """整条模板都要检查: 目录段引用刮削变量同样会让期望路径落在别的目录."""
    for body in _PLACEHOLDER_RE.findall(template):
        name = body.partition("|")[0].partition(":")[0].strip()
        if name in _UNSTABLE_SIDECAR_PLACEHOLDERS:
            return name
    return None


@lru_cache(maxsize=256)
def _warn_unstable_once(template: str, placeholder: str, kind: str = "video") -> None:
    """模板配置问题只告警一次, 不按视频刷屏."""
    logger.warning(
        "sidecar preview skipped unstable template",
        kind=kind,
        template=template,
        placeholder=placeholder,
    )


@lru_cache(maxsize=256)
def _engine(template: str) -> PathEngine:
    return PathEngine(template)
