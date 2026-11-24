"""Expose completed, regularized kilogram weighings in normal OT reads."""

from collections import defaultdict

from sqlalchemy import select

from app.models.scm_manga_historica import ScmMangaHistorica
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental


def _regularized_sources():
    manga = ScmMangaHistorica
    evidence = ScmPesajeHistoricoDocumental
    return select(manga).join(manga.pesaje_historico).where(
        evidence.estado == "VALIDADA_DOCUMENTAL",
        evidence.disposicion == "SOLO_DOCUMENTAL",
        manga.estado_logistico == "RETIRADA_ARMADO",
        evidence.ot_id == manga.ot_id,
        evidence.trabajo_ot_id == manga.trabajo_ot_id,
        evidence.salida_id == manga.salida_id,
        evidence.articulo_scm_id == manga.articulo_scm_id,
        evidence.fecha_local_pesaje == manga.fecha_local_pesaje,
        evidence.turno == manga.turno,
        evidence.peso_bruto_kg == manga.peso_bruto_kg,
        evidence.tara_kg == manga.tara_kg,
        evidence.peso_neto_kg == manga.peso_neto_kg,
    )


def _manga_row(manga):
    return {
        "public_id": str(manga.id),
        "codigo": manga.codigo,
        "articulo_nombre": manga.articulo_nombre,
        "articulo_codigo": manga.articulo_codigo,
        "trabajo_color_actual_id": str(manga.trabajo_ot_id),
        "estado": manga.estado_logistico,
        "unidad_medida": "KG",
        "kg_medido": format(manga.peso_neto_kg, "f"),
        "fecha_local_pesaje": manga.fecha_local_pesaje.isoformat(),
        "fecha_operativa": manga.fecha_operativa.isoformat(),
        "turno": manga.turno,
        "regularizado": True,
    }


def attach_regularized_weighings(session, *, ot_id, payload):
    rows_by_work = defaultdict(list)
    for manga in session.scalars(
        _regularized_sources().where(ScmMangaHistorica.ot_id == ot_id).order_by(ScmMangaHistorica.secuencia_ot)
    ):
        rows_by_work[str(manga.trabajo_ot_id)].append(_manga_row(manga))
    for work in payload.get("trabajos_color", ()):
        if work["id"] in rows_by_work:
            work["mangas_regularizadas"] = rows_by_work[work["id"]]


def get_regularized_final_weighing(session, manga_id):
    manga = session.scalar(_regularized_sources().where(ScmMangaHistorica.id == manga_id))
    if manga is None:
        return None
    row = _manga_row(manga)
    peso = {
        "public_id": str(manga.pesaje_historico.public_id),
        "estado": "VIGENTE",
        "origen": "PESAJE_HISTORICO_DOCUMENTAL",
        "fecha_local_pesaje": row["fecha_local_pesaje"],
        "pesada_at": None,
        "peso_bruto_kg": format(manga.peso_bruto_kg, "f"),
        "tara_kg": format(manga.tara_kg, "f"),
        "peso_fisico_neto_kg": row["kg_medido"],
        "cantidad_confirmada": None,
    }
    return {
        "manga": row,
        "regularizado": True,
        "original": peso,
        "vigente": peso,
        "linea_fuente": manga.linea_fuente,
        "estado_entrega": "ENTREGA_ARMADO_DOCUMENTADA",
    }
