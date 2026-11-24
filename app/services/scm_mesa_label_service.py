"""Shared Estación 2 label identity and compact QR helpers."""

from __future__ import annotations

import json

from sqlalchemy import case, select

from app.models.scm_inventory_kg import (
    ScmEtiquetaUnidadKg,
    ScmExistenciaMangaKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_ot import ScmEtiquetaManga


def compact_qr_public_id(public_id):
    """Return the byte-stable compact QR for a persisted public label id."""
    if public_id is None:
        return None
    return json.dumps(
        {"v": 1, "label_id": str(public_id)},
        sort_keys=True,
        separators=(",", ":"),
    )


def compact_qr_value(label):
    """Return the canonical QR for a persisted label, never for a raw id."""
    return compact_qr_public_id(getattr(label, "public_id", None))


def current_prepesaje_label(session, unit):
    """Find the original manga label only through a non-reversed receipt."""
    if unit is None or unit.estado == "HISTORICA":
        return None
    manga_id = session.scalar(
        select(ScmExistenciaMangaKg.manga_id)
        .where(
            ScmExistenciaMangaKg.unidad_fisica_kg_id == unit.id,
            ScmExistenciaMangaKg.manga_id.is_not(None),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .order_by(
            case((ScmExistenciaMangaKg.origen_tipo == "PRODUCCION", 0), else_=1),
            ScmExistenciaMangaKg.recibida_at.desc(),
        )
        .limit(1)
    )
    if manga_id is None:
        return None
    return session.scalar(
        select(ScmEtiquetaManga)
        .where(
            ScmEtiquetaManga.manga_id == manga_id,
            ScmEtiquetaManga.tipo == "PREPESAJE",
        )
        .order_by(ScmEtiquetaManga.version.desc(), ScmEtiquetaManga.id.desc())
        .limit(1)
    )


def current_kg_label(session, unit):
    """Find only the newest KG label for a non-historical identity."""
    if unit is None or unit.estado == "HISTORICA":
        return None
    return session.scalar(
        select(ScmEtiquetaUnidadKg)
        .where(ScmEtiquetaUnidadKg.unidad_id == unit.id)
        .order_by(ScmEtiquetaUnidadKg.version.desc(), ScmEtiquetaUnidadKg.id.desc())
        .limit(1)
    )


def unit_qr_value(session, unit):
    """Resolve a current QR with PREPESAJE precedence and no unsafe fallback."""
    prelabel = current_prepesaje_label(session, unit)
    if prelabel is not None:
        return compact_qr_value(prelabel) if prelabel.estado == "IMPRESA" else None
    kg_label = current_kg_label(session, unit)
    if kg_label is None or kg_label.estado == "INVALIDADA":
        return None
    return compact_qr_value(kg_label)


def unit_qr_values(session, unit_ids):
    """Resolve many unit QRs with bounded label/existence queries."""
    unit_ids = list(dict.fromkeys(unit_ids or []))
    if not unit_ids:
        return {}
    units = {
        unit.id: unit
        for unit in session.scalars(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id.in_(unit_ids))).all()
    }
    existences = session.scalars(
        select(ScmExistenciaMangaKg)
        .where(
            ScmExistenciaMangaKg.unidad_fisica_kg_id.in_(unit_ids),
            ScmExistenciaMangaKg.manga_id.is_not(None),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .order_by(
            ScmExistenciaMangaKg.unidad_fisica_kg_id,
            case((ScmExistenciaMangaKg.origen_tipo == "PRODUCCION", 0), else_=1),
            ScmExistenciaMangaKg.recibida_at.desc(),
            ScmExistenciaMangaKg.id.desc(),
        )
    ).all()
    manga_ids = []
    original_by_unit = {}
    for existence in existences:
        if existence.unidad_fisica_kg_id not in original_by_unit:
            original_by_unit[existence.unidad_fisica_kg_id] = existence
            manga_ids.append(existence.manga_id)
    prelabels = session.scalars(
        select(ScmEtiquetaManga)
        .where(
            ScmEtiquetaManga.manga_id.in_(manga_ids),
            ScmEtiquetaManga.tipo == "PREPESAJE",
        )
        .order_by(ScmEtiquetaManga.manga_id, ScmEtiquetaManga.version.desc(), ScmEtiquetaManga.id.desc())
    ).all() if manga_ids else []
    prelabel_by_manga = {}
    for label in prelabels:
        prelabel_by_manga.setdefault(label.manga_id, label)
    kglabels = session.scalars(
        select(ScmEtiquetaUnidadKg)
        .where(ScmEtiquetaUnidadKg.unidad_id.in_(unit_ids))
        .order_by(ScmEtiquetaUnidadKg.unidad_id, ScmEtiquetaUnidadKg.version.desc(), ScmEtiquetaUnidadKg.id.desc())
    ).all()
    kglabel_by_unit = {}
    for label in kglabels:
        kglabel_by_unit.setdefault(label.unidad_id, label)
    result = {}
    for unit_id in unit_ids:
        unit = units.get(unit_id)
        if unit is None or unit.estado == "HISTORICA":
            result[unit_id] = None
            continue
        existence = original_by_unit.get(unit_id)
        prelabel = prelabel_by_manga.get(existence.manga_id) if existence is not None else None
        if prelabel is not None:
            result[unit_id] = compact_qr_value(prelabel) if prelabel.estado == "IMPRESA" else None
            continue
        kglabel = kglabel_by_unit.get(unit_id)
        result[unit_id] = compact_qr_value(kglabel) if kglabel is not None and kglabel.estado != "INVALIDADA" else None
    return result


def create_kg_label(session, unit, *, state="GENERADA"):
    """Materialize the first KG label for an identity if it has none."""
    current = session.scalar(
        select(ScmEtiquetaUnidadKg)
        .where(ScmEtiquetaUnidadKg.unidad_id == unit.id)
        .order_by(ScmEtiquetaUnidadKg.version.desc(), ScmEtiquetaUnidadKg.id.desc())
        .limit(1)
    )
    if current is not None:
        return current
    import hashlib
    import uuid

    label_id = uuid.uuid4()
    payload = {"v": 1, "label_id": str(label_id)}
    payload["qr_value"] = compact_qr_public_id(label_id)
    label = ScmEtiquetaUnidadKg(
        public_id=label_id,
        unidad_id=unit.id,
        version=(current.version + 1) if current is not None else 1,
        payload_json=payload,
        payload_hash=hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        estado=state,
    )
    session.add(label)
    session.flush()
    return label


def missing_mesa_kg_units_query(*, limit=None):
    query = select(ScmUnidadFisicaKg).where(
        ScmUnidadFisicaKg.codigo.like("INV-MESA-%"),
        ScmUnidadFisicaKg.estado == "ACTIVA",
        ScmExistenciaMangaKg.id == ScmUnidadFisicaKg.recepcion_vigente_id,
        ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        ~select(ScmEtiquetaUnidadKg.id)
        .where(ScmEtiquetaUnidadKg.unidad_id == ScmUnidadFisicaKg.id)
        .exists(),
    ).order_by(ScmUnidadFisicaKg.codigo)
    return query.limit(limit) if limit is not None else query


def backfill_missing_mesa_kg_labels(session, *, limit=None):
    """Create labels only for Mesa identities that have never had one."""
    created = []
    for unit in session.scalars(missing_mesa_kg_units_query(limit=limit)).all():
        created.append(create_kg_label(session, unit))
    return created


__all__ = [
    "compact_qr_value",
    "compact_qr_public_id",
    "current_prepesaje_label",
    "current_kg_label",
    "unit_qr_value",
    "unit_qr_values",
    "create_kg_label",
    "missing_mesa_kg_units_query",
    "backfill_missing_mesa_kg_labels",
]
