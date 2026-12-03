"""Workbook export for the protected piece/WIP KG subledger."""

from datetime import date, datetime, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from sqlalchemy import select

from app.models.scm_articulos import ScmArticulo
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_kg import ScmSaldoInventarioKg
from app.models.scm_inventory_operations import ScmAlmacen
from app.services.scm_service_support import ScmServiceError, load_actor
from app.services.scm_kg_service import (
    _kg_inventory_metadata,
    _kg_row_metadata,
    _kg_movement_row_metadata,
    kg_article_selector,
    kg_balance_selection,
    kg_movement_selection,
    latest_kg_movement_at,
)


XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
LIMA = ZoneInfo("America/Lima")


def _safe_text(value):
    """Prevent spreadsheet formula interpretation for untrusted text."""
    if isinstance(value, str) and value[:1] in {"=", "+", "-", "@"}:
        return "'" + value
    return value


def _as_float(value):
    return float(value or 0)


def _lima_iso(value):
    """Render movement timestamps in the civil timezone used by the API filter."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LIMA).isoformat()


def _metadata_lima_iso(value):
    """Convert an API evidence timestamp to the same civil timezone as movements."""
    if not value:
        return None
    if isinstance(value, str):
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            # ``zona_informada_el`` is a source date, not a count timestamp;
            # preserve the civil date instead of shifting midnight to Lima.
            return value
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    return _lima_iso(value)


def _excel_datetime(value):
    if not value:
        return None
    if isinstance(value, str):
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            try:
                return date.fromisoformat(value)
            except ValueError:
                return value
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not isinstance(value, datetime):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(LIMA).replace(tzinfo=None)
    return value


def _write_sheet(workbook, title, headers, rows, table_name):
    sheet = workbook.create_sheet(title)
    sheet.append(headers)
    for row in rows:
        sheet.append([value if isinstance(value, (int, float)) else _safe_text(value) for value in row])
    header_fill = PatternFill("solid", fgColor="1F4E78")
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = header_fill
    sheet.freeze_panes = "A2"
    max_row = sheet.max_row
    if max_row > 1:
        table_ref = f"A1:{get_column_letter(len(headers))}{max_row}"
        table = Table(displayName=table_name, ref=table_ref)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showFirstColumn=False,
            showLastColumn=False, showRowStripes=True, showColumnStripes=False,
        )
        sheet.add_table(table)
    for column_number, header in enumerate(headers, 1):
        values = [str(header)] + [str(sheet.cell(row, column_number).value or "") for row in range(2, max_row + 1)]
        sheet.column_dimensions[get_column_letter(column_number)].width = min(max(len(value) for value in values) + 2, 42)
        if "kg" in str(header).lower():
            for row in range(2, max_row + 1):
                sheet.cell(row, column_number).number_format = "0.000"
        if "fecha" in str(header).lower() or "creado" in str(header).lower() or "actualizado" in str(header).lower():
            for row in range(2, max_row + 1):
                cell_value = sheet.cell(row, column_number).value
                if isinstance(cell_value, datetime):
                    sheet.cell(row, column_number).number_format = "yyyy-mm-dd hh:mm:ss"
                elif isinstance(cell_value, date):
                    sheet.cell(row, column_number).number_format = "yyyy-mm-dd"
    return sheet


def _write_balances(workbook, session, actor_id, article_filter, filters, *, include_summary=False, excel_dates=False):
    balance = ScmSaldoInventarioKg
    location = ScmUbicacionInventario
    conditions, _, _, ordering, _ = kg_balance_selection(
        session, actor_id, filters.get("q"), filters.get("ubicacion"), filters.get("almacen_id"),
        filters.get("disponibilidad", "TODOS"), filters.get("ordenar", "CODIGO"),
    )
    if article_filter is not None:
        conditions.append(article_filter)
    balance_rows = session.execute(
        select(
            balance.id.label("balance_id"),
            balance.articulo_scm_id.label("article_id"),
            ScmArticulo.codigo.label("article_code"),
            ScmArticulo.nombre.label("article_name"),
            ScmArticulo.clase.label("class_name"),
            location.codigo.label("location_code"),
            location.nombre.label("location_name"),
            location.almacen_id,
            ScmAlmacen.codigo.label("warehouse_code"),
            ScmAlmacen.nombre.label("warehouse_name"),
            balance.cantidad_fisica_kg,
            balance.cantidad_reservada_kg,
            balance.cantidad_no_disponible_kg,
            balance.cantidad_retirada_kg,
            balance.atributo_proceso,
            balance.version,
            balance.updated_at,
        )
        .select_from(balance)
        .join(ScmArticulo, ScmArticulo.id == balance.articulo_scm_id)
        .join(location, location.id == balance.ubicacion_id)
        .outerjoin(ScmAlmacen, ScmAlmacen.id == location.almacen_id)
        .where(*conditions)
        .order_by(*ordering)
    ).mappings().all()

    balance_metadata = _kg_row_metadata(session, [
        {"row_key": row["balance_id"], "balance_id": row["balance_id"], "article_id": row["article_id"],
         "class_name": row["class_name"], "article_name": row["article_name"]}
        for row in balance_rows
    ])
    inventory_metadata = _kg_inventory_metadata(session, [row["balance_id"] for row in balance_rows])
    latest = latest_kg_movement_at(session, [row["balance_id"] for row in balance_rows])
    balance_headers = [
        "Almacén", "Pieza ID", "Pieza", "Moldes registrados", "Color", "Color HEX",
        "Físico (kg)", "Reservado (kg)", "No disponible (kg)", "Libre (kg)",
        "Código pieza", "Clave pieza", "Saldo ID", "Artículo SCM ID", "Código artículo",
        "Nombre artículo", "Clase", "Ubicación código", "Ubicación nombre",
        "Retirado (kg)", "Atributo proceso", "Versión", "Actualizado", "Último movimiento",
        "Zonas registradas", "Sin zona registrada", "Último inventariado",
        "Zona informada el (no es fecha de conteo)", "Tipo último inventariado",
        "Clase evidencia último inventariado", "Estado sesión último inventariado",
    ]
    balance_values = []
    for row in balance_rows:
        identity = balance_metadata.get(row["balance_id"], {})
        evidence = inventory_metadata.get(row["balance_id"], {}).get("ultimo_inventariado") or {}
        balance_values.append([
            row["warehouse_name"] or row["warehouse_code"] or (str(row["almacen_id"]) if row["almacen_id"] else None),
            identity.get("pieza_id"), identity.get("pieza_nombre"),
            identity.get("molde_nombre"), identity.get("color_nombre"), identity.get("color_hex"),
            _as_float(row["cantidad_fisica_kg"]),
            _as_float(row["cantidad_reservada_kg"]), _as_float(row["cantidad_no_disponible_kg"]),
            _as_float(row["cantidad_fisica_kg"] - row["cantidad_reservada_kg"] - row["cantidad_no_disponible_kg"]),
            identity.get("pieza_codigo"), identity.get("pieza_clave"), str(row["balance_id"]), row["article_id"],
            row["article_code"], row["article_name"], row["class_name"], row["location_code"],
            row["location_name"], _as_float(row["cantidad_retirada_kg"]), row["atributo_proceso"], row["version"],
            _excel_datetime(row["updated_at"]) if excel_dates else (row["updated_at"].isoformat() if row["updated_at"] else None),
            _excel_datetime(latest.get(row["balance_id"])) if excel_dates else _lima_iso(latest.get(row["balance_id"])),
            " · ".join(inventory_metadata.get(row["balance_id"], {}).get("zonas_registradas", [])),
            inventory_metadata.get(row["balance_id"], {}).get("sin_zona_registrada", False),
            _excel_datetime(evidence.get("fecha")) if excel_dates else _metadata_lima_iso(evidence.get("fecha")),
            _excel_datetime(evidence.get("fecha_referencia")) if excel_dates else evidence.get("fecha_referencia"),
            evidence.get("tipo"), evidence.get("clase_evidencia"), evidence.get("estado_sesion"),
        ])

    _write_sheet(workbook, "Saldos", balance_headers, balance_values, "SaldosKardex")
    if include_summary:
        _write_sheet(
            workbook, "Resumen stock", ["Métrica", "Valor (kg)"], [
                ["Stock registrado", float(sum(row["cantidad_fisica_kg"] for row in balance_rows))],
                ["Reservado", float(sum(row["cantidad_reservada_kg"] for row in balance_rows))],
                ["No disponible", float(sum(row["cantidad_no_disponible_kg"] for row in balance_rows))],
                ["Libre", float(sum(row["cantidad_fisica_kg"] - row["cantidad_reservada_kg"] - row["cantidad_no_disponible_kg"] for row in balance_rows))],
            ], "ResumenStockKardex",
        )


def _write_movements(workbook, session, actor_id, article_filter, filters, default_sort, *, excel_dates=False):
    location = ScmUbicacionInventario
    movement_query, _, ordering = kg_movement_selection(
        session, actor_id, filters.get("q"), filters.get("ubicacion"), filters.get("ordenar", default_sort),
        fecha_desde=filters.get("fecha_desde"), fecha_hasta=filters.get("fecha_hasta"),
    )
    if article_filter is not None:
        movement_query = movement_query.where(article_filter)
    movements = session.scalars(movement_query.order_by(*ordering)).all()
    warehouse_by_location = {
        row["location_id"]: row
        for row in session.execute(
            select(
                location.id.label("location_id"), location.almacen_id,
                ScmAlmacen.codigo.label("warehouse_code"),
                ScmAlmacen.nombre.label("warehouse_name"),
            )
            .select_from(location)
            .outerjoin(ScmAlmacen, ScmAlmacen.id == location.almacen_id)
            .where(location.id.in_({movement.saldo.ubicacion_id for movement in movements}))
        ).mappings()
    } if movements else {}

    movement_metadata = _kg_movement_row_metadata(session, [
        {"row_key": movement.id, "movement_id": movement.id, "article_id": movement.saldo.articulo_scm_id,
         "class_name": movement.saldo.articulo.clase, "article_name": movement.saldo.articulo.nombre}
        for movement in movements
    ])
    movement_headers = [
        "Almacén", "Pieza ID", "Pieza", "Molde", "Color", "Color HEX",
        "Cantidad (kg)", "Saldo resultante (kg)", "Código pieza", "Clave pieza", "Movimiento ID",
        "Saldo ID", "Artículo SCM ID", "Código artículo", "Nombre artículo", "Clase",
        "Ubicación código", "Tipo", "Motivo", "Referencia tipo", "Referencia ID", "Actor ID",
        "Operación ID", "Creado",
    ]
    movement_values = []
    for movement in movements:
        identity = movement_metadata.get(movement.id, {})
        warehouse = warehouse_by_location.get(movement.saldo.ubicacion_id, {})
        movement_values.append([
            warehouse.get("warehouse_name") or warehouse.get("warehouse_code") or (str(warehouse.get("almacen_id")) if warehouse.get("almacen_id") else None),
            identity.get("pieza_id"), identity.get("pieza_nombre"),
            identity.get("molde_nombre"), identity.get("color_nombre"), identity.get("color_hex"),
            _as_float(movement.cantidad_delta_kg), _as_float(movement.saldo_fisico_resultante_kg),
            identity.get("pieza_codigo"), identity.get("pieza_clave"), str(movement.id), str(movement.saldo.id),
            movement.saldo.articulo_scm_id, movement.saldo.articulo.codigo,
            movement.saldo.articulo.nombre, movement.saldo.articulo.clase,
            movement.saldo.ubicacion.codigo, movement.tipo, movement.motivo,
            movement.referencia_tipo, movement.referencia_id, movement.actor_id,
            str(movement.operation_id), _excel_datetime(movement.created_at) if excel_dates else _lima_iso(movement.created_at),
        ])

    _write_sheet(workbook, "Movimientos", movement_headers, movement_values, "MovimientosKardex")
    if default_sort == "RECIENTES":
        entries = sum(item.cantidad_delta_kg for item in movements if item.cantidad_delta_kg > 0)
        exits = sum(-item.cantidad_delta_kg for item in movements if item.cantidad_delta_kg < 0)
        _write_sheet(
            workbook, "Resumen movimientos", ["Métrica", "Valor (kg)"], [
                ["Entradas", float(entries)], ["Salidas", float(exits)], ["Saldo del período", float(entries - exits)],
            ], "ResumenMovimientosKardex",
        )


def _write_physical_inventory(workbook, session, actor_id, filters):
    from app.services.scm_inventario_inicial_service import list_physical_inventory

    data = list_physical_inventory(session, actor_id=actor_id)
    zone = filters.get("zona")
    query = (filters.get("q") or "").strip().lower()
    search_keys = ("manga", "of", "ot", "pieza", "color", "zona_codigo", "zona", "custodia", "estado", "origen",
                   "custodia_nombre", "estado_nombre", "origen_nombre")
    headers = ["Manga", "OF", "OT", "Pieza", "Color", "Habitación", "Origen", "Última observación",
               "Fecha de pesaje", "Neto registrado (kg)", "Disponible (kg)", "Estado de inventario", "Custodia",
               "Estado de repesaje", "Neto observado en repesaje (kg)"]
    filtered_items = []
    rows = []
    for item in data["items"]:
        if zone and (item.get("zona_codigo") or "SIN_ZONA") != zone:
            continue
        if query and query not in " ".join(str(item[key]) for key in search_keys if item.get(key)).lower():
            continue
        filtered_items.append(item)
        registered = item.get("neto_kardex_kg")
        if registered is None:
            registered = item.get("neto_kg")
        rows.append([
            item["manga"], item.get("of"), item.get("ot"), item.get("pieza"), item.get("color"),
            item.get("zona") or item.get("zona_codigo") or "Zona por confirmar", item.get("origen_nombre") or item.get("origen"),
            _excel_datetime(item.get("fecha_observacion")), _excel_datetime(item.get("fecha_pesaje")),
            _as_float(registered) if registered is not None else None,
            _as_float(item["disponible_kg"]) if item.get("disponible_kg") is not None else None,
            item.get("estado_nombre") or item.get("estado"), item.get("custodia_nombre") or item.get("custodia"),
            (item.get("estado_repesaje") or "").capitalize() or None,
            _as_float(item["neto_observado_kg"]) if item.get("neto_observado_kg") is not None else None,
        ])
    _write_sheet(workbook, "Inventario por habitación", headers, rows, "InventarioPorHabitacion")
    by_zone = {}
    for item in filtered_items:
        zone_name = item.get("zona") or item.get("zona_codigo") or "Zona por confirmar"
        current = by_zone.setdefault(zone_name, [0, 0.0, 0.0])
        current[0] += 1
        registered = item.get("neto_kardex_kg")
        current[1] += _as_float(registered if registered is not None else item.get("neto_kg"))
        current[2] += _as_float(item.get("disponible_kg"))
    no_weight = []
    for item in data.get("pendientes", []):
        if zone and (item.get("zona_codigo") or "SIN_ZONA") != zone:
            continue
        if query and query not in " ".join(str(item.get(key)) for key in search_keys if item.get(key)).lower():
            continue
        no_weight.append(item)
    _write_sheet(
        workbook, "Resumen por habitación", ["Habitación", "Mangas", "Neto (kg)", "Disponible (kg)"],
        [[zone, values[0], values[1], values[2]] for zone, values in sorted(by_zone.items())],
        "ResumenHabitacionKardex",
    )
    _write_sheet(
        workbook, "Piezas sin pesaje", ["Manga", "OF", "OT", "Pieza", "Color", "Habitación", "Origen", "Estado"],
        [[item.get("manga"), item.get("of"), item.get("ot"), item.get("pieza"), item.get("color"), item.get("zona") or item.get("zona_codigo"), item.get("origen_nombre") or item.get("origen"), item.get("estado_nombre") or item.get("estado")] for item in no_weight],
        "PiezasSinPesajeKardex",
    )


def _write_weighings(workbook, session, actor_id, filters):
    from app.services.scm_inventory_weighings_service import export_inventory_weighings

    payload = export_inventory_weighings(
        session, actor_id=actor_id, manga=filters.get("manga"),
        fecha_desde=filters.get("fecha_desde"), fecha_hasta=filters.get("fecha_hasta"),
    )
    headers = [
        "Manga", "Fecha (America/Lima)", "Operación", "Pieza", "Color",
        "Bruto (kg)", "Tara (kg)", "Neto (kg)", "Variación (kg)",
        "Estado", "Zona", "ID",
    ]
    values = []
    for item in payload["items"]:
        values.append([
            item.get("manga"), _excel_datetime(item.get("fecha")), item.get("operacion"), item.get("pieza"), item.get("color"),
            _as_float(item["bruto_kg"]) if item.get("bruto_kg") is not None else None,
            _as_float(item["tara_kg"]) if item.get("tara_kg") is not None else None,
            _as_float(item["neto_kg"]) if item.get("neto_kg") is not None else None,
            _as_float(item["variacion_kg"]) if item.get("variacion_kg") is not None else None,
            item.get("estado"), item.get("zona"), item.get("id"),
        ])
    _write_sheet(workbook, "Pesajes", headers, values, "PesajesKardex")


def generate_kg_kardex_xlsx(session, *, actor_id, pieza_id=None, table=None, filters=None, _snapshot=False):
    """Export the selected table, or the original combined ledger for legacy API callers."""
    if not _snapshot and session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.orm import Session
        bind = session.get_bind().execution_options(isolation_level="REPEATABLE READ")
        with Session(bind=bind) as reader:
            return generate_kg_kardex_xlsx(reader, actor_id=actor_id, pieza_id=pieza_id,
                                           table=table, filters=filters, _snapshot=True)

    load_actor(session, actor_id, capability="INVENTARIO_VER")
    if table not in (None, "saldos", "movimientos", "inventario", "pesajes"):
        raise ScmServiceError("INVALID_TABLE", "Selecciona una tabla de piezas y WIP.", status_code=400)
    filters = filters or {}
    article_filter = kg_article_selector(pieza_id)
    workbook = Workbook()
    workbook.remove(workbook.active)
    if table is None or table == "saldos":
        _write_balances(
            workbook, session, actor_id, article_filter, filters,
            include_summary=table == "saldos", excel_dates=table is not None,
        )
    if table is None or table == "movimientos":
        _write_movements(
            workbook, session, actor_id, article_filter, filters,
            "ANTIGUOS" if table is None else "RECIENTES", excel_dates=table is not None,
        )
    if table == "inventario":
        _write_physical_inventory(workbook, session, actor_id, filters)
    if table == "pesajes":
        _write_weighings(workbook, session, actor_id, filters)
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output

