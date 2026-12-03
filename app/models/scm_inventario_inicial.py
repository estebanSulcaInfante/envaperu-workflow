"""Reference-only rows for the initial physical inventory projection.

These tables deliberately do not point at a balance, movement, session, or
reading. The API joins the manga to facts already recorded by production and
projects the current logistical custody without creating a second authority.
"""

from datetime import datetime, timezone

from app.extensions import db


def utc_now():
    return datetime.now(timezone.utc)


class ScmInventarioInicialManga(db.Model):
    __tablename__ = "scm_inventario_inicial_manga"
    __table_args__ = (
        db.Index("ix_scm_inventario_inicial_manga_zona", "zona_codigo"),
    )

    manga_id = db.Column(
        db.Integer,
        db.ForeignKey("scm_manga.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    zona_codigo = db.Column(db.String(64), nullable=True)
    fuente_tipo = db.Column(db.String(64), nullable=True)
    fuente_referencia = db.Column(db.String(160), nullable=True)
    evidencia_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=db.func.now(),
    )

    manga = db.relationship("ScmManga")


class ScmInventarioInicialPendiente(db.Model):
    """Informative piece/OF row with no physical manga or inventory effect."""

    __tablename__ = "scm_inventario_inicial_pendiente"
    __table_args__ = (
        db.Index("ix_scm_inventario_inicial_pendiente_pieza", "pieza_id"),
        db.Index("ix_scm_inventario_inicial_pendiente_zona", "zona_codigo"),
        db.UniqueConstraint(
            "pieza_id", "of_codigo",
            name="uq_scm_inventario_inicial_pendiente_pieza_of",
        ),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    pieza_id = db.Column(
        db.Integer,
        db.ForeignKey("pieza.id", ondelete="RESTRICT"),
        nullable=False,
    )
    of_codigo = db.Column(db.String(32), nullable=False)
    zona_codigo = db.Column(db.String(64), nullable=True)
    fuente_tipo = db.Column(db.String(64), nullable=True)
    fuente_referencia = db.Column(db.String(160), nullable=True)
    evidencia_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=db.func.now(),
    )

    pieza = db.relationship("Pieza")
