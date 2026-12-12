from datetime import datetime, timezone

from app.extensions import db


def utc_now():
    return datetime.now(timezone.utc)


class ScmEstacionAcceso(db.Model):
    """Feature visibility configured centrally for each operational station."""

    __tablename__ = "scm_estacion_acceso"
    __table_args__ = (
        db.CheckConstraint("revision >= 0", name="ck_scm_estacion_acceso_revision"),
    )

    station_id = db.Column(db.String(2), primary_key=True)
    revision = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    features = db.Column(db.JSON, nullable=False)
    supported = db.Column(db.JSON, nullable=False)
    updated_by_id = db.Column(
        db.Integer,
        db.ForeignKey("trabajador.id", ondelete="RESTRICT"),
        nullable=True,
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=db.func.now(),
    )

    updated_by = db.relationship("Trabajador", foreign_keys=[updated_by_id])

    def to_dict(self):
        return {
            "station_id": self.station_id,
            "revision": self.revision,
            "features": dict(self.features or {}),
            "supported": list(self.supported or []),
        }
