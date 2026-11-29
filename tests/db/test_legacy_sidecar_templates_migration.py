"""存量库默认模板回填: 升级不静默换名, 降级回到 NULL."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "16f5f16906e2"
_TARGET = "a5caa4fa2379"

_LEGACY = {
    "thumb_template": "{link_dir}/thumb.jpg",
    "poster_template": "{link_dir}/poster.jpg",
    "fanart_template": "{link_dir}/fanart.jpg",
    "extrafanart_name_template": "{index}.jpg",
    "trailer_template": "{link_dir}/trailer.mp4",
    "subtitle_template": "{link_dir}/{raw_srt_name}.{ext}",
}


def _insert_library(engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO libraries "
                "(name, path, recursive, patterns, video_template, thumb_template) "
                "VALUES ('t', '/m', 1, '[]', '{number}.{ext}', '{link_dir}/custom.jpg')"
            )
        )


def test_null_templates_backfilled_with_legacy_defaults(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)

    engine = create_engine(f"sqlite:///{db_path}")
    _insert_library(engine)
    command.upgrade(cfg, _TARGET)

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT thumb_template, poster_template, fanart_template, extrafanart_name_template, "
                "trailer_template, subtitle_template, extrafanart_template, nfo_template FROM libraries"
            )
        ).one()
        assert row.thumb_template == "{link_dir}/custom.jpg"
        for column, expected in _LEGACY.items():
            if column != "thumb_template":
                assert row._mapping[column] == expected
        assert row.extrafanart_template is None
        assert row.nfo_template is None

    engine.dispose()


def test_downgrade_returns_legacy_defaults_to_null(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _TARGET)

    engine = create_engine(f"sqlite:///{db_path}")
    _insert_library(engine)
    with engine.begin() as conn:
        for column, value in _LEGACY.items():
            if column != "thumb_template":
                conn.execute(text(f"UPDATE libraries SET {column} = :value").bindparams(value=value))

    command.downgrade(cfg, _PREVIOUS)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT thumb_template, poster_template, subtitle_template, extrafanart_name_template FROM libraries")
        ).one()
        assert row.thumb_template == "{link_dir}/custom.jpg"
        assert row.poster_template is None
        assert row.subtitle_template is None
        assert row.extrafanart_name_template is None

    engine.dispose()
