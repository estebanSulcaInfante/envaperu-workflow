"""Append-only report attribution for a final KG manga already withdrawn."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Uuid

from app.extensions import db


def utc_now():
    return datetime.now(timezone.utc)


class ScmCorreccionReporteRetiroKg(db.Model):
    """A report-only overlay; it never rewrites custody or production facts."""

    __tablename__ = "scm_correccion_reporte_retiro_kg"
    __table_args__ = (
        db.CheckConstraint(
            "estado = 'APLICADA'",
            name="ck_scm_correccion_reporte_retiro_kg_estado",
        ),
        db.UniqueConstraint(
            "public_id", name="uq_scm_correccion_reporte_retiro_kg_public"
        ),
        db.UniqueConstraint(
            "manga_id", name="uq_scm_correccion_reporte_retiro_kg_manga"
        ),
        db.UniqueConstraint(
            "operation_id", name="uq_scm_correccion_reporte_retiro_kg_operation"
        ),
        db.Index(
            "ix_scm_correccion_reporte_retiro_kg_destino",
            "destino_trabajo_ot_id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    public_id = db.Column(Uuid(as_uuid=True), nullable=False, default=uuid.uuid4)
    manga_id = db.Column(
        db.Integer, db.ForeignKey("scm_manga.id", ondelete="RESTRICT"), nullable=False
    )
    pesaje_id = db.Column(
        db.Integer, db.ForeignKey("scm_pesaje_manga.id", ondelete="RESTRICT"), nullable=False
    )
    unidad_id = db.Column(
        Uuid(as_uuid=True), db.ForeignKey("scm_unidad_fisica_kg.id", ondelete="RESTRICT"), nullable=False
    )
    retiro_id = db.Column(
        Uuid(as_uuid=True), db.ForeignKey("scm_retiro_armado_kg.id", ondelete="RESTRICT"), nullable=False
    )
    retiro_item_id = db.Column(
        Uuid(as_uuid=True), db.ForeignKey("scm_retiro_armado_kg_item.id", ondelete="RESTRICT"), nullable=False
    )
    origen_ot_id = db.Column(
        db.Integer, db.ForeignKey("registro_diario_produccion.id", ondelete="RESTRICT"), nullable=False
    )
    origen_trabajo_ot_id = db.Column(
        Uuid(as_uuid=True), db.ForeignKey("scm_trabajo_ot.id", ondelete="RESTRICT"), nullable=False
    )
    destino_ot_id = db.Column(
        db.Integer, db.ForeignKey("registro_diario_produccion.id", ondelete="RESTRICT"), nullable=False
    )
    destino_trabajo_ot_id = db.Column(
        Uuid(as_uuid=True), db.ForeignKey("scm_trabajo_ot.id", ondelete="RESTRICT"), nullable=False
    )
    manga_version_observada = db.Column(db.Integer, nullable=False)
    motivo = db.Column(db.String(500), nullable=False)
    evidencia_json = db.Column(db.JSON, nullable=False, default=dict, server_default="{}")
    actor_id = db.Column(
        db.Integer, db.ForeignKey("trabajador.id", ondelete="RESTRICT"), nullable=False
    )
    operation_id = db.Column(
        Uuid(as_uuid=True), db.ForeignKey("scm_operacion.operation_id", ondelete="RESTRICT"), nullable=False
    )
    estado = db.Column(db.String(16), nullable=False, default="APLICADA", server_default="APLICADA")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, server_default=db.func.now())

    manga = db.relationship("ScmManga")
    pesaje = db.relationship("ScmPesajeManga")
    unidad = db.relationship("ScmUnidadFisicaKg")
    retiro = db.relationship("ScmRetiroArmadoKg")
    retiro_item = db.relationship("ScmRetiroArmadoKgItem")
    origen_ot = db.relationship("RegistroDiarioProduccion", foreign_keys=[origen_ot_id])
    origen_trabajo = db.relationship("ScmTrabajoOt", foreign_keys=[origen_trabajo_ot_id])
    destino_ot = db.relationship("RegistroDiarioProduccion", foreign_keys=[destino_ot_id])
    destino_trabajo = db.relationship("ScmTrabajoOt", foreign_keys=[destino_trabajo_ot_id])
    actor = db.relationship("Trabajador")
    operacion = db.relationship("ScmOperacion")

    def to_dict(self):
        return {
            "id": str(self.public_id),
            "manga_id": str(self.manga.public_id) if self.manga else None,
            "pesaje_id": self.pesaje_id,
            "unidad_id": str(self.unidad_id),
            "retiro_id": str(self.retiro_id),
            "retiro_item_id": str(self.retiro_item_id),
            "origen": {
                "ot_id": self.origen_ot_id,
                "ot_codigo": self.origen_ot.codigo_ot if self.origen_ot else None,
                "trabajo_id": str(self.origen_trabajo_ot_id),
                "trabajo_codigo": self.origen_trabajo.codigo if self.origen_trabajo else None,
            },
            "destino": {
                "ot_id": self.destino_ot_id,
                "ot_codigo": self.destino_ot.codigo_ot if self.destino_ot else None,
                "trabajo_id": str(self.destino_trabajo_ot_id),
                "trabajo_codigo": self.destino_trabajo.codigo if self.destino_trabajo else None,
            },
            "manga_version_observada": self.manga_version_observada,
            "motivo": self.motivo,
            "evidencia": self.evidencia_json,
            "actor_id": self.actor_id,
            "operation_id": str(self.operation_id),
            "estado": self.estado,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "solo_reporte": True,
        }
