from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from packages.database.models import XMetricSnapshot
from packages.shared.config import settings


def test_metrics_migration_upgrade_and_rollback(tmp_path, monkeypatch):
    path = tmp_path / "metrics-migration.db"
    monkeypatch.setattr(settings(), "database_url", f"sqlite+aiosqlite:///{path.as_posix()}")
    config = Config("alembic.ini")
    command.upgrade(config, "20261119_email_schedule")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    before = set(inspect(engine).get_table_names())
    command.upgrade(config, "head")
    actual = inspect(engine)
    assert set(actual.get_table_names()) == before | {"x_metric_snapshots"}
    assert {c["name"] for c in actual.get_columns("x_metric_snapshots")} == set(
        XMetricSnapshot.__table__.columns.keys()
    )
    assert any(
        c["column_names"] == ["root_id", "observed_date"]
        for c in actual.get_unique_constraints("x_metric_snapshots")
    )
    command.downgrade(config, "20261119_email_schedule")
    assert set(inspect(engine).get_table_names()) == before
    command.upgrade(config, "head")
    assert "x_metric_snapshots" in inspect(engine).get_table_names()
    engine.dispose()
