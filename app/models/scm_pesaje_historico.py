"""Evidencia documental de pesajes históricos capturados fuera de estación.

These rows are deliberately separate from ``ScmPesajeManga``.  They preserve
what was transcribed and its audit trail without making a production weighing,
inventory movement, label or manga.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Uuid

from app.extensions import db


def utc_now():
    return datetime.now(timezone.utc)


class ScmPesajeHistoricoDocumental(db.Model):
    __tablename__ = "scm_pesaje_historico_documental"
    __table_args__ = (
        db.CheckConstraint(
            "peso_bruto_kg > 0 AND tara_kg >= 0 AND peso_neto_kg > 0",
            name="ck_scm_pesaje_historico_pesos_positivos",
        ),
        db.CheckConstraint(
            "peso_neto_kg = peso_bruto_kg - tara_kg",
            name="ck_scm_pesaje_historico_neto",
        ),
        db.CheckConstraint(
            "estado = 'PENDIENTE_REVISION'",
            name="ck_scm_pesaje_historico_estado",
        ),
        db.CheckConstraint(
            "turno IN ('DIA', 'NOCHE')",
            name="ck_scm_pesaje_historico_turno",
        ),
        db.UniqueConstraint(
            "public_id", name="uq_scm_pesaje_historico_public_id"
        ),
        db.UniqueConstraint(
            "operation_id", name="uq_scm_pesaje_historico_operation"
        ),
        db.UniqueConstraint(
            "fuente_documental_id", "linea_fuente",
            name="uq_scm_pesaje_historico_evidence_line",
        ),
        db.Index(
            "ix_scm_pesaje_historico_trabajo_fecha",
            "trabajo_ot_id", "fecha_local_pesaje",
        ),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    public_id = db.Column(Uuid(as_uuid=True), nullable=False, default=uuid.uuid4)
    operation_id = db.Column(
        Uuid(as_uuid=True),
        db.ForeignKey("scm_operacion.operation_id", ondelete="RESTRICT"),
        nullable=False,
    )
    actor_id = db.Column(
        db.Integer,
        db.ForeignKey("trabajador.id", ondelete="RESTRICT"),
        nullable=False,
    )
    trabajo_ot_id = db.Column(
        Uuid(as_uuid=True),
        db.ForeignKey("scm_trabajo_ot.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ot_id = db.Column(
        db.Integer,
        db.ForeignKey("registro_diario_produccion.id", ondelete="RESTRICT"),
        nullable=False,
    )
    salida_id = db.Column(
        Uuid(as_uuid=True),
        db.ForeignKey("scm_orden_operacion_salida.id", ondelete="RESTRICT"),
        nullable=False,
    )
    articulo_scm_id = db.Column(
        db.Integer,
        db.ForeignKey("scm_articulo.id", ondelete="RESTRICT"),
        nullable=False,
    )
    fecha_local_pesaje = db.Column(db.Date, nullable=False)
    turno = db.Column(db.String(8), nullable=False)
    peso_bruto_kg = db.Column(db.Numeric(15, 3), nullable=False)
    tara_kg = db.Column(db.Numeric(15, 3), nullable=False)
    peso_neto_kg = db.Column(db.Numeric(15, 3), nullable=False)
    # These are identifiers in the source document, not SCM manga identity.
    # They make duplicate evidence lines detectable independently of HTTP
    # idempotency and remain stable if the descriptive text changes.
    fuente_documental_id = db.Column(db.String(160), nullable=False)
    linea_fuente = db.Column(db.String(120), nullable=False)
    motivo = db.Column(db.String(500), nullable=False)
    estado = db.Column(
        db.String(24),
        nullable=False,
        default="PENDIENTE_REVISION",
        server_default="PENDIENTE_REVISION",
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=db.func.now(),
    )

    operacion = db.relationship("ScmOperacion")
    actor = db.relationship("Trabajador")
    trabajo = db.relationship("ScmTrabajoOt")
    ot = db.relationship("RegistroDiarioProduccion")
    salida = db.relationship("ScmOrdenOperacionSalida")
    articulo = db.relationship("ScmArticulo")

    def to_dict(self):
        def decimal(value):
            return format(value, "f") if value is not None else None

        return {
            "id": str(self.public_id),
            "operation_id": str(self.operation_id),
            "actor_id": self.actor_id,
            "trabajo_ot_id": str(self.trabajo_ot_id),
            "ot_id": self.ot_id,
            "salida_id": str(self.salida_id),
            "articulo_scm_id": self.articulo_scm_id,
            "fecha_local_pesaje": self.fecha_local_pesaje.isoformat(),
            "turno": self.turno,
            "peso_bruto_kg": decimal(self.peso_bruto_kg),
            "tara_kg": decimal(self.tara_kg),
            "peso_neto_kg": decimal(self.peso_neto_kg),
            "fuente_documental_id": self.fuente_documental_id,
            "linea_fuente": self.linea_fuente,
            "motivo": self.motivo,
            "estado": self.estado,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "sin_pesaje_final_ni_inventario": True,
        }
