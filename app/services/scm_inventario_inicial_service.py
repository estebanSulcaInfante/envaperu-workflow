"""Physical inventory and its historical source, projected without stock mutations."""

from datetime import datetime, timedelta, timezone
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
from app.models.scm_ot import ScmManga, ScmPesajeManga
from app.models.scm_articulos import ScmArticulo, ScmArticuloPiezaColor
from app.models.producto import PiezaColor
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_mesa_inventory import (
    ScmMesaInventarioLectura,
    ScmMesaInventarioManga,
    ScmMesaInventarioNoHabida,
    ScmMesaInventarioPesaje,
    ScmMesaInventarioRepesaje,
)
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


def _latest_by_manga(session, model, ids, *criteria):
    ranked = select(
        model.id, func.row_number().over(
            partition_by=model.manga_id, order_by=(model.created_at.desc(), model.id.desc())
        ).label("position")
    ).where(model.manga_id.in_(ids), *criteria).subquery()
    rows = session.scalars(select(model).join(ranked, ranked.c.id == model.id).where(ranked.c.position == 1))
    return {event.manga_id: event for event in rows}


def _free_kg(unit, quantity, reserved):
    if (unit is None or unit.estado != "ACTIVA" or unit.estado_calidad not in {"LIBERADA", "SIN_CONTROL"}
            or unit.estado_logistico not in {"DISPONIBLE_PRODUCCION", "RECIBIDA_ALMACEN", "ALMACENADA_CONTROLADA"}):
        return Decimal(0)
    return max(Decimal(quantity or 0) - Decimal(reserved or 0), Decimal(0))


def _utc_iso(value):
    if value is None:
        return None
    if value.tzinfo is None:  # SQLite and older timestamp columns store UTC.
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _regular_inventory_items(session, scope):
    article = selectinload(ScmMesaInventarioManga.articulo).selectinload(
        ScmArticulo.pieza_color
    ).selectinload(ScmArticuloPiezaColor.pieza_color)
    query = select(ScmMesaInventarioManga).join(ScmMesaInventarioManga.articulo).where(
        ScmArticulo.clase.in_(("PIEZA_COLOR", "SUBENSAMBLE_WIP")), ScmArticulo.unidad_inventario == "KG"
    ).options(article.selectinload(PiezaColor.pieza_rel), article.selectinload(PiezaColor.color_produccion_rel),
              selectinload(ScmMesaInventarioManga.unidad_fisica))
    if scope["configured"] and not scope["transversal"]:
        unit = ScmUnidadFisicaKg
        location = ScmUbicacionInventario
        permitted = [
            (ScmArticulo.clase.in_(classes)) & (
                (location.almacen_id == warehouse) |
                ((unit.ubicacion_id.is_(None)) & (unit.almacen_responsable_id == warehouse)))
            for warehouse, classes in scope["classes"].items() if classes
        ]
        if not permitted:
            return []
        query = query.join(ScmMesaInventarioManga.unidad_fisica).outerjoin(
            location, location.id == unit.ubicacion_id).where(or_(*permitted))
    rows = session.scalars(query).all()
    if not rows:
        return []
    ids = [row.id for row in rows]
    reads = _latest_by_manga(session, ScmMesaInventarioLectura, ids)
    missing = _latest_by_manga(session, ScmMesaInventarioNoHabida, ids)
    weights = _latest_by_manga(session, ScmMesaInventarioPesaje, ids)
    reweights = _latest_by_manga(session, ScmMesaInventarioRepesaje, ids,
                                 ScmMesaInventarioRepesaje.estado != "ANULADO")
    unit_ids = [row.unidad_fisica_id for row in rows if row.unidad_fisica_id]
    existences = {}
    inverse_ids = [row.unidad_fisica.existencia_manga_kg_id for row in rows
                   if row.unidad_fisica and row.unidad_fisica.existencia_manga_kg_id]
    by_id = {}
    for existence in session.scalars(select(ScmExistenciaMangaKg).options(
        selectinload(ScmExistenciaMangaKg.manga).selectinload(ScmManga.ot)
    ).where(
            or_(ScmExistenciaMangaKg.unidad_fisica_kg_id.in_(unit_ids), ScmExistenciaMangaKg.id.in_(inverse_ids)),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA"
    ).order_by(ScmExistenciaMangaKg.recibida_at.desc(), ScmExistenciaMangaKg.id.desc())):
        existences.setdefault(existence.unidad_fisica_kg_id, existence)
        by_id[existence.id] = existence
    reservations = dict(session.execute(select(
        ScmReservaUnidadKg.unidad_id, func.sum(ScmReservaUnidadKg.cantidad_snapshot_kg)
    ).where(ScmReservaUnidadKg.unidad_id.in_(unit_ids), ScmReservaUnidadKg.estado == "ACTIVA")
      .group_by(ScmReservaUnidadKg.unidad_id)).all())
    result = []
    for row in rows:
        unit = row.unidad_fisica
        reading, absence = reads.get(row.id), missing.get(row.id)
        reweigh, weighing = reweights.get(row.id), weights.get(row.id)
        events = [e for e in (reading, reweigh, weighing) if e is not None]
        observed = max(events, key=lambda event: event.created_at) if events else None
        if observed is None and absence is None and not row.zona_hallazgo:
            continue  # A materialized lookup alone does not establish a physical finding.
        zone = row.zona_hallazgo
        if observed is not None and observed is reading:
            zone = reading.zona_lectura or zone
        elif observed is not None and observed is reweigh:
            zone = reweigh.zona_hallazgo
        observed_at = observed.created_at if observed is not None else (row.created_at if zone else None)
        absent = absence is not None and (observed_at is None or absence.created_at > observed_at)
        state = row.estado
        if absent and state not in {"BAJA_COMPROBADA", "BAJA_NO_RECUPERABLE"}:
            state = "NO_HABIDA_PENDIENTE"
        existence = existences.get(row.unidad_fisica_id) if unit is not None else None
        if unit is not None and existence is None:
            existence = by_id.get(unit.existencia_manga_kg_id)
        if existence and (unit.articulo_scm_id != existence.articulo_scm_id
                          or (unit.ubicacion_id and unit.ubicacion_id != existence.ubicacion_id)):
            existence = None
        order = existence.manga.ot if existence is not None and existence.manga is not None else None
        quantity = existence.cantidad_fisica_kg if existence is not None else None
        reserved = max(reservations.get(row.unidad_fisica_id, 0),
                       existence.cantidad_reservada_kg if existence is not None else 0)
        available = _free_kg(unit, quantity, reserved)
        if state in {"BAJA_COMPROBADA", "BAJA_NO_RECUPERABLE"} or (
                existence is not None and existence.estado_calidad not in {"LIBERADA", "SIN_CONTROL"}):
            available = 0
        weight_events = [e for e in (reweigh, weighing) if e is not None]
        latest_weight = max(weight_events, key=lambda event: event.created_at) if weight_events else None
        net = latest_weight.neto_kg if latest_weight is not None else row.neto_kg
        if net is None:
            net = quantity
        sku = row.articulo.pieza_color
        variant = sku.pieza_color if sku is not None else None
        piece = variant.pieza_rel if variant is not None else None
        color = variant.color_produccion_rel if variant is not None else None
        origin = "INVENTARIO_C66" if (absent or (reading is not None and observed is reading)) else "ESTACION_PESAJE"
        result.append({
            "manga": row.codigo, "of": order.orden_id if order else None, "ot": order.codigo_ot if order else None,
            "pieza": piece.nombre if piece is not None else row.articulo.nombre,
            "color": color.nombre if color is not None else None,
            "zona_codigo": zone, "zona": _zone_payload(zone),
            "fecha_observacion": _utc_iso(observed_at),
            "fecha_pesaje": _utc_iso(latest_weight.created_at if latest_weight else (unit.kg_verificados_at if unit else None)),
            "neto_kg": _decimal(net) if net is not None else None,
            "neto_kardex_kg": _decimal(quantity) if quantity is not None else None,
            "neto_observado_kg": _decimal(reweigh.neto_kg) if reweigh else None,
            "estado_repesaje": reweigh.estado if reweigh is not None else None,
            "disponible_kg": _decimal(available),
            "custodia": unit.estado_logistico if unit is not None else None,
            "estado": state, "origen": origin,
        })
    return result


def _merge_inventory_items(initial_items, regular_items):
    merged = {}
    for item in initial_items:
        value = dict(item, origen="PRECARGA_HISTORICA")
        value["estado"] = "DISPONIBLE" if Decimal(item["disponible_kg"]) > 0 else "NO_DISPONIBLE"
        merged[item["manga"]] = value
    for item in regular_items:
        previous = merged.get(item["manga"])
        if previous is None:
            merged[item["manga"]] = item
            continue
        value = {**previous, **{key: val for key, val in item.items() if val is not None}}
        previous_day = previous.get("fecha_observacion")
        observation = item.get("fecha_observacion")
        # Plant supplied a Lima calendar date, not a time of day. A dated scan on
        # that day supplies a more precise location; an older scan cannot move it.
        local_day = (datetime.fromisoformat(observation).astimezone(timezone(timedelta(hours=-5))).date().isoformat()
                     if observation else None)
        if previous_day and (local_day is None or local_day < previous_day[:10]):
            for field in ("zona_codigo", "zona", "fecha_observacion"):
                value[field] = previous.get(field)
        value["origen"] = f"PRECARGA_HISTORICA+{item['origen']}"
        merged[item["manga"]] = value
    return sorted(merged.values(), key=lambda item: item["manga"])


def list_initial_inventory(session, *, actor_id):
    actor = load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id, actor=actor)

    return _load_preload(session, actor_id, scope)


def _load_preload(session, actor_id, scope):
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
            **({"fecha_observacion": evidence["zona_informada_el"]} if evidence.get("zona_informada_el") else {}),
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


def list_physical_inventory(session, *, actor_id):
    """Unified physical inventory read model.

    ``list_initial_inventory`` remains available for old clients that expect
    exactly the historical cut. New Kardex and inventory screens call this
    projection, which combines that cut with regular C66/Mesa observations by
    the canonical manga code.
    """
    actor = load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id, actor=actor)
    payload = _load_preload(session, actor_id, scope)
    payload["items"] = _merge_inventory_items(payload["items"], _regular_inventory_items(session, scope))
    labels = {
        "HALLAZGO": "Habida", "NO_HABIDA_PENDIENTE": "No habida · pendiente de aprobación",
        "BAJA_COMPROBADA": "Baja aprobada", "BAJA_NO_RECUPERABLE": "Baja no recuperable",
        "DISPONIBLE_PRODUCCION": "Disponible en Producción", "RETIRADA_ARMADO": "Salida a Armado",
        "RECIBIDA_ALMACEN": "Recibida en almacén", "ALMACENADA_CONTROLADA": "Almacenada y controlada",
        "PESADA_PENDIENTE_CONFIRMACION": "Pesada · pendiente de confirmación",
    }
    origins = {"PRECARGA_HISTORICA": "Precarga histórica", "INVENTARIO_C66": "Conteo C66",
               "ESTACION_PESAJE": "Estación de pesaje"}
    for item in payload["items"]:
        item["origen_nombre"] = " y ".join(origins[source] for source in item["origen"].split("+"))
        state = item["estado"]
        if item["origen"] == "PRECARGA_HISTORICA":
            item["estado_nombre"] = "Inventariada en precarga"
        elif state == "DISPONIBLE":
            item["estado_nombre"] = "Inventariada"
        else:
            item["estado_nombre"] = labels.get(state, state.replace("_", " ").capitalize())
        custody = item.get("custodia")
        item["custodia_nombre"] = labels.get(custody, custody.replace("_", " ").capitalize()) if custody else None
    return payload
