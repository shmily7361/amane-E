"""扫描排除文件夹: 名称规范化、路径判定与整棵子树跳过."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from amane.library import (
    DEFAULT_EXCLUDED_FOLDER_NAMES,
    ExcludedFolderNames,
    LibraryFileKind,
    LibraryScan,
    has_excluded_folder,
    normalize_excluded_folder_names,
)
from amane.library.cleanup.inventory import scan_inventory
from amane.library.scan import LibraryHit


def test_default_excludes_output() -> None:
    assert DEFAULT_EXCLUDED_FOLDER_NAMES == ("output",)
    scan = LibraryScan()
    assert scan.classify(Path("/lib/output/ABC-123.mp4")) is LibraryFileKind.SKIP
    assert scan.classify(Path("/lib/normal/ABC-123.mp4")) is LibraryFileKind.MEDIA


def test_excluded_names_are_literal_and_normalized() -> None:
    names = normalize_excluded_folder_names([" 中文目录 , output ,$tmp, 函数(), output "])
    assert names == ["中文目录", "output", "$tmp", "函数()"]

    with pytest.raises(ValidationError):
        TypeAdapter(ExcludedFolderNames).validate_python(["a/b"])


def test_has_excluded_folder_ignores_library_root_name(tmp_path: Path) -> None:
    root = tmp_path / "output"
    names = ["output"]
    assert not has_excluded_folder(root, names, root=root, include_self=True)
    assert has_excluded_folder(root / "output" / "a.mp4", names, root=root)
    assert has_excluded_folder(root / "中文目录" / "a.mp4", ["中文目录"], root=root)


def test_library_scan_skips_special_folder_names(tmp_path: Path) -> None:
    scan = LibraryScan(
        excluded_folder_names=["中文目录", "$tmp", "函数()"],
        library_root=tmp_path,
    )
    assert scan.classify(tmp_path / "中文目录" / "ABC-123.mp4") is LibraryFileKind.SKIP
    assert scan.classify(tmp_path / "$tmp" / "ABC-123.mp4") is LibraryFileKind.SKIP
    assert scan.classify(tmp_path / "函数()" / "ABC-123.mp4") is LibraryFileKind.SKIP
    assert scan.classify(tmp_path / "normal" / "ABC-123.mp4") is LibraryFileKind.MEDIA


def test_inventory_does_not_walk_excluded_subtree(tmp_path: Path) -> None:
    root = tmp_path / "library"
    (root / "output" / "nested").mkdir(parents=True)
    (root / "normal").mkdir()
    (root / "output" / "nested" / "SKIP-001.mp4").write_bytes(b"x" * 100)
    (root / "output" / "SKIP-002.mp4").write_bytes(b"x" * 100)
    (root / "normal" / "KEEP-001.mp4").write_bytes(b"x" * 100)

    scan = LibraryScan(library_root=root)
    inventory = scan_inventory.sync(
        root,
        library_id=1,
        library_root=root,
        recursive=True,
        patterns=[],
        scan=scan,
        collect_media=True,
    )

    assert [hit.path.name for hit in inventory.media_hits] == ["KEEP-001.mp4"]
    assert all(path != root / "output" for path in inventory.dirs)
    assert all(not path_is_under_local(path, root / "output") for path in inventory.dirs)


def path_is_under_local(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def test_library_hit_default_has_no_companion_subtitle() -> None:
    hit = LibraryHit(Path("/lib/video.mp4"), LibraryFileKind.MEDIA)
    assert hit.has_companion_subtitle is False
