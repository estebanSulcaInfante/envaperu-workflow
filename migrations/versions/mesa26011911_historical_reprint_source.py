"""Allow the durable print ledger to carry validated historical mangas."""

from alembic import op
import sqlalchemy as sa


revision = "mesa26011911"
down_revision = "mesa26011910"
branch_labels = None
depends_on = None


ITEM_SHAPE = (
    "(source_label_id IS NOT NULL AND source_historical_manga_id IS NULL "
    "AND manga_id IS NOT NULL AND weighing_id IS NOT NULL) OR "
    "(source_label_id IS NULL AND source_historical_manga_id IS NOT NULL "
    "AND manga_id IS NULL AND weighing_id IS NULL)"
)


def upgrade():
    op.add_column(
        "scm_postpesaje_reprint_item",
        sa.Column("source_historical_manga_id", sa.Uuid(), nullable=True),
    )
    op.alter_column(
        "scm_postpesaje_reprint_item", "source_label_id", nullable=True
    )
    op.alter_column(
        "scm_postpesaje_reprint_item", "manga_id", nullable=True
    )
    op.alter_column(
        "scm_postpesaje_reprint_item", "weighing_id", nullable=True
    )
    op.create_foreign_key(
        "fk_scm_postpesaje_reprint_item_historical_manga",
        "scm_postpesaje_reprint_item",
        "scm_manga_historica",
        ["source_historical_manga_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_scm_postpesaje_reprint_item_historical_source",
        "scm_postpesaje_reprint_item",
        ["request_id", "source_historical_manga_id"],
    )
    op.create_check_constraint(
        "ck_scm_postpesaje_reprint_item_source_shape",
        "scm_postpesaje_reprint_item",
        ITEM_SHAPE,
    )


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT COUNT(*) FROM scm_postpesaje_reprint_item "
        "WHERE source_historical_manga_id IS NOT NULL"
    )).scalar_one():
        raise RuntimeError(
            "downgrade bloqueado: existen reimpresiones historicas"
        )
    op.drop_constraint(
        "ck_scm_postpesaje_reprint_item_source_shape",
        "scm_postpesaje_reprint_item",
        type_="check",
    )
    op.drop_constraint(
        "uq_scm_postpesaje_reprint_item_historical_source",
        "scm_postpesaje_reprint_item",
        type_="unique",
    )
    op.drop_constraint(
        "fk_scm_postpesaje_reprint_item_historical_manga",
        "scm_postpesaje_reprint_item",
        type_="foreignkey",
    )
    op.drop_column(
        "scm_postpesaje_reprint_item", "source_historical_manga_id"
    )
    op.alter_column(
        "scm_postpesaje_reprint_item", "source_label_id", nullable=False
    )
    op.alter_column(
        "scm_postpesaje_reprint_item", "manga_id", nullable=False
    )
    op.alter_column(
        "scm_postpesaje_reprint_item", "weighing_id", nullable=False
    )
