"""Create the audited identity of a documentary manga delivered to Armado."""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011910"
down_revision = "mesa26011909"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scm_manga_historica",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("codigo", sa.String(length=80), nullable=False),
        sa.Column("pesaje_historico_id", sa.Integer(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("trabajo_ot_id", sa.Uuid(), nullable=False),
        sa.Column("salida_id", sa.Uuid(), nullable=False),
        sa.Column("articulo_scm_id", sa.Integer(), nullable=False),
        sa.Column("ot_id", sa.Integer(), nullable=False),
        sa.Column("ot_codigo", sa.String(length=32), nullable=False),
        sa.Column("of_codigo", sa.String(length=32), nullable=False),
        sa.Column("secuencia_ot", sa.Integer(), nullable=False),
        sa.Column("articulo_codigo", sa.String(length=64), nullable=False),
        sa.Column("articulo_nombre", sa.String(length=200), nullable=False),
        sa.Column("fecha_local_pesaje", sa.Date(), nullable=False),
        sa.Column("fecha_operativa", sa.Date(), nullable=False),
        sa.Column("turno", sa.String(length=8), nullable=False),
        sa.Column("peso_bruto_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("tara_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("peso_neto_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("fuente_documental_id", sa.String(length=160), nullable=False),
        sa.Column("linea_fuente", sa.String(length=120), nullable=False),
        sa.Column("motivo", sa.String(length=500), nullable=False),
        sa.Column(
            "estado_logistico", sa.String(length=24), nullable=False,
            server_default="RETIRADA_ARMADO",
        ),
        sa.Column("fecha_entrega_observada", sa.Date(), nullable=True),
        sa.Column(
            "registrada_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "estado_logistico = 'RETIRADA_ARMADO'",
            name="ck_scm_manga_historica_estado_logistico",
        ),
        sa.CheckConstraint(
            "secuencia_ot > 0",
            name="ck_scm_manga_historica_secuencia",
        ),
        sa.CheckConstraint(
            "peso_bruto_kg > 0 AND tara_kg >= 0 AND peso_neto_kg > 0",
            name="ck_scm_manga_historica_pesos_positivos",
        ),
        sa.CheckConstraint(
            "peso_neto_kg = peso_bruto_kg - tara_kg",
            name="ck_scm_manga_historica_neto",
        ),
        sa.ForeignKeyConstraint(
            ["pesaje_historico_id"],
            ["scm_pesaje_historico_documental.id"],
            name="fk_scm_manga_historica_pesaje",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"], ["scm_operacion.operation_id"],
            name="fk_scm_manga_historica_operation", ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["trabajador.id"],
            name="fk_scm_manga_historica_actor", ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trabajo_ot_id"], ["scm_trabajo_ot.id"], ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["salida_id"], ["scm_orden_operacion_salida.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["articulo_scm_id"], ["scm_articulo.id"], ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["ot_id"], ["registro_diario_produccion.id"], ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("codigo", name="uq_scm_manga_historica_codigo"),
        sa.UniqueConstraint(
            "pesaje_historico_id", name="uq_scm_manga_historica_pesaje",
        ),
        sa.UniqueConstraint(
            "ot_id", "secuencia_ot",
            name="uq_scm_manga_historica_ot_secuencia",
        ),
    )
    op.create_index(
        "ix_scm_manga_historica_ot",
        "scm_manga_historica",
        ["ot_id", "secuencia_ot"],
    )
    op.create_index(
        "ix_scm_manga_historica_articulo",
        "scm_manga_historica",
        ["articulo_scm_id", "fecha_local_pesaje"],
    )

    # This table is only reachable through the backend service.  Keep RLS
    # forced and do not grant direct PUBLIC table access here; deployment
    # documentation owns the narrowly scoped runtime grants.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        schema = bind.execute(sa.text("SELECT current_schema()")).scalar_one()
        quoted_schema = bind.dialect.identifier_preparer.quote(schema)
        qualified = f"{quoted_schema}.scm_manga_historica"
        op.execute(sa.text(f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY"))
        # The policy is deliberately permissive only after the deployment
        # role receives an explicit table grant.  ACLs below remove direct
        # PUBLIC/anonymous/authenticated access; deployment owns role grants.
        op.execute(sa.text(f"""
            CREATE POLICY scm_manga_historica_backend_access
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
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT COUNT(*) FROM scm_manga_historica"
    )).scalar_one():
        raise RuntimeError(
            "downgrade bloqueado: existen identidades historicas de Armado"
        )
    op.drop_index(
        "ix_scm_manga_historica_articulo",
        table_name="scm_manga_historica",
    )
    op.drop_index(
        "ix_scm_manga_historica_ot",
        table_name="scm_manga_historica",
    )
    op.drop_table("scm_manga_historica")
