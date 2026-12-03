"""Read-only, paginated history of real KG measurements for pieces/WIP.

The inventory ledger contains projections of measurements (balances and
movements).  This read model deliberately selects the physical captures from
their source tables and never treats a movement as a zero-weight measurement.
"""

from datetime import timezone
from decimal import Decimal

from sqlalchemy import String, and_, case, cast, exists, func, literal, or_, select, union_all
from sqlalchemy.orm import aliased

from app.models.molde import Pieza
from app.models.producto import ColorBase, ColorProduccion, FamiliaColor, PiezaColor
from app.models.scm_articulos import ScmArticulo, ScmArticuloPiezaColor
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_kg import (
    ScmExistenciaMangaKg,
    ScmMedicionUnidadKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_mesa_inventory import (
    ScmMesaInventarioManga,
    ScmMesaInventarioPesaje,
    ScmMesaInventarioRepesaje,
)
from app.models.scm_mesa_returns import ScmMesaRetornoOrigen, ScmMesaRetornoUnion
from app.models.scm_ot import (
    ScmAnulacionPesajeManga,
    ScmControlPesoManga,
    ScmCorreccionPesajeManga,
    ScmLoteArticulo,
    ScmManga,
    ScmPesajeManga,
)
from app.services.scm_service_support import ScmServiceError, load_actor
from app.services.scm_mesa_zones import ZONE_NAMES
from app.services.scm_kg_service import _movement_date_bounds
from app.services.scm_warehouse_scope_service import allowed_location_ids, warehouse_scope


KG_CLASSES = ("PIEZA_COLOR", "SUBENSAMBLE_WIP")
_TEXT = String(180)


def _article_visual_from(from_clause):
    """Attach the optional catalog subtype without changing row cardinality."""
    return (
        from_clause
        .outerjoin(ScmArticuloPiezaColor, ScmArticuloPiezaColor.articulo_id == ScmArticulo.id)
        .outerjoin(PiezaColor, PiezaColor.sku == ScmArticuloPiezaColor.pieza_color_sku)
        .outerjoin(Pieza, Pieza.id == PiezaColor.pieza_id)
        .outerjoin(ColorProduccion, ColorProduccion.id == PiezaColor.color_produccion_id)
        .outerjoin(ColorBase, ColorBase.id == ColorProduccion.color_base_id)
        .outerjoin(FamiliaColor, FamiliaColor.id == ColorProduccion.familia_color_id)
    )


def _catalog_piece():
    # Prefer the shape master (without its colour suffix); legacy text is only
    # a fallback for articles that have not yet been linked to that master.
    return func.coalesce(Pieza.nombre, PiezaColor.piezas, ScmArticulo.nombre)


def _catalog_color():
    return ColorBase.nombre + literal(" ") + FamiliaColor.nombre


def _related_manga_codes(session, printed_code):
    """Resolve a printed KG alias through custody FKs, never by prefix."""
    if not printed_code:
        return set()
    return set(session.scalars(select(ScmManga.codigo).distinct().join(
        ScmExistenciaMangaKg,
        ScmExistenciaMangaKg.manga_id == ScmManga.id,
    ).join(
        ScmUnidadFisicaKg,
        or_(
            ScmUnidadFisicaKg.recepcion_vigente_id == ScmExistenciaMangaKg.id,
            ScmUnidadFisicaKg.existencia_manga_kg_id == ScmExistenciaMangaKg.id,
        ),
    ).where(ScmUnidadFisicaKg.codigo == printed_code)).all())


def _as_text(value):
    return cast(value, _TEXT)


def _null(type_=_TEXT):
    return cast(literal(None), type_)


def _decimal(value):
    if value is None:
        return None
    return format(Decimal(str(value)).quantize(Decimal("0.001")), "f")


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _read_scope(session, actor_id):
    actor = load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id, actor=actor)
    if not scope["configured"] or scope["transversal"]:
        return actor, scope, None, None
    locations_by_class = {}
    warehouses_by_class = {}
    for article_class in KG_CLASSES:
        locations, _ = allowed_location_ids(
            session, actor_id=actor_id, article_class=article_class,
        )
        locations_by_class[article_class] = locations or set()
        warehouses_by_class[article_class] = {
            warehouse_id for warehouse_id, classes in scope["classes"].items()
            if article_class in classes
        }
    return actor, scope, locations_by_class, warehouses_by_class


def _class_scope(class_expr, location_expr, warehouse_expr, locations_by_class,
                 warehouses_by_class):
    if locations_by_class is None:
        return None
    clauses = []
    for article_class in KG_CLASSES:
        locations = locations_by_class.get(article_class, set())
        warehouses = warehouses_by_class.get(article_class, set())
        if not locations and not warehouses:
            continue
        location_clauses = []
        if locations:
            location_clauses.append(location_expr.in_(locations))
        if warehouses and warehouse_expr is not None:
            location_clauses.append(and_(
                location_expr.is_(None), warehouse_expr.in_(warehouses),
            ))
        if not location_clauses:
            continue
        clauses.append(and_(class_expr == article_class, or_(*location_clauses)))
    return or_(*clauses) if clauses else literal(False)


def _unit_in_scope(unit, class_expr, locations_by_class, warehouses_by_class):
    return _class_scope(
        class_expr, unit.ubicacion_id, unit.almacen_responsable_id,
        locations_by_class, warehouses_by_class,
    )


def _production_in_scope(manga, locations_by_class, warehouses_by_class):
    if locations_by_class is None:
        return None
    unit = ScmUnidadFisicaKg
    location_scope = _class_scope(
        ScmArticulo.clase, ScmExistenciaMangaKg.ubicacion_id,
        None, locations_by_class, warehouses_by_class,
    )
    unit_scope = _unit_in_scope(
        unit, ScmArticulo.clase, locations_by_class, warehouses_by_class,
    )
    existence_scope = or_(
        location_scope,
        exists(
            select(literal(1)).select_from(unit)
            .correlate(ScmExistenciaMangaKg, ScmArticulo).where(
                unit.id == ScmExistenciaMangaKg.unidad_fisica_kg_id,
                unit.articulo_scm_id == ScmArticulo.id,
                unit_scope,
            )
        ),
    )
    return exists(
        select(literal(1)).select_from(ScmExistenciaMangaKg)
        .correlate(manga, ScmArticulo).where(
            ScmExistenciaMangaKg.manga_id == manga.id,
            ScmExistenciaMangaKg.articulo_scm_id == ScmArticulo.id,
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
            existence_scope,
        )
    )


def _columns(*, source, source_id, event_at, identity, manga, piece, color,
             gross, tare, net, state, zone, operation, valid_for_delta=True):
    state_expr = state if state is not None else _null()
    source_expr = _as_text(source)
    prefixed_id = source_expr + literal(":") + _as_text(source_id)
    valid_expr = literal(True) if valid_for_delta is True else valid_for_delta
    return (
        source_expr.label("source"),
        prefixed_id.label("source_id"),
        prefixed_id.label("stable_id"),
        event_at.label("event_at"),
        _as_text(identity).label("identity"),
        _as_text(manga).label("manga"),
        _as_text(piece).label("piece"),
        _as_text(color).label("color"),
        gross.label("gross"),
        tare.label("tare"),
        net.label("net"),
        state_expr.label("state"),
        _as_text(zone).label("zone"),
        _as_text(operation).label("operation"),
        valid_expr.label("valid_for_delta"),
    )


def _source_queries(session, *, manga_code, manga_codes, locations_by_class, warehouses_by_class,
                    include_production):
    article_filter = and_(
        ScmArticulo.clase.in_(KG_CLASSES),
        ScmArticulo.unidad_inventario == "KG",
    )
    result = []

    # Production controls are measurements even though they do not create a
    # final manga weighing or a Kardex movement.
    production_scope = _production_in_scope(
        ScmManga, locations_by_class, warehouses_by_class,
    )
    control_from = _article_visual_from(
        (
        ScmControlPesoManga.__table__
        .join(ScmManga.__table__, ScmManga.id == ScmControlPesoManga.manga_id)
        .join(ScmLoteArticulo.__table__, ScmLoteArticulo.id == ScmManga.lote_articulo_id)
        .join(ScmArticulo.__table__, ScmArticulo.id == ScmLoteArticulo.articulo_id)
        )
    )
    control_where = [article_filter]
    if manga_code:
        control_where.append(ScmManga.codigo.in_(manga_codes))
    if production_scope is not None:
        control_where.append(production_scope)
    if include_production:
        result.append(select(*_columns(
            source="PRODUCTION_CONTROL",
            source_id=ScmControlPesoManga.public_id,
            event_at=ScmControlPesoManga.pesado_at,
            identity=ScmManga.codigo,
            manga=ScmManga.codigo,
            piece=func.coalesce(ScmManga.articulo_nombre_snapshot, _catalog_piece()),
            color=func.coalesce(ScmManga.color_snapshot, _catalog_color()),
            gross=ScmControlPesoManga.peso_bruto_kg,
            tare=ScmControlPesoManga.tara_kg,
            net=ScmControlPesoManga.peso_neto_kg,
            state=None,
            zone=None,
            operation=literal("Control de producción · ") + ScmControlPesoManga.tipo,
        )).select_from(control_from).where(*control_where))

    correction_exists = exists(select(literal(1)).where(
        ScmCorreccionPesajeManga.pesaje_id == ScmPesajeManga.id,
        ScmCorreccionPesajeManga.estado == "APLICADA",
    ))
    annulment_exists = exists(select(literal(1)).where(
        ScmAnulacionPesajeManga.pesaje_id == ScmPesajeManga.id,
    ))
    weighing_operation = case(
        (ScmPesajeManga.estado == "ANULADO", literal("Lectura original anulada")),
        (correction_exists, literal("Lectura original con corrección")),
        (annulment_exists, literal("Lectura original anulada")),
        else_=literal("Pesaje de producción"),
    )
    weighing_from = _article_visual_from(
        (
        ScmPesajeManga.__table__
        .join(ScmManga.__table__, ScmManga.id == ScmPesajeManga.manga_id)
        .join(ScmLoteArticulo.__table__, ScmLoteArticulo.id == ScmManga.lote_articulo_id)
        .join(ScmArticulo.__table__, ScmArticulo.id == ScmLoteArticulo.articulo_id)
        )
    )
    weighing_where = [article_filter]
    if manga_code:
        weighing_where.append(ScmManga.codigo.in_(manga_codes))
    if production_scope is not None:
        weighing_where.append(production_scope)
    if include_production:
        result.append(select(*_columns(
            source="PRODUCTION_WEIGHING",
            source_id=ScmPesajeManga.public_id,
            event_at=ScmPesajeManga.pesada_at,
            identity=ScmManga.codigo,
            manga=ScmManga.codigo,
            piece=func.coalesce(ScmManga.articulo_nombre_snapshot, _catalog_piece()),
            color=func.coalesce(ScmManga.color_snapshot, _catalog_color()),
            gross=ScmPesajeManga.peso_bruto_kg,
            tare=ScmPesajeManga.tara_kg,
            net=ScmPesajeManga.peso_fisico_neto_kg,
            state=ScmPesajeManga.estado,
            zone=None,
            operation=weighing_operation,
            valid_for_delta=ScmPesajeManga.estado != "ANULADO",
        )).select_from(weighing_from).where(*weighing_where))

    unit_scope = _unit_in_scope(
        ScmUnidadFisicaKg, ScmArticulo.clase, locations_by_class, warehouses_by_class,
    )
    mesa_existence = aliased(ScmExistenciaMangaKg)
    mesa_legacy_existence = aliased(ScmExistenciaMangaKg)
    mesa_origin_manga = aliased(ScmManga)
    mesa_from = _article_visual_from(
        (
        ScmMesaInventarioPesaje.__table__
        .join(ScmMesaInventarioManga.__table__, ScmMesaInventarioManga.id == ScmMesaInventarioPesaje.manga_id)
        .join(ScmArticulo.__table__, ScmArticulo.id == ScmMesaInventarioManga.articulo_id)
        .outerjoin(ScmUnidadFisicaKg.__table__, ScmUnidadFisicaKg.id == ScmMesaInventarioManga.unidad_fisica_id)
        .outerjoin(mesa_existence, mesa_existence.id == ScmUnidadFisicaKg.recepcion_vigente_id)
        .outerjoin(mesa_legacy_existence, and_(
            mesa_legacy_existence.id == ScmUnidadFisicaKg.existencia_manga_kg_id,
            mesa_existence.manga_id.is_(None),
        ))
        .outerjoin(mesa_origin_manga, mesa_origin_manga.id == func.coalesce(
            mesa_existence.manga_id, mesa_legacy_existence.manga_id,
        ))
        .outerjoin(ScmUbicacionInventario.__table__, ScmUbicacionInventario.codigo == ScmMesaInventarioManga.zona_hallazgo)
        )
    )
    mesa_where = [article_filter]
    if manga_code:
        mesa_where.append(or_(
            ScmMesaInventarioManga.codigo == manga_code,
            ScmUnidadFisicaKg.codigo == manga_code,
            mesa_origin_manga.codigo.in_(manga_codes),
        ))
    if unit_scope is not None:
        mesa_where.append(or_(
            unit_scope,
            _class_scope(
                ScmArticulo.clase, ScmUbicacionInventario.id,
                ScmUbicacionInventario.almacen_id,
                locations_by_class, warehouses_by_class,
            ),
        ))
    result.append(select(*_columns(
        source="INVENTORY_WEIGHING",
        source_id=ScmMesaInventarioPesaje.id,
        event_at=func.coalesce(ScmMesaInventarioPesaje.captura_at, ScmMesaInventarioPesaje.created_at),
        identity=func.coalesce(mesa_origin_manga.codigo, ScmMesaInventarioManga.codigo),
        manga=func.coalesce(mesa_origin_manga.codigo, ScmMesaInventarioManga.codigo),
        piece=_catalog_piece(),
        color=_catalog_color(),
        gross=ScmMesaInventarioPesaje.bruto_kg,
        tare=ScmMesaInventarioPesaje.tara_kg,
        net=ScmMesaInventarioPesaje.neto_kg,
        state=ScmMesaInventarioManga.estado,
        zone=func.coalesce(ScmUbicacionInventario.nombre, ScmMesaInventarioManga.zona_hallazgo),
        operation=literal("Pesaje de inventario"),
    )).select_from(mesa_from).where(*mesa_where))

    repesaje_existence = aliased(ScmExistenciaMangaKg)
    repesaje_legacy_existence = aliased(ScmExistenciaMangaKg)
    repesaje_origin_manga = aliased(ScmManga)
    repesaje_from = _article_visual_from(
        (
        ScmMesaInventarioRepesaje.__table__
        .join(ScmMesaInventarioManga.__table__, ScmMesaInventarioManga.id == ScmMesaInventarioRepesaje.manga_id)
        .join(ScmArticulo.__table__, ScmArticulo.id == ScmMesaInventarioManga.articulo_id)
        .outerjoin(ScmUnidadFisicaKg.__table__, ScmUnidadFisicaKg.id == ScmMesaInventarioManga.unidad_fisica_id)
        .outerjoin(repesaje_existence, repesaje_existence.id == ScmUnidadFisicaKg.recepcion_vigente_id)
        .outerjoin(repesaje_legacy_existence, and_(
            repesaje_legacy_existence.id == ScmUnidadFisicaKg.existencia_manga_kg_id,
            repesaje_existence.manga_id.is_(None),
        ))
        .outerjoin(repesaje_origin_manga, repesaje_origin_manga.id == func.coalesce(
            repesaje_existence.manga_id, repesaje_legacy_existence.manga_id,
        ))
        .outerjoin(ScmUbicacionInventario.__table__, ScmUbicacionInventario.codigo == ScmMesaInventarioRepesaje.zona_hallazgo)
        )
    )
    repesaje_where = [article_filter]
    if manga_code:
        repesaje_where.append(or_(
            ScmMesaInventarioManga.codigo == manga_code,
            ScmUnidadFisicaKg.codigo == manga_code,
            repesaje_origin_manga.codigo.in_(manga_codes),
        ))
    if unit_scope is not None:
        repesaje_where.append(or_(
            unit_scope,
            _class_scope(
                ScmArticulo.clase, ScmUbicacionInventario.id,
                ScmUbicacionInventario.almacen_id,
                locations_by_class, warehouses_by_class,
            ),
        ))
    result.append(select(*_columns(
        source="INVENTORY_REWEIGHING",
        source_id=ScmMesaInventarioRepesaje.id,
        event_at=func.coalesce(ScmMesaInventarioRepesaje.captura_at, ScmMesaInventarioRepesaje.created_at),
        identity=func.coalesce(repesaje_origin_manga.codigo, ScmMesaInventarioManga.codigo),
        manga=func.coalesce(repesaje_origin_manga.codigo, ScmMesaInventarioManga.codigo),
        piece=func.coalesce(ScmMesaInventarioRepesaje.pieza_snapshot, _catalog_piece()),
        color=func.coalesce(ScmMesaInventarioRepesaje.color_snapshot, _catalog_color()),
        gross=ScmMesaInventarioRepesaje.bruto_kg,
        tare=ScmMesaInventarioRepesaje.tara_kg,
        net=ScmMesaInventarioRepesaje.neto_kg,
        state=ScmMesaInventarioRepesaje.estado,
        zone=func.coalesce(ScmUbicacionInventario.nombre, ScmMesaInventarioRepesaje.zona_hallazgo),
        operation=literal("Repesaje de inventario"),
        valid_for_delta=ScmMesaInventarioRepesaje.estado != "ANULADO",
    )).select_from(repesaje_from).where(*repesaje_where))

    return_existence = aliased(ScmExistenciaMangaKg)
    return_legacy_existence = aliased(ScmExistenciaMangaKg)
    return_origin_manga = aliased(ScmManga)
    simple_return_origin = exists(select(literal(1)).where(
        ScmMesaRetornoOrigen.union_id == ScmMesaRetornoUnion.id,
        ScmMesaRetornoOrigen.unidad_fisica_id == ScmMesaRetornoUnion.unidad_fisica_id,
    ))
    split_return_origin = exists(select(literal(1)).where(
        ScmMesaRetornoOrigen.union_id == ScmMesaRetornoUnion.id,
        ScmMesaRetornoOrigen.unidad_fisica_id != ScmMesaRetornoUnion.unidad_fisica_id,
    ))
    return_identity = case(
        (
            and_(simple_return_origin, ~split_return_origin),
            func.coalesce(return_origin_manga.codigo, ScmUnidadFisicaKg.codigo),
        ),
        else_=ScmMesaRetornoUnion.codigo,
    )
    return_from = _article_visual_from(
        (
        ScmMesaRetornoUnion.__table__
        .join(ScmUnidadFisicaKg.__table__, ScmUnidadFisicaKg.id == ScmMesaRetornoUnion.unidad_fisica_id)
        .join(ScmArticulo.__table__, ScmArticulo.id == ScmMesaRetornoUnion.articulo_scm_id)
        .outerjoin(return_existence, return_existence.id == ScmUnidadFisicaKg.recepcion_vigente_id)
        .outerjoin(return_legacy_existence, and_(
            return_legacy_existence.id == ScmUnidadFisicaKg.existencia_manga_kg_id,
            return_existence.manga_id.is_(None),
        ))
        .outerjoin(return_origin_manga, return_origin_manga.id == func.coalesce(
            return_existence.manga_id, return_legacy_existence.manga_id,
        ))
        .outerjoin(ScmUbicacionInventario.__table__, ScmUbicacionInventario.codigo == ScmMesaRetornoUnion.zona_hallazgo)
        )
    )
    return_where = [article_filter, ScmMesaRetornoUnion.neto_kg.is_not(None)]
    if manga_code:
        return_where.append(or_(
            ScmMesaRetornoUnion.codigo == manga_code,
            ScmUnidadFisicaKg.codigo == manga_code,
            return_origin_manga.codigo.in_(manga_codes),
        ))
    if unit_scope is not None:
        return_where.append(or_(
            unit_scope,
            _class_scope(
                ScmArticulo.clase, ScmUbicacionInventario.id,
                ScmUbicacionInventario.almacen_id,
                locations_by_class, warehouses_by_class,
            ),
        ))
    result.append(select(*_columns(
        source="RETURN_MESA",
        source_id=ScmMesaRetornoUnion.id,
        event_at=func.coalesce(ScmMesaRetornoUnion.captura_at, ScmMesaRetornoUnion.created_at),
        identity=return_identity,
        manga=return_identity,
        piece=func.coalesce(_catalog_piece(), ScmMesaRetornoUnion.pieza_color_sku),
        color=func.coalesce(ScmMesaRetornoUnion.color, _catalog_color()),
        gross=ScmMesaRetornoUnion.bruto_kg,
        tare=ScmMesaRetornoUnion.tara_kg,
        net=ScmMesaRetornoUnion.neto_kg,
        state=ScmMesaRetornoUnion.estado,
        zone=func.coalesce(ScmUbicacionInventario.nombre, ScmMesaRetornoUnion.zona_hallazgo),
        operation=literal("Retorno medido"),
    )).select_from(return_from).where(*return_where))

    # Generic custody returns are real scale readings too.  The unit code is
    # the canonical identity for a return/union that no longer has a manga.
    current_existence = aliased(ScmExistenciaMangaKg)
    legacy_existence = aliased(ScmExistenciaMangaKg)
    return_union_identity = aliased(ScmMesaRetornoUnion)
    measurement_from = _article_visual_from(
        (
        ScmMedicionUnidadKg.__table__
        .join(ScmUnidadFisicaKg.__table__, ScmUnidadFisicaKg.id == ScmMedicionUnidadKg.unidad_id)
        .join(ScmArticulo.__table__, ScmArticulo.id == ScmUnidadFisicaKg.articulo_scm_id)
        .outerjoin(
            current_existence,
            current_existence.id == ScmUnidadFisicaKg.recepcion_vigente_id,
        )
        .outerjoin(
            legacy_existence,
            and_(
                legacy_existence.id == ScmUnidadFisicaKg.existencia_manga_kg_id,
                # A later custody receipt can be current while retaining no
                # manga_id.  Only then may the immutable original existence
                # supply the identity; never join both identities at once.
                current_existence.manga_id.is_(None),
            ),
        )
        .outerjoin(
            ScmManga.__table__,
            ScmManga.id == func.coalesce(current_existence.manga_id, legacy_existence.manga_id),
        )
        .outerjoin(return_union_identity, return_union_identity.unidad_fisica_id == ScmUnidadFisicaKg.id)
        .outerjoin(ScmUbicacionInventario.__table__, ScmUbicacionInventario.id == ScmUnidadFisicaKg.ubicacion_id)
        )
    )
    measurement_simple_origin = exists(select(literal(1)).where(
        ScmMesaRetornoOrigen.union_id == return_union_identity.id,
        ScmMesaRetornoOrigen.unidad_fisica_id == ScmUnidadFisicaKg.id,
    ))
    measurement_split_origin = exists(select(literal(1)).where(
        ScmMesaRetornoOrigen.union_id == return_union_identity.id,
        ScmMesaRetornoOrigen.unidad_fisica_id != ScmUnidadFisicaKg.id,
    ))
    measurement_identity = case(
        (
            and_(measurement_simple_origin, ~measurement_split_origin),
            func.coalesce(ScmManga.codigo, ScmUnidadFisicaKg.codigo),
        ),
        else_=func.coalesce(
            return_union_identity.codigo, ScmManga.codigo, ScmUnidadFisicaKg.codigo,
        ),
    )
    measurement_where = [
        article_filter,
        ScmMedicionUnidadKg.intencion == "RETORNO",
        ScmMedicionUnidadKg.neto_kg > 0,
    ]
    if manga_code:
        # A custody unit may retain the historical KG-* identity while its
        # vigente receipt points at a production manga without that prefix.
        # Resolve this through the real FK and keep exact equality on either
        # canonical code; never infer a parent/child relationship by prefix.
        measurement_where.append(or_(
            return_union_identity.codigo == manga_code,
            ScmManga.codigo == manga_code,
            ScmUnidadFisicaKg.codigo == manga_code,
        ))
    if unit_scope is not None:
        measurement_where.append(unit_scope)
    result.append(select(*_columns(
        source="RETURN_MEASUREMENT",
        source_id=ScmMedicionUnidadKg.id,
        event_at=ScmMedicionUnidadKg.captured_at_utc,
        identity=measurement_identity,
        manga=measurement_identity,
        piece=_catalog_piece(),
        color=None,
        gross=ScmMedicionUnidadKg.bruto_kg,
        tare=ScmMedicionUnidadKg.tara_kg,
        net=ScmMedicionUnidadKg.neto_kg,
        state=ScmUnidadFisicaKg.estado_logistico,
        zone=None,
        operation=literal("Retorno medido"),
    )).select_from(measurement_from).where(*measurement_where))
    return result


def list_inventory_weighings(
    session, *, actor_id, manga=None, page=1, limit=25,
    fecha_desde=None, fecha_hasta=None,
):
    """Return real measurements in stable reverse chronological order."""
    try:
        page = int(page or 1)
        limit = None if limit is None else int(limit or 25)
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_PAGINATION", "pagina y limite deben ser enteros positivos.", status_code=400,
        ) from error
    if page < 1 or (limit is not None and (limit < 1 or limit > 100)):
        raise ScmServiceError(
            "INVALID_PAGINATION", "pagina debe ser >= 1 y limite debe estar entre 1 y 100.", status_code=400,
        )
    start_at, end_at = _movement_date_bounds(fecha_desde, fecha_hasta)
    manga_code = str(manga or "").strip() or None
    actor, _, locations_by_class, warehouses_by_class = _read_scope(session, actor_id)
    manga_codes = {manga_code} if manga_code else set()
    if manga_code:
        manga_codes.update(_related_manga_codes(session, manga_code))
    sources = _source_queries(
        session,
        manga_code=manga_code,
        manga_codes=manga_codes,
        locations_by_class=locations_by_class,
        warehouses_by_class=warehouses_by_class,
        include_production=actor.tiene_capacidad("MANGA_PESAJE_VER"),
    )
    base = union_all(*sources).subquery("real_measurements")
    # Compute the predecessor on the comparable subset.  Joining it back to
    # the complete stream keeps annulled readings visible without allowing an
    # annulled value to become the predecessor of a later valid reading.
    comparable = select(base).where(base.c.valid_for_delta.is_(True)).subquery("comparable_measurements")
    previous = func.lag(comparable.c.net).over(
        partition_by=comparable.c.identity,
        order_by=(comparable.c.event_at.asc(), comparable.c.stable_id.asc()),
    )
    variations = select(
        comparable.c.stable_id.label("variation_id"),
        previous.label("variation"),
    ).subquery("measurement_variations")
    with_variation = (
        select(base, (base.c.net - variations.c.variation).label("variation"))
        .outerjoin(variations, variations.c.variation_id == base.c.stable_id)
    ).subquery("measurements_with_variation")
    base_date_filter = []
    if start_at is not None:
        base_date_filter.append(base.c.event_at >= start_at)
    if end_at is not None:
        base_date_filter.append(base.c.event_at < end_at)
    date_filter = []
    if start_at is not None:
        date_filter.append(with_variation.c.event_at >= start_at)
    if end_at is not None:
        date_filter.append(with_variation.c.event_at < end_at)
    query = select(with_variation).where(*date_filter).order_by(
        with_variation.c.event_at.desc(), with_variation.c.stable_id.desc(),
    )
    if limit is not None:
        total = session.scalar(select(func.count()).select_from(base).where(*base_date_filter)) or 0
        query = query.offset((page - 1) * limit).limit(limit)
    rows = session.execute(query).mappings().all()
    items = []
    for row in rows:
        items.append({
            "id": row["source_id"],
            "manga": row["manga"],
            "fecha": _iso(row["event_at"]),
            "operacion": row["operation"],
            "pieza": row["piece"],
            "color": row["color"],
            "bruto_kg": _decimal(row["gross"]),
            "tara_kg": _decimal(row["tare"]),
            "neto_kg": _decimal(row["net"]),
            "variacion_kg": _decimal(row["variation"]),
            "estado": row["state"],
            "zona": ZONE_NAMES.get(row["zone"], row["zone"]) if row["zone"] else None,
        })
    return {"items": items, "total": len(items) if limit is None else int(total)}


def export_inventory_weighings(session, *, actor_id, manga=None, fecha_desde=None, fecha_hasta=None):
    """Load the filtered stream once for a workbook export."""
    return list_inventory_weighings(
        session, actor_id=actor_id, manga=manga, page=1, limit=None,
        fecha_desde=fecha_desde, fecha_hasta=fecha_hasta,
    )


__all__ = ["list_inventory_weighings", "export_inventory_weighings"]
