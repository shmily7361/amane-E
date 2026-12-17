"""官方 0.30/0.31 库升级到本分支时幂等补齐分支独有 schema 与旧模板数据."""

from __future__ import annotations

import json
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


_TEMPLATE_COLUMNS = tuple(_LEGACY_TEMPLATES)


def _read_templates(engine: sa.Engine, name: str) -> dict[str, str | None]:
    with engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT {', '.join(_TEMPLATE_COLUMNS)} FROM libraries WHERE name = :name"),
            {"name": name},
        ).one()
    return dict(zip(_TEMPLATE_COLUMNS, row, strict=True))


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
    # 空串与 NULL 同义 (都表示「跟默认模板走」), 不一起回填的话升级后照样换名.
    _insert_library(db_path, "official_blank", dict.fromkeys(_LEGACY_TEMPLATES, ""))

    # 模拟官方库: 官方迁移链不会创建这些分支对象, 六个模板列也维持 NULL / 空串.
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

        assert _read_templates(engine, "official") == _LEGACY_TEMPLATES
        assert _read_templates(engine, "official_blank") == _LEGACY_TEMPLATES

        # E0.33 的 head 迁移同时补齐 exclude_folder_names 与上游新索引.
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT name, exclude_folder_names FROM libraries")).all()
        exclude_values = {name: json.loads(value) for name, value in rows}
        assert exclude_values == {"official": ["output"], "official_blank": ["output"]}
        metadata_indexes = _index_names(engine, "metadata")
        assert {"ix_metadata_created_at", "ix_metadata_title", "ix_metadata_release"} <= metadata_indexes
        assert "ix_feed_items_unread" in _index_names(engine, "feed_items")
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
        assert _read_templates(engine, "fork") == custom
    finally:
        engine.dispose()


def _index_names(engine: sa.Engine, table: str) -> set[str]:
    return {name for index in sa.inspect(engine).get_indexes(table) if (name := index.get("name"))}


def test_official_033_head_gains_fork_schema_and_exclude_default(tmp_path: Path) -> None:
    """官方 v0.33.1 (335d) 库直接升级 head 时补齐分支 schema 与默认排除目录."""
    db_path = tmp_path / "official033.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, "335d6ba6c277")
    custom = {column: "{link_dir}/custom-" + column for column in _LEGACY_TEMPLATES}
    _insert_library(db_path, "fork_custom", custom)
    _insert_library(db_path, "official_default", dict.fromkeys(_LEGACY_TEMPLATES))

    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        # 模拟纯官方 v0.33.1 库: 已经走过 335d, 但没有任何分支对象.
        conn.execute(text("DROP TABLE IF EXISTS name_mappings"))
        conn.execute(text("DROP TABLE IF EXISTS pending_writebacks"))
        conn.execute(text("DROP INDEX IF EXISTS ix_tasks_type_status"))
        conn.execute(text("ALTER TABLE libraries DROP COLUMN allow_metadata_trailer_only"))
        conn.execute(text("ALTER TABLE libraries DROP COLUMN root_media_protects_subdirs"))
        conn.execute(text("ALTER TABLE libraries DROP COLUMN exclude_folder_names"))
    engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"name_mappings", "pending_writebacks"} <= tables
        columns = {column["name"] for column in inspector.get_columns("libraries")}
        assert {"allow_metadata_trailer_only", "root_media_protects_subdirs", "exclude_folder_names"} <= columns

        with engine.connect() as conn:
            rows = conn.execute(text("SELECT name, exclude_folder_names FROM libraries")).all()
        excludes = {name: json.loads(value) for name, value in rows}
        assert excludes["fork_custom"] == ["output"]
        assert excludes["official_default"] == ["output"]

        assert _read_templates(engine, "fork_custom") == custom
        assert _read_templates(engine, "official_default") == _LEGACY_TEMPLATES
    finally:
        engine.dispose()


def test_local_0321_upgrade_keeps_exclude_value_and_gains_new_indexes(tmp_path: Path) -> None:
    """本地 E0.32.1 库升级 head: 自定义排除值与模板不变, 上游新索引补齐."""
    db_path = tmp_path / "local0321.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, "eb01f608de5b")
    custom = {column: "{link_dir}/custom-" + column for column in _LEGACY_TEMPLATES}
    _insert_library(db_path, "local", custom)

    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("UPDATE libraries SET exclude_folder_names = :value"), {"value": '["中文目录","output"]'})
    engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            value = conn.execute(text("SELECT exclude_folder_names FROM libraries WHERE name = 'local'")).scalar_one()
        assert json.loads(value) == ["中文目录", "output"]
        assert _read_templates(engine, "local") == custom
        metadata_indexes = _index_names(engine, "metadata")
        assert {"ix_metadata_created_at", "ix_metadata_title", "ix_metadata_release"} <= metadata_indexes
        assert "ix_feed_items_unread" in _index_names(engine, "feed_items")
    finally:
        engine.dispose()
