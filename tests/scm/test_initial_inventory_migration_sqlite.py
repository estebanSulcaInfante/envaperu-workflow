import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def _load_migration():
    path = Path(__file__).parents[2] / "migrations/versions/mesa26011914_initial_manga_inventory_reference.py"
    spec = importlib.util.spec_from_file_location("mesa26011914", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_initial_inventory_migration_creates_reference_tables_and_constraints():
    engine = sa.create_engine("sqlite:///:memory:")
    metadata = sa.MetaData()
    sa.Table("scm_manga", metadata, sa.Column("id", sa.Integer, primary_key=True))
    sa.Table("pieza", metadata, sa.Column("id", sa.Integer, primary_key=True))
    metadata.create_all(engine)

    with engine.begin() as connection:
        migration = _load_migration()
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()

        inspector = sa.inspect(connection)
        assert {
            "scm_inventario_inicial_manga",
            "scm_inventario_inicial_pendiente",
        } <= set(inspector.get_table_names())
        manga_columns = {
            item["name"] for item in inspector.get_columns("scm_inventario_inicial_manga")
        }
        assert {"manga_id", "zona_codigo", "evidencia_json"} <= manga_columns
        pending_unique = inspector.get_unique_constraints(
            "scm_inventario_inicial_pendiente"
        )
        assert any(
            constraint["name"] == "uq_scm_inventario_inicial_pendiente_pieza_of"
            for constraint in pending_unique
        )
