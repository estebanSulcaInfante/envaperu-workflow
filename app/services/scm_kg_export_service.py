"""Workbook export for the protected piece/WIP KG subledger."""

from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from sqlalchemy import select

from app.models.scm_articulos import ScmArticulo
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_kg import ScmMovimientoInventarioKg, ScmSaldoInventarioKg
from app.models.scm_inventory_operations import ScmAlmacen
from app.models.producto import PiezaColor
from app.models.scm_articulos import ScmArticuloPiezaColor
from app.services.scm_kg_service import (
    KG_CLASSES,
    _kg_row_metadata,
    _kg_movement_row_metadata,
    _kg_movement_query,
    _scope_filter,
)


XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _safe_text(value):
    """Prevent spreadsheet formula interpretation for untrusted text."""
    if isinstance(value, str) and value[:1] in {"=", "+", "-", "@"}:
        return "'" + value
    return value


def _as_float(value):
    return float(value or 0)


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
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(sheet.max_row, 1)}"
    if sheet.max_row > 1:
        table = Table(displayName=table_name, ref=sheet.auto_filter.ref)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showFirstColumn=False,
            showLastColumn=False, showRowStripes=True, showColumnStripes=False,
        )
        sheet.add_table(table)
    for column_number, header in enumerate(headers, 1):
        values = [str(header)] + [str(sheet.cell(row, column_number).value or "") for row in range(2, sheet.max_row + 1)]
        sheet.column_dimensions[get_column_letter(column_number)].width = min(max(len(value) for value in values) + 2, 42)
    return sheet


def generate_kg_kardex_xlsx(session, *, actor_id, pieza_id=None):
    """Build the complete scoped balances and movements workbook in memory."""
    from app.services.scm_service_support import load_actor
    from app.services.scm_warehouse_scope_service import warehouse_scope

    load_actor(session, actor_id, capability="INVENTARIO_VER")
    scope = warehouse_scope(session, actor_id=actor_id)
    balance = ScmSaldoInventarioKg
    location = ScmUbicacionInventario
    conditions = [
        ScmArticulo.clase.in_(KG_CLASSES),
        ScmArticulo.unidad_inventario == "KG",
    ]
    if pieza_id is not None:
        try:
            pieza_id = int(pieza_id)
        except (TypeError, ValueError) as exc:
            from app.services.scm_service_support import ScmServiceError
            raise ScmServiceError("INVALID_PIEZA_ID", "pieza_id debe ser un entero.", status_code=422) from exc
        if pieza_id <= 0:
            from app.services.scm_service_support import ScmServiceError
            raise ScmServiceError("INVALID_PIEZA_ID", "pieza_id debe ser positivo.", status_code=422)
        piece_articles = (
            select(ScmArticuloPiezaColor.articulo_id)
            .join(PiezaColor, PiezaColor.sku == ScmArticuloPiezaColor.pieza_color_sku)
            .where(PiezaColor.pieza_id == pieza_id)
        )
        conditions.append(ScmArticulo.id.in_(piece_articles))
    scoped = _scope_filter(scope, ScmArticulo.clase)
    if scoped is not None:
        conditions.append(scoped)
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
        .order_by(ScmArticulo.codigo, location.codigo, balance.id)
    ).mappings().all()

    movement_query, _ = _kg_movement_query(session, actor_id)
    if pieza_id is not None:
        movement_query = movement_query.where(ScmArticulo.id.in_(piece_articles))
    movements = session.scalars(
        movement_query
        .where(ScmArticulo.clase.in_(KG_CLASSES), ScmArticulo.unidad_inventario == "KG")
        .order_by(ScmMovimientoInventarioKg.created_at.asc(), ScmMovimientoInventarioKg.id.asc())
    ).all()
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

    all_metadata_rows = [
        {
            "row_key": row["balance_id"], "balance_id": row["balance_id"],
            "article_id": row["article_id"], "class_name": row["class_name"],
            "article_name": row["article_name"],
        }
        for row in balance_rows
    ]
    all_metadata_rows.extend({
        "row_key": movement.id, "movement_id": movement.id,
        "article_id": movement.saldo.articulo_scm_id,
        "class_name": movement.saldo.articulo.clase,
        "article_name": movement.saldo.articulo.nombre,
    } for movement in movements)
    balance_metadata = _kg_row_metadata(session, all_metadata_rows[:len(balance_rows)])
    movement_metadata = _kg_movement_row_metadata(session, all_metadata_rows[len(balance_rows):])

    balance_headers = [
        "almacen_id", "almacen_codigo", "almacen_nombre", "pieza_id", "pieza_clave",
        "pieza_codigo", "pieza_nombre", "Moldes registrados", "color_nombre", "color_hex", "saldo_id",
        "articulo_scm_id", "articulo_codigo", "articulo_nombre", "clase", "ubicacion_codigo",
        "ubicacion_nombre", "cantidad_fisica_kg", "cantidad_reservada_kg",
        "cantidad_no_disponible_kg", "cantidad_libre_kg", "cantidad_retirada_kg",
        "atributo_proceso", "version", "updated_at",
    ]
    balance_values = []
    for row in balance_rows:
        identity = balance_metadata.get(row["balance_id"], {})
        balance_values.append([
            str(row["almacen_id"]) if row["almacen_id"] else None, row["warehouse_code"],
            row["warehouse_name"], identity.get("pieza_id"), identity.get("pieza_clave"),
            identity.get("pieza_codigo"), identity.get("pieza_nombre"), identity.get("molde_nombre"), identity.get("color_nombre"),
            identity.get("color_hex"), str(row["balance_id"]), row["article_id"],
            row["article_code"], row["article_name"], row["class_name"], row["location_code"],
            row["location_name"], _as_float(row["cantidad_fisica_kg"]),
            _as_float(row["cantidad_reservada_kg"]), _as_float(row["cantidad_no_disponible_kg"]),
            _as_float(row["cantidad_fisica_kg"] - row["cantidad_reservada_kg"] - row["cantidad_no_disponible_kg"]),
            _as_float(row["cantidad_retirada_kg"]), row["atributo_proceso"], row["version"],
            row["updated_at"].isoformat() if row["updated_at"] else None,
        ])

    movement_headers = [
        "almacen_id", "almacen_codigo", "almacen_nombre", "pieza_id", "pieza_clave",
        "pieza_codigo", "pieza_nombre", "Molde", "color_nombre", "color_hex", "movimiento_id", "saldo_id",
        "articulo_scm_id", "articulo_codigo", "articulo_nombre", "clase", "ubicacion_codigo", "tipo", "cantidad_delta_kg",
        "saldo_fisico_resultante_kg", "motivo", "referencia_tipo", "referencia_id",
        "actor_id", "operation_id", "created_at",
    ]
    movement_values = []
    for movement in movements:
        identity = movement_metadata.get(movement.id, {})
        warehouse = warehouse_by_location.get(movement.saldo.ubicacion_id, {})
        movement_values.append([
            str(warehouse.get("almacen_id")) if warehouse.get("almacen_id") else None,
            warehouse.get("warehouse_code"), warehouse.get("warehouse_name"),
            identity.get("pieza_id"), identity.get("pieza_clave"), identity.get("pieza_codigo"), identity.get("pieza_nombre"),
            identity.get("molde_nombre"), identity.get("color_nombre"), identity.get("color_hex"),
            str(movement.id), str(movement.saldo.id),
            movement.saldo.articulo_scm_id, movement.saldo.articulo.codigo,
            movement.saldo.articulo.nombre, movement.saldo.articulo.clase,
            movement.saldo.ubicacion.codigo, movement.tipo, _as_float(movement.cantidad_delta_kg),
            _as_float(movement.saldo_fisico_resultante_kg), movement.motivo,
            movement.referencia_tipo, movement.referencia_id, movement.actor_id,
            str(movement.operation_id), movement.created_at.isoformat() if movement.created_at else None,
        ])

    workbook = Workbook()
    workbook.remove(workbook.active)
    _write_sheet(workbook, "Saldos", balance_headers, balance_values, "SaldosKardex")
    _write_sheet(workbook, "Movimientos", movement_headers, movement_values, "MovimientosKardex")
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output

