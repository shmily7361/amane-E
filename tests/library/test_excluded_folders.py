"""扫描排除文件夹: 名称规范化、路径判定与整棵子树跳过."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from amane.handlers._common import scan_library
from amane.library import (
    DEFAULT_EXCLUDED_FOLDER_NAMES,
    LIBRARY_WATCH_FIELDS,
    ExcludedFolderKeys,
    ExcludedFolderNames,
    LibraryFileKind,
    LibraryScan,
    excluded_folder_keys,
    has_excluded_folder,
    normalize_excluded_folder_names,
)
from amane.library.cleanup.inventory import scan_inventory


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


def test_empty_excluded_names_disables_exclusion(tmp_path: Path) -> None:
    scan = LibraryScan(excluded_folder_names=[], library_root=tmp_path)
    assert scan.classify(tmp_path / "output" / "ABC-123.mp4") is LibraryFileKind.MEDIA


def test_invalid_stored_names_are_ignored(tmp_path: Path) -> None:
    scan = LibraryScan(excluded_folder_names=["bad/name", "output"], library_root=tmp_path)
    assert scan.excluded_folder_names == ("output",)
    assert scan.classify(tmp_path / "output" / "ABC-123.mp4") is LibraryFileKind.SKIP


def test_trash_inside_excluded_dir_keeps_trash_semantics(tmp_path: Path) -> None:
    scan = LibraryScan(library_root=tmp_path)
    path = tmp_path / "output" / ".amane_trash" / "ABC-123.mp4"
    assert scan.classify(path) is None


def test_scan_library_prunes_excluded_subtree(tmp_path: Path) -> None:
    excluded = tmp_path / "output" / "nested"
    excluded.mkdir(parents=True)
    normal = tmp_path / "normal"
    normal.mkdir()
    for index in range(3):
        (excluded / f"SKIP-{index}.mp4").write_bytes(b"x" * 100)
    (normal / "KEEP-001.mp4").write_bytes(b"x" * 100)

    hits = scan_library.sync(tmp_path, recursive=True, scan=LibraryScan(library_root=tmp_path))

    assert [hit.path.name for hit in hits] == ["KEEP-001.mp4"]


def test_watch_fields_include_excluded_folder_names() -> None:
    assert "exclude_folder_names" in LIBRARY_WATCH_FIELDS


def test_bare_string_excluded_folder_name(tmp_path: Path) -> None:
    scan = LibraryScan(excluded_folder_names="output", library_root=tmp_path)
    assert scan.excluded_folder_names == ("output",)
    assert scan.is_excluded_dir(tmp_path / "output")
    assert scan.classify(tmp_path / "output" / "ABC-123.mp4") is LibraryFileKind.SKIP


def test_plain_frozenset_is_normalized_as_names() -> None:
    path = Path("/lib/Output/a.mp4")
    root = Path("/lib")
    keys = excluded_folder_keys(["Output"])
    assert isinstance(keys, ExcludedFolderKeys)
    assert excluded_folder_keys(keys) is keys
    assert has_excluded_folder(path, frozenset({"Output"}), root=root)
    assert has_excluded_folder(path, keys, root=root)


def test_has_excluded_folder_same_source_fast_path() -> None:
    root = Path("/Media/Lib")
    assert not has_excluded_folder(Path("/Media/Lib/normal/a.mp4"), excluded_folder_keys(["media"]), root=root)
    assert has_excluded_folder(Path("/Media/Lib/output/a.mp4"), excluded_folder_keys(["output"]), root=root)


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径大小写语义")
def test_root_prefix_match_is_case_insensitive_on_windows() -> None:
    # root 大小写不同时, 根路径段必须被裁掉, 否则库根里的 media 会被误判为排除目录.
    keys = excluded_folder_keys(["media"])
    assert not has_excluded_folder(Path("c:/media/lib/normal/a.mp4"), keys, root=Path("C:/Media/Lib"))


def test_scan_library_returns_empty_when_root_inside_excluded_dir(tmp_path: Path) -> None:
    excluded = tmp_path / "output"
    excluded.mkdir()
    (excluded / "ABC-123.mp4").write_bytes(b"x" * 100)
    scan = LibraryScan(excluded_folder_names=["output"], library_root=tmp_path)
    assert scan_library.sync(excluded, recursive=True, scan=scan) == []
