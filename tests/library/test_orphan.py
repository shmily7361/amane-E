"""残留目录判定: 子树只含附属文件与可随目录删除的垃圾项的目录进清理清单, 其余一律不判定.

判定同时覆盖三个方向 (祖先的直接子项、自身、子树), 因此用例按方向分组, 并单独覆盖
登记形态 (嵌套候选、内部条目保留、库根与扫描范围目录的退化) 与冷却期边界.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from amane.db.models import Library
from amane.library import (
    DEFAULT_SUBTITLE_EXTENSIONS,
    ORPHAN_COOLDOWN_SECONDS,
    TRASH_DIRNAME,
    CleanupInventory,
    InventoryEntryKind,
    InventoryReason,
    LibraryScan,
    OrphanScan,
    SidecarTemplateSet,
    build_inventory_tree,
    find_inventory_node,
    scan_inventory,
)
from amane.library.cleanup import inventory as inventory_module
from amane.library.cleanup import sidecars as sidecars_module
from amane.organize.path_templates import (
    NFO_TEMPLATE_DEFAULT,
    SUBTITLE_TEMPLATE_DEFAULT,
)
from tests.helpers import make_junction

# 判定用的固定时刻; 夹具文件的 mtime 统一设成它, 冷却期因此不影响默认用例.
_NOW = 1_800_000_000.0


def _orphan_scan(
    lib: Path,
    *,
    scope: Path | None = None,
    subtitles: list[str] | None = None,
    patterns: list[str] | None = None,
    allow_metadata_trailer_only: bool = False,
    min_file_size: int = 0,
    blacklist: list[str] | None = None,
    root_media_protects_subdirs: bool = True,
    templates: SidecarTemplateSet | None = None,
) -> OrphanScan:
    return OrphanScan.from_library(
        library_root=lib,
        scope_dir=scope or lib,
        subtitle_extensions=subtitles if subtitles is not None else [".srt", ".ass", ".ssa", ".vtt", ".sub"],
        trailer_pattern="(?i)trailer",
        patterns=patterns or [],
        media_extensions=None,
        allow_metadata_trailer_only=allow_metadata_trailer_only,
        min_file_size=min_file_size,
        blacklist_patterns=blacklist or [],
        root_media_protects_subdirs=root_media_protects_subdirs,
        sidecar_templates=templates
        or SidecarTemplateSet(subtitle_extensions=tuple(subtitles or DEFAULT_SUBTITLE_EXTENSIONS)),
    )


def _touch(path: Path, *, mtime: float = _NOW - 7200, size: int = 4) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


def _scan(
    lib: Path,
    *,
    scope: Path | None = None,
    subtitles: list[str] | None = None,
    patterns: list[str] | None = None,
    recursive: bool = True,
    limit: int = 20000,
    blacklist: list[str] | None = None,
    orphan: bool = True,
    allow_metadata_trailer_only: bool = False,
    min_file_size: int = 0,
    root_media_protects_subdirs: bool = True,
    templates: SidecarTemplateSet | None = None,
    now: float = _NOW,
) -> CleanupInventory:
    scope_dir = scope or lib
    return scan_inventory.sync(
        scope_dir,
        library_id=1,
        library_root=lib,
        recursive=recursive,
        patterns=patterns or [],
        scan=LibraryScan(
            blacklist_patterns=blacklist,
            trailer_pattern="(?i)trailer",
            patterns=patterns,
            min_file_size=min_file_size,
            subtitle_extensions=subtitles if subtitles is not None else DEFAULT_SUBTITLE_EXTENSIONS,
        ),
        subtitle_extensions=subtitles if subtitles is not None else DEFAULT_SUBTITLE_EXTENSIONS,
        limit=limit,
        orphan_scan=_orphan_scan(
            lib,
            scope=scope,
            subtitles=subtitles,
            patterns=patterns,
            allow_metadata_trailer_only=allow_metadata_trailer_only,
            min_file_size=min_file_size,
            blacklist=blacklist,
            root_media_protects_subdirs=root_media_protects_subdirs,
            templates=templates,
        )
        if orphan
        else None,
        now=now,
    )


def _touch_at(path: Path, *, mtime: float) -> Path:
    """写入并把文件与其父目录的 mtime 定到给定时刻.

    目录自身的 mtime 也必须定: 否则夹具目录带着真实时间, 冷却期用例无从构造边界.
    """
    _touch(path, mtime=mtime)
    os.utime(path.parent, (mtime, mtime))
    return path


def _reasons(inventory: CleanupInventory, lib: Path) -> dict[str, InventoryReason]:
    """执行集合里的条目 (容器条目也在内, 它承载徽章与整目录汇总)."""
    return {entry.path.relative_to(lib).as_posix(): entry.reason for entry in inventory.entries}


def _sizes(inventory: CleanupInventory, lib: Path) -> dict[str, int | None]:
    return {entry.path.relative_to(lib).as_posix(): entry.size for entry in inventory.entries}


class TestOrphanVerdict:
    def test_companion_only_dir_is_registered(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-039.nfo")
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "NSFS-039.zh.srt")

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {
            "old": InventoryReason.ORPHAN,
            "old/NSFS-039.nfo": InventoryReason.ORPHAN,
            "old/NSFS-039.zh.srt": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
        }
        assert _sizes(inventory, lib)["old"] == 12

    def test_companion_files_under_subdir(self, tmp_path: Path) -> None:
        """容器是最外层的候选, 子目录里的附属文件上浮成它的条目."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "images" / "poster.jpg")
        _touch(lib / "old" / "NSFS-039.nfo")

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/NSFS-039.nfo": InventoryReason.ORPHAN,
            "old/images/poster.jpg": InventoryReason.ORPHAN,
        }

    def test_media_in_subdir_blocks_parent(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-039.nfo")
        _touch(lib / "old" / "CD2" / "NSFS-039-CD2.mp4")

        assert _reasons(_scan(lib), lib) == {}

    def test_media_in_same_dir_blocks(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-039.nfo")
        _touch(lib / "old" / "NSFS-039.mp4")

        assert _reasons(_scan(lib), lib) == {}

    def test_sibling_media_does_not_block_by_enumeration_order(self, tmp_path: Path) -> None:
        """兄弟目录之间不是祖先关系.

        「祖先直接子项含媒体」必须在同一层里一次算完: 边下钻边更新会让排在媒体之后的兄弟
        被当成「祖先含媒体」, 判定结果因此取决于目录枚举顺序.
        """
        lib = tmp_path / "lib"
        _touch(lib / "a_media" / "NSFS-001.mp4")
        _touch(lib / "z_orphan" / "NSFS-039.nfo")

        assert _reasons(_scan(lib), lib) == {
            "z_orphan": InventoryReason.ORPHAN,
            "z_orphan/NSFS-039.nfo": InventoryReason.ORPHAN,
        }

    def test_media_in_ancestor_blocks_subdir(self, tmp_path: Path) -> None:
        """extrafanart 这类附属子目录由直接父目录里的正片保护."""
        lib = tmp_path / "lib"
        _touch(lib / "work" / "NSFS-039.mp4")
        _touch(lib / "work" / "extrafanart" / "1.jpg")

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.total == 0

    def test_sibling_dir_still_registered_when_ancestor_has_media(self, tmp_path: Path) -> None:
        """祖先有媒体只否决它的后代, 不否决祖先的兄弟."""
        lib = tmp_path / "lib"
        _touch(lib / "work" / "NSFS-039.mp4")
        _touch(lib / "old" / "NSFS-039.nfo")

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/NSFS-039.nfo": InventoryReason.ORPHAN,
        }

    def test_root_companion_of_live_media_is_not_registered(self, tmp_path: Path) -> None:
        """库根的直接子项里有正片时, 根层的 NFO 是它的附属文件."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-001.mp4")
        _touch(lib / "NSFS-001.nfo")

        assert _reasons(_scan(lib), lib) == {}

    def test_root_media_blocks_subdirs(self, tmp_path: Path) -> None:
        """库根直接子项里有媒体时, 子目录一律不判定 (平铺库不会误删)."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-001.mp4")
        _touch(lib / "old" / "NSFS-039.nfo")

        assert _reasons(_scan(lib), lib) == {}

    def test_root_media_does_not_protect_subdirs_when_disabled(self, tmp_path: Path) -> None:
        """关闭边界开关后, 根目录平铺视频与子目录相互独立."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-001.mp4")
        _touch(lib / "old" / "NSFS-039.nfo")

        assert _reasons(_scan(lib, root_media_protects_subdirs=False), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/NSFS-039.nfo": InventoryReason.ORPHAN,
        }

    def test_deeper_parent_media_still_protects_its_subdirs(self, tmp_path: Path) -> None:
        """只放开库根这一层; 子目录里的正片仍保护自己的 extrafanart."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-001.mp4")
        _touch(lib / "movie" / "NSFS-039.mp4")
        _touch(lib / "movie" / "extrafanart" / "1.jpg")

        assert _reasons(_scan(lib, root_media_protects_subdirs=False), lib) == {}

    def test_trailer_only_directory_is_orphan_by_default(self, tmp_path: Path) -> None:
        """默认不允许元数据/预告片独立存在: 只含预告片的目录按残留目录清理."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "trailer.mp4")

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/trailer.mp4": InventoryReason.ORPHAN,
        }

    def test_trailer_counts_as_media_when_allowed(self, tmp_path: Path) -> None:
        """显式允许后保留原行为: 单独的预告片继续保护目录."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "trailer.mp4")

        assert _reasons(_scan(lib, allow_metadata_trailer_only=True), lib) == {}

    def test_trailer_with_other_companions_is_orphan(self, tmp_path: Path) -> None:
        """旧视频搬走后留下的预告片与 NFO/海报同属残留, 不应再把目录判成有媒体."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "trailer.mp4")
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "NSFS-039.nfo")

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/trailer.mp4": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
            "old/NSFS-039.nfo": InventoryReason.ORPHAN,
        }

    @pytest.mark.parametrize(
        ("files", "default_orphan", "allowed_orphan"),
        [
            (("trailer.mp4",), True, False),
            (("trailer.mp4", "poster.jpg", "movie.nfo"), True, False),
            (("trailer.mp4", "extrafanart/1.jpg"), True, False),
            (("trailers/ABC-123.mp4",), True, False),
            (("poster.jpg",), True, True),
            (("NSFS-039.mp4", "trailer.mp4"), False, False),
        ],
        ids=["trailer", "trailer+companions", "trailer+nested-companion", "trailers-dir", "poster", "video+trailer"],
    )
    def test_trailer_switch_matrix(
        self, tmp_path: Path, files: tuple[str, ...], default_orphan: bool, allowed_orphan: bool
    ) -> None:
        """勾选语义只看有无预告片, 不再依赖同层是否还有其它附属文件."""
        lib = tmp_path / "lib"
        for rel in files:
            _touch(lib / "old" / rel, size=2048)

        default = _reasons(_scan(lib), lib)
        allowed = _reasons(_scan(lib, allow_metadata_trailer_only=True), lib)

        def has_orphan(reasons: dict[str, InventoryReason]) -> bool:
            return any(
                path == "old" or path.startswith("old/")
                for path, reason in reasons.items()
                if reason is InventoryReason.ORPHAN
            )

        assert has_orphan(default) is default_orphan
        assert has_orphan(allowed) is allowed_orphan

    @pytest.mark.parametrize(
        ("files", "allow", "min_file_size", "blacklist", "orphan", "file_reason"),
        [
            (("trailer.mp4", "sample.mp4"), False, 1024, None, True, InventoryReason.UNDERSIZED),
            (("sample.mp4",), False, 1024, None, True, InventoryReason.UNDERSIZED),
            (("sample.mp4",), True, 1024, None, True, InventoryReason.UNDERSIZED),
            (("video.mp4",), False, 1024, None, False, None),
            (("sample.mp4",), False, 1024, ["sample"], False, InventoryReason.BLACKLIST),
            (("sample.mp4",), False, 0, None, False, None),
        ],
        ids=["trailer+small", "small-only", "small-only-allowed", "valid", "blacklisted", "size-off"],
    )
    def test_min_file_size_participates_in_orphan_verdict(
        self,
        tmp_path: Path,
        files: tuple[str, ...],
        allow: bool,
        min_file_size: int,
        blacklist: list[str] | None,
        orphan: bool,
        file_reason: InventoryReason | None,
    ) -> None:
        lib = tmp_path / "lib"
        for name in files:
            _touch(lib / "old" / name, size=2048 if name == "video.mp4" else 64)

        reasons = _reasons(
            _scan(
                lib,
                allow_metadata_trailer_only=allow,
                min_file_size=min_file_size,
                blacklist=blacklist,
            ),
            lib,
        )

        assert ("old" in reasons) is orphan
        if file_reason is None:
            assert "old/sample.mp4" not in reasons and "old/video.mp4" not in reasons
        else:
            assert reasons["old/sample.mp4"] is file_reason

    def test_blacklisted_video_blocks_orphan_and_stays_an_entry(self, tmp_path: Path) -> None:
        """命中黑名单的视频同样是库内的一份内容: 目录不成残留, 它自己仍是黑名单条目."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "sample.mp4")
        _touch(lib / "old" / "poster.jpg")

        inventory = _scan(lib, blacklist=["sample"])

        assert _reasons(inventory, lib) == {"old/sample.mp4": InventoryReason.BLACKLIST}

    def test_video_extension_in_subtitle_whitelist_still_media(self, tmp_path: Path) -> None:
        """用户可以把 .mp4 写进 subtitle_extensions; 扩展名检查必须先于白名单."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-039.mp4")

        inventory = _scan(lib, subtitles=[".mp4"])

        assert _reasons(inventory, lib) == {}

    def test_patterns_library_media_via_pattern(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-039.weird")
        _touch(lib / "old" / "NSFS-039-poster.jpg")

        assert _reasons(_scan(lib, patterns=["**/*.weird"]), lib) == {}

    def test_recursive_false_registers_nothing(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "sub" / "NSFS-039.mp4")

        assert _reasons(_scan(lib, recursive=False), lib) == {}

    def test_orphan_scan_absent_keeps_old_behaviour(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")

        assert _reasons(_scan(lib, orphan=False), lib) == {}


_NAMED_SIDECARS = SidecarTemplateSet(
    nfo=NFO_TEMPLATE_DEFAULT,
    thumb="{link_dir}/{video_name}-thumb.jpg",
    poster="{link_dir}/{video_name}-poster.jpg",
    fanart="{link_dir}/{video_name}-fanart.jpg",
    subtitle=SUBTITLE_TEMPLATE_DEFAULT,
)


class TestOrphanSidecars:
    def test_from_library_reads_templates(self, tmp_path: Path) -> None:
        library = Library(
            name="x",
            path=str(tmp_path / "lib"),
            poster_template="{link_dir}/{video_name}-poster.jpg",
            subtitle_extensions=[".srt"],
        )

        templates = SidecarTemplateSet.from_library(library)

        assert templates.poster == "{link_dir}/{video_name}-poster.jpg"
        assert templates.nfo == NFO_TEMPLATE_DEFAULT
        assert templates.subtitle_extensions == (".srt",)

    def test_sidecar_template_with_scrape_placeholder_keeps_all(self, tmp_path: Path) -> None:
        """附件模板引用刮削元数据时不可预演, 整层保守保留."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "某部作品.nfo", size=2048)
        _touch(lib / "old" / "2023-thumb.jpg", size=2048)
        templates = SidecarTemplateSet(
            nfo="{link_dir}/{title}.nfo",
            thumb="{link_dir}/{year}-thumb.jpg",
        )

        assert _reasons(_scan(lib, templates=templates), lib) == {}

    def test_raw_srt_name_template_ignores_unrelated_subtitle(self, tmp_path: Path) -> None:
        """存量字幕模板只认属于本视频的字幕源, 无关番号字幕仍应清理."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "ABC-123.srt", size=2048)
        _touch(lib / "old" / "DEF-999.srt", size=2048)
        templates = SidecarTemplateSet(subtitle="{link_dir}/{raw_srt_name}.{ext}")

        reasons = _reasons(_scan(lib, templates=templates), lib)

        assert reasons == {"old/DEF-999.srt": InventoryReason.ORPHAN_COMPANION}

    def test_raw_srt_name_template_uses_actual_subtitle_source(self, tmp_path: Path) -> None:
        """存量库的 {raw_srt_name} 字幕模板按字幕源名判定, 不能拿落盘视频名冒充."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123-C.mp4", size=2048)
        _touch(lib / "old" / "ABC-123.srt", size=2048)
        _touch(lib / "old" / "ABC-123-C.nfo", size=2048)
        templates = SidecarTemplateSet(subtitle="{link_dir}/{raw_srt_name}.{ext}")

        assert _reasons(_scan(lib, templates=templates), lib) == {}

    def test_disabled_subtitle_discovery_does_not_drive_sub_flag(self, tmp_path: Path) -> None:
        """库关闭字幕发现时, 磁盘上的字幕不能把 sub? 推成 C."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "ABC-123.srt", size=2048)
        _touch(lib / "old" / "ABC-123.nfo", size=2048)

        assert _reasons(_scan(lib, subtitles=[]), lib) == {}

    def test_external_subtitle_feeds_sub_flag(self, tmp_path: Path) -> None:
        """同目录有字幕时, 预演应按整理后的 -C 视频名判定."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "ABC-123.srt", size=2048)
        _touch(lib / "old" / "ABC-123.nfo", size=2048)
        _touch(lib / "old" / "ABC-123-C.nfo", size=2048)

        reasons = _reasons(_scan(lib), lib)

        assert reasons["old/ABC-123.nfo"] is InventoryReason.ORPHAN_COMPANION
        assert reasons["old/ABC-123.srt"] is InventoryReason.ORPHAN_COMPANION
        assert "old/ABC-123-C.nfo" not in reasons

    @pytest.mark.parametrize(
        "video_template",
        ["{number}/{title}.mp4", "{number}/{number}-{year}.mp4", ""],
    )
    def test_unusable_video_template_keeps_all_sidecars(self, tmp_path: Path, video_template: str) -> None:
        """元数据类文件名占位符与空模板都无法预演, 必须保守保留."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "ABC-123.nfo", size=2048)
        _touch(lib / "old" / "poster.jpg", size=2048)
        templates = SidecarTemplateSet(video_template=video_template)

        assert _reasons(_scan(lib, templates=templates), lib) == {}

    def test_template_failure_keeps_all_sidecars(self, tmp_path: Path, monkeypatch) -> None:
        """P0 回归: 预演不可信时保守保留, 不能把整目录附属文件判成孤立."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        for name in ("ABC-123.nfo", "poster.jpg", "ABC-123.srt"):
            _touch(lib / "old" / name, size=2048)

        def _fail(self, video: Path, library_root: Path, **kwargs: Any) -> frozenset[Path] | None:
            return None

        monkeypatch.setattr(SidecarTemplateSet, "expected_paths", _fail)

        assert _reasons(_scan(lib), lib) == {}

    def test_parse_failure_does_not_abort_scan(self, tmp_path: Path, monkeypatch) -> None:
        """P1 回归: 解析异常只让本次预演不可信, 扫描照常完成."""
        lib = tmp_path / "lib"
        from amane.library.cleanup import inventory as inventory_module

        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "ABC-123.nfo", size=2048)
        _touch(lib / "old" / "poster.jpg", size=2048)

        def _broken(video: Path, **kwargs: Any) -> object:
            raise RuntimeError("simulated parse failure")

        monkeypatch.setattr(sidecars_module, "parse_file_info", _broken)
        monkeypatch.setattr(inventory_module, "parse_file_info", _broken)

        assert _reasons(_scan(lib), lib) == {}

    def test_no_candidate_skips_preview(self, tmp_path: Path, monkeypatch) -> None:
        """P1 回归: 没有附属文件的目录不调用预演."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        calls: list[Path] = []
        original = SidecarTemplateSet.expected_paths

        def _count(self, video: Path, library_root: Path, **kwargs: Any) -> frozenset[Path] | None:
            calls.append(video)
            return original(self, video, library_root, **kwargs)

        monkeypatch.setattr(SidecarTemplateSet, "expected_paths", _count)

        assert _reasons(_scan(lib), lib) == {}
        assert calls == []

    def test_preview_uses_landing_name_not_disk_name(self, tmp_path: Path) -> None:
        """P1 回归: 待整理目录里旧命名进清单, 整理后会生成的名字保留."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-001.cd1.mp4", size=2048)
        _touch(lib / "old" / "NSFS-001 cd1.nfo", size=2048)
        _touch(lib / "old" / "NSFS-001-CD1.nfo", size=2048)

        reasons = _reasons(_scan(lib), lib)

        assert reasons["old/NSFS-001 cd1.nfo"] is InventoryReason.ORPHAN_COMPANION
        assert "old/NSFS-001-CD1.nfo" not in reasons

    def test_sidecars_without_video_are_listed(self, tmp_path: Path) -> None:
        """示例 1: 视频已移走, 仍按残留目录登记, 不重复单列."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.nfo")
        _touch(lib / "old" / "poster.jpg")
        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {
            "old": InventoryReason.ORPHAN,
            "old/ABC-123.nfo": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
        }
        assert len(inventory.entries) == 3

    def test_old_numbering_is_orphaned_after_rename(self, tmp_path: Path) -> None:
        """示例 2: 按模板预演 ABC-123-C, 旧一套 ABC-123 附属文件全部待清理."""
        lib = tmp_path / "lib"
        old = ("ABC-123.nfo", "ABC-123-poster.jpg", "ABC-123-fanart.jpg", "ABC-123-thumb.jpg", "ABC-123.srt")
        for name in old:
            _touch(lib / "old" / name, size=2048)
        kept = (
            "ABC-123-C.mp4",
            "ABC-123-C.nfo",
            "ABC-123-C-poster.jpg",
            "ABC-123-C-fanart.jpg",
            "ABC-123-C-thumb.jpg",
            "ABC-123-C.srt",
        )
        for name in kept:
            _touch(lib / "old" / name, size=2048)

        reasons = _reasons(_scan(lib, templates=_NAMED_SIDECARS), lib)

        assert all(reasons.get(f"old/{name}") is InventoryReason.ORPHAN_COMPANION for name in old)
        assert "old" not in reasons
        assert all(f"old/{name}" not in reasons for name in kept)

    def test_unmatched_numbering_variant_is_orphaned(self, tmp_path: Path) -> None:
        """示例 3: 正片在旁边但整套 censored 附属文件没有对应视频."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.MP4", size=2048)
        kept = ("ABC-123.nfo", "ABC-123-fanart.jpg")
        for name in kept:
            _touch(lib / "old" / name, size=2048)
        unmatched = (
            "ABC-123-censored.nfo",
            "ABC-123-censored-poster.jpg",
            "ABC-123-censored-fanart.jpg",
            "ABC-123-censored-thumb.jpg",
        )
        for name in unmatched:
            _touch(lib / "old" / name, size=2048)

        reasons = _reasons(_scan(lib, templates=_NAMED_SIDECARS), lib)

        assert all(reasons.get(f"old/{name}") is InventoryReason.ORPHAN_COMPANION for name in unmatched)
        assert all(f"old/{name}" not in reasons for name in kept)
        assert "old" not in reasons

    def test_default_templates_decide_generic_names(self, tmp_path: Path) -> None:
        """默认模板跟随落盘视频名; 通用 `poster.jpg` 反而不匹配."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        valid = (
            "ABC-123.nfo",
            "ABC-123-thumb.jpg",
            "ABC-123-poster.jpg",
            "ABC-123-fanart.jpg",
        )
        for name in valid:
            _touch(lib / "old" / name, size=2048)
        _touch(lib / "old" / "poster.jpg", size=2048)

        reasons = _reasons(_scan(lib), lib)

        assert all(f"old/{name}" not in reasons for name in valid)
        assert reasons["old/poster.jpg"] is InventoryReason.ORPHAN_COMPANION

    def test_validity_ignores_copy_flags(self, tmp_path: Path) -> None:
        """有效性只看模板; 自定义模板下通用名无效, 带 video_name 的名有效."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "ABC-123-poster.jpg", size=2048)
        _touch(lib / "old" / "poster.jpg", size=2048)

        reasons = _reasons(_scan(lib, templates=_NAMED_SIDECARS), lib)

        assert "old/ABC-123-poster.jpg" not in reasons
        assert reasons["old/poster.jpg"] is InventoryReason.ORPHAN_COMPANION

    def test_trailer_and_extrafanart_rules_are_unchanged(self, tmp_path: Path) -> None:
        """trailer 与 extrafanart 子目录不进入孤立附属文件规则."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ABC-123.mp4", size=2048)
        _touch(lib / "old" / "trailer.mp4", size=2048)
        _touch(lib / "old" / "extrafanart" / "1.jpg", size=2048)

        assert _reasons(_scan(lib), lib) == {}


class TestCompanionWhitelist:
    @pytest.mark.parametrize(
        "name",
        [
            "NSFS-039.nfo",
            "POSTER.JPG",
            "cover.avif",
            "cover.HEIC",
            "NSFS-039.idx",
            "NSFS-039.ass",
            "thumb.tbn",
            "NSFS-039.bif",
        ],
    )
    def test_whitelisted_names(self, tmp_path: Path, name: str) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / name)

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            f"old/{name}": InventoryReason.ORPHAN,
        }

    def test_empty_subtitle_extensions_falls_back_to_defaults(self, tmp_path: Path) -> None:
        """清空字幕扩展名表示关闭字幕发现, 不代表 .srt 不再是附属文件."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "NSFS-039.srt")

        assert _reasons(_scan(lib, subtitles=[]), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/NSFS-039.srt": InventoryReason.ORPHAN,
        }

    def test_extensionless_file_blocks(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "README")

        assert _reasons(_scan(lib), lib) == {}


class TestJunk:
    @pytest.mark.parametrize("name", [".DS_Store", "Thumbs.db", "desktop.ini", "notes.tmp", "._README", "._.DS_Store"])
    def test_deletable_junk_is_listed_as_noise(self, tmp_path: Path, name: str) -> None:
        """垃圾文件同样会被删除, 因此也登记为条目; 标记为 noise 供面板默认折叠."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / name)
        _touch(lib / "old" / "poster.jpg")

        inventory = _scan(lib)
        node = find_inventory_node(build_inventory_tree(inventory), lib / "old")

        assert _sizes(inventory, lib)["old"] == 4
        assert node is not None
        assert [(child.name, child.noise) for child in node.children] == [(name, True), ("poster.jpg", False)]

    def test_apple_double_video_sidecar_is_junk_not_media(self, tmp_path: Path) -> None:
        """._x.mp4 是 macOS 伴生文件; 垃圾项判定必须先于媒体判据."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "._NSFS-039.mp4")
        _touch(lib / "old" / "poster.jpg")

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/._NSFS-039.mp4": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
        }

    @pytest.mark.parametrize("name", ["library.db", "settings.ini", "notes.tmp.bak"])
    def test_lookalike_names_are_not_junk(self, tmp_path: Path, name: str) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / name)

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.unexplained == 1

    @pytest.mark.parametrize(
        "name", ["#recycle", ".stversions", ".stfolder", "@eaDir", ".AppleDouble", "#Recycle", "@EADIR"]
    )
    def test_veto_dirs_are_left_alone(self, tmp_path: Path, name: str) -> None:
        """有不可删除子项的目录与正常媒体目录同样不处理: 不登记, 也不计数; 匹配大小写不敏感."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / name / "inner.bin")
        _touch(lib / "old" / "poster.jpg")

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.total == 0

    @pytest.mark.parametrize("name", ["NSFS-039.part", "x.crdownload"])
    def test_veto_files_are_left_alone(self, tmp_path: Path, name: str) -> None:
        """暂停中的下载进度删掉不可恢复: 该目录整个不碰."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / name)
        _touch(lib / "old" / "poster.jpg")

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.total == 0

    def test_junk_only_dir_is_not_registered_as_empty(self, tmp_path: Path) -> None:
        """只含垃圾项的目录不是空的: 登记成空目录会让删除动作带走整棵子树."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / ".DS_Store")

        inventory = _scan(lib)

        # 它不作为空目录登记: 空目录条目会连带整棵子树被删, 而这里只该删垃圾文件与目录本身.
        assert InventoryReason.EMPTY_DIR not in _reasons(inventory, lib).values()
        # 垃圾文件不会被删 (它随目录一起删), 因此这条条目执行完目录并不空.
        assert inventory.dirs[lib / "old"].will_be_empty is False


class TestCooldown:
    def test_recent_subtree_is_not_registered(self, tmp_path: Path) -> None:
        """冷却期内的目录按「刚变动过」处理, 不登记也不计数."""
        lib = tmp_path / "lib"
        _touch_at(lib / "old" / "poster.jpg", mtime=_NOW - 60)

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.total == 0

    def test_exactly_at_threshold_is_not_registered(self, tmp_path: Path) -> None:
        """阈值处算「仍在冷却期」; 目录自身的 mtime 单独设旧, 让边界只由文件决定."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg", mtime=_NOW - ORPHAN_COOLDOWN_SECONDS)
        os.utime(lib / "old", (_NOW - 7200, _NOW - 7200))

        assert _reasons(_scan(lib), lib) == {}

    def test_just_past_threshold_is_registered(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch_at(lib / "old" / "poster.jpg", mtime=_NOW - ORPHAN_COOLDOWN_SECONDS - 1)

        assert _reasons(_scan(lib), lib) == {
            "old": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
        }

    def test_directory_mtime_counts(self, tmp_path: Path) -> None:
        """目录自身的 mtime 来自父目录那次 lstat, 也必须参与冷却期."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg", mtime=_NOW - 7200)
        os.utime(lib / "old", (_NOW - 60, _NOW - 60))

        assert _reasons(_scan(lib), lib) == {}

    def test_future_mtime_is_treated_as_in_cooldown(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch_at(lib / "old" / "poster.jpg", mtime=_NOW + 3600)

        assert _reasons(_scan(lib), lib) == {}

    def test_cooldown_does_not_affect_blacklist_entries(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "ad-1.mkv", mtime=_NOW - 60)
        os.utime(lib / "old", (_NOW - 60, _NOW - 60))

        inventory = _scan(lib, blacklist=["ad-"])

        assert _reasons(inventory, lib) == {"old/ad-1.mkv": InventoryReason.BLACKLIST}


class TestRegistration:
    def test_nested_candidates_register_outermost_only(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg", size=10)
        _touch(lib / "old" / "extrafanart" / "1.jpg", size=20)

        inventory = _scan(lib)

        assert _sizes(inventory, lib)["old"] == 30
        assert _reasons(inventory, lib) == {
            "old": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
            "old/extrafanart/1.jpg": InventoryReason.ORPHAN,
        }

    def test_inner_entries_are_kept(self, tmp_path: Path) -> None:
        """候选内部的空目录与黑名单文件保留为条目: 保留条目才能使面板列出并删除这些内容."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg", size=10)
        _touch(lib / "old" / "sample.jpg", size=20)
        (lib / "old" / "emptysub").mkdir(parents=True)

        inventory = _scan(lib, blacklist=["sample"])

        assert _sizes(inventory, lib)["old"] == 30
        assert _reasons(inventory, lib) == {
            "old": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
            "old/sample.jpg": InventoryReason.BLACKLIST,
            "old/emptysub": InventoryReason.EMPTY_DIR,
        }
        assert inventory.truncated is False
        assert inventory.dropped == 0
        # 容器条目排在它保留的内容之后: 触顶丢弃的是内容条目, 容器占住的位置保留.
        assert inventory.entries[-1].path == lib / "old"
        node = find_inventory_node(build_inventory_tree(inventory), lib / "old")
        assert node is not None
        assert {child.path.name for child in node.children} == {"poster.jpg", "sample.jpg", "emptysub"}

    def test_tree_has_single_node_per_path(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "extrafanart" / "1.jpg")

        inventory = _scan(lib)
        root = build_inventory_tree(inventory)

        paths = [child.path for child in root.children]
        assert paths == sorted(set(paths))
        node = find_inventory_node(root, lib / "old")
        assert node is not None
        assert node.reason is InventoryReason.ORPHAN

    def test_coverage_reflects_what_will_remain(self, tmp_path: Path) -> None:
        """覆盖信息按子树的真实结论算.

        残留条目的父目录里必然还有别的内容 (否则父目录自己就是候选), 因此它不会被预告清空;
        只含黑名单文件的目录确实会空.
        """
        lib = tmp_path / "lib"
        _touch(lib / "with_entry" / "ad-1.mkv")

        inventory = _scan(lib, blacklist=["ad-"])

        assert _reasons(inventory, lib) == {"with_entry/ad-1.mkv": InventoryReason.BLACKLIST}
        assert inventory.dirs[lib / "with_entry"].will_be_empty is True

    def test_orphan_entry_parent_is_not_marked_will_be_empty(self, tmp_path: Path) -> None:
        """外层目录本身就是候选, 覆盖信息不预告它将被清空."""
        lib = tmp_path / "lib"
        _touch(lib / "work" / "old" / "poster.jpg")

        inventory = _scan(lib)

        assert "work/old" in _reasons(inventory, lib)
        assert lib / "work" not in inventory.dirs or inventory.dirs[lib / "work"].will_be_empty is False

    def test_truncation_keeps_container_when_content_dropped(self, tmp_path: Path) -> None:
        """触顶时容器条目仍登记, 内容条目被丢弃并计数: 面板不会漏掉这处残留."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")

        inventory = _scan(lib, limit=1)
        node = find_inventory_node(build_inventory_tree(inventory), lib / "old")

        assert inventory.truncated is True
        assert inventory.dropped == 1
        assert [entry.path.name for entry in inventory.entries] == ["old"]
        assert node is not None
        assert node.expandable is True


class TestScopeLayer:
    def test_root_companion_files_are_registered_individually(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-039.nfo", size=7)
        _touch(lib / "poster.jpg", size=3)

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {
            "NSFS-039.nfo": InventoryReason.ORPHAN,
            "poster.jpg": InventoryReason.ORPHAN,
        }
        assert _sizes(inventory, lib) == {"NSFS-039.nfo": 7, "poster.jpg": 3}

    def test_root_companion_files_skipped_when_root_has_media(self, tmp_path: Path) -> None:
        """正片旁边活着的 NFO 是它的附属文件, 不是残留."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-001.mp4")
        _touch(lib / "NSFS-001.nfo")

        assert _reasons(_scan(lib), lib) == {}

    def test_root_files_and_subdir_candidates_coexist(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-039.nfo")
        _touch(lib / "old" / "poster.jpg")

        assert _reasons(_scan(lib), lib) == {
            "NSFS-039.nfo": InventoryReason.ORPHAN,
            "old": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
        }

    def test_root_symlink_entry_is_marked(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        target = tmp_path / "outside.nfo"
        target.write_bytes(b"x" * 5)
        lib.mkdir(parents=True)
        (lib / "link.nfo").symlink_to(target)

        inventory = _scan(lib)

        assert [entry.kind for entry in inventory.entries] == [InventoryEntryKind.SYMLINK]

    def test_subdir_scope_files_are_registered_individually(self, tmp_path: Path) -> None:
        """扫描范围目录永不登记为条目, 但它的直接子项按文件登记."""
        lib = tmp_path / "lib"
        scope = lib / "old"
        _touch(scope / "poster.jpg")
        _touch(scope / "NSFS-039.nfo")

        inventory = _scan(lib, scope=scope)

        assert _reasons(inventory, lib) == {
            "old/NSFS-039.nfo": InventoryReason.ORPHAN,
            "old/poster.jpg": InventoryReason.ORPHAN,
        }

    def test_scope_with_media_skips_its_files(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        scope = lib / "old"
        _touch(scope / "NSFS-039.mp4")
        _touch(scope / "NSFS-039.nfo")

        assert _reasons(_scan(lib, scope=scope), lib) == {}

    def test_root_files_respect_cooldown(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "poster.jpg", mtime=_NOW - 60)
        os.utime(lib, (_NOW - 60, _NOW - 60))

        assert _reasons(_scan(lib), lib) == {}

    def test_root_files_registered_when_media_elsewhere(self, tmp_path: Path) -> None:
        """库内别处有正片与库根这一层的文件是不是残留无关: 门槛只按本层算."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-039.nfo")
        _touch(lib / "work" / "NSFS-001.mp4")

        assert _reasons(_scan(lib), lib) == {"NSFS-039.nfo": InventoryReason.ORPHAN}

    def test_root_files_registered_with_trash_present(self, tmp_path: Path) -> None:
        """库根的回收站目录不拦逐文件登记: 这一层不会被整层删除, 回收站不受牵连."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-039.nfo")
        (lib / TRASH_DIRNAME).mkdir(parents=True)

        assert _reasons(_scan(lib), lib) == {"NSFS-039.nfo": InventoryReason.ORPHAN}

    def test_root_files_skipped_when_download_in_progress(self, tmp_path: Path) -> None:
        """本层有下载进度时不登记: 附属文件可能属于那个还没落地的下载."""
        lib = tmp_path / "lib"
        _touch(lib / "NSFS-039.nfo")
        _touch(lib / "NSFS-039.mp4.part")

        assert _reasons(_scan(lib), lib) == {}

    def test_junk_video_does_not_count_as_media(self, tmp_path: Path) -> None:
        """`._x.mp4` 是伴生文件, 命中黑名单也只是条目: 它不把同一层变成「有媒体」."""
        lib = tmp_path / "lib"
        _touch(lib / "._NSFS-039.mp4", size=1)
        _touch(lib / "NSFS-039.nfo")

        inventory = _scan(lib, blacklist=["_"])

        assert _reasons(inventory, lib) == {
            "._NSFS-039.mp4": InventoryReason.BLACKLIST,
            "NSFS-039.nfo": InventoryReason.ORPHAN,
        }


class TestBlockedUnexplained:
    """只暴露用户能据此行动的那一种原因: 目录里有无法识别的文件."""

    def test_unexplained_file_is_counted(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "notes.txt")

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.unexplained == 1

    def test_nested_candidates_are_counted_once(self, tmp_path: Path) -> None:
        """嵌套的候选只按最外层那一个计数: 里外各计一次会让面板提示的数量虚高."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "notes.txt")
        _touch(lib / "old" / "sub" / "notes2.txt")

        inventory = _scan(lib)

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.unexplained == 1

    def test_media_and_veto_are_not_counted(self, tmp_path: Path) -> None:
        """目录里有媒体或不可删除的子项时与正常媒体目录一样, 不进任何计数."""
        lib = tmp_path / "lib"
        _touch(lib / "with_media" / "NSFS-001.mp4")
        _touch(lib / "with_media" / "NSFS-001.nfo")
        _touch(lib / "with_veto" / "poster.jpg")
        _touch(lib / "with_veto" / "NSFS-002.part")

        inventory = _scan(lib)

        assert inventory.blocked.total == 0

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows 无 POSIX 权限位")
    def test_skipped_is_separate_from_blocked(self, tmp_path: Path) -> None:
        """读不到的目录进 `skipped_*`, 白名单外的文件进 `blocked`: 两种原因分开计数."""
        if os.geteuid() == 0:  # pragma: no cover - root 无视权限位
            pytest.skip("root 可以读任意目录")
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "notes.txt")
        unreadable = lib / "blocked"
        unreadable.mkdir(parents=True)
        unreadable.chmod(0)
        try:
            inventory = _scan(lib)
        finally:
            unreadable.chmod(0o755)

        assert inventory.skipped_dirs == 1
        assert inventory.skipped_files == 0
        assert inventory.blocked.unexplained == 1


class TestContainerNotCounted:
    """容器条目不是删除目标: 面板按它的子项算选中量, 它自己不能被算成一项."""

    def test_root_count_excludes_container(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")

        inventory = _scan(lib)
        root = build_inventory_tree(inventory)

        # 只有 1 个文件会被删: 容器条目代表它整棵子树, 不能与它的内容各算一次.
        assert root.entry_count == 1

    def test_container_count_sums_its_content(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _touch(lib / "old" / "poster.jpg")
        _touch(lib / "old" / "NSFS-039.nfo")

        inventory = _scan(lib)
        node = find_inventory_node(build_inventory_tree(inventory), lib / "old")

        assert node is not None
        assert node.entry_count == 2

    def test_junk_only_dir_counts_one(self, tmp_path: Path) -> None:
        """只含垃圾文件的目录算 1 项: 取消它之后就没有可提交的内容."""
        lib = tmp_path / "lib"
        _touch(lib / "old" / ".DS_Store")

        inventory = _scan(lib)

        assert build_inventory_tree(inventory).entry_count == 1


class TestSurrogateDirectory:
    """目录链接 (Windows 的 junction 与挂载点): 不进去, 里面的内容不算库内条目."""

    def test_surrogate_content_is_not_collected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """非 Windows 没有 junction, 用替代谓词验证同一分支."""
        lib = tmp_path / "lib"
        _touch(lib / "keep" / "poster.jpg")
        _touch(lib / "keep" / "linked" / "ad.mp4")
        monkeypatch.setattr(
            inventory_module,
            "is_name_surrogate",
            lambda st: st.st_ino == os.lstat(lib / "keep" / "linked").st_ino,
        )

        inventory = _scan(lib, blacklist=["ad"])

        assert _reasons(inventory, lib) == {}
        assert inventory.blocked.unexplained == 1

    def test_surrogate_at_root_is_not_traversed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """库根下的目录链接同样不进去: 库外内容一条也不进清单."""
        lib = tmp_path / "lib"
        _touch(lib / "linked" / "ad.mp4")
        monkeypatch.setattr(
            inventory_module, "is_name_surrogate", lambda st: st.st_ino == os.lstat(lib / "linked").st_ino
        )

        inventory = _scan(lib, blacklist=["ad"])

        assert inventory.entries == []
        assert inventory.blocked.total == 0

    @pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
    def test_junction_content_is_not_collected(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        outside = tmp_path / "outside"
        (lib / "keep").mkdir(parents=True)
        outside.mkdir()
        _touch(outside / "ad.mp4")
        _touch(lib / "keep" / "poster.jpg")
        make_junction(lib / "keep" / "linked", outside)

        inventory = _scan(lib, blacklist=["ad"])

        assert _reasons(inventory, lib) == {}
