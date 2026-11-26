"""Persist central station-2 reweigh observations.

Revision ID: mesa26011913
Revises: mesa26011912
"""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011913"
down_revision = "mesa26011912"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scm_mesa_inventario_repesaje",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("sesion_id", sa.Uuid(), nullable=False),
        sa.Column("manga_id", sa.Uuid(), nullable=False),
        sa.Column("zona_hallazgo", sa.String(length=64), nullable=False),
        sa.Column("bruto_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("tara_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("neto_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("neto_anterior_kg", sa.Numeric(15, 3), nullable=False),
        sa.Column("lectura_id", sa.String(length=120), nullable=False),
        sa.Column("station_id", sa.String(length=80), nullable=False),
        sa.Column("captura_base", sa.String(length=2), nullable=True),
        sa.Column("captura_kg", sa.Numeric(15, 3), nullable=True),
        sa.Column("captura_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("label_id", sa.String(length=80), nullable=True),
        sa.Column("qr_value", sa.String(length=512), nullable=True),
        sa.Column("turno", sa.String(length=80), nullable=True),
        sa.Column("pieza_snapshot", sa.String(length=160), nullable=True),
        sa.Column("color_snapshot", sa.String(length=160), nullable=True),
        sa.Column("unidad_version", sa.Integer(), nullable=True),
        sa.Column("existencia_id_snapshot", sa.Uuid(), nullable=True),
        sa.Column("existencia_version", sa.Integer(), nullable=True),
        sa.Column("clave", sa.String(length=120), nullable=False),
        sa.Column("estado", sa.String(length=16), nullable=False, server_default="PENDIENTE"),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("aprobada_por_id", sa.Integer(), nullable=True),
        sa.Column("aprobada_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("operation_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["sesion_id"], ["scm_mesa_inventario_sesion.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["manga_id"], ["scm_mesa_inventario_manga.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["actor_id"], ["trabajador.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["aprobada_por_id"], ["trabajador.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["operation_id"], ["scm_operacion.operation_id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("clave", name="uq_mesa_inv_repesaje_clave"),
        sa.UniqueConstraint("station_id", "lectura_id", name="uq_mesa_inv_repesaje_capture"),
        sa.CheckConstraint("estado IN ('PENDIENTE', 'APROBADO', 'ANULADO')", name="ck_mesa_inv_repesaje_estado"),
    )
    op.create_index(
        "ix_mesa_inv_repesaje_sesion_manga",
        "scm_mesa_inventario_repesaje",
        ["sesion_id", "manga_id", "created_at"],
    )


def downgrade():
    op.drop_index("ix_mesa_inv_repesaje_sesion_manga", table_name="scm_mesa_inventario_repesaje")
    op.drop_table("scm_mesa_inventario_repesaje")
