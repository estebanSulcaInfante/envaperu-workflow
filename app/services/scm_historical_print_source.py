"""Build the immutable print source for a validated historical manga.

This adapter deliberately has no dependency on label, capture, station or
inventory services.  It reads the documentary weighing as the authority and
rejects a historical identity whose stored snapshot no longer matches it.
"""

import hashlib
import json
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select

from app.models.scm_manga_historica import ScmMangaHistorica
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_service_support import ScmServiceError


RENDERER_VERSION = "PESAJE_HISTORICO_COPY_TSPL_2"


def _hash(value):
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def _decimal(value):
    return format(Decimal(value), "f") if value is not None else None


def _maquinista(manga):
    workers = {
        assignment.trabajador_id: assignment.trabajador
        for assignment in manga.trabajo.asignaciones_personal
        if assignment.estado != "CANCELADA"
    }
    if not workers:
        worker = manga.ot.maquinista_previsto
    elif len(workers) == 1:
        worker = next(iter(workers.values()))
    else:
        return None
    return worker.nombre_completo if worker else None


def get_historical_print_source(session, historical_manga_id):
    """Return ``(payload, snapshot, payload_hash)`` for a valid history row."""
    try:
        parsed = UUID(str(historical_manga_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise ScmServiceError(
            "INVALID_UUID",
            "manga_historica_id debe ser UUID valido.",
            status_code=422,
        ) from error
    manga = session.scalar(
        select(ScmMangaHistorica).where(ScmMangaHistorica.id == parsed)
    )
    if manga is None:
        raise ScmServiceError(
            "HISTORICAL_MANGA_NOT_FOUND",
            "La manga historica no existe.",
            status_code=404,
        )
    document = session.scalar(
        select(ScmPesajeHistoricoDocumental).where(
            ScmPesajeHistoricoDocumental.id == manga.pesaje_historico_id
        )
    )
    if (
        manga.estado_logistico != "RETIRADA_ARMADO"
        or document is None
        or document.estado != "VALIDADA_DOCUMENTAL"
        or document.disposicion != "SOLO_DOCUMENTAL"
    ):
        raise ScmServiceError(
            "HISTORICAL_SOURCE_NOT_VALIDATED",
            "La evidencia documental historica ya no esta validada.",
            status_code=409,
        )
    if (
        document.articulo_scm_id != manga.articulo_scm_id
        or document.trabajo_ot_id != manga.trabajo_ot_id
        or document.ot_id != manga.ot_id
        or document.salida_id != manga.salida_id
        or document.fecha_local_pesaje != manga.fecha_local_pesaje
        or document.turno != manga.turno
        or document.peso_bruto_kg != manga.peso_bruto_kg
        or document.tara_kg != manga.tara_kg
        or document.peso_neto_kg != manga.peso_neto_kg
        or document.linea_fuente != manga.linea_fuente
        or document.fuente_documental_id != manga.fuente_documental_id
    ):
        raise ScmServiceError(
            "HISTORICAL_SOURCE_SNAPSHOT_INVALID",
            "La identidad historica no coincide con su evidencia documental.",
            status_code=409,
        )

    source_id = str(manga.id)
    net = _decimal(document.peso_neto_kg)
    payload = {
        "document_type": "POSTPESAJE",
        "template": {"version": "POSTPESAJE_TSPL_5", "qr_required": False},
        "source_historical_manga_id": source_id,
        "manga_historica_id": source_id,
        "codigo_manga": manga.codigo,
        "pieza_color": f"{manga.articulo_nombre} ({manga.articulo_codigo})",
        "pieza_color_sku": manga.articulo_codigo,
        "articulo_codigo": manga.articulo_codigo,
        "articulo_nombre": manga.articulo_nombre,
        "fecha_local_pesaje": document.fecha_local_pesaje.isoformat(),
        "fecha_operativa": manga.fecha_operativa.isoformat(),
        "fecha_ot": manga.fecha_operativa.isoformat(),
        "ot_cierre": manga.ot_codigo,
        "of_ot": f"{manga.of_codigo} - {manga.ot_codigo}",
        "maquinista": _maquinista(manga),
        "turno": document.turno,
        "peso_neto_real_kg": net,
        "aporte_desde_control_anterior_kg": net,
        "cantidad_confirmada_un": None,
        # El renderer normal usa esta variante para una emisión de KG. El
        # valor de unidades se conserva vacío en la evidencia.
        "fuente_cantidad": "RESPONSABLE_ARMADO",
        "peso_bruto_kg": _decimal(document.peso_bruto_kg),
        "tara_kg": _decimal(document.tara_kg),
        "of_codigo": manga.of_codigo,
        "ot_codigo": manga.ot_codigo,
        "trabajo_ot_id": str(manga.trabajo_ot_id),
        "origen": "PESAJE_HISTORICO_DOCUMENTAL",
        # These keys are explicit negative evidence: the historical document
        # never supplied a physical timestamp, station or capture id.
        "hora_pesaje": None,
        "station_id": None,
        "capture_id": None,
    }
    snapshot = {
        "source_historical_manga_id": source_id,
        "pesaje_historico_id": document.id,
        "document_version": document.version,
        "document_state": document.estado,
        "disposicion": document.disposicion,
        "fecha_local_pesaje": payload["fecha_local_pesaje"],
        "fecha_operativa": payload["fecha_operativa"],
        "turno": document.turno,
        "peso_neto_real_kg": payload["peso_neto_real_kg"],
        "peso_bruto_kg": payload["peso_bruto_kg"],
        "tara_kg": payload["tara_kg"],
        "of_codigo": manga.of_codigo,
        "ot_codigo": manga.ot_codigo,
        "trabajo_ot_id": str(manga.trabajo_ot_id),
        "articulo_codigo": manga.articulo_codigo,
        "articulo_nombre": manga.articulo_nombre,
        "fuente_documental_id": document.fuente_documental_id,
        "linea_fuente": document.linea_fuente,
    }
    snapshot["snapshot_hash"] = _hash(snapshot)
    return payload, snapshot, _hash(payload)
