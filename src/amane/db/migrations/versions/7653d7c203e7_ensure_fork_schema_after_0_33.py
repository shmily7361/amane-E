"""ensure fork schema after official v0.33.x

Revision ID: 7653d7c203e7
Revises: 335d6ba6c277
Create Date: 2026-12-17 13:14:20.122510

官方 v0.33.0/0.33.1 库直接升级到本分支时, version_num 已经是 335d6ba6c277,
不会再经过 c9f4a7d1e3b2 与 eb01f608de5b. 本迁移幂等补齐分支独有的表、列、索引与
exclude_folder_names 默认值, 避免手工 stamp. 已有分支库再次执行不应改写自定义值.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7653d7c203e7"
down_revision: str | None = "335d6ba6c277"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 官方库的这六列是 NULL, 落盘仍用上一版模板名. 分支库在 a5caa4fa2379 已回填过,
# 这里只对「进入时没有分支表」的官方库补, 避免把分支里显式留空的新库翻回旧命名.
_LEGACY_TEMPLATES = {
    "thumb_template": "{link_dir}/thumb.jpg",
    "poster_template": "{link_dir}/poster.jpg",
    "fanart_template": "{link_dir}/fanart.jpg",
    "extrafanart_name_template": "{index}.jpg",
    "trailer_template": "{link_dir}/trailer.mp4",
    "subtitle_template": "{link_dir}/{raw_srt_name}.{ext}",
}
_EXCLUDE_FOLDER_DEFAULT = '["output"]'


def _indexes(inspector: sa.Inspector, table: str) -> set[str]:
    return {index["name"] for index in inspector.get_indexes(table) if index.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    fork_schema_missing = not {"name_mappings", "pending_writebacks"} <= tables

    if "pending_writebacks" not in tables:
        op.create_table(
            "pending_writebacks",
            sa.Column("metadata_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("metadata_id"),
        )
    columns = {column["name"] for column in inspector.get_columns("pending_writebacks")}
    if "attempts" not in columns:
        op.add_column("pending_writebacks", sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"))
    if "next_attempt_at" not in columns:
        op.add_column("pending_writebacks", sa.Column("next_attempt_at", sa.DateTime(), nullable=True))
        op.execute("UPDATE pending_writebacks SET next_attempt_at = created_at WHERE next_attempt_at IS NULL")
    if "last_error" not in columns:
        op.add_column("pending_writebacks", sa.Column("last_error", sa.String(), nullable=True))

    inspector = sa.inspect(bind)
    indexes = _indexes(inspector, "pending_writebacks")
    if "ix_pending_writebacks_created_at" not in indexes:
        op.create_index("ix_pending_writebacks_created_at", "pending_writebacks", ["created_at"], unique=False)
    if "ix_pending_writebacks_next_attempt_at" not in indexes:
        op.create_index(
            "ix_pending_writebacks_next_attempt_at", "pending_writebacks", ["next_attempt_at"], unique=False
        )

    if "ix_tasks_type_status" not in _indexes(sa.inspect(bind), "tasks"):
        op.create_index("ix_tasks_type_status", "tasks", ["type", "status"], unique=False)

    if "name_mappings" not in tables:
        op.create_table(
            "name_mappings",
            sa.Column("file_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
            sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("file_name"),
        )
    if "ix_name_mappings_number" not in _indexes(sa.inspect(bind), "name_mappings"):
        op.create_index("ix_name_mappings_number", "name_mappings", ["number"], unique=False)

    library_columns = {column["name"] for column in sa.inspect(bind).get_columns("libraries")}
    if "allow_metadata_trailer_only" not in library_columns:
        op.add_column(
            "libraries",
            sa.Column(
                "allow_metadata_trailer_only",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
    if "root_media_protects_subdirs" not in library_columns:
        op.add_column(
            "libraries",
            sa.Column(
                "root_media_protects_subdirs",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
        )
    if "exclude_folder_names" not in library_columns:
        op.add_column(
            "libraries",
            sa.Column(
                "exclude_folder_names",
                sa.JSON(),
                nullable=False,
                server_default=sa.text(f"'{_EXCLUDE_FOLDER_DEFAULT}'"),
            ),
        )

    if fork_schema_missing:
        assignments = ", ".join(
            f"{column} = CASE WHEN {column} IS NULL OR {column} = '' THEN :{column} ELSE {column} END"
            for column in _LEGACY_TEMPLATES
        )
        op.execute(sa.text(f"UPDATE libraries SET {assignments}").bindparams(**_LEGACY_TEMPLATES))


def downgrade() -> None:
    # 这些对象早于本 revision 就属于分支 schema; 回退时不能删除, 否则分支功能会立刻失效.
    # 回填的模板值也故意留着: 退回 NULL 等于让官方库改回新默认命名, 反把存量 thumb/poster/fanart
    # 变孤立; 保留上一版命名在前后两个版本里都能正确识别已落盘的文件.
    pass
