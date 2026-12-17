from __future__ import annotations

import os
import re
import stat
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import AfterValidator

from ..parsing.file_info import has_subtitle_in_dir
from ..utils.path import path_forms
from ..utils.threads import in_thread

if TYPE_CHECKING:
    from re import Pattern

MEDIA_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".avi",
        ".wmv",
        ".flv",
        ".mov",
        ".ts",
        ".iso",
        ".strm",
    }
)

# 默认 trailer 模板 `{link_dir}/trailers/trailer.mp4` 由父目录名命中; 空串表示不跳过.
DEFAULT_TRAILER_PATTERN = "(?i)trailer"

# 空列表关闭字幕发现. 不纳入 MEDIA_EXTENSIONS (字幕不是正片).
DEFAULT_SUBTITLE_EXTENSIONS: tuple[str, ...] = (".srt", ".ass", ".ssa", ".vtt", ".sub")

# 新建媒体库默认排除 output 目录; 用户可清空输入框关闭该行为.
DEFAULT_EXCLUDED_FOLDER_NAMES: tuple[str, ...] = ("output",)

_SUBTITLE_EXT_RE = re.compile(r"^\.[a-z0-9]+$")

# 固定保留名. 路径任一深度含此目录名则不入库.
TRASH_DIRNAME = ".amane_trash"

POINTER_EXTENSIONS = frozenset({".strm"})
"""路径指针: 在扫描扩展名里 (当正片入口), 但内容是地址而不是视频字节, 大小过滤不按它算."""


def compile_skip_patterns(patterns: Sequence[str | None] | None) -> list[Pattern[str]] | None:
    """逐条编译, 不能用 `|` 拼接: 用户书写的全局旗标 (如 `(?i)ads`) 出现在拼接中间会导致整体编译失败.
    空列表/全是空串返回 None (不跳过). 非法模式跳过该项.
    """
    compiled: list[Pattern[str]] = []
    for p in patterns or []:
        if not p or not p.strip():
            continue
        try:
            compiled.append(re.compile(p))
        except re.error:
            continue
    return compiled or None


def validate_regex_pattern(pattern: str, field: str) -> str:
    """校验用户输入的正则; 空串合法 (关闭)."""
    if pattern.strip():
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid {field}: {exc}") from exc
    return pattern


def validate_trailer_pattern(pattern: str) -> str:
    return validate_regex_pattern(pattern, "trailer_pattern")


def validate_blacklist_pattern(pattern: str) -> str:
    return validate_regex_pattern(pattern, "blacklist_pattern")


def validate_subtitle_extension(value: str) -> str:
    """规范化字幕扩展名: 小写、补前导点. 空串/路径分隔符/非字母数字非法."""
    stripped = value.strip().lower()
    if not stripped:
        raise ValueError("subtitle extension must not be empty")
    if not stripped.startswith("."):
        stripped = f".{stripped}"
    if "/" in stripped or "\\" in stripped or _SUBTITLE_EXT_RE.fullmatch(stripped) is None:
        raise ValueError(f"invalid subtitle extension: {value!r}")
    return stripped


def normalize_subtitle_extensions(values: list[str]) -> list[str]:
    """逐项规范化并去重 (保序). 空列表合法, 表示关闭字幕发现."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        ext = validate_subtitle_extension(raw)
        if ext not in seen:
            seen.add(ext)
            out.append(ext)
    return out


def normalize_excluded_folder_names(values: Sequence[str]) -> list[str]:
    """规范化排除目录名: 半角逗号分隔, 去空白, NFC 归一, 去重.

    只比较文件夹名字符串, 不做正则解析或求值; 中文名、函数名/变量名等按字面量处理.
    """
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        for chunk in str(raw).split(","):
            name = unicodedata.normalize("NFC", chunk.strip())
            if not name:
                continue
            if name in {".", ".."} or "/" in name or "\\" in name:
                raise ValueError(f"invalid excluded folder name: {name!r}")
            key = name.casefold()
            if key not in seen:
                seen.add(key)
                out.append(name)
    return out


class ExcludedFolderKeys(frozenset[str]):
    """已归一化的排除名比较键; 只有它能走免归一化快路径."""


def excluded_folder_keys(names: Sequence[str] | frozenset[str]) -> ExcludedFolderKeys:
    """预计算排除名的比较键, 供高频路径判定复用."""
    if isinstance(names, ExcludedFolderKeys):
        return names
    return ExcludedFolderKeys(unicodedata.normalize("NFC", name).casefold() for name in names)


def has_excluded_folder(
    path: Path,
    names: Sequence[str] | frozenset[str],
    *,
    root: Path | None = None,
    include_self: bool = False,
) -> bool:
    """路径的目录段是否命中排除名.

    `include_self=True` 用于判断目录自身; 文件路径默认只检查其父目录段.
    `root` 用于避免库根自身同名 (例如库路径末尾就是 output) 时误伤整个库.
    只有 `ExcludedFolderKeys` 会走免归一化快路径, 普通 `frozenset` 仍按原始名归一.
    """
    keys = names if isinstance(names, ExcludedFolderKeys) else excluded_folder_keys(names)
    if not keys:
        return False
    parts = path.parts
    if root is not None and len(parts) >= len(root.parts):
        # 同源路径先按原样比较: 这是绝大多数情况, 不该付 normcase 成本.
        root_parts = root.parts
        head = parts[: len(root_parts)]
        if head != root_parts:
            # normcase 补回 Path.relative_to 在 Windows 上的大小写不敏感语义.
            root_parts = tuple(map(os.path.normcase, root_parts))
            head = tuple(map(os.path.normcase, head))
        if head == root_parts:
            parts = parts[len(root_parts) :]
    if not include_self:
        parts = parts[:-1]
    return any(unicodedata.normalize("NFC", part).casefold() in keys for part in parts)


def validate_min_file_size(value: int) -> int:
    """字节阈值; 0 关闭. 负数非法."""
    if value < 0:
        raise ValueError("min_file_size must be >= 0")
    return value


TrailerPattern = Annotated[str, AfterValidator(validate_trailer_pattern)]
BlacklistPattern = Annotated[str, AfterValidator(validate_blacklist_pattern)]
SubtitleExtensions = Annotated[list[str], AfterValidator(normalize_subtitle_extensions)]
ExcludedFolderNames = Annotated[list[str], AfterValidator(normalize_excluded_folder_names)]
MinFileSize = Annotated[int, AfterValidator(validate_min_file_size)]


SIDECAR_IMAGE_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".avif",
        ".bmp",
        ".tif",
        ".tiff",
        ".heic",
        ".jfif",
        ".gif",
        ".tbn",
    }
)
"""图片类附属资源; `orphan.py::COMPANION_EXTENSIONS` 由此派生, 避免两处漂移."""


def is_video_media(path: Path, media_extensions: frozenset[str] | None = None) -> bool:
    extensions = MEDIA_EXTENSIONS if media_extensions is None else media_extensions
    return path.suffix.lower() in extensions


@in_thread
def media_file_size(path: Path, *, entry_stat: os.stat_result | None = None) -> int | None:
    """读取媒体文件的字节数; 路径指针、非普通文件或读取失败均返回 None, 与零字节区分.

    可复用遍历取得的 lstat; 符号链接必须读取目标的大小.
    """
    if path.suffix.lower() in POINTER_EXTENSIONS:
        return None
    if entry_stat is not None and not stat.S_ISLNK(entry_stat.st_mode):
        return entry_stat.st_size if stat.S_ISREG(entry_stat.st_mode) else None
    for candidate in path_forms(path):
        try:
            target_stat = candidate.stat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        return target_stat.st_size if stat.S_ISREG(target_stat.st_mode) else None
    return None


def is_undersized_video(path: Path, min_file_size: int, media_extensions: frozenset[str] | None = None) -> bool:
    """低于阈值的视频文件.

    - min_file_size <= 0 视为关闭.
    - 只对扫描视频扩展名判定; 图片 / nfo / 字幕等后缀一律不算.
    - 只比较可取得的媒体文件大小, 读取失败不参与过滤.
    """
    if min_file_size <= 0 or not is_video_media(path, media_extensions):
        return False
    size = media_file_size.sync(path)
    return size is not None and size < min_file_size


def is_trailer_path(path: Path, matcher: Pattern[str] | None) -> bool:
    """文件名或其父目录名命中预告片正则即视为预告片.

    父目录一层足以覆盖 `trailers/<任意名>.mp4` 这种由 trailer_template 生成的布局;
    不按绝对路径匹配, 避免库外同名目录造成误判.
    """
    if matcher is None:
        return False
    return bool(matcher.search(path.name) or matcher.search(path.parent.name))


def is_skipped_media(path: Path, pattern: str | None) -> bool:
    """只匹配文件名 (含扩展名), 不匹配目录段."""
    compiled = compile_skip_patterns([pattern])
    if compiled is None:
        return False
    return any(r.search(path.name) for r in compiled)


def is_in_trash(path: Path) -> bool:
    """路径任一深度组件为 `.amane_trash` 则视为回收目录内容: 不入库、不触发监控事件."""
    return any(part == TRASH_DIRNAME for part in path.parts)


@in_thread
def has_companion_subtitle(video_path: Path, subtitle_extensions: Sequence[str]) -> bool:
    """视频同目录 (不递归) 是否存在与它关联的字幕文件.

    口径见 `parsing.file_info.has_subtitle_in_dir`: 同目录其它影片的字幕不算命中.
    空扩展名列表关闭发现; 目录读不到 (不存在 / 无权限) 按无字幕处理.
    """
    extensions = {f".{ext.lower().lstrip('.')}" for ext in subtitle_extensions}
    if not extensions:
        return False
    try:
        if video_path.suffix.lower() in extensions:
            return True
        names = [entry.name for entry in os.scandir(video_path.parent) if entry.is_file()]
    except OSError:
        return False
    return has_subtitle_in_dir(video_path, names, extensions)
