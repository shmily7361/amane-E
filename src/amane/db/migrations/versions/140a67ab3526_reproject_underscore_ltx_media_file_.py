"""reproject underscore ltx media file mosaic

Revision ID: 140a67ab3526
Revises: a5caa4fa2379
Create Date: 2026-11-28 14:24:01.930225

上游原值为 ``Revises: dc04a8ae624e``. 本分支在 dc04a8ae624e 之后另接了 7 条迁移
(末条 a5caa4fa2379), 与上游这条并行; 沿用上游原值会让 alembic 出现两个 head.
因此这里改挂到本分支当时的 head 上做线性化, 得到单链:

    dc04a8ae624e → … → a5caa4fa2379 → 140a67ab3526 → e23ae9ca4a36

勿跟随上游把 Revises 改回 dc04a8ae624e, 也勿用 ``alembic merge`` 建空节点.
以后再融合上游新迁移时, 直接接在当前分支 head 之后即可.
"""

import re
from collections.abc import Sequence
from pathlib import Path

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "140a67ab3526"
# 上游为 dc04a8ae624e; 改链原因见模块 docstring, 勿改回.
down_revision: str | None = "a5caa4fa2379"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_LTX_MARKER = re.compile(r"_LTX(?![A-Z0-9])")


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(text("SELECT id, path FROM media_files WHERE instr(upper(path), '_LTX') > 0")).all()
    ids = [{"id": row.id} for row in rows if _LTX_MARKER.search(Path(row.path).stem.upper())]
    if ids:
        conn.execute(text("UPDATE media_files SET mosaic = 'CRACKED' WHERE id = :id"), ids)


def downgrade() -> None:
    # 回填前的标记未保存.
    pass
