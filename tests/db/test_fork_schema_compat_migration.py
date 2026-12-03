"""官方 0.30/0.31 库升级到本分支时幂等补齐分支独有 schema 与旧模板数据."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "e23ae9ca4a36"
_LEGACY_TEMPLATES = {
    "thumb_template": "{link_dir}/thumb.jpg",
    "poster_template": "{link_dir}/poster.jpg",
    "fanart_template": "{link_dir}/fanart.jpg",
    "extrafanart_name_template": "{index}.jpg",
    "trailer_template": "{link_dir}/trailer.mp4",
    "subtitle_template": "{link_dir}/{raw_srt_name}.{ext}",
}


def _insert_library(db_path: Path, name: str, templates: Mapping[str, str | None]) -> None:
    columns = ", ".join(templates)
    placeholders = ", ".join(f":{column}" for column in templates)
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO libraries (name, path, recursive, patterns, video_template, "
                f"{columns}) VALUES (:name, '/lib', 1, '[]', '{{number}}.{{ext}}', {placeholders})"
            ),
            {"name": name, **templates},
        )
    engine.dispose()


def test_official_head_gains_fork_only_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "official.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)
    _insert_library(db_path, "official", dict.fromkeys(_LEGACY_TEMPLATES))

    # 模拟官方库: 官方迁移链不会创建这些分支对象, 六个模板列也维持 NULL.
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS name_mappings"))
        conn.execute(text("DROP TABLE IF EXISTS pending_writebacks"))
        conn.execute(text("DROP INDEX IF EXISTS ix_tasks_type_status"))
        conn.execute(text("ALTER TABLE libraries DROP COLUMN allow_metadata_trailer_only"))
        conn.execute(text("ALTER TABLE libraries DROP COLUMN root_media_protects_subdirs"))
    engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"name_mappings", "pending_writebacks"} <= tables

        pending_columns = {column["name"] for column in inspector.get_columns("pending_writebacks")}
        assert {"created_at", "attempts", "next_attempt_at", "last_error"} <= pending_columns

        task_indexes = {index["name"] for index in inspector.get_indexes("tasks")}
        assert "ix_tasks_type_status" in task_indexes

        library_columns = {column["name"] for column in inspector.get_columns("libraries")}
        assert {"allow_metadata_trailer_only", "root_media_protects_subdirs"} <= library_columns

        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT thumb_template, poster_template, fanart_template, extrafanart_name_template, "
                    "trailer_template, subtitle_template FROM libraries WHERE name = 'official'"
                )
            ).one()
        assert dict(zip(_LEGACY_TEMPLATES, row, strict=True)) == _LEGACY_TEMPLATES
    finally:
        engine.dispose()


def test_partial_fork_schema_gains_missing_column_without_template_rewrite(tmp_path: Path) -> None:
    """表在但只缺一列时补齐该列, 不能把分支库显式设过的模板翻回旧默认."""
    db_path = tmp_path / "partial.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)
    custom = {column: "{link_dir}/custom-" + column for column in _LEGACY_TEMPLATES}
    _insert_library(db_path, "fork", custom)

    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_pending_writebacks_next_attempt_at"))
        conn.execute(text("ALTER TABLE pending_writebacks DROP COLUMN next_attempt_at"))
    engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        assert "next_attempt_at" in {column["name"] for column in inspector.get_columns("pending_writebacks")}
        assert "ix_pending_writebacks_next_attempt_at" in {
            index["name"] for index in inspector.get_indexes("pending_writebacks")
        }
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT thumb_template, poster_template, fanart_template, extrafanart_name_template, "
                    "trailer_template, subtitle_template FROM libraries WHERE name = 'fork'"
                )
            ).one()
        assert dict(zip(_LEGACY_TEMPLATES, row, strict=True)) == custom
    finally:
        engine.dispose()
