"""Persist station task access profiles with optimistic revisions."""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011915"
down_revision = "mesa26011914"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scm_estacion_acceso",
        sa.Column("station_id", sa.String(length=2), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("features", sa.JSON(), nullable=False),
        sa.Column("supported", sa.JSON(), nullable=False),
        sa.Column(
            "updated_by_id",
            sa.Integer(),
            sa.ForeignKey("trabajador.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("revision >= 0", name="ck_scm_estacion_acceso_revision"),
        sa.PrimaryKeyConstraint("station_id"),
    )
    table = sa.table(
        "scm_estacion_acceso",
        sa.column("station_id", sa.String()),
        sa.column("revision", sa.Integer()),
        sa.column("features", sa.JSON()),
        sa.column("supported", sa.JSON()),
    )
    op.bulk_insert(table, [
        {
            "station_id": "E1",
            "revision": 0,
            "features": {
                "production_weighing": True,
                "print_queue": True,
                "inventory": True,
                "assembly_returns": True,
                "assembly_dispatch": False,
            },
            "supported": [
                "production_weighing",
                "print_queue",
                "inventory",
                "assembly_returns",
                "assembly_dispatch",
            ],
        },
        {
            "station_id": "E2",
            "revision": 0,
            "features": {
                "production_weighing": False,
                "print_queue": False,
                "inventory": True,
                "assembly_returns": True,
                "assembly_dispatch": True,
            },
            "supported": ["inventory", "assembly_returns", "assembly_dispatch"],
        },
    ])

    # The table is reachable only through the backend service. Keep RLS
    # forced and remove direct PostgREST/Supabase role access; deployment owns
    # the narrowly scoped runtime grant for the API database role.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        schema = bind.execute(sa.text("SELECT current_schema()")).scalar_one()
        quoted_schema = bind.dialect.identifier_preparer.quote(schema)
        qualified = f"{quoted_schema}.scm_estacion_acceso"
        op.execute(sa.text(f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"""
            CREATE POLICY scm_estacion_acceso_backend_access
            ON {qualified} FOR ALL TO PUBLIC
            USING (true) WITH CHECK (true)
        """))
        op.execute(sa.text(f"REVOKE ALL PRIVILEGES ON TABLE {qualified} FROM PUBLIC"))
        op.execute(sa.text(f"""
            DO $body$
            BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                REVOKE ALL PRIVILEGES ON TABLE {qualified} FROM anon;
              END IF;
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                REVOKE ALL PRIVILEGES ON TABLE {qualified} FROM authenticated;
              END IF;
            END
            $body$;
        """))


def downgrade():
    op.drop_table("scm_estacion_acceso")
