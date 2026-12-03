"""Reference-only historical manga inventory preload.

Revision ID: mesa26011914
Revises: mesa26011913
"""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011914"
down_revision = "mesa26011913"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scm_inventario_inicial_manga",
        sa.Column("manga_id", sa.Integer(), nullable=False),
        sa.Column("zona_codigo", sa.String(length=64), nullable=True),
        sa.Column("fuente_tipo", sa.String(length=64), nullable=True),
        sa.Column("fuente_referencia", sa.String(length=160), nullable=True),
        sa.Column("evidencia_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["manga_id"], ["scm_manga.id"], ondelete="RESTRICT", name="fk_scm_inventario_inicial_manga_manga"),
        sa.PrimaryKeyConstraint("manga_id"),
    )
    op.create_index("ix_scm_inventario_inicial_manga_zona", "scm_inventario_inicial_manga", ["zona_codigo"])
    op.create_table(
        "scm_inventario_inicial_pendiente",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("pieza_id", sa.Integer(), nullable=False),
        sa.Column("of_codigo", sa.String(length=32), nullable=False),
        sa.Column("zona_codigo", sa.String(length=64), nullable=True),
        sa.Column("fuente_tipo", sa.String(length=64), nullable=True),
        sa.Column("fuente_referencia", sa.String(length=160), nullable=True),
        sa.Column("evidencia_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["pieza_id"], ["pieza.id"], ondelete="RESTRICT", name="fk_scm_inventario_inicial_pendiente_pieza"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("pieza_id", "of_codigo", name="uq_scm_inventario_inicial_pendiente_pieza_of"),
    )
    op.create_index("ix_scm_inventario_inicial_pendiente_pieza", "scm_inventario_inicial_pendiente", ["pieza_id"])
    op.create_index("ix_scm_inventario_inicial_pendiente_zona", "scm_inventario_inicial_pendiente", ["zona_codigo"])


def downgrade():
    op.drop_index("ix_scm_inventario_inicial_pendiente_zona", table_name="scm_inventario_inicial_pendiente")
    op.drop_index("ix_scm_inventario_inicial_pendiente_pieza", table_name="scm_inventario_inicial_pendiente")
    op.drop_table("scm_inventario_inicial_pendiente")
    op.drop_index("ix_scm_inventario_inicial_manga_zona", table_name="scm_inventario_inicial_manga")
    op.drop_table("scm_inventario_inicial_manga")
