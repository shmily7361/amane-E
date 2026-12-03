"""官方 0.30/0.31 库升级到本分支时幂等补齐分支独有 schema."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "e23ae9ca4a36"


def test_official_head_gains_fork_only_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "official.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)

    # 模拟官方库: 官方迁移链不会创建这些分支对象.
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
    finally:
        engine.dispose()
