"""Validate historical KG evidence without creating productive facts."""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011909"
down_revision = "mesa26011908"
branch_labels = None
depends_on = None

CAPABILITY = "PESAJE_HISTORICO_VALIDAR_DOCUMENTAL"
CAPABILITY_MARKER = (
    "Creada por mesa26011909 para validar evidencia historica documental."
)


def upgrade():
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column(
            "disposicion",
            sa.String(length=24),
            nullable=False,
            server_default="SOLO_DOCUMENTAL",
        ),
    )
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column("validada_por_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column("validacion_operation_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column(
            "validada_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column("motivo_validacion", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "scm_pesaje_historico_documental",
        sa.Column("retiro_armado_item_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_scm_pesaje_historico_validada_por",
        "scm_pesaje_historico_documental",
        "trabajador",
        ["validada_por_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_scm_pesaje_historico_validacion_operation",
        "scm_pesaje_historico_documental",
        "scm_operacion",
        ["validacion_operation_id"],
        ["operation_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_scm_pesaje_historico_retiro_armado_item",
        "scm_pesaje_historico_documental",
        "scm_retiro_armado_kg_item",
        ["retiro_armado_item_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_scm_pesaje_historico_validation_operation",
        "scm_pesaje_historico_documental",
        ["validacion_operation_id"],
    )
    op.drop_constraint(
        "ck_scm_pesaje_historico_estado",
        "scm_pesaje_historico_documental",
        type_="check",
    )
    op.create_check_constraint(
        "ck_scm_pesaje_historico_estado",
        "scm_pesaje_historico_documental",
        "estado IN ('PENDIENTE_REVISION', 'VALIDADA_DOCUMENTAL')",
    )
    op.create_check_constraint(
        "ck_scm_pesaje_historico_disposicion",
        "scm_pesaje_historico_documental",
        "disposicion IN ('SOLO_DOCUMENTAL', 'EN_STOCK_VERIFICADO')",
    )
    op.create_check_constraint(
        "ck_scm_pesaje_historico_validation_coherent",
        "scm_pesaje_historico_documental",
        "estado <> 'VALIDADA_DOCUMENTAL' OR ("
        "disposicion = 'SOLO_DOCUMENTAL' AND "
        "validada_por_id IS NOT NULL AND "
        "validacion_operation_id IS NOT NULL AND "
        "validada_at IS NOT NULL"
        ")",
    )
    op.create_check_constraint(
        "ck_scm_pesaje_historico_version",
        "scm_pesaje_historico_documental",
        "version > 0",
    )
    bind = op.get_bind()
    op.execute(sa.text("""
        INSERT INTO scm_capacidad (codigo, nombre, descripcion, activo)
        SELECT :code, 'Validar pesaje historico documental', :marker, true
        WHERE NOT EXISTS (
            SELECT 1 FROM scm_capacidad WHERE codigo = :code
        )
    """).bindparams(code=CAPABILITY, marker=CAPABILITY_MARKER))


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text("""
        SELECT COUNT(*) FROM scm_pesaje_historico_documental
        WHERE estado = 'VALIDADA_DOCUMENTAL'
    """)).scalar_one():
        raise RuntimeError(
            "downgrade bloqueado: existen validaciones documentales"
        )
    op.drop_constraint(
        "ck_scm_pesaje_historico_validation_coherent",
        "scm_pesaje_historico_documental",
        type_="check",
    )
    op.drop_constraint(
        "ck_scm_pesaje_historico_version",
        "scm_pesaje_historico_documental",
        type_="check",
    )
    op.drop_constraint(
        "ck_scm_pesaje_historico_disposicion",
        "scm_pesaje_historico_documental",
        type_="check",
    )
    op.drop_constraint(
        "ck_scm_pesaje_historico_estado",
        "scm_pesaje_historico_documental",
        type_="check",
    )
    op.create_check_constraint(
        "ck_scm_pesaje_historico_estado",
        "scm_pesaje_historico_documental",
        "estado = 'PENDIENTE_REVISION'",
    )
    op.drop_constraint(
        "uq_scm_pesaje_historico_validation_operation",
        "scm_pesaje_historico_documental",
        type_="unique",
    )
    op.drop_constraint(
        "fk_scm_pesaje_historico_retiro_armado_item",
        "scm_pesaje_historico_documental",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_scm_pesaje_historico_validacion_operation",
        "scm_pesaje_historico_documental",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_scm_pesaje_historico_validada_por",
        "scm_pesaje_historico_documental",
        type_="foreignkey",
    )
    for name in (
        "retiro_armado_item_id",
        "motivo_validacion",
        "validada_at",
        "validacion_operation_id",
        "validada_por_id",
        "version",
        "disposicion",
    ):
        op.drop_column("scm_pesaje_historico_documental", name)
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
                "downgrade bloqueado: la capacidad documental ya fue asignada"
            )
        op.execute(sa.text("""
            DELETE FROM scm_capacidad
            WHERE id = :capability_id AND descripcion = :marker
        """).bindparams(
            capability_id=capability["id"], marker=CAPABILITY_MARKER,
        ))
