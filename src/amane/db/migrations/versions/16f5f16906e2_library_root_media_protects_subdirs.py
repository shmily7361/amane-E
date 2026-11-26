"""library root media protects subdirs

Revision ID: 16f5f16906e2
Revises: 240c841b3619
Create Date: 2026-11-26 21:12:17.593569

新增库级开关: 库根目录中的视频是否保护同级子目录. 默认开启, 保持既有行为.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "16f5f16906e2"
down_revision: str | None = "240c841b3619"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "libraries",
        sa.Column(
            "root_media_protects_subdirs",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("libraries") as batch:
        batch.drop_column("root_media_protects_subdirs")
