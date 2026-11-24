"""Administrative identity for a historically delivered manga.

This model is intentionally not a subclass of :class:`ScmManga`.  A historic
documentary weighing is the sole source for its kg values and this identity
does not create a production weighing, stock unit, movement, reservation or
order of assembly.  The row is an immutable-looking audit projection of the
explicit administrative declaration that the physical bag was already
delivered to Armado.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Uuid

from app.extensions import db


def utc_now():
    return datetime.now(timezone.utc)


def _isoformat(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class ScmMangaHistorica(db.Model):
    __tablename__ = "scm_manga_historica"
    __table_args__ = (
        db.CheckConstraint(
            "estado_logistico = 'RETIRADA_ARMADO'",
            name="ck_scm_manga_historica_estado_logistico",
        ),
        db.CheckConstraint(
            "secuencia_ot > 0",
            name="ck_scm_manga_historica_secuencia",
        ),
        db.CheckConstraint(
            "peso_bruto_kg > 0 AND tara_kg >= 0 AND peso_neto_kg > 0",
            name="ck_scm_manga_historica_pesos_positivos",
        ),
        db.CheckConstraint(
            "peso_neto_kg = peso_bruto_kg - tara_kg",
            name="ck_scm_manga_historica_neto",
        ),
        db.UniqueConstraint("codigo", name="uq_scm_manga_historica_codigo"),
        db.UniqueConstraint(
            "pesaje_historico_id",
            name="uq_scm_manga_historica_pesaje",
        ),
        db.UniqueConstraint(
            "ot_id",
            "secuencia_ot",
            name="uq_scm_manga_historica_ot_secuencia",
        ),
        db.Index(
            "ix_scm_manga_historica_ot",
            "ot_id",
            "secuencia_ot",
        ),
        db.Index(
            "ix_scm_manga_historica_articulo",
            "articulo_scm_id",
            "fecha_local_pesaje",
        ),
    )

    # The public identity is a UUID rather than the internal sequence of the
    # ordinary manga table.  It remains stable for QR/ficha consumers.
    id = db.Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    codigo = db.Column(db.String(80), nullable=False)
    pesaje_historico_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "scm_pesaje_historico_documental.id",
            name="fk_scm_manga_historica_pesaje",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    operation_id = db.Column(
        Uuid(as_uuid=True),
        db.ForeignKey(
            "scm_operacion.operation_id",
            name="fk_scm_manga_historica_operation",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    actor_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "trabajador.id",
            name="fk_scm_manga_historica_actor",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    trabajo_ot_id = db.Column(
        Uuid(as_uuid=True),
        db.ForeignKey("scm_trabajo_ot.id", ondelete="RESTRICT"),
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
    ot_id = db.Column(
        db.Integer,
        db.ForeignKey("registro_diario_produccion.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ot_codigo = db.Column(db.String(32), nullable=False)
    of_codigo = db.Column(db.String(32), nullable=False)
    secuencia_ot = db.Column(db.Integer, nullable=False)
    articulo_codigo = db.Column(db.String(64), nullable=False)
    articulo_nombre = db.Column(db.String(200), nullable=False)
    fecha_local_pesaje = db.Column(db.Date, nullable=False)
    fecha_operativa = db.Column(db.Date, nullable=False)
    turno = db.Column(db.String(8), nullable=False)
    peso_bruto_kg = db.Column(db.Numeric(15, 3), nullable=False)
    tara_kg = db.Column(db.Numeric(15, 3), nullable=False)
    peso_neto_kg = db.Column(db.Numeric(15, 3), nullable=False)
    fuente_documental_id = db.Column(db.String(160), nullable=False)
    linea_fuente = db.Column(db.String(120), nullable=False)
    motivo = db.Column(db.String(500), nullable=False)
    estado_logistico = db.Column(
        db.String(24), nullable=False, default="RETIRADA_ARMADO",
        server_default="RETIRADA_ARMADO",
    )
    # The date of physical delivery was not observed in the evidence.  Keep
    # it nullable instead of replacing it with the administrative timestamp.
    fecha_entrega_observada = db.Column(db.Date, nullable=True)
    registrada_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=db.func.now(),
    )

    pesaje_historico = db.relationship("ScmPesajeHistoricoDocumental")
    operacion = db.relationship("ScmOperacion")
    actor = db.relationship("Trabajador")
    trabajo = db.relationship("ScmTrabajoOt")
    salida = db.relationship("ScmOrdenOperacionSalida")
    articulo = db.relationship("ScmArticulo")
    ot = db.relationship("RegistroDiarioProduccion")

    @staticmethod
    def _decimal(value):
        return format(value, "f") if value is not None else None

    def to_dict(self):
        return {
            "id": str(self.id),
            "codigo": self.codigo,
            "origen": "PESAJE_HISTORICO_DOCUMENTAL",
            "estado_logistico": self.estado_logistico,
            "pesaje_historico_id": self.pesaje_historico_id,
            "operation_id": str(self.operation_id),
            "of_codigo": self.of_codigo,
            "ot_codigo": self.ot_codigo,
            "articulo_codigo": self.articulo_codigo,
            "articulo_nombre": self.articulo_nombre,
            "peso_neto_kg": self._decimal(self.peso_neto_kg),
            "peso_bruto_kg": self._decimal(self.peso_bruto_kg),
            "tara_kg": self._decimal(self.tara_kg),
            "fecha_local_pesaje": (
                self.fecha_local_pesaje.isoformat()
                if self.fecha_local_pesaje else None
            ),
            "fecha_operativa": (
                self.fecha_operativa.isoformat() if self.fecha_operativa else None
            ),
            "fecha_entrega_observada": (
                self.fecha_entrega_observada.isoformat()
                if self.fecha_entrega_observada else None
            ),
            "fuente_documental_id": self.fuente_documental_id,
            "linea_fuente": self.linea_fuente,
            "turno": self.turno,
            "registrada_at": (
                _isoformat(self.registrada_at)
            ),
            "motivo": self.motivo,
        }
