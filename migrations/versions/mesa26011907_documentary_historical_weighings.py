"""Capture historical weighing evidence without promoting production facts."""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011907"
down_revision = "mesa26011906"
branch_labels = None
depends_on = None

CAPABILITY = "PESAJE_HISTORICO_REGISTRAR"
CAPABILITY_MARKER = "Creada por mesa26011907 para captura documental historica."


def upgrade():
    op.create_table(
        "scm_pesaje_historico_documental",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("public_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("trabajo_ot_id", sa.Uuid(), nullable=False),
        sa.Column("ot_id", sa.Integer(), nullable=False),
        sa.Column("salida_id", sa.Uuid(), nullable=False),
        sa.Column("articulo_scm_id", sa.Integer(), nullable=False),
        sa.Column("fecha_local_pesaje", sa.Date(), nullable=False),
        sa.Column("turno", sa.String(length=8), nullable=False),
        sa.Column("peso_bruto_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("tara_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("peso_neto_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("fuente_documental_id", sa.String(length=160), nullable=False),
        sa.Column("linea_fuente", sa.String(length=120), nullable=False),
        sa.Column("motivo", sa.String(length=500), nullable=False),
        sa.Column(
            "estado", sa.String(length=24), nullable=False,
            server_default="PENDIENTE_REVISION",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "peso_bruto_kg > 0 AND tara_kg >= 0 AND peso_neto_kg > 0",
            name="ck_scm_pesaje_historico_pesos_positivos",
        ),
        sa.CheckConstraint(
            "peso_neto_kg = peso_bruto_kg - tara_kg",
            name="ck_scm_pesaje_historico_neto",
        ),
        sa.CheckConstraint(
            "estado = 'PENDIENTE_REVISION'",
            name="ck_scm_pesaje_historico_estado",
        ),
        sa.CheckConstraint(
            "turno IN ('DIA', 'NOCHE')",
            name="ck_scm_pesaje_historico_turno",
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"], ["scm_operacion.operation_id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["trabajador.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["trabajo_ot_id"], ["scm_trabajo_ot.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["ot_id"], ["registro_diario_produccion.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["salida_id"], ["scm_orden_operacion_salida.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["articulo_scm_id"], ["scm_articulo.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("public_id", name="uq_scm_pesaje_historico_public_id"),
        sa.UniqueConstraint("operation_id", name="uq_scm_pesaje_historico_operation"),
        sa.UniqueConstraint(
            "fuente_documental_id", "linea_fuente",
            name="uq_scm_pesaje_historico_evidence_line",
        ),
    )
    op.create_index(
        "ix_scm_pesaje_historico_trabajo_fecha",
        "scm_pesaje_historico_documental",
        ["trabajo_ot_id", "fecha_local_pesaje"],
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        schema = bind.execute(sa.text("SELECT current_schema()")).scalar_one()
        quoted_schema = bind.dialect.identifier_preparer.quote(schema)
        qualified = f"{quoted_schema}.scm_pesaje_historico_documental"
        op.execute(sa.text(f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"""
            CREATE POLICY scm_pesaje_historico_backend_access
            ON {qualified}
            FOR ALL TO PUBLIC USING (true) WITH CHECK (true)
        """))
        op.execute(sa.text(f"""
            REVOKE ALL PRIVILEGES ON TABLE {qualified} FROM PUBLIC;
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
    op.execute(sa.text("""
        INSERT INTO scm_capacidad (codigo, nombre, descripcion, activo)
        SELECT :code, 'Registrar pesaje historico documental', :marker, true
        WHERE NOT EXISTS (
            SELECT 1 FROM scm_capacidad WHERE codigo = :code
        )
    """).bindparams(code=CAPABILITY, marker=CAPABILITY_MARKER))


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT COUNT(*) FROM scm_pesaje_historico_documental"
    )).scalar_one():
        raise RuntimeError(
            "downgrade bloqueado: existen pesajes historicos documentales"
        )
    op.drop_index(
        "ix_scm_pesaje_historico_trabajo_fecha",
        table_name="scm_pesaje_historico_documental",
    )
    op.drop_table("scm_pesaje_historico_documental")
    capability = bind.execute(sa.text("""
        SELECT id, descripcion FROM scm_capacidad
        WHERE codigo = :code
    """), {"code": CAPABILITY}).mappings().first()
    if capability and capability["descripcion"] == CAPABILITY_MARKER:
        role_count = bind.execute(sa.text("""
            SELECT COUNT(*) FROM scm_rol_capacidad
            WHERE capacidad_id = :capability_id
        """), {"capability_id": capability["id"]}).scalar_one()
        if role_count:
            raise RuntimeError(
                "downgrade bloqueado: la capacidad historica ya fue asignada"
            )
        op.execute(sa.text("""
            DELETE FROM scm_capacidad
            WHERE id = :capability_id AND descripcion = :marker
        """).bindparams(
            capability_id=capability["id"], marker=CAPABILITY_MARKER,
        ))
