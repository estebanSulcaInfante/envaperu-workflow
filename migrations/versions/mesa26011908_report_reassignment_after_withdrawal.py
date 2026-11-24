"""Audit-only report attribution for a final KG manga already withdrawn."""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011908"
down_revision = "mesa26011907"
branch_labels = None
depends_on = None

CAPABILITY = "MANGA_REATRIBUIR_REPORTE_RETIRADO"
CAPABILITY_MARKER = "Creada por mesa26011908 para reatribucion de reportes KG retirados."


def upgrade():
    op.create_table(
        "scm_correccion_reporte_retiro_kg",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("public_id", sa.Uuid(), nullable=False),
        sa.Column("manga_id", sa.Integer(), nullable=False),
        sa.Column("pesaje_id", sa.Integer(), nullable=False),
        sa.Column("unidad_id", sa.Uuid(), nullable=False),
        sa.Column("retiro_id", sa.Uuid(), nullable=False),
        sa.Column("retiro_item_id", sa.Uuid(), nullable=False),
        sa.Column("origen_ot_id", sa.Integer(), nullable=False),
        sa.Column("origen_trabajo_ot_id", sa.Uuid(), nullable=False),
        sa.Column("destino_ot_id", sa.Integer(), nullable=False),
        sa.Column("destino_trabajo_ot_id", sa.Uuid(), nullable=False),
        sa.Column("manga_version_observada", sa.Integer(), nullable=False),
        sa.Column("motivo", sa.String(length=500), nullable=False),
        sa.Column("evidencia_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("estado", sa.String(length=16), nullable=False, server_default="APLICADA"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("estado = 'APLICADA'", name="ck_scm_correccion_reporte_retiro_kg_estado"),
        sa.ForeignKeyConstraint(["manga_id"], ["scm_manga.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["pesaje_id"], ["scm_pesaje_manga.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["unidad_id"], ["scm_unidad_fisica_kg.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["retiro_id"], ["scm_retiro_armado_kg.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["retiro_item_id"], ["scm_retiro_armado_kg_item.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["origen_ot_id"], ["registro_diario_produccion.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["origen_trabajo_ot_id"], ["scm_trabajo_ot.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["destino_ot_id"], ["registro_diario_produccion.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["destino_trabajo_ot_id"], ["scm_trabajo_ot.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["actor_id"], ["trabajador.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["operation_id"], ["scm_operacion.operation_id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("public_id", name="uq_scm_correccion_reporte_retiro_kg_public"),
        sa.UniqueConstraint("manga_id", name="uq_scm_correccion_reporte_retiro_kg_manga"),
        sa.UniqueConstraint("operation_id", name="uq_scm_correccion_reporte_retiro_kg_operation"),
    )
    op.create_index(
        "ix_scm_correccion_reporte_retiro_kg_destino",
        "scm_correccion_reporte_retiro_kg",
        ["destino_trabajo_ot_id"],
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        schema = bind.execute(sa.text("SELECT current_schema()")).scalar_one()
        quoted_schema = bind.dialect.identifier_preparer.quote(schema)
        qualified = f"{quoted_schema}.scm_correccion_reporte_retiro_kg"
        op.execute(sa.text(f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"""
            CREATE POLICY scm_correccion_reporte_retiro_backend_access
            ON {qualified} FOR ALL TO PUBLIC USING (true) WITH CHECK (true)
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
            CREATE FUNCTION scm_guard_report_reassignment_immutable()
            RETURNS trigger LANGUAGE plpgsql AS $fn$
            BEGIN
                RAISE EXCEPTION 'report reassignments are append-only';
            END;
            $fn$;
        """))
        op.execute(sa.text(f"""
            CREATE TRIGGER trg_scm_report_reassignment_immutable
            BEFORE UPDATE OR DELETE ON {qualified}
            FOR EACH ROW EXECUTE FUNCTION scm_guard_report_reassignment_immutable()
        """))
        op.execute(
            f"ALTER FUNCTION {quoted_schema}.scm_guard_report_reassignment_immutable() "
            f"SET search_path = pg_catalog, {quoted_schema}"
        )
        op.execute(sa.text(f"""
            REVOKE ALL PRIVILEGES ON FUNCTION
              {quoted_schema}.scm_guard_report_reassignment_immutable() FROM PUBLIC;
            DO $body$
            BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                REVOKE ALL PRIVILEGES ON FUNCTION
                  {quoted_schema}.scm_guard_report_reassignment_immutable() FROM anon;
              END IF;
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                REVOKE ALL PRIVILEGES ON FUNCTION
                  {quoted_schema}.scm_guard_report_reassignment_immutable() FROM authenticated;
              END IF;
            END
            $body$;
        """))
    op.execute(sa.text("""
        INSERT INTO scm_capacidad (codigo, nombre, descripcion, activo)
        SELECT :code, 'Reatribuir reportes de mangas KG retiradas', :marker, true
        WHERE NOT EXISTS (
            SELECT 1 FROM scm_capacidad WHERE codigo = :code
        )
    """).bindparams(code=CAPABILITY, marker=CAPABILITY_MARKER))


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT COUNT(*) FROM scm_correccion_reporte_retiro_kg"
    )).scalar_one():
        raise RuntimeError(
            "downgrade bloqueado: existen correcciones de reporte aplicadas"
        )
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(
            "DROP TRIGGER IF EXISTS trg_scm_report_reassignment_immutable "
            "ON scm_correccion_reporte_retiro_kg"
        ))
        op.execute(sa.text(
            "DROP FUNCTION IF EXISTS scm_guard_report_reassignment_immutable()"
        ))
    op.drop_index(
        "ix_scm_correccion_reporte_retiro_kg_destino",
        table_name="scm_correccion_reporte_retiro_kg",
    )
    op.drop_table("scm_correccion_reporte_retiro_kg")
    capability = bind.execute(sa.text("""
        SELECT id, descripcion FROM scm_capacidad WHERE codigo = :code
    """), {"code": CAPABILITY}).mappings().first()
    if capability and capability["descripcion"] == CAPABILITY_MARKER:
        role_count = bind.execute(sa.text("""
            SELECT COUNT(*) FROM scm_rol_capacidad
            WHERE capacidad_id = :capability_id
        """), {"capability_id": capability["id"]}).scalar_one()
        if role_count:
            raise RuntimeError("downgrade bloqueado: la capacidad ya fue asignada")
        op.execute(sa.text("""
            DELETE FROM scm_capacidad
            WHERE id = :capability_id AND descripcion = :marker
        """).bindparams(
            capability_id=capability["id"], marker=CAPABILITY_MARKER,
        ))
