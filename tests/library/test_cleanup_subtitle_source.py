"""字幕归属口径与分支清理依赖的回归断言."""

from __future__ import annotations

import inspect

from amane.handlers import delete as delete_module
from amane.library.cleanup import sidecars as cleanup_sidecars
from amane.library.rules import SIDECAR_IMAGE_EXTENSIONS, is_trailer_path
from amane.organize import subtitles as organize_subtitles
from amane.parsing import SubtitleIndex


def test_subtitle_index_rejects_media_siblings() -> None:
    """sibling 名单混入媒体扩展名时, 同名正片不能被当成字幕."""
    index = SubtitleIndex(["ABC-123.mp4", "ABC-123.srt"], ["srt"])
    assert index.find("ABC-123.mp4") == ["ABC-123.srt"]


def test_cleanup_sidecars_has_no_belongs_dependency() -> None:
    """字幕源由调用方按 SubtitleIndex 过滤, sidecars 不得再依赖 belongs."""
    assert not hasattr(cleanup_sidecars, "belongs")
    source = inspect.getsource(cleanup_sidecars.SidecarTemplateSet.expected_paths)
    assert "belongs" not in source


def test_organize_subtitles_has_no_belongs_helper() -> None:
    """整理侧只保留上游 SubtitleIndex 判定, 避免与清理侧双口径."""
    assert not hasattr(organize_subtitles, "belongs")
    assert not hasattr(organize_subtitles, "_cd_belongs")


def test_delete_reverify_uses_subtitle_index() -> None:
    """删除前复验必须按视频过滤字幕源, 不能用目录级全量."""
    source = inspect.getsource(delete_module._MediaProbe.sidecar_refusal)
    assert "SubtitleIndex(" in source
    assert "owned_sources" in source


def test_fork_sidecar_symbols_remain_importable() -> None:
    """本地清理依赖的符号必须仍在, 上游合并不能把它们吃掉."""
    assert "jpg" in {ext.lower().lstrip(".") for ext in SIDECAR_IMAGE_EXTENSIONS}
    source = inspect.getsource(is_trailer_path)
    assert "parent.name" in source
