"""add library exclude folder names

Revision ID: eb01f608de5b
Revises: c9f4a7d1e3b2
Create Date: 2026-12-11 07:45:44.722939

新增库级扫描排除目录名. 老库默认排除 output; autogenerate 对表达式索引与 Enum 的误报
不属本次变更, 已从迁移中剔除.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "eb01f608de5b"
down_revision: str | None = "c9f4a7d1e3b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEFAULT = '["output"]'


def upgrade() -> None:
    op.add_column(
        "libraries",
        sa.Column(
            "exclude_folder_names",
            sa.JSON(),
            nullable=False,
            server_default=sa.text(f"'{_DEFAULT}'"),
        ),
    )
    op.execute(f"UPDATE libraries SET exclude_folder_names = '{_DEFAULT}' WHERE exclude_folder_names IS NULL")


def downgrade() -> None:
    op.drop_column("libraries", "exclude_folder_names")
