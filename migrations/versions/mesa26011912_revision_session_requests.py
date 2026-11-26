"""Persist named-count revision requests and their approved movements.

Revision ID: mesa26011912
Revises: mesa26011911
"""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011912"
down_revision = "mesa26011911"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scm_mesa_inventario_revision_solicitud",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("sesion_id", sa.Uuid(), nullable=False),
        sa.Column("estado", sa.String(length=16), nullable=False, server_default="SOLICITADA"),
        sa.Column("version_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("evidence_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("resultado_aprobado_json", sa.JSON(), nullable=True),
        sa.Column("solicitada_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("solicitada_por_id", sa.Integer(), nullable=False),
        sa.Column("aprobada_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("aprobada_por_id", sa.Integer(), nullable=True),
        sa.Column("motivo", sa.String(length=240), nullable=True),
        sa.Column("cobertura", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("movimientos_revisados", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("busqueda", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("codigos_json", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("comprobante", sa.String(length=120), nullable=True),
        sa.Column("operation_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["sesion_id"], ["scm_mesa_inventario_sesion.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["solicitada_por_id"], ["trabajador.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["aprobada_por_id"], ["trabajador.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["operation_id"], ["scm_operacion.operation_id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("sesion_id", name="uq_mesa_inv_revision_solicitud_sesion"),
        sa.CheckConstraint("estado IN ('SOLICITADA', 'APROBADA', 'INVALIDADA')", name="ck_mesa_inv_revision_solicitud_estado"),
    )
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("scm_mesa_inventario_movimiento", recreate="always") as batch:
            batch.add_column(sa.Column("revision_solicitud_id", sa.Uuid(), nullable=True))
            batch.create_foreign_key(
                "fk_mesa_inv_mov_revision_solicitud",
                "scm_mesa_inventario_revision_solicitud",
                ["revision_solicitud_id"], ["id"], ondelete="RESTRICT",
            )
    else:
        op.add_column("scm_mesa_inventario_movimiento", sa.Column("revision_solicitud_id", sa.Uuid(), nullable=True))
        op.create_foreign_key("fk_mesa_inv_mov_revision_solicitud", "scm_mesa_inventario_movimiento", "scm_mesa_inventario_revision_solicitud", ["revision_solicitud_id"], ["id"], ondelete="RESTRICT")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("scm_mesa_inventario_movimiento", recreate="always") as batch:
            batch.drop_constraint("fk_mesa_inv_mov_revision_solicitud", type_="foreignkey")
            batch.drop_column("revision_solicitud_id")
    else:
        op.drop_constraint("fk_mesa_inv_mov_revision_solicitud", "scm_mesa_inventario_movimiento", type_="foreignkey")
        op.drop_column("scm_mesa_inventario_movimiento", "revision_solicitud_id")
    op.drop_table("scm_mesa_inventario_revision_solicitud")
