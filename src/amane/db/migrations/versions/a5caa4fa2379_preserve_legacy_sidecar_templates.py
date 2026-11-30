"""preserve legacy sidecar templates

Revision ID: a5caa4fa2379
Revises: 16f5f16906e2
Create Date: 2026-11-29 22:40:00.000000

附属资源默认模板改为跟随落盘视频名。存量库的这些列多为 NULL, 升级后会被新默认静默换名;
本迁移把 NULL 回填为上一版默认值, 让新默认只作用于新建库, 避免升级即换名。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a5caa4fa2379"
down_revision: str | None = "16f5f16906e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEGACY = {
    "thumb_template": "{link_dir}/thumb.jpg",
    "poster_template": "{link_dir}/poster.jpg",
    "fanart_template": "{link_dir}/fanart.jpg",
    "extrafanart_name_template": "{index}.jpg",
    "trailer_template": "{link_dir}/trailer.mp4",
    "subtitle_template": "{link_dir}/{raw_srt_name}.{ext}",
}


def upgrade() -> None:
    # 空串与 NULL 一样等价于「用默认模板」, 一并回填, 否则升级后仍会静默换成新默认.
    assignments = ", ".join(
        f"{column} = CASE WHEN {column} IS NULL OR {column} = '' THEN :{column} ELSE {column} END" for column in _LEGACY
    )
    op.execute(sa.text(f"UPDATE libraries SET {assignments}").bindparams(**_LEGACY))


def downgrade() -> None:
    # 无法区分「显式配置成旧默认」与「迁移回填」, 两者都退回 NULL (即使用新默认).
    for column, value in _LEGACY.items():
        op.execute(sa.text(f"UPDATE libraries SET {column} = NULL WHERE {column} = :legacy").bindparams(legacy=value))
