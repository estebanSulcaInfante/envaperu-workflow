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


def generate_kg_kardex_xlsx(session, *, actor_id, pieza_id=None, _snapshot=False):
    """Build the complete scoped balances and movements workbook in memory."""
    if not _snapshot:
        bind = session.get_bind()
        if bind.dialect.name == "postgresql":
            from sqlalchemy.orm import Session
            reader = Session(bind=bind.execution_options(isolation_level="REPEATABLE READ"))
            try:
                return generate_kg_kardex_xlsx(
                    reader, actor_id=actor_id, pieza_id=pieza_id, _snapshot=True,
                )
            finally:
                reader.close()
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
    article_filter = None
    if pieza_id is not None:
        from app.services.scm_service_support import ScmServiceError
        selector = str(pieza_id).strip().upper()
        if ":" in selector:
            selector_kind, selector_value = selector.split(":", 1)
        else:
            selector_kind, selector_value = "PIEZA", selector
        try:
            selector_number = int(selector_value)
        except (TypeError, ValueError) as exc:
            raise ScmServiceError("INVALID_PIEZA_ID", "pieza_id debe ser un identificador PIEZA/WIP/ARTICULO válido.", status_code=422) from exc
        if selector_number <= 0 or selector_kind not in {"PIEZA", "WIP", "ARTICULO"}:
            raise ScmServiceError("INVALID_PIEZA_ID", "pieza_id debe ser un identificador PIEZA/WIP/ARTICULO válido.", status_code=422)
        if selector_kind == "PIEZA":
            piece_articles = (
                select(ScmArticuloPiezaColor.articulo_id)
                .join(PiezaColor, PiezaColor.sku == ScmArticuloPiezaColor.pieza_color_sku)
                .where(PiezaColor.pieza_id == selector_number)
            )
            article_filter = ScmArticulo.id.in_(piece_articles)
        elif selector_kind == "WIP":
            article_filter = (ScmArticulo.id == selector_number) & (ScmArticulo.clase == "SUBENSAMBLE_WIP")
        else:
            article_filter = ScmArticulo.id == selector_number
        conditions.append(article_filter)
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
    if article_filter is not None:
        movement_query = movement_query.where(article_filter)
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
        "Almacén", "Pieza ID", "Pieza", "Moldes registrados", "Color", "Color HEX",
        "Físico (kg)", "Reservado (kg)", "No disponible (kg)", "Libre (kg)",
        "Código pieza", "Clave pieza", "Saldo ID", "Artículo SCM ID", "Código artículo",
        "Nombre artículo", "Clase", "Ubicación código", "Ubicación nombre",
        "Retirado (kg)", "Atributo proceso", "Versión", "Actualizado",
    ]
    balance_values = []
    for row in balance_rows:
        identity = balance_metadata.get(row["balance_id"], {})
        balance_values.append([
            row["warehouse_name"] or row["warehouse_code"] or (str(row["almacen_id"]) if row["almacen_id"] else None),
            identity.get("pieza_id"), identity.get("pieza_nombre") or row["article_name"],
            identity.get("molde_nombre"), identity.get("color_nombre"), identity.get("color_hex"),
            _as_float(row["cantidad_fisica_kg"]),
            _as_float(row["cantidad_reservada_kg"]), _as_float(row["cantidad_no_disponible_kg"]),
            _as_float(row["cantidad_fisica_kg"] - row["cantidad_reservada_kg"] - row["cantidad_no_disponible_kg"]),
            identity.get("pieza_codigo"), identity.get("pieza_clave"), str(row["balance_id"]), row["article_id"],
            row["article_code"], row["article_name"], row["class_name"], row["location_code"],
            row["location_name"], _as_float(row["cantidad_retirada_kg"]), row["atributo_proceso"], row["version"],
            row["updated_at"].isoformat() if row["updated_at"] else None,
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
            identity.get("pieza_id"), identity.get("pieza_nombre") or movement.saldo.articulo.nombre,
            identity.get("molde_nombre"), identity.get("color_nombre"), identity.get("color_hex"),
            _as_float(movement.cantidad_delta_kg), _as_float(movement.saldo_fisico_resultante_kg),
            identity.get("pieza_codigo"), identity.get("pieza_clave"), str(movement.id), str(movement.saldo.id),
            movement.saldo.articulo_scm_id, movement.saldo.articulo.codigo,
            movement.saldo.articulo.nombre, movement.saldo.articulo.clase,
            movement.saldo.ubicacion.codigo, movement.tipo, movement.motivo,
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

