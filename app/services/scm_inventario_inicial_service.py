"""Read-only projection of the explicit historical inventory preload."""

from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from app.models.scm_inventory_kg import (
    ScmExistenciaMangaKg,
    ScmReservaUnidadKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_inventario_inicial import (
    ScmInventarioInicialManga,
    ScmInventarioInicialPendiente,
)
from app.models.scm_ot import ScmPesajeManga
from app.services.scm_mesa_zones import ZONES, ZONE_NAMES
from app.services.scm_service_support import load_actor
from app.services.scm_warehouse_scope_service import allowed_location_ids, warehouse_scope
from app.services.scm_manga_detail_service import _pesaje_timestamp


INITIAL_INVENTORY_CLASS = "PIEZA_COLOR"


def _decimal(value):
    if value is None:
        return "0.000"
    return format(Decimal(value).quantize(Decimal("0.001")), "f")


def _zone_payload(code):
    return ZONE_NAMES.get(code) if code else None


def _pending_visible(scope):
    # Pending rows have no accounting warehouse/location FK. Exposing them to
    # a partial warehouse scope would imply a false physical placement.
    return bool(scope["transversal"])


def _unit_in_scope(unit, allowed_locations, allowed_piece_warehouses):
    if allowed_locations is None:
        return True
    if unit is None:
        return False
    if unit.ubicacion_id is not None:
        return unit.ubicacion_id in allowed_locations
    return unit.almacen_responsable_id in allowed_piece_warehouses


def _allowed_initial_piece_warehouses(scope):
    return {
        warehouse_id
        for warehouse_id, classes in scope["classes"].items()
        if INITIAL_INVENTORY_CLASS in classes
    }


def list_initial_inventory(session, *, actor_id):
    actor = load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id, actor=actor)

    rows = session.scalars(
        select(ScmInventarioInicialManga)
        .options(selectinload(ScmInventarioInicialManga.manga))
        .order_by(ScmInventarioInicialManga.manga_id)
    ).all()
    manga_ids = [row.manga_id for row in rows]
    weighings = {}
    existences = {}
    units = {}
    reservations = {}
    if manga_ids:
        weighings = {
            item.manga_id: item
            for item in session.scalars(
                select(ScmPesajeManga).where(
                    ScmPesajeManga.manga_id.in_(manga_ids),
                    ScmPesajeManga.estado == "VIGENTE",
                )
            ).all()
        }
        existences = {
            item.manga_id: item
            for item in session.scalars(
                select(ScmExistenciaMangaKg).where(
                    ScmExistenciaMangaKg.manga_id.in_(manga_ids),
                )
            ).all()
        }
        existence_ids = [item.id for item in existences.values()]
        unit_ids = [
            item.unidad_fisica_kg_id
            for item in existences.values()
            if item.unidad_fisica_kg_id is not None
        ]
        if existence_ids or unit_ids:
            unit_rows = session.scalars(
                select(ScmUnidadFisicaKg).where(
                    or_(
                        ScmUnidadFisicaKg.existencia_manga_kg_id.in_(existence_ids),
                        ScmUnidadFisicaKg.id.in_(unit_ids),
                    )
                )
            ).all()
            units = {}
            for item in unit_rows:
                if item.existencia_manga_kg_id is not None:
                    units[item.existencia_manga_kg_id] = item
                units.setdefault(item.id, item)
            reservations = {
                unit_id: amount
                for unit_id, amount in session.execute(
                    select(
                        ScmReservaUnidadKg.unidad_id,
                        func.sum(ScmReservaUnidadKg.cantidad_snapshot_kg),
                    )
                    .where(
                        ScmReservaUnidadKg.unidad_id.in_(
                            [item.id for item in unit_rows]
                        ),
                        ScmReservaUnidadKg.estado == "ACTIVA",
                    )
                    .group_by(ScmReservaUnidadKg.unidad_id)
                ).all()
            }

    allowed_locations = None
    allowed_piece_warehouses = set()
    if scope["configured"] and not scope["transversal"]:
        allowed_locations, _ = allowed_location_ids(
            session,
            actor_id=actor_id,
            article_class=INITIAL_INVENTORY_CLASS,
        )
        allowed_piece_warehouses = _allowed_initial_piece_warehouses(scope)

    visible_rows = []
    for row in rows:
        existence = existences.get(row.manga_id)
        visible_rows.append((row, existence))

    items = []
    for row, existence in visible_rows:
        manga = row.manga
        weighing = weighings.get(row.manga_id)
        unit = None
        if existence is not None:
            unit = units.get(existence.unidad_fisica_kg_id)
            if unit is None:
                unit = units.get(existence.id)
        if not _unit_in_scope(unit, allowed_locations, allowed_piece_warehouses):
            continue
        current_kg = (
            Decimal(unit.kg_verificados or unit.kg_entregado)
            if unit is not None and (unit.kg_verificados or unit.kg_entregado) is not None
            else Decimal("0")
        )
        reserved_kg = Decimal(reservations.get(unit.id, 0)) if unit is not None else Decimal("0")
        # ``evidencia_json`` is the immutable cut snapshot supplied by the
        # coordinator. It prevents a later correction of the production
        # weighing from rewriting the historical inventory view. Custody and
        # available kg remain dynamic facts from the canonical existence.
        evidence = row.evidencia_json if isinstance(row.evidencia_json, dict) else {}
        zone = row.zona_codigo
        of_code = evidence.get("of")
        ot_code = evidence.get("ot")
        piece = evidence.get("pieza")
        color = evidence.get("color")
        if manga.ot is not None:
            if of_code is None:
                of_code = manga.ot.orden_id
            if ot_code is None:
                ot_code = manga.ot.codigo_ot
        if piece is None:
            piece = manga.pieza_color_sku_snapshot or manga.articulo_codigo_snapshot
        if color is None:
            color = manga.color_snapshot
        items.append({
            "manga": manga.codigo,
            "of": of_code,
            "ot": ot_code,
            "pieza": piece,
            "color": color,
            "fecha_pesaje": (
                evidence.get("fecha_pesaje")
                or (
                    _pesaje_timestamp(weighing.pesada_at, weighing.timezone_snapshot)
                    if weighing is not None else None
                )
            ),
            "neto_kg": (
                str(evidence["neto_kg"])
                if evidence.get("neto_kg") is not None
                else (_decimal(weighing.peso_fisico_neto_kg) if weighing is not None else "0.000")
            ),
            "disponible_kg": _decimal(
                (
                    max(current_kg - reserved_kg, Decimal("0"))
                )
                if (
                    existence is not None
                    and unit is not None
                    and unit.estado == "ACTIVA"
                    and unit.estado_calidad in {"LIBERADA", "SIN_CONTROL"}
                    and unit.estado_logistico in {
                        "DISPONIBLE_PRODUCCION",
                        "RECIBIDA_ALMACEN",
                        "ALMACENADA_CONTROLADA",
                    }
                ) else Decimal("0")
            ),
            "custodia": unit.estado_logistico if unit is not None else None,
            "zona_codigo": zone,
            "zona": _zone_payload(zone),
        })

    pending = []
    if _pending_visible(scope):
        pending_rows = session.scalars(
            select(ScmInventarioInicialPendiente)
            .options(selectinload(ScmInventarioInicialPendiente.pieza))
            .order_by(ScmInventarioInicialPendiente.id)
        ).all()
        pending = [
            {
                "pieza": row.pieza.nombre,
                "of": row.of_codigo,
                "zona_codigo": row.zona_codigo,
                "zona": _zone_payload(row.zona_codigo),
            }
            for row in pending_rows
        ]

    return {
        "items": items,
        "pendientes": pending,
        "zonas": [{"codigo": code, "nombre": name} for code, name in ZONES],
    }


__all__ = ["list_initial_inventory"]
