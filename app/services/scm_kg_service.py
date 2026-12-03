"""Boundaries and read helpers for the protected piece/WIP KG subledger."""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, case, cast, false, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.orm import contains_eager

from app.models.scm_articulos import (
    CLASE_PIEZA_COLOR,
    CLASE_SUBENSAMBLE_WIP,
    ScmArticulo,
)
from app.models.scm_inventory import ScmSaldoInventario, ScmUnidadLogisticaInventario, ScmUbicacionInventario
from app.models.scm_inventory_kg import (
    _iso,
    ScmExistenciaMangaKg,
    ScmMovimientoInventarioKg,
    ScmRetiroArmadoKgItem,
    ScmSaldoInventarioKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_inventario_inicial import ScmInventarioInicialManga
from app.models.scm_mesa_inventory import (
    ScmMesaInventarioLectura,
    ScmMesaInventarioManga,
    ScmMesaInventarioNoHabida,
    ScmMesaInventarioPesaje,
    ScmMesaInventarioRepesaje,
    ScmMesaInventarioRevisionSolicitud,
    ScmMesaInventarioSesion,
)
from app.models.molde import Molde, MoldePieza, Pieza
from app.models.producto import ColorBase, ColorProduccion, FamiliaColor, PiezaColor
from app.models.scm_articulos import ScmArticuloPiezaColor
from app.models.scm_ot import (
    ScmControlPesoManga,
    ScmCorreccionPesajeManga,
    ScmManga,
    ScmPesajeManga,
    ScmTrabajoColor,
    ScmTrabajoOt,
)
from app.services.scm_service_support import (
    ScmServiceError,
    acquire_kg_productive_write_lock,
)
from app.services.scm_inventory_service import (
    INVENTORY_SORTS,
    INVENTORY_STOCK_FILTERS,
    _availability_condition,
    _cursor_condition,
    _decode_inventory_cursor,
    _encode_inventory_cursor,
    _inventory_order,
    _warehouse_condition,
    _page_limit,
    _search_pattern,
)


KG_CLASSES = {CLASE_PIEZA_COLOR, CLASE_SUBENSAMBLE_WIP}
LIMA = ZoneInfo("America/Lima")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def kg_write_enabled():
    try:
        from flask import current_app
        configured = current_app.config.get("KG_RECEIPT_WRITE_ENABLED")
        if configured is not None:
            return bool(configured)
    except RuntimeError:
        pass
    return os.getenv("KG_RECEIPT_WRITE_ENABLED", "false").strip().lower() == "true"


def is_kg_article(article):
    return article is not None and article.unidad_inventario == "KG"


def assert_kg_article(article):
    if article is None or article.unidad_inventario != "KG":
        raise ScmServiceError("ARTICLE_NOT_KG_ENABLED", "El articulo no esta habilitado para inventario KG.", status_code=409)
    if article.clase not in KG_CLASSES:
        raise ScmServiceError("KG_CLASS_NOT_ALLOWED", "Solo piezas y subensambles WIP pueden usar el sublibro KG.", status_code=409)


def assert_kg_write_enabled():
    if not kg_write_enabled():
        raise ScmServiceError("KG_OPERATION_NOT_ENABLED", "La escritura del sublibro KG esta deshabilitada.", status_code=409)


def _canonical_projection(weighing, projection, correction_id=None):
    return {
        "pesaje_public_id": str(weighing.public_id),
        "correccion_aplicada_public_id": str(correction_id) if correction_id else None,
        "projection": projection,
    }


def source_token(session, weighing, projection):
    correction = session.scalar(
        select(ScmCorreccionPesajeManga)
        .where(ScmCorreccionPesajeManga.pesaje_id == weighing.id, ScmCorreccionPesajeManga.estado == "APLICADA")
        .order_by(ScmCorreccionPesajeManga.id.desc())
    )
    correction_id = correction.public_id if correction else None
    canonical = _canonical_projection(weighing, projection, correction_id)
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    return {
        "pesaje_public_id": str(weighing.public_id),
        "correccion_aplicada_public_id": str(correction_id) if correction_id else None,
        "projection_sha256": digest,
        "peso_neto_snapshot_kg": format(Decimal(str(projection["peso_fisico_neto_kg"])).quantize(Decimal("0.001")), "f"),
        "pesada_at_snapshot": projection["pesada_at"],
    }


def expected_source_payload(session, weighing, projection):
    token = source_token(session, weighing, projection)
    return {key: token[key] for key in ("pesaje_public_id", "correccion_aplicada_public_id", "projection_sha256")}


def validate_expected_source(session, weighing, projection, expected):
    if not isinstance(expected, dict):
        raise ScmServiceError("EXPECTED_WEIGHING_SOURCE_REQUIRED", "Se requiere expected_weighing_source para recibir un articulo KG.", status_code=409)
    required = {"pesaje_public_id", "correccion_aplicada_public_id", "projection_sha256"}
    if set(expected) != required:
        raise ScmServiceError("EXPECTED_WEIGHING_SOURCE_INVALID", "El token de fuente de pesaje es incompleto.", status_code=422)
    current = expected_source_payload(session, weighing, projection)
    if any(str(expected.get(key)) != str(current.get(key)) for key in required):
        raise ScmServiceError("PESAJE_VERSION_CONFLICT", "La fuente de pesaje cambio; revisa el NET vigente.", status_code=409, details={"expected_weighing_source": current})
    return source_token(session, weighing, projection)


def activate_article_for_kg(session, *, article_id):
    """Internal fixture-only opt-in. No API/admin route calls this helper."""
    acquire_kg_productive_write_lock(session)
    article = session.scalar(
        select(ScmArticulo)
        .where(ScmArticulo.id == article_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if article is None:
        raise ScmServiceError("ARTICLE_NOT_FOUND", "El articulo no existe.", status_code=404)
    if article.unidad_inventario == "KG":
        return article
    if article.clase not in KG_CLASSES:
        raise ScmServiceError("KG_CLASS_NOT_ALLOWED", "Solo piezas y subensambles WIP pueden usar el sublibro KG.", status_code=409)
    legacy_rows = session.scalars(select(ScmSaldoInventario).where(ScmSaldoInventario.articulo_scm_id == article.id).with_for_update()).all()
    if any(Decimal(value or 0) != 0 for legacy in legacy_rows for value in (legacy.cantidad_fisica, legacy.cantidad_reservada, legacy.cantidad_no_disponible)):
        raise ScmServiceError("KG_OPT_IN_LEGACY_BALANCE", "El articulo conserva saldo UN y no puede activarse como KG.", status_code=409)
    from app.models.scm_warehouse import ScmExistenciaManga
    if session.scalar(select(ScmExistenciaManga.id).where(ScmExistenciaManga.articulo_scm_id == article.id, ScmExistenciaManga.estado_logistico != "REVERSADA")) is not None:
        raise ScmServiceError("KG_OPT_IN_LEGACY_EXISTENCE", "El articulo conserva una existencia UN.", status_code=409)
    if session.scalar(select(ScmUnidadLogisticaInventario.id).where(ScmUnidadLogisticaInventario.articulo_scm_id == article.id)) is not None:
        raise ScmServiceError("KG_OPT_IN_LOGISTIC_UNIT", "El articulo conserva una unidad logistica generica.", status_code=409)
    article.unidad_inventario = "KG"
    article.version += 1
    session.flush()
    return article


def deactivate_article_from_kg(session, *, article_id):
    # Serialize downgrade with every productive KG writer before taking the
    # article row lock, then force a fresh version for the governed decision.
    acquire_kg_productive_write_lock(session)
    article = session.scalar(
        select(ScmArticulo)
        .where(ScmArticulo.id == article_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if article is None:
        raise ScmServiceError("ARTICLE_NOT_FOUND", "El articulo no existe.", status_code=404)
    if article.unidad_inventario != "KG":
        return article
    if article.clase in KG_CLASSES:
        raise ScmServiceError(
            "KG_ARTICLE_POLICY_IMMUTABLE",
            "Las piezas y subensambles WIP deben conservar KG como unidad oficial.",
            status_code=409,
        )
    balance_rows = session.scalars(select(ScmSaldoInventarioKg).where(ScmSaldoInventarioKg.articulo_scm_id == article.id).with_for_update()).all()
    if any(Decimal(value or 0) != 0 for balance in balance_rows for value in (balance.cantidad_fisica_kg, balance.cantidad_reservada_kg, balance.cantidad_no_disponible_kg)):
        raise ScmServiceError("KG_DOWNGRADE_NONZERO", "El sublibro KG conserva saldo.", status_code=409)
    if session.scalar(select(ScmExistenciaMangaKg.id).where(ScmExistenciaMangaKg.articulo_scm_id == article.id, ScmExistenciaMangaKg.estado_logistico != "REVERSADA")) is not None:
        raise ScmServiceError("KG_DOWNGRADE_ACTIVE_EXISTENCE", "El sublibro KG conserva una existencia activa.", status_code=409)
    marker = object()
    previous_bypass = getattr(article, "_allow_kg_downgrade", marker)
    article._allow_kg_downgrade = True
    try:
        article.unidad_inventario = "UN"
        article.version += 1
        session.flush()
    finally:
        if previous_bypass is marker:
            delattr(article, "_allow_kg_downgrade")
        else:
            article._allow_kg_downgrade = previous_bypass
    return article


def kg_balance_payload(balance):
    return balance.to_dict()


def _kg_total_text(value):
    return format(Decimal(str(value or 0)).quantize(Decimal("0.001")), "f")


def kg_piece_selector_key(pieza_id):
    """Return the canonical scope key shared by API filtering and cursors."""
    if pieza_id is None:
        return None
    selector = str(pieza_id).strip().upper()
    if ":" in selector:
        selector_kind, selector_value = selector.split(":", 1)
    else:
        selector_kind, selector_value = "PIEZA", selector
    try:
        selector_number = int(selector_value)
    except (TypeError, ValueError) as exc:
        raise ScmServiceError(
            "INVALID_PIEZA_ID",
            "pieza_id debe ser un identificador PIEZA/WIP/ARTICULO válido.",
            status_code=422,
        ) from exc
    if selector_number <= 0 or selector_kind not in {"PIEZA", "WIP", "ARTICULO"}:
        raise ScmServiceError(
            "INVALID_PIEZA_ID",
            "pieza_id debe ser un identificador PIEZA/WIP/ARTICULO válido.",
            status_code=422,
        )
    return f"{selector_kind}:{selector_number}"


def kg_piece_selector_keys(pieza_id):
    """Normalize a CSV selector to a deterministic, duplicate-free scope."""
    if pieza_id is None or not str(pieza_id).strip():
        return ()
    values = [part.strip() for part in str(pieza_id).split(",")]
    if any(not value for value in values):
        raise ScmServiceError(
            "INVALID_PIEZA_ID",
            "pieza_id debe ser un identificador PIEZA/WIP/ARTICULO válido.",
            status_code=422,
        )
    return tuple(sorted({kg_piece_selector_key(value) for value in values}))


def kg_piece_selector_scope(pieza_id):
    """Return the canonical cursor scope without putting a long CSV in it."""
    keys = kg_piece_selector_keys(pieza_id)
    if not keys:
        return None
    if len(keys) == 1:
        return keys[0]
    digest = hashlib.sha256(",".join(keys).encode("utf-8")).hexdigest()[:16]
    return f"SET:{digest}"


def kg_article_selector(pieza_id):
    """Build the shared master-piece/WIP selector for read-only views."""
    selector_keys = kg_piece_selector_keys(pieza_id)
    if not selector_keys:
        return None
    piece_ids = []
    wip_ids = []
    article_ids = []
    for selector_key in selector_keys:
        selector_kind, selector_value = selector_key.split(":", 1)
        selector_number = int(selector_value)
        if selector_kind == "PIEZA":
            piece_ids.append(selector_number)
        elif selector_kind == "WIP":
            wip_ids.append(selector_number)
        else:
            article_ids.append(selector_number)
    clauses = []
    if piece_ids:
        piece_articles = (
            select(ScmArticuloPiezaColor.articulo_id)
            .join(PiezaColor, PiezaColor.sku == ScmArticuloPiezaColor.pieza_color_sku)
            .where(PiezaColor.pieza_id.in_(piece_ids))
        )
        clauses.append(ScmArticulo.id.in_(piece_articles))
    if wip_ids:
        clauses.append(
            (ScmArticulo.id.in_(wip_ids))
            & (ScmArticulo.clase == CLASE_SUBENSAMBLE_WIP)
        )
    if article_ids:
        clauses.append(ScmArticulo.id.in_(article_ids))
    return or_(*clauses)


def latest_kg_movement_at(session, balance_ids):
    """Return one grouped latest-movement lookup for a page/export snapshot."""
    balance_ids = {value for value in balance_ids if value is not None}
    if not balance_ids:
        return {}
    return {
        saldo_id: created_at
        for saldo_id, created_at in session.execute(
            select(
                ScmMovimientoInventarioKg.saldo_id,
                func.max(ScmMovimientoInventarioKg.created_at),
            ).where(ScmMovimientoInventarioKg.saldo_id.in_(balance_ids))
            .group_by(ScmMovimientoInventarioKg.saldo_id)
        )
    }


def kg_movement_payload(movement, metadata=None):
    payload = movement.to_dict()
    payload.update({
        "articulo_scm_id": movement.saldo.articulo_scm_id,
        "articulo_codigo": movement.saldo.articulo.codigo,
        "articulo_nombre": movement.saldo.articulo.nombre,
        "ubicacion_codigo": movement.saldo.ubicacion.codigo,
    })
    if metadata:
        payload.update(metadata)
    return payload


def _kg_catalog_metadata(session, article_ids):
    """Bulk-load the normalized piece/color catalog for KG articles.

    A piece can legitimately have several colors and several compatible
    molds.  The sets are retained so callers can expose a value only when it
    is unambiguous; a catalog name is never parsed from an article label.
    """
    article_ids = {int(value) for value in article_ids if value is not None}
    if not article_ids:
        return {}
    rows = session.execute(
        select(
            ScmArticuloPiezaColor.articulo_id,
            Pieza.id.label("piece_id"), Pieza.codigo.label("piece_code"), Pieza.nombre.label("piece_name"),
            ColorBase.nombre.label("base_name"), FamiliaColor.nombre.label("family_name"),
            ColorProduccion.hex_referencia.label("color_hex"),
            Molde.nombre.label("mold_name"),
        )
        .select_from(ScmArticuloPiezaColor)
        .join(PiezaColor, PiezaColor.sku == ScmArticuloPiezaColor.pieza_color_sku)
        .outerjoin(Pieza, Pieza.id == PiezaColor.pieza_id)
        .outerjoin(ColorProduccion, ColorProduccion.id == PiezaColor.color_produccion_id)
        .outerjoin(ColorBase, ColorBase.id == ColorProduccion.color_base_id)
        .outerjoin(FamiliaColor, FamiliaColor.id == ColorProduccion.familia_color_id)
        .outerjoin(
            MoldePieza,
            and_(MoldePieza.pieza_id == Pieza.id, MoldePieza.activo.is_(True)),
        )
        .outerjoin(Molde, and_(Molde.codigo == MoldePieza.molde_id, Molde.activo.is_(True)))
        .where(ScmArticuloPiezaColor.articulo_id.in_(article_ids))
    ).mappings()
    metadata = {}
    for row in rows:
        value = metadata.setdefault(row["articulo_id"], {
            "piece_ids": set(), "piece_codes": set(), "piece_names": set(), "colors": set(), "molds": set(),
        })
        if row["piece_id"] is not None:
            value["piece_ids"].add(row["piece_id"])
            if row["piece_code"]:
                value["piece_codes"].add(row["piece_code"])
            if row["piece_name"]:
                value["piece_names"].add(row["piece_name"])
        color_name = " ".join(
            part for part in (row["base_name"], row["family_name"]) if part
        ).strip()
        if color_name:
            value["colors"].add((color_name, row["color_hex"]))
        if row["mold_name"]:
            value["molds"].add(row["mold_name"])
    return metadata


def _kg_actual_metadata(session, balance_ids):
    """Bulk-load production snapshots that can identify a physical balance."""
    balance_ids = {value for value in balance_ids if value is not None}
    if not balance_ids:
        return {}
    rows = session.execute(
        select(
            ScmExistenciaMangaKg.saldo_id,
            ScmTrabajoColor.molde_codigo_snapshot,
            ScmTrabajoColor.color_nombre_snapshot,
            Molde.nombre.label("mold_name"),
            ColorProduccion.hex_referencia.label("color_hex"),
        )
        .select_from(ScmExistenciaMangaKg)
        .join(ScmManga, ScmManga.id == ScmExistenciaMangaKg.manga_id)
        .join(ScmTrabajoOt, ScmTrabajoOt.id == ScmManga.trabajo_ot_id)
        .join(ScmTrabajoColor, ScmTrabajoColor.trabajo_ot_id == ScmTrabajoOt.id)
        .outerjoin(Molde, Molde.codigo == ScmTrabajoColor.molde_codigo_snapshot)
        .outerjoin(ColorProduccion, ColorProduccion.id == ScmTrabajoColor.color_id_snapshot)
        .where(
            ScmExistenciaMangaKg.saldo_id.in_(balance_ids),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
    ).mappings()
    metadata = {}
    for row in rows:
        value = metadata.setdefault(row["saldo_id"], {"colors": set(), "molds": set()})
        mold_name = row["mold_name"] or row["molde_codigo_snapshot"]
        if mold_name:
            value["molds"].add(mold_name)
        if row["color_nombre_snapshot"]:
            value["colors"].add((row["color_nombre_snapshot"], row["color_hex"]))
    return metadata


def _kg_movement_actual_metadata(session, movement_ids):
    """Resolve snapshots attached to each movement or its referenced manga."""
    movement_ids = {value for value in movement_ids if value is not None}
    if not movement_ids:
        return {}
    movement = ScmMovimientoInventarioKg
    unit_existence = aliased(ScmExistenciaMangaKg)
    rows = session.execute(
        select(
            movement.id.label("movement_id"),
            ScmTrabajoColor.molde_codigo_snapshot,
            ScmTrabajoColor.color_nombre_snapshot,
            Molde.nombre.label("mold_name"),
            ColorProduccion.hex_referencia.label("color_hex"),
        )
        .select_from(movement)
        .outerjoin(
            ScmExistenciaMangaKg,
            ScmExistenciaMangaKg.movimiento_ingreso_id == movement.id,
        )
        .outerjoin(ScmRetiroArmadoKgItem, ScmRetiroArmadoKgItem.movimiento_id == movement.id)
        .outerjoin(ScmUnidadFisicaKg, or_(
            ScmUnidadFisicaKg.id == ScmRetiroArmadoKgItem.unidad_id,
            and_(
                movement.referencia_tipo == "RETIRO_ARMADO_KG",
                cast(ScmUnidadFisicaKg.id, String) == movement.referencia_id,
            ),
        ))
        .outerjoin(unit_existence, unit_existence.id == ScmUnidadFisicaKg.existencia_manga_kg_id)
        .outerjoin(
            ScmPesajeManga,
            and_(
                movement.referencia_tipo == "PESAJE_MANGA",
                cast(ScmPesajeManga.public_id, String) == movement.referencia_id,
            ),
        )
        .outerjoin(
            ScmControlPesoManga,
            and_(
                movement.referencia_tipo == "CONTROL_PESO_MANGA",
                cast(ScmControlPesoManga.public_id, String) == movement.referencia_id,
            ),
        )
        .outerjoin(
            ScmManga,
            or_(
                ScmManga.id == ScmExistenciaMangaKg.manga_id,
                ScmManga.id == unit_existence.manga_id,
                and_(
                    movement.referencia_tipo == "MANGA",
                    cast(ScmManga.public_id, String) == movement.referencia_id,
                ),
                ScmManga.id == ScmPesajeManga.manga_id,
                ScmManga.id == ScmControlPesoManga.manga_id,
            ),
        )
        .outerjoin(ScmTrabajoOt, ScmTrabajoOt.id == ScmManga.trabajo_ot_id)
        .outerjoin(ScmTrabajoColor, ScmTrabajoColor.trabajo_ot_id == ScmTrabajoOt.id)
        .outerjoin(Molde, Molde.codigo == ScmTrabajoColor.molde_codigo_snapshot)
        .outerjoin(ColorProduccion, ColorProduccion.id == ScmTrabajoColor.color_id_snapshot)
        .where(movement.id.in_(movement_ids))
    ).mappings()
    metadata = {}
    for row in rows:
        value = metadata.setdefault(row["movement_id"], {"colors": set(), "molds": set()})
        mold_name = row["mold_name"] or row["molde_codigo_snapshot"]
        if mold_name:
            value["molds"].add(mold_name)
        if row["color_nombre_snapshot"]:
            value["colors"].add((row["color_nombre_snapshot"], row["color_hex"]))
    return metadata


def _kg_movement_row_metadata(session, rows):
    """Enrich movements only with their own/manga snapshots.

    A movement has no safe implied mold from its balance or from the piece
    catalog.  Missing or multiple snapshots therefore remain null.
    """
    rows = list(rows)
    catalog = _kg_catalog_metadata(session, [row.get("article_id") for row in rows])
    actual = _kg_movement_actual_metadata(session, [row.get("movement_id") for row in rows])
    output = {}
    for row in rows:
        article_id = row.get("article_id")
        value = catalog.get(article_id, {})
        piece_ids = value.get("piece_ids", set())
        piece_names = value.get("piece_names", set())
        if row.get("class_name") == CLASE_SUBENSAMBLE_WIP:
            piece_id = None
            piece_key = f"WIP:{article_id}"
            piece_name = row.get("article_name")
        elif row.get("class_name") == CLASE_PIEZA_COLOR and len(piece_ids) == 1:
            piece_id = next(iter(piece_ids))
            piece_key = f"PIEZA:{piece_id}"
            piece_name = next(iter(piece_names), None)
        else:
            piece_id = None
            piece_key = f"ARTICULO:{article_id}"
            piece_name = None if row.get("class_name") == CLASE_PIEZA_COLOR else row.get("article_name")
        actual_value = actual.get(row.get("movement_id"), {})
        if row.get("class_name") == CLASE_SUBENSAMBLE_WIP:
            actual_colors = actual_molds = set()
        else:
            actual_colors = actual_value.get("colors", set())
            actual_molds = actual_value.get("molds", set())
        color = next(iter(actual_colors), None) if len(actual_colors) == 1 else None
        catalog_colors = value.get("colors", set())
        if color is None and not actual_colors and len(catalog_colors) == 1:
            color = next(iter(catalog_colors))
        output[row.get("row_key", row.get("movement_id", article_id))] = {
            "pieza_id": piece_id,
            "pieza_clave": piece_key,
            "pieza_codigo": next(iter(value.get("piece_codes", set())), None) if piece_id is not None else None,
            "pieza_nombre": piece_name,
            "molde_nombre": next(iter(actual_molds), None) if len(actual_molds) == 1 else None,
            "color_nombre": color[0] if color else None,
            "color_hex": color[1] if color else None,
        }
    return output


def _kg_row_metadata(session, rows):
    """Return stable piece/WIP identities for balance-shaped mappings."""
    rows = list(rows)
    catalog = _kg_catalog_metadata(session, [row.get("article_id") for row in rows])
    actual = _kg_actual_metadata(session, [row.get("balance_id") for row in rows])
    output = {}
    for row in rows:
        article_id = row.get("article_id")
        article_class = row.get("class_name")
        catalog_value = catalog.get(article_id, {})
        piece_ids = catalog_value.get("piece_ids", set())
        piece_names = catalog_value.get("piece_names", set())
        if article_class == CLASE_SUBENSAMBLE_WIP:
            piece_id = None
            piece_key = f"WIP:{article_id}"
            piece_name = row.get("article_name")
            color_name = color_hex = mold_name = None
        elif article_class == CLASE_PIEZA_COLOR:
            piece_id = next(iter(piece_ids)) if len(piece_ids) == 1 else None
            piece_key = f"PIEZA:{piece_id}" if piece_id is not None else f"ARTICULO:{article_id}"
            piece_name = next(iter(piece_names), None) if piece_id is not None else None
            actual_value = actual.get(row.get("balance_id"), {})
            actual_colors = actual_value.get("colors", set())
            catalog_colors = catalog_value.get("colors", set())
            actual_molds = actual_value.get("molds", set())
            chosen_color = next(iter(actual_colors), None) if len(actual_colors) == 1 else None
            if chosen_color is None and not actual_colors and len(catalog_colors) == 1:
                chosen_color = next(iter(catalog_colors))
            color_name, color_hex = chosen_color or (None, None)
            mold_name = " · ".join(sorted(actual_molds)) if actual_molds else None
        else:
            piece_id = None
            piece_key = f"ARTICULO:{article_id}"
            piece_name = row.get("article_name")
            color_name = color_hex = mold_name = None
        output[row.get("row_key", row.get("balance_id", article_id))] = {
            "pieza_id": piece_id,
            "pieza_clave": piece_key,
            "pieza_codigo": next(iter(catalog_value.get("piece_codes", set())), None) if piece_id is not None else None,
            "pieza_nombre": piece_name,
            "molde_nombre": mold_name,
            "color_nombre": color_name,
            "color_hex": color_hex,
        }
    return output


def _kg_inventory_metadata(session, balance_ids):
    """Bulk-resolve current physical-inventory evidence for balance rows.

    The stock ledger remains authoritative.  This read model only follows
    stable existence/unit and inventory-evidence foreign keys for the balances
    already visible to the caller; it never guesses a room from article text.
    """
    from app.services.scm_mesa_zones import ZONE_NAMES

    balance_ids = {value for value in balance_ids if value is not None}
    if not balance_ids:
        return {}
    current_states = {"EN_PRODUCCION", "DISPONIBLE_PRODUCCION", "RECIBIDA_ALMACEN"}
    outgoing_states = {"RETIRADA_ARMADO", "RETIRADA_CLIENTE_MN31", "REVERSADA"}
    current = session.execute(
        select(
            ScmExistenciaMangaKg.id,
            ScmExistenciaMangaKg.saldo_id,
            ScmExistenciaMangaKg.manga_id,
            ScmExistenciaMangaKg.unidad_fisica_kg_id,
            ScmExistenciaMangaKg.cantidad_fisica_kg,
        )
        .select_from(ScmExistenciaMangaKg)
        .join(ScmSaldoInventarioKg, ScmSaldoInventarioKg.id == ScmExistenciaMangaKg.saldo_id)
        .where(
            ScmExistenciaMangaKg.saldo_id.in_(balance_ids),
            ScmExistenciaMangaKg.ubicacion_id == ScmSaldoInventarioKg.ubicacion_id,
            ScmExistenciaMangaKg.articulo_scm_id == ScmSaldoInventarioKg.articulo_scm_id,
            ScmExistenciaMangaKg.estado_logistico.in_(current_states),
            ScmExistenciaMangaKg.cantidad_fisica_kg > 0,
        )
    ).all()
    evidence_rows = session.execute(
        select(
            ScmExistenciaMangaKg.id,
            ScmExistenciaMangaKg.saldo_id,
            ScmExistenciaMangaKg.manga_id,
            ScmExistenciaMangaKg.unidad_fisica_kg_id,
        )
        .select_from(ScmExistenciaMangaKg)
        .join(ScmSaldoInventarioKg, ScmSaldoInventarioKg.id == ScmExistenciaMangaKg.saldo_id)
        .where(
            ScmExistenciaMangaKg.saldo_id.in_(balance_ids),
            ScmExistenciaMangaKg.ubicacion_id == ScmSaldoInventarioKg.ubicacion_id,
            ScmExistenciaMangaKg.articulo_scm_id == ScmSaldoInventarioKg.articulo_scm_id,
        )
    ).all()
    unit_ids = {row.unidad_fisica_kg_id for row in current if row.unidad_fisica_kg_id is not None}
    units = {
        row.id: row for row in session.scalars(
            select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id.in_(unit_ids))
        )
    } if unit_ids else {}
    orphan_units = session.scalars(
        select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.saldo_id.in_(balance_ids))
    ).all()
    for unit in orphan_units:
        units.setdefault(unit.id, unit)
    balance_attrs = session.execute(
        select(ScmSaldoInventarioKg.id, ScmSaldoInventarioKg.ubicacion_id, ScmSaldoInventarioKg.articulo_scm_id)
        .where(ScmSaldoInventarioKg.id.in_(balance_ids))
    ).all()
    balance_location_by_id = {row.id: row.ubicacion_id for row in balance_attrs}
    balance_article_by_id = {row.id: row.articulo_scm_id for row in balance_attrs}
    valid_unit_rows = [
        unit for unit in units.values()
        if unit.estado == "ACTIVA"
        and unit.estado_logistico not in outgoing_states
        and unit.saldo_id in balance_ids
        and unit.ubicacion_id == balance_location_by_id.get(unit.saldo_id)
        and unit.articulo_scm_id == balance_article_by_id.get(unit.saldo_id)
    ]
    live_unit_saldos = {unit.id: unit.saldo_id for unit in valid_unit_rows}
    valid_current = [
        row for row in current
        if row.unidad_fisica_kg_id is None or live_unit_saldos.get(row.unidad_fisica_kg_id) == row.saldo_id
    ]
    by_existence = {row.id: row.saldo_id for row in valid_current}
    by_unit = {row.unidad_fisica_kg_id: row.saldo_id for row in valid_current if row.unidad_fisica_kg_id is not None}
    evidence_by_existence = {row.id: row.saldo_id for row in evidence_rows}
    evidence_by_unit = {row.unidad_fisica_kg_id: row.saldo_id for row in evidence_rows if row.unidad_fisica_kg_id is not None}
    for unit in valid_unit_rows:
        by_unit.setdefault(unit.id, unit.saldo_id)
    by_shadow = {}
    result = {
        balance_id: {
            "zonas_registradas": [],
            "sin_zona_registrada": False,
            "ultimo_inventariado": None,
            "_latest_sort": None,
        }
        for balance_id in balance_ids
    }
    physical_by_balance = dict(session.execute(
        select(ScmSaldoInventarioKg.id, ScmSaldoInventarioKg.cantidad_fisica_kg)
        .where(ScmSaldoInventarioKg.id.in_(balance_ids))
    ).all())
    covered_by_balance = {}
    identity_records = []
    unit_ids_by_existence = {}
    for unit in valid_unit_rows:
        parent = unit.existencia_manga_kg_id
        if parent is not None and by_existence.get(parent) == unit.saldo_id:
            unit_ids_by_existence.setdefault(parent, set()).add(unit.id)
    matched_units = set()
    for row in valid_current:
        linked_units = unit_ids_by_existence.get(row.id, set())
        if row.unidad_fisica_kg_id is not None:
            linked_units.add(row.unidad_fisica_kg_id)
        identity_records.append((row.saldo_id, row.manga_id, row.id, linked_units))
        matched_units.update(linked_units)
        covered_by_balance[row.saldo_id] = covered_by_balance.get(row.saldo_id, Decimal("0")) + Decimal(row.cantidad_fisica_kg or 0)
    for unit in valid_unit_rows:
        if unit.id in matched_units:
            continue
        identity_records.append((unit.saldo_id, None, None, {unit.id}))
        weight = unit.kg_verificados if unit.kg_verificados is not None else unit.kg_entregado
        covered_by_balance[unit.saldo_id] = covered_by_balance.get(unit.saldo_id, Decimal("0")) + Decimal(weight or 0)
    for balance_id, physical in physical_by_balance.items():
        if Decimal(physical or 0) > covered_by_balance.get(balance_id, Decimal("0")):
            result[balance_id]["sin_zona_registrada"] = True

    def zone_name(code):
        code = str(code or "").strip()
        return ZONE_NAMES.get(code, code) if code else None

    def state_label(session_state, revision_state=None):
        if revision_state == "APROBADA":
            return "APROBADA"
        if revision_state == "SOLICITADA":
            return "EN_REVISION"
        return "ABIERTA" if session_state == "ABIERTA" else "CERRADA"

    def add_zone(balance_id, code):
        name = zone_name(code)
        if name:
            result[balance_id]["zonas_registradas"].append(name)
        else:
            result[balance_id]["sin_zona_registrada"] = True

    def add_latest(balance_id, *, event_at, tipo, clase_evidencia, estado_sesion=None, fecha_referencia=None):
        candidate_sort = event_at
        previous_sort = result[balance_id]["_latest_sort"]
        if candidate_sort is None and previous_sort is not None:
            return
        if candidate_sort is not None and previous_sort is not None and candidate_sort <= previous_sort:
            return
        result[balance_id]["_latest_sort"] = candidate_sort
        result[balance_id]["ultimo_inventariado"] = {
            "tipo": tipo,
            "fecha": _iso(event_at) if event_at is not None else None,
            "fecha_referencia": fecha_referencia,
            "procedencia": tipo,
            "clase_evidencia": clase_evidencia,
            "estado": estado_sesion,
            "estado_sesion": estado_sesion,
        }

    existence_keys = set(by_existence) | set(evidence_by_existence)
    unit_keys = set(by_unit) | set(evidence_by_unit)
    shadow_filter = or_(
        ScmMesaInventarioManga.kardex_existence_id.in_(existence_keys),
        ScmMesaInventarioManga.unidad_fisica_id.in_(unit_keys),
    ) if existence_keys or unit_keys else false()
    shadows = session.execute(
        select(
            ScmMesaInventarioManga.id,
            ScmMesaInventarioManga.kardex_existence_id,
            ScmMesaInventarioManga.unidad_fisica_id,
            ScmMesaInventarioManga.zona_hallazgo,
            ScmMesaInventarioManga.estado,
            ScmMesaInventarioManga.articulo_id,
            ScmMesaInventarioManga.created_at,
        ).where(shadow_filter)
    ).all()
    shadow_ids = set()
    base_zones = {}
    base_created_at = {}
    shadow_states = {}
    shadows_by_existence = {}
    shadows_by_unit = {}
    latest_events = {}
    for shadow in shadows:
        balance_id = (
            by_existence.get(shadow.kardex_existence_id)
            or by_unit.get(shadow.unidad_fisica_id)
            or evidence_by_existence.get(shadow.kardex_existence_id)
            or evidence_by_unit.get(shadow.unidad_fisica_id)
        )
        if balance_id is None:
            continue
        if shadow.articulo_id != balance_article_by_id.get(balance_id):
            continue
        shadow_ids.add(shadow.id)
        by_shadow[shadow.id] = balance_id
        base_zones[shadow.id] = shadow.zona_hallazgo
        base_created_at[shadow.id] = shadow.created_at
        shadow_states[shadow.id] = shadow.estado
        if shadow.kardex_existence_id is not None:
            shadows_by_existence.setdefault(shadow.kardex_existence_id, []).append(shadow.id)
        if shadow.unidad_fisica_id is not None:
            shadows_by_unit.setdefault(shadow.unidad_fisica_id, []).append(shadow.id)

    if shadow_ids:
        reading_rows = session.execute(
            select(
                ScmMesaInventarioLectura.manga_id,
                ScmMesaInventarioLectura.zona_lectura,
                ScmMesaInventarioLectura.created_at,
                ScmMesaInventarioSesion.estado.label("session_state"),
                ScmMesaInventarioRevisionSolicitud.estado.label("revision_state"),
            )
            .select_from(ScmMesaInventarioLectura)
            .join(ScmMesaInventarioSesion, ScmMesaInventarioSesion.id == ScmMesaInventarioLectura.sesion_id)
            .outerjoin(ScmMesaInventarioRevisionSolicitud, ScmMesaInventarioRevisionSolicitud.sesion_id == ScmMesaInventarioSesion.id)
            .where(ScmMesaInventarioLectura.manga_id.in_(shadow_ids))
            .order_by(ScmMesaInventarioLectura.created_at.desc(), ScmMesaInventarioLectura.id.desc())
        ).all()
        for row in reading_rows:
            latest_events.setdefault(row.manga_id, {
                "at": row.created_at,
                "zone": row.zona_lectura,
                "tipo": "CONTEO_C66",
                "clase": "LECTURA_HABITACION",
                "estado": state_label(row.session_state, row.revision_state),
            })
        reweigh_rows = session.execute(
            select(
                ScmMesaInventarioRepesaje.manga_id,
                ScmMesaInventarioRepesaje.zona_hallazgo,
                ScmMesaInventarioRepesaje.created_at,
                ScmMesaInventarioRepesaje.estado.label("reweigh_state"),
                ScmMesaInventarioSesion.estado.label("session_state"),
                ScmMesaInventarioRevisionSolicitud.estado.label("revision_state"),
            )
            .select_from(ScmMesaInventarioRepesaje)
            .join(ScmMesaInventarioSesion, ScmMesaInventarioSesion.id == ScmMesaInventarioRepesaje.sesion_id)
            .outerjoin(ScmMesaInventarioRevisionSolicitud, ScmMesaInventarioRevisionSolicitud.sesion_id == ScmMesaInventarioSesion.id)
            .where(
                ScmMesaInventarioRepesaje.manga_id.in_(shadow_ids),
                ScmMesaInventarioRepesaje.estado != "ANULADO",
            )
            .order_by(ScmMesaInventarioRepesaje.created_at.desc(), ScmMesaInventarioRepesaje.id.desc())
        ).all()
        for row in reweigh_rows:
            previous = latest_events.get(row.manga_id)
            if previous is None or row.created_at > previous["at"]:
                latest_events[row.manga_id] = {
                    "at": row.created_at,
                    "zone": row.zona_hallazgo,
                    "tipo": "REPESAJE_INVENTARIO",
                    "clase": "REPESAJE",
                    "estado": state_label(row.session_state, row.revision_state),
                }
        no_habida_rows = session.execute(
            select(
                ScmMesaInventarioNoHabida.manga_id,
                ScmMesaInventarioNoHabida.created_at,
                ScmMesaInventarioSesion.estado.label("session_state"),
                ScmMesaInventarioRevisionSolicitud.estado.label("revision_state"),
            )
            .select_from(ScmMesaInventarioNoHabida)
            .join(ScmMesaInventarioSesion, ScmMesaInventarioSesion.id == ScmMesaInventarioNoHabida.sesion_id)
            .outerjoin(ScmMesaInventarioRevisionSolicitud, ScmMesaInventarioRevisionSolicitud.sesion_id == ScmMesaInventarioNoHabida.sesion_id)
            .where(ScmMesaInventarioNoHabida.manga_id.in_(shadow_ids))
            .order_by(ScmMesaInventarioNoHabida.created_at.desc(), ScmMesaInventarioNoHabida.id.desc())
        ).all()
        for row in no_habida_rows:
            previous = latest_events.get(row.manga_id)
            if previous is None or row.created_at > previous["at"]:
                latest_events[row.manga_id] = {
                    "at": row.created_at,
                    "zone": None,
                    "tipo": "CONTEO_C66",
                    "clase": "NO_HABIDA",
                    "estado": state_label(row.session_state, row.revision_state),
                }
        weighing_rows = session.execute(
            select(
                ScmMesaInventarioPesaje.manga_id,
                ScmMesaInventarioPesaje.created_at,
            )
            .where(ScmMesaInventarioPesaje.manga_id.in_(shadow_ids))
            .order_by(ScmMesaInventarioPesaje.created_at.desc(), ScmMesaInventarioPesaje.id.desc())
        ).all()
        for row in weighing_rows:
            previous = latest_events.get(row.manga_id)
            if previous is None or row.created_at > previous["at"]:
                latest_events[row.manga_id] = {
                    "at": row.created_at,
                    # Mesa pesaje has no room field; keep the materialized
                    # shadow room if it is still current.
                    "zone": base_zones.get(row.manga_id),
                    "tipo": "PESAJE_INVENTARIO",
                    "clase": "PESAJE_MESA",
                    "estado": None,
                }

    for shadow_id in shadow_ids:
        balance_id = by_shadow[shadow_id]
        event = latest_events.get(shadow_id)
        if event is not None:
            add_latest(
                balance_id, event_at=event["at"], tipo=event["tipo"],
                clase_evidencia=event["clase"], estado_sesion=event["estado"],
            )

    production_manga_ids = {manga_id for _, manga_id, _, _ in identity_records if manga_id is not None}
    preload_by_manga = {}
    if production_manga_ids:
        preload_rows = session.execute(
            select(
                ScmInventarioInicialManga.manga_id,
                ScmInventarioInicialManga.zona_codigo,
                ScmInventarioInicialManga.fuente_tipo,
                ScmInventarioInicialManga.evidencia_json,
            ).where(ScmInventarioInicialManga.manga_id.in_(production_manga_ids))
        ).all()
        for row in preload_rows:
            preload_by_manga[row.manga_id] = row

    def local_date(value):
        if value is None:
            return None
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value).date()
            except ValueError:
                return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(LIMA).date()

    def preload_date(row):
        evidence = row.evidencia_json if isinstance(row.evidencia_json, dict) else {}
        value = evidence.get("zona_informada_el")
        try:
            return datetime.strptime(str(value), "%Y-%m-%d").date() if value else None
        except ValueError:
            return None

    # A physical existence is not fully attributable merely because its KG is
    # included in the saldo.  Every current identity needs either a current
    # shadow/event zone or a stable historical preload zone.
    for saldo_id, manga_id, existence_id, linked_units in identity_records:
        preload = preload_by_manga.get(manga_id)
        reference_day = preload_date(preload) if preload is not None else None
        identity_shadows = set(shadows_by_existence.get(existence_id, ()))
        for unit_id in linked_units:
            identity_shadows.update(shadows_by_unit.get(unit_id, ()))
        identity_shadows = {shadow for shadow in identity_shadows if by_shadow[shadow] == saldo_id}
        covered = False
        had_real_event = False
        for shadow_id in identity_shadows:
            event = latest_events.get(shadow_id)
            zone = None
            if event is not None:
                had_real_event = True
                event_day = local_date(event["at"])
                # The historical zone is authoritative only when the real
                # observation is older than the date Planta reported it.
                zone = (
                    preload.zona_codigo
                    if preload is not None and preload.zona_codigo and reference_day and event_day and event_day < reference_day
                    else event.get("zone")
                )
            else:
                base_zone = base_zones.get(shadow_id)
                base_day = local_date(base_created_at.get(shadow_id))
                zone = (
                    preload.zona_codigo
                    if preload is not None and preload.zona_codigo and reference_day and base_day and base_day < reference_day
                    else base_zone
                )
                if not zone and preload is not None:
                    zone = preload.zona_codigo
            if shadow_states.get(shadow_id) in {"BAJA_COMPROBADA", "BAJA_NO_RECUPERABLE"}:
                zone = None
            if zone:
                add_zone(saldo_id, zone)
                covered = True
        if not identity_shadows and preload is not None and preload.zona_codigo:
            add_zone(saldo_id, preload.zona_codigo)
            covered = True
        if preload is not None and not had_real_event:
            evidence = preload.evidencia_json if isinstance(preload.evidencia_json, dict) else {}
            add_latest(
                saldo_id, event_at=None, tipo="PRECARGA_HISTORICA",
                clase_evidencia=preload.fuente_tipo or "PRECARGA_HISTORICA",
                fecha_referencia=evidence.get("zona_informada_el"),
            )
        if not covered:
            result[saldo_id]["sin_zona_registrada"] = True

    output = {}
    for balance_id, value in result.items():
        value["zonas_registradas"] = sorted(set(value["zonas_registradas"]))
        value.pop("_latest_sort", None)
        output[balance_id] = value
    return output


def _scope_filter(scope, article_column):
    if not scope["configured"] or scope["transversal"]:
        return None
    clauses = [and_(ScmUbicacionInventario.almacen_id == wid, article_column.in_(classes)) for wid, classes in scope["classes"].items() if classes]
    return or_(*clauses) if clauses else false()


def _read_metadata(scope):
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "scope": {"configurado": scope["configured"], "control_transversal": scope["transversal"]},
    }


def list_kg_balances(session, *, actor_id, pieza_id=None):
    from app.services.scm_service_support import load_actor
    from app.services.scm_warehouse_scope_service import warehouse_scope
    load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id)
    query = select(ScmSaldoInventarioKg).join(ScmSaldoInventarioKg.articulo).join(ScmSaldoInventarioKg.ubicacion).order_by(ScmArticulo.codigo, ScmUbicacionInventario.codigo)
    scoped = _scope_filter(scope, ScmArticulo.clase)
    if scoped is not None:
        query = query.where(scoped)
    article_filter = kg_article_selector(pieza_id)
    if article_filter is not None:
        query = query.where(article_filter)
    balances = session.scalars(query).all()
    latest = latest_kg_movement_at(session, [item.id for item in balances])
    items = []
    for item in balances:
        payload = item.to_dict()
        payload["ultimo_movimiento_at"] = _iso(latest[item.id]) if latest.get(item.id) else None
        items.append(payload)
    return {"items": items, "unidad": "KG", "unidad_inventario": "KG"}


def _kg_movement_query(session, actor_id):
    from app.services.scm_service_support import load_actor
    from app.services.scm_warehouse_scope_service import warehouse_scope
    load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id)
    saldo = contains_eager(ScmMovimientoInventarioKg.saldo)
    query = (
        select(ScmMovimientoInventarioKg).select_from(ScmMovimientoInventarioKg)
        .join(ScmMovimientoInventarioKg.saldo)
        .join(ScmSaldoInventarioKg.articulo)
        .join(ScmSaldoInventarioKg.ubicacion)
        .options(saldo.contains_eager(ScmSaldoInventarioKg.articulo),
                 saldo.contains_eager(ScmSaldoInventarioKg.ubicacion))
    )
    scoped = _scope_filter(scope, ScmArticulo.clase)
    if scoped is not None:
        query = query.where(scoped)
    return query, scope


def list_kg_movements(session, *, actor_id, limit=100):
    query, _ = _kg_movement_query(session, actor_id)
    query = query.order_by(ScmMovimientoInventarioKg.created_at.desc()).limit(min(max(int(limit or 100), 1), 500))
    return {"items": [kg_movement_payload(item) for item in session.scalars(query).all()], "unidad": "KG", "unidad_inventario": "KG"}


def _movement_date_bounds(fecha_desde=None, fecha_hasta=None):
    """Return UTC bounds for inclusive civil dates in America/Lima."""
    parsed = {}
    for field, raw in (("fecha_desde", fecha_desde), ("fecha_hasta", fecha_hasta)):
        if raw is None:
            parsed[field] = None
            continue
        value = str(raw).strip()
        if not ISO_DATE_RE.fullmatch(value):
            raise ScmServiceError(
                "INVALID_DATE",
                f"{field} debe usar YYYY-MM-DD.",
                status_code=422,
                details={"field": field},
            )
        try:
            parsed[field] = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ScmServiceError(
                "INVALID_DATE",
                f"{field} debe usar una fecha válida.",
                status_code=422,
                details={"field": field},
            ) from exc
    if parsed["fecha_desde"] and parsed["fecha_hasta"] and parsed["fecha_desde"] > parsed["fecha_hasta"]:
        raise ScmServiceError(
            "INVALID_DATE_RANGE",
            "fecha_desde no puede ser posterior a fecha_hasta.",
            status_code=422,
            details={"field": "fecha_desde"},
        )
    start = (
        datetime.combine(parsed["fecha_desde"], datetime.min.time(), tzinfo=LIMA)
        .astimezone(timezone.utc)
        if parsed["fecha_desde"] else None
    )
    # There is no civil date after 9999-12-31; omitting the upper predicate is
    # the inclusive equivalent and avoids overflowing date.max + one day.
    end = None
    if parsed["fecha_hasta"] and parsed["fecha_hasta"] != datetime.max.date():
        end = datetime.combine(
            parsed["fecha_hasta"] + timedelta(days=1), datetime.min.time(), tzinfo=LIMA,
        ).astimezone(timezone.utc)
    return start, end


def _movement_date_scope(fecha_desde=None, fecha_hasta=None):
    if fecha_desde is None and fecha_hasta is None:
        return None
    _movement_date_bounds(fecha_desde, fecha_hasta)
    return {
        "fecha_desde": str(fecha_desde).strip() if fecha_desde is not None else None,
        "fecha_hasta": str(fecha_hasta).strip() if fecha_hasta is not None else None,
    }


def kg_movement_selection(session, actor_id, query, location, sort, fecha_desde=None, fecha_hasta=None, article_filter=None):
    movement = ScmMovimientoInventarioKg
    statement, scope = _kg_movement_query(session, actor_id)
    sort = str(sort).strip().upper()
    if sort not in {"RECIENTES", "ANTIGUOS"}:
        raise ScmServiceError("INVALID_INVENTORY_SORT", "Orden de movimientos no válido.", status_code=400)
    statement = statement.where(ScmArticulo.clase.in_(KG_CLASSES), ScmArticulo.unidad_inventario == "KG")
    if article_filter is not None:
        statement = statement.where(article_filter)
    if location:
        statement = statement.where(ScmUbicacionInventario.codigo == location.strip().upper())
    start, end = _movement_date_bounds(fecha_desde, fecha_hasta)
    if start is not None:
        statement = statement.where(movement.created_at >= start)
    if end is not None:
        statement = statement.where(movement.created_at < end)
    pattern = _search_pattern(query)
    if pattern:
        search_fields = (ScmArticulo.codigo, ScmArticulo.nombre, ScmUbicacionInventario.codigo,
                         ScmUbicacionInventario.nombre, movement.tipo, func.replace(movement.tipo, "_", " "),
                         movement.motivo, movement.referencia_id)
        statement = statement.where(or_(*(field.ilike(pattern, escape="\\") for field in search_fields)))
    chronological = movement.created_at.desc() if sort == "RECIENTES" else movement.created_at.asc()
    return statement, scope, (chronological, movement.id.asc())


def explore_kg_movements(session, *, actor_id, query=None, location=None, sort="RECIENTES", limit=25, cursor=None,
                          fecha_desde=None, fecha_hasta=None, pieza_id=None):
    movement = ScmMovimientoInventarioKg
    sort = str(sort).strip().upper()
    date_scope = _movement_date_scope(fecha_desde, fecha_hasta)
    statement, scope, ordering = kg_movement_selection(
        session, actor_id, query, location, sort, fecha_desde=fecha_desde, fecha_hasta=fecha_hasta,
        article_filter=kg_article_selector(pieza_id),
    )
    limit = _page_limit(limit)
    selector_key = kg_piece_selector_scope(pieza_id)
    ledger = "MOVIMIENTOS_PIEZAS_WIP_KG"
    if selector_key:
        ledger = f"{ledger}:{selector_key}"
    decoded = _decode_inventory_cursor(cursor, ledger=ledger, sort=sort, date_scope=date_scope)
    delta = movement.cantidad_delta_kg
    aggregate = session.execute(
        statement.with_only_columns(
            func.count(movement.id),
            func.sum(case((delta > 0, delta), else_=0)),
            func.sum(case((delta < 0, -delta), else_=0)),
            func.sum(delta),
        ).order_by(None)
    ).one()
    total, entries, exits, net = aggregate
    after = _cursor_condition(decoded, sort=sort, primary=movement.created_at, row_id=movement.id)
    if after is not None:
        statement = statement.where(after)
    rows = session.scalars(statement.order_by(*ordering).limit(limit + 1)).all()
    visible = rows[:limit]
    row_metadata = _kg_movement_row_metadata(session, [
        {
            "row_key": row.id,
            "movement_id": row.id,
            "article_id": row.saldo.articulo_scm_id,
            "class_name": row.saldo.articulo.clase,
            "article_name": row.saldo.articulo.nombre,
        }
        for row in visible
    ])
    next_cursor = None
    if len(rows) > limit:
        last = visible[-1]
        next_cursor = _encode_inventory_cursor(
            ledger=ledger, sort=sort, value=last.created_at.isoformat(), row_id=last.id,
            date_scope=date_scope,
        )
    return {
        "items": [kg_movement_payload(row, row_metadata.get(row.id)) for row in visible],
        "page": {"total": total, "limit": limit, "has_more": next_cursor is not None, "next_cursor": next_cursor},
        "totales": {
            "entradas_kg": _kg_total_text(entries),
            "salidas_kg": _kg_total_text(exits),
            "saldo_neto_kg": _kg_total_text(net),
        },
        "unidad": "KG", "unidad_inventario": "KG", **_read_metadata(scope),
    }


def kg_balance_selection(session, actor_id, query, location, warehouse_id, stock_filter, sort, article_filter=None):
    from app.services.scm_service_support import load_actor
    from app.services.scm_warehouse_scope_service import warehouse_scope
    load_actor(session, actor_id, capability="INVENTARIO_VER")
    sort = str(sort or "CODIGO").strip().upper()
    if sort not in INVENTORY_SORTS:
        raise ScmServiceError("INVALID_INVENTORY_SORT", "ordenar no es valido.", status_code=400)
    stock_filter = str(stock_filter or "TODOS").strip().upper()
    if stock_filter not in INVENTORY_STOCK_FILTERS:
        raise ScmServiceError("INVALID_INVENTORY_FILTER", "disponibilidad no es valida.", status_code=400)
    scope = warehouse_scope(session, actor_id=actor_id)
    free = ScmSaldoInventarioKg.cantidad_fisica_kg - ScmSaldoInventarioKg.cantidad_reservada_kg - ScmSaldoInventarioKg.cantidad_no_disponible_kg
    conditions = [ScmArticulo.clase.in_(sorted(KG_CLASSES)), ScmArticulo.unidad_inventario == "KG"]
    scoped = _scope_filter(scope, ScmArticulo.clase)
    if scoped is not None: conditions.append(scoped)
    if article_filter is not None: conditions.append(article_filter)
    pattern = _search_pattern(query)
    if pattern:
        conditions.append(or_(
            ScmArticulo.codigo.ilike(pattern, escape="\\"),
            ScmArticulo.nombre.ilike(pattern, escape="\\"),
            ScmUbicacionInventario.codigo.ilike(pattern, escape="\\"),
            ScmUbicacionInventario.nombre.ilike(pattern, escape="\\"),
        ))
    if location: conditions.append(ScmUbicacionInventario.codigo == str(location).strip().upper())
    if warehouse_id:
        conditions.append(_warehouse_condition(
            ScmUbicacionInventario.almacen_id, warehouse_id,
        ))
    available = _availability_condition(
        stock_filter,
        ScmSaldoInventarioKg.cantidad_fisica_kg,
        ScmSaldoInventarioKg.cantidad_reservada_kg,
        ScmSaldoInventarioKg.cantidad_no_disponible_kg,
    )
    if available is not None:
        conditions.append(available)
    primary, ordering = _inventory_order(
        sort,
        code=ScmArticulo.codigo,
        name=ScmArticulo.nombre,
        physical=ScmSaldoInventarioKg.cantidad_fisica_kg,
        free=free,
        updated=ScmSaldoInventarioKg.updated_at,
        row_id=ScmSaldoInventarioKg.id,
    )
    return conditions, scope, primary, ordering, free


def explore_kg_balances(session, *, actor_id, query=None, location=None, warehouse_id=None, stock_filter="TODOS", sort="CODIGO", limit=25, cursor=None, pieza_id=None):
    sort = str(sort or "CODIGO").strip().upper()
    stock_filter = str(stock_filter or "TODOS").strip().upper()
    article_filter = kg_article_selector(pieza_id)
    conditions, scope, primary, ordering, free = kg_balance_selection(
        session, actor_id, query, location, warehouse_id, stock_filter, sort,
        article_filter=article_filter,
    )
    safe_limit = _page_limit(limit)
    selector_scope = kg_piece_selector_scope(pieza_id)
    ledger = "PIEZAS_WIP_KG" if selector_scope is None else f"PIEZAS_WIP_KG:{selector_scope}"
    decoded_cursor = _decode_inventory_cursor(cursor, ledger=ledger, sort=sort)
    page_after = _cursor_condition(
        decoded_cursor,
        sort=sort,
        primary=primary,
        row_id=ScmSaldoInventarioKg.id,
    )
    page_conditions = conditions + ([page_after] if page_after is not None else [])
    base_from = (
        ScmSaldoInventarioKg.__table__
        .join(ScmArticulo, ScmArticulo.id == ScmSaldoInventarioKg.articulo_scm_id)
        .join(ScmUbicacionInventario, ScmUbicacionInventario.id == ScmSaldoInventarioKg.ubicacion_id)
    )
    columns = (
        ScmSaldoInventarioKg.id.label("id"),
        ScmSaldoInventarioKg.articulo_scm_id.label("article_id"),
        ScmArticulo.codigo.label("code"), ScmArticulo.nombre.label("name"),
        ScmArticulo.clase.label("class_name"),
        ScmSaldoInventarioKg.ubicacion_id.label("location_id"),
        ScmUbicacionInventario.codigo.label("location_code"),
        ScmUbicacionInventario.nombre.label("location_name"),
        ScmSaldoInventarioKg.cantidad_fisica_kg.label("physical"),
        ScmSaldoInventarioKg.cantidad_reservada_kg.label("reserved"),
        ScmSaldoInventarioKg.cantidad_no_disponible_kg.label("unavailable"),
        ScmSaldoInventarioKg.cantidad_retirada_kg.label("withdrawn"),
        ScmSaldoInventarioKg.atributo_proceso.label("process_attribute"),
        free.label("free"), ScmSaldoInventarioKg.version.label("version"),
        ScmSaldoInventarioKg.updated_at.label("updated_at"),
    )
    rows = session.execute(
        select(*columns).select_from(base_from)
        .where(*page_conditions).order_by(*ordering).limit(safe_limit + 1)
    ).mappings().all()
    aggregate = session.execute(
        select(
            func.count(),
            func.sum(ScmSaldoInventarioKg.cantidad_fisica_kg),
            func.sum(ScmSaldoInventarioKg.cantidad_reservada_kg),
            func.sum(ScmSaldoInventarioKg.cantidad_no_disponible_kg),
            func.sum(free),
        ).select_from(base_from).where(*conditions)
    ).one()
    total, physical, reserved, unavailable, available = aggregate
    visible = rows[:safe_limit]
    inventory_metadata = _kg_inventory_metadata(session, [row["id"] for row in visible])
    inventory_locations = [code for code, in session.execute(
        select(ScmUbicacionInventario.codigo)
        .select_from(base_from)
        .where(*conditions)
        .distinct()
        .order_by(ScmUbicacionInventario.codigo)
    )]
    row_metadata = _kg_row_metadata(session, [
        {
            "row_key": row["id"],
            "balance_id": row["id"],
            "article_id": row["article_id"],
            "class_name": row["class_name"],
            "article_name": row["name"],
        }
        for row in visible
    ])
    latest = latest_kg_movement_at(session, [row["id"] for row in visible])
    items = [{
        "id": str(row["id"]), "articulo_scm_id": row["article_id"],
        "articulo": {"codigo": row["code"], "nombre": row["name"], "clase": row["class_name"], "unidad": "KG", "unidad_inventario": "KG"},
        "ubicacion": {"id": row["location_id"], "codigo": row["location_code"], "nombre": row["location_name"]},
        "cantidad_fisica": format(Decimal(row["physical"]).quantize(Decimal("0.001")), "f"),
        "cantidad_reservada": format(Decimal(row["reserved"]).quantize(Decimal("0.001")), "f"),
        "cantidad_no_disponible": format(Decimal(row["unavailable"]).quantize(Decimal("0.001")), "f"),
        "cantidad_retirada": format(Decimal(row["withdrawn"] or 0).quantize(Decimal("0.001")), "f"),
        "cantidad_libre": format(Decimal(row["free"]).quantize(Decimal("0.001")), "f"),
        "cantidad_medida_kg": format(Decimal(row["physical"]).quantize(Decimal("0.001")), "f"),
        "cantidad_disponible_kg": format(Decimal(row["free"]).quantize(Decimal("0.001")), "f"),
        "cantidad_comprometida_kg": format(Decimal(row["reserved"]).quantize(Decimal("0.001")), "f"),
        "atributo_proceso": row["process_attribute"],
        "ultimo_movimiento_at": _iso(latest[row["id"]]) if latest.get(row["id"]) else None,
        "unidad": "KG", "unidad_inventario": "KG", "version": row["version"],
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
         **inventory_metadata.get(row["id"], {"zonas_registradas": [], "sin_zona_registrada": False, "ultimo_inventariado": None}),
        **row_metadata.get(row["id"], {}),
    } for row in visible]
    next_cursor = None
    if len(rows) > safe_limit and visible:
        last = visible[-1]
        value = {
            "CODIGO": last["code"], "NOMBRE": last["name"],
            "FISICO_DESC": last["physical"], "LIBRE_DESC": last["free"],
            "ACTUALIZADO": last["updated_at"].isoformat(),
        }[sort]
        next_cursor = _encode_inventory_cursor(
            ledger=ledger, sort=sort, value=value, row_id=last["id"],
        )
    return {
        "items": items, "unidad": "KG", "unidad_inventario": "KG",
        "page": {"next_cursor": next_cursor, "limit": safe_limit, "has_more": next_cursor is not None, "total": int(total)},
        "totales": {
            "fisico_kg": _kg_total_text(physical),
            "reservado_kg": _kg_total_text(reserved),
            "no_disponible_kg": _kg_total_text(unavailable),
            "libre_kg": _kg_total_text(available),
        },
        "ubicaciones_kardex": inventory_locations,
        "filters": {"kardex": "PIEZAS_WIP", "unidad": "KG", "q": str(query or "").strip(),
                    "pieza_id": ",".join(kg_piece_selector_keys(pieza_id)) or None,
                    "ubicacion": str(location or "").strip().upper() or None,
                    "almacen_id": str(warehouse_id).strip() if warehouse_id else None,
                    "disponibilidad": stock_filter, "ordenar": sort},
        **_read_metadata(scope),
    }


def kg_summary_payload(session, *, actor_id, include_locations=False):
    from app.services.scm_service_support import load_actor
    from app.services.scm_warehouse_scope_service import warehouse_scope
    load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id)
    balance = ScmSaldoInventarioKg
    location = ScmUbicacionInventario
    free = balance.cantidad_fisica_kg - balance.cantidad_reservada_kg - balance.cantidad_no_disponible_kg
    source = (select(location.almacen_id).select_from(location)
              .join(balance, balance.ubicacion_id == location.id)
              .join(ScmArticulo, ScmArticulo.id == balance.articulo_scm_id)
              .where(ScmArticulo.unidad_inventario == "KG", ScmArticulo.clase.in_(KG_CLASSES)))
    scoped = _scope_filter(scope, ScmArticulo.clase)
    if scoped is not None:
        source = source.where(scoped)
    totals = source.add_columns(func.count(balance.id), func.sum(balance.cantidad_fisica_kg),
                               func.sum(balance.cantidad_reservada_kg), func.sum(balance.cantidad_no_disponible_kg),
                               func.sum(free)).group_by(location.almacen_id)
    payload = {"piezas_kg": [
        {"almacen_id": str(warehouse) if warehouse else None, "posiciones": positions, "unidad": "KG",
         "fisico": format(physical or 0, "f"), "reservado": format(reserved or 0, "f"),
         "no_disponible": format(unavailable or 0, "f"), "libre": format(available or 0, "f")}
        for warehouse, positions, physical, reserved, unavailable, available in session.execute(totals)
    ]}
    if include_locations:
        locations = source.with_only_columns(location.codigo, location.nombre).distinct().order_by(location.codigo)
        payload["ubicaciones"] = [{"codigo": code, "nombre": name} for code, name in session.execute(locations)]
        scoped_rows = session.execute(
            select(
                balance.id.label("balance_id"),
                balance.articulo_scm_id.label("article_id"),
                ScmArticulo.codigo.label("article_code"),
                ScmArticulo.clase.label("class_name"),
                ScmArticulo.nombre.label("article_name"),
            )
            .select_from(balance)
            .join(location, location.id == balance.ubicacion_id)
            .join(ScmArticulo, ScmArticulo.id == balance.articulo_scm_id)
            .where(
                ScmArticulo.unidad_inventario == "KG",
                ScmArticulo.clase.in_(KG_CLASSES),
                *([scoped] if scoped is not None else []),
            )
        ).mappings().all()
        identities = _kg_row_metadata(session, scoped_rows)
        articles = {}
        catalog = {}
        for row in scoped_rows:
            article_id = row["article_id"]
            article_key = (
                f"WIP:{article_id}"
                if row["class_name"] == CLASE_SUBENSAMBLE_WIP
                else f"ARTICULO:{article_id}"
            )
            articles[article_key] = {
                "id": article_key,
                "nombre": row["article_name"],
                "codigo": row["article_code"],
            }
            identity = identities.get(row["balance_id"], {})
            key = identity.get("pieza_clave")
            if key and key not in catalog:
                catalog[key] = {
                    "id": key,
                    "nombre": identity.get("pieza_nombre") or row["article_name"],
                }
                if identity.get("pieza_codigo"):
                    catalog[key]["codigo"] = identity["pieza_codigo"]
        payload["articulos"] = sorted(
            articles.values(), key=lambda item: (item["nombre"], item["id"]),
        )
        payload["piezas"] = sorted(catalog.values(), key=lambda item: (item["nombre"], item["id"]))
    return payload
