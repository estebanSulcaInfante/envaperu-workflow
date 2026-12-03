from datetime import datetime, timezone
from io import BytesIO
from uuid import uuid4
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from openpyxl import load_workbook

from app import db


OOXML_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _worksheet_has_filter(data, sheet_number):
    with ZipFile(BytesIO(data)) as archive:
        root = ET.fromstring(archive.read(f"xl/worksheets/sheet{sheet_number}.xml"))
    return root.find(f"{OOXML_MAIN_NS}autoFilter") is not None


def _table_has_filter(data, table_number):
    with ZipFile(BytesIO(data)) as archive:
        root = ET.fromstring(archive.read(f"xl/tables/table{table_number}.xml"))
    return root.find(f"{OOXML_MAIN_NS}autoFilter") is not None


def _workbook_defined_names(data):
    with ZipFile(BytesIO(data)) as archive:
        root = ET.fromstring(archive.read("xl/workbook.xml"))
    return [node.text for node in root.findall(f"{OOXML_MAIN_NS}definedNames/{OOXML_MAIN_NS}definedName")]


def _headers(actor_id):
    return {"X-Actor-Id": str(actor_id)}


def _catalog_fixture(app):
    from app.models.molde import Molde, MoldePieza, Pieza
    from app.models.producto import ColorBase, ColorProduccion, FamiliaColor, PiezaColor
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import ScmMovimientoInventarioKg, ScmSaldoInventarioKg
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        actor.roles.append(RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one())
        base = ColorBase(nombre="ROJO-KARDEX")
        family = FamiliaColor(codigo=9901, nombre="SOLIDO-KARDEX")
        db.session.add_all([base, family])
        db.session.flush()
        color = ColorProduccion(
            color_base_id=base.id,
            familia_color_id=family.id,
            hex_referencia="#AA0011",
        )
        piece = Pieza(codigo="PZ-KARDEX-001", nombre="Tapa Kardex", peso_nominal_gr=10)
        db.session.add_all([color, piece])
        db.session.flush()
        variant = PiezaColor(
            sku="PC-KARDEX-001",
            piezas="Tapa Kardex ROJO",
            pieza_id=piece.id,
            color_produccion_id=color.id,
        )
        mold = Molde(codigo="M-KARDEX-001", nombre="Molde Kardex", peso_tiro_gr=20)
        db.session.add_all([variant, mold])
        db.session.flush()
        db.session.add(MoldePieza(molde_id=mold.codigo, pieza_id=piece.id, peso_unitario_gr=10))
        wip = ScmArticulo(
            codigo="WIP-KARDEX-001",
            nombre="Subensamble Kardex",
            clase="SUBENSAMBLE_WIP",
        )
        db.session.add(wip)
        db.session.flush()
        article = ScmArticulo.query.filter_by(codigo=variant.sku).one()
        location = ScmUbicacionInventario(codigo="PZ-KARDEX-A1", nombre="Kardex A1")
        db.session.add(location)
        db.session.flush()
        balances = []
        for current_article, weight in ((article, 3), (wip, 4)):
            balance = ScmSaldoInventarioKg(
                articulo_scm_id=current_article.id,
                ubicacion_id=location.id,
                cantidad_fisica_kg=weight,
            )
            db.session.add(balance)
            db.session.flush()
            operation = ScmOperacion(
                operation_id=uuid4(),
                endpoint="test/kardex-enrichment",
                actor_id=actor.id,
                request_sha256="0" * 64,
                estado_http=201,
                response_json={},
            )
            db.session.add(operation)
            db.session.add(ScmMovimientoInventarioKg(
                saldo_id=balance.id,
                tipo="INGRESO_PRODUCCION",
                cantidad_delta_kg=weight,
                saldo_fisico_resultante_kg=weight,
                motivo="Muestra",
                actor_id=actor.id,
                operation_id=operation.operation_id,
                projection_sha256="0" * 64,
                peso_neto_snapshot_kg=weight,
                pesada_at_snapshot=datetime(2026, 11, 30, tzinfo=timezone.utc),
            ))
            balances.append(balance.id)
        db.session.commit()
        return actor.id, article.id, wip.id, balances


def test_kardex_enriquece_pieza_color_sin_atribuir_wip(app, client, scm_config):
    actor_id, article_id, wip_id, _ = _catalog_fixture(app)
    headers = _headers(actor_id)

    balances = client.get(
        "/api/scm/v1/inventario/explorador",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG"},
    )
    assert balances.status_code == 200
    rows = {row["articulo_scm_id"]: row for row in balances.get_json()["items"]}
    piece = rows[article_id]
    assert piece["pieza_id"] is not None
    assert piece["pieza_clave"] == f"PIEZA:{piece['pieza_id']}"
    assert piece["color_nombre"] == "ROJO-KARDEX SOLIDO-KARDEX"
    assert piece["color_hex"] == "#AA0011"
    assert piece["molde_nombre"] is None
    wip = rows[wip_id]
    assert wip["pieza_id"] is None
    assert wip["pieza_clave"] == f"WIP:{wip_id}"
    assert wip["color_nombre"] is None
    assert wip["molde_nombre"] is None

    movements = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG"},
    )
    assert movements.status_code == 200
    movement_rows = {row["articulo_scm_id"]: row for row in movements.get_json()["items"]}
    assert movement_rows[article_id]["pieza_id"] == piece["pieza_id"]
    assert movement_rows[wip_id]["pieza_id"] is None


def test_kardex_pieza_drilldown_usa_identidad_maestra_y_ultima_fecha(app, client, scm_config):
    actor_id, _, wip_id, balance_ids = _catalog_fixture(app)
    from app.models.producto import ColorProduccion, FamiliaColor, PiezaColor
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import ScmMovimientoInventarioKg, ScmSaldoInventarioKg

    with app.app_context():
        movement = ScmMovimientoInventarioKg.query.filter_by(saldo_id=balance_ids[0]).one()
        movement.created_at = datetime(2026, 11, 30, 18, 45, tzinfo=timezone.utc)
        color = ColorProduccion.query.filter_by(hex_referencia="#AA0011").one()
        family = FamiliaColor(codigo=9902, nombre="METAL-KARDEX")
        db.session.add(family)
        db.session.flush()
        # The fixture's master piece is resolved from the existing variant.
        master_piece_id = PiezaColor.query.filter_by(sku="PC-KARDEX-001").one().pieza_id
        blue = ColorProduccion(color_base_id=color.color_base_id, familia_color_id=family.id, hex_referencia="#0000AA")
        variant = PiezaColor(sku="PC-KARDEX-002", piezas="Tapa Kardex Azul", pieza_id=master_piece_id, color_produccion_id=blue.id)
        db.session.add(variant)
        second_location = ScmUbicacionInventario(codigo="PZ-KARDEX-A2", nombre="Kardex A2")
        db.session.add(second_location)
        db.session.flush()
        second_article = ScmArticulo.query.filter_by(codigo="PC-KARDEX-002").one()
        second_balance = ScmSaldoInventarioKg(articulo_scm_id=second_article.id, ubicacion_id=second_location.id, cantidad_fisica_kg=5)
        db.session.add(second_balance)
        db.session.flush()
        operation = ScmOperacion(operation_id=uuid4(), endpoint="test/kardex-drilldown", actor_id=actor_id, request_sha256="0" * 64, estado_http=201, response_json={})
        db.session.add(operation)
        db.session.add(ScmMovimientoInventarioKg(saldo_id=second_balance.id, tipo="INGRESO_PRODUCCION", cantidad_delta_kg=5, saldo_fisico_resultante_kg=5, motivo="Muestra", actor_id=actor_id, operation_id=operation.operation_id, projection_sha256="0" * 64, peso_neto_snapshot_kg=5, pesada_at_snapshot=datetime(2026, 12, 1, tzinfo=timezone.utc)))
        db.session.commit()
        piece_id = master_piece_id

    headers = _headers(actor_id)
    balances = client.get("/api/scm/v1/inventario/explorador", headers=headers, query_string={"kardex": "PIEZAS_WIP", "unidad": "KG"})
    assert balances.status_code == 200
    rows = balances.get_json()["items"]
    selected = [row for row in rows if row.get("pieza_id") == piece_id]
    assert len(selected) == 2
    assert {row["ubicacion"]["codigo"] for row in selected} == {"PZ-KARDEX-A1", "PZ-KARDEX-A2"}
    assert all(row["ultimo_movimiento_at"] for row in selected)

    movements = client.get("/api/scm/v1/inventario/movimientos", headers=headers, query_string={"kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": f"PIEZA:{piece_id}"})
    assert movements.status_code == 200
    assert {row["pieza_id"] for row in movements.get_json()["items"]} == {piece_id}
    assert len(movements.get_json()["items"]) == 2

    first_page = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": f"PIEZA:{piece_id}", "limite": 1,
        },
    )
    assert first_page.status_code == 200
    cursor = first_page.get_json()["page"]["next_cursor"]
    assert cursor
    second_page = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": f"PIEZA:{piece_id}",
            "limite": 1, "cursor": cursor,
        },
    )
    assert second_page.status_code == 200
    assert len(second_page.get_json()["items"]) == 1
    other_scope = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": f"WIP:{wip_id}",
            "limite": 1, "cursor": cursor,
        },
    )
    assert other_scope.status_code == 400
    assert other_scope.get_json()["error"]["code"] == "INVALID_INVENTORY_CURSOR"

    exported = client.get("/api/scm/v1/inventario/kardex-piezas/exportar", headers=headers, query_string={"tabla": "movimientos", "pieza_id": f"PIEZA:{piece_id}"})
    assert exported.status_code == 200
    workbook = load_workbook(BytesIO(exported.data), read_only=False)
    sheet_rows = list(workbook["Movimientos"].values)
    assert len(sheet_rows) == 3
    assert {row[sheet_rows[0].index("Pieza ID")] for row in sheet_rows[1:]} == {piece_id}


def test_kardex_wip_drilldown_lista_y_exporta_su_movimiento(app, client, scm_config):
    actor_id, _, wip_id, _ = _catalog_fixture(app)
    headers = _headers(actor_id)
    listed = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": f"WIP:{wip_id}",
        },
    )
    assert listed.status_code == 200
    payload = listed.get_json()
    assert payload["page"]["total"] == 1
    assert payload["items"][0]["articulo_scm_id"] == wip_id
    assert payload["items"][0]["pieza_id"] is None

    exported = client.get(
        "/api/scm/v1/inventario/kardex-piezas/exportar",
        headers=headers,
        query_string={"tabla": "movimientos", "pieza_id": f"WIP:{wip_id}"},
    )
    assert exported.status_code == 200
    rows = list(load_workbook(BytesIO(exported.data), read_only=False)["Movimientos"].values)
    assert len(rows) == 2
    assert rows[1][rows[0].index("Artículo SCM ID")] == wip_id
    assert rows[1][rows[0].index("Pieza ID")] is None


def test_kardex_legacy_pieza_no_promueve_sku_a_pieza_base(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    from app.models.producto import ColorProduccion, PiezaColor
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import ScmSaldoInventarioKg

    with app.app_context():
        color = ColorProduccion.query.filter_by(hex_referencia="#AA0011").one()
        variant = PiezaColor(
            sku="PC-KARDEX-LEGACY", piezas="Legacy sin maestro",
            color_produccion_id=color.id, pieza_id=None,
        )
        db.session.add(variant)
        db.session.flush()
        article = ScmArticulo.query.filter_by(codigo=variant.sku).one()
        location = ScmUbicacionInventario(codigo="PZ-KARDEX-LEGACY", nombre="Legacy")
        db.session.add(location)
        db.session.flush()
        db.session.add(ScmSaldoInventarioKg(
            articulo_scm_id=article.id, ubicacion_id=location.id,
            cantidad_fisica_kg=2,
        ))
        db.session.commit()
        legacy_article_id = article.id

    response = client.get(
        "/api/scm/v1/inventario/explorador",
        headers=_headers(actor_id),
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG"},
    )
    assert response.status_code == 200
    legacy = next(row for row in response.get_json()["items"] if row["articulo_scm_id"] == legacy_article_id)
    assert legacy["pieza_id"] is None
    assert legacy["pieza_nombre"] is None
    assert legacy["color_nombre"] == "ROJO-KARDEX SOLIDO-KARDEX"
    assert legacy["color_hex"] == "#AA0011"


def test_kardex_resumen_expone_catalogo_estable_y_exporta_todo(app, client, scm_config):
    actor_id, article_id, wip_id, _ = _catalog_fixture(app)
    headers = _headers(actor_id)
    summary = client.get(
        "/api/scm/v1/inventario/resumen",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG"},
    )
    assert summary.status_code == 200
    entries = summary.get_json()["piezas"]
    assert len(entries) == 2
    piece_entries = [entry for entry in entries if entry["id"].startswith("PIEZA:")]
    assert len(piece_entries) == 1
    assert {entry["id"] for entry in entries if entry["id"].startswith("WIP:")} == {f"WIP:{wip_id}"}
    assert {entry["nombre"] for entry in entries} == {"Tapa Kardex", "Subensamble Kardex"}

    exported = client.get(
        "/api/scm/v1/inventario/kardex-piezas/exportar",
        headers=headers,
    )
    assert exported.status_code == 200
    assert exported.mimetype == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    workbook = load_workbook(BytesIO(exported.data), read_only=False)
    assert workbook.sheetnames == ["Saldos", "Movimientos"]
    for sheet in workbook.worksheets:
        assert sheet.freeze_panes == "A2"
        assert sheet.auto_filter.ref is None
        assert list(sheet.tables)
    assert not _worksheet_has_filter(exported.data, 1)
    assert not _worksheet_has_filter(exported.data, 2)
    assert _table_has_filter(exported.data, 1)
    assert _table_has_filter(exported.data, 2)
    assert _workbook_defined_names(exported.data) == []
    saldo_sheet = workbook["Saldos"]
    headers_row = [cell.value for cell in saldo_sheet[1]]
    assert "Pieza ID" in headers_row
    assert "Moldes registrados" in headers_row
    assert "Físico (kg)" in headers_row
    assert "Libre (kg)" in headers_row
    assert saldo_sheet.max_row == 3
    kilos_column = headers_row.index("Físico (kg)") + 1
    assert isinstance(saldo_sheet.cell(2, kilos_column).value, (int, float))

    for selector in (piece_entries[0]["id"], f"WIP:{wip_id}", f"ARTICULO:{article_id}"):
        filtered = client.get(
            "/api/scm/v1/inventario/kardex-piezas/exportar",
            headers=headers,
            query_string={"pieza_id": selector},
        )
        filtered_book = load_workbook(BytesIO(filtered.data), read_only=False)
        assert filtered.status_code == 200
        assert filtered_book["Saldos"].max_row == 2
        assert filtered_book["Movimientos"].max_row == 2


def test_kardex_acepta_seleccion_multiple_or_en_saldos_movimientos_excel_y_resumen_global(
    app, client, scm_config,
):
    actor_id, article_id, wip_id, _ = _catalog_fixture(app)
    from app.models.producto import PiezaColor
    with app.app_context():
        master_piece_id = PiezaColor.query.filter_by(sku="PC-KARDEX-001").one().pieza_id
    headers = _headers(actor_id)
    selector = f"ARTICULO:{article_id},WIP:{wip_id}"

    balances = client.get(
        "/api/scm/v1/inventario/explorador",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": selector},
    )
    assert balances.status_code == 200
    assert {row["articulo_scm_id"] for row in balances.get_json()["items"]} == {article_id, wip_id}
    listed_balances = client.get(
        "/api/scm/v1/inventario/saldos",
        headers=headers,
        query_string={"unidad": "KG", "pieza_id": f"ARTICULO:{article_id}"},
    )
    assert listed_balances.status_code == 200
    assert {row["articulo_scm_id"] for row in listed_balances.get_json()["items"]} == {article_id}
    numeric_piece = client.get(
        "/api/scm/v1/inventario/explorador",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": str(master_piece_id)},
    )
    assert numeric_piece.status_code == 200
    assert {row["articulo_scm_id"] for row in numeric_piece.get_json()["items"]} == {article_id}

    movements = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG", "pieza_id": selector},
    )
    assert movements.status_code == 200
    assert movements.get_json()["page"]["total"] == 2

    duplicate_scope = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG",
            "pieza_id": f"PIEZA:{master_piece_id},ARTICULO:{article_id}",
        },
    )
    assert duplicate_scope.status_code == 200
    assert duplicate_scope.get_json()["page"]["total"] == 1

    first_page = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG", "limite": 1,
            "pieza_id": f"WIP:{wip_id},ARTICULO:{article_id}",
        },
    )
    assert first_page.status_code == 200
    second_page = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "kardex": "PIEZAS_WIP", "unidad": "KG", "limite": 1,
            "pieza_id": selector, "cursor": first_page.get_json()["page"]["next_cursor"],
        },
    )
    assert second_page.status_code == 200

    summary = client.get(
        "/api/scm/v1/inventario/resumen",
        headers=headers,
        query_string={"kardex": "PIEZAS_WIP", "unidad": "KG"},
    )
    assert summary.status_code == 200
    articles = summary.get_json()["articulos"]
    assert {entry["id"] for entry in articles} == {f"ARTICULO:{article_id}", f"WIP:{wip_id}"}
    assert {entry["codigo"] for entry in articles} == {"PC-KARDEX-001", "WIP-KARDEX-001"}
    assert {entry["nombre"] for entry in articles} == {"Tapa Kardex ROJO", "Subensamble Kardex"}

    exported = client.get(
        "/api/scm/v1/inventario/kardex-piezas/exportar",
        headers=headers,
        query_string={"tabla": "movimientos", "pieza_id": selector},
    )
    assert exported.status_code == 200
    rows = list(load_workbook(BytesIO(exported.data), read_only=False)["Movimientos"].values)
    assert len(rows) == 3
    assert {row[rows[0].index("Artículo SCM ID")] for row in rows[1:]} == {article_id, wip_id}


def test_kardex_totales_son_globales_filtrados_y_no_dependen_de_cursor_o_limite(
    app, client, scm_config,
):
    actor_id, article_id, wip_id, balance_ids = _catalog_fixture(app)
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory_kg import ScmMovimientoInventarioKg, ScmSaldoInventarioKg

    with app.app_context():
        balances = [db.session.get(ScmSaldoInventarioKg, balance_id) for balance_id in balance_ids]
        balances[0].cantidad_reservada_kg = 0.500
        balances[0].cantidad_no_disponible_kg = 0.250
        balances[1].cantidad_reservada_kg = 1.000
        balances[1].cantidad_no_disponible_kg = 0.500
        for movement in ScmMovimientoInventarioKg.query.filter(
            ScmMovimientoInventarioKg.saldo_id.in_(balance_ids)
        ):
            movement.created_at = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        for delta, result in ((-1, 2), (2, 4)):
            operation = ScmOperacion(
                operation_id=uuid4(), endpoint="test/kardex-totales", actor_id=actor_id,
                request_sha256="0" * 64, estado_http=201, response_json={},
            )
            db.session.add(operation)
            db.session.add(ScmMovimientoInventarioKg(
                saldo_id=balance_ids[0], tipo="AJUSTE_NEGATIVO" if delta < 0 else "AJUSTE_POSITIVO",
                cantidad_delta_kg=delta, saldo_fisico_resultante_kg=result, motivo="Totales",
                actor_id=actor_id, operation_id=operation.operation_id,
                projection_sha256="0" * 64, peso_neto_snapshot_kg=abs(delta),
                pesada_at_snapshot=datetime(2026, 11, 30, 12, tzinfo=timezone.utc),
                created_at=datetime(2026, 11, 30, 12, tzinfo=timezone.utc),
            ))
        db.session.commit()

    headers = _headers(actor_id)
    common = {
        "kardex": "PIEZAS_WIP", "unidad": "KG",
        "pieza_id": f"ARTICULO:{article_id},WIP:{wip_id}", "q": "KARDEX",
        "ubicacion": "PZ-KARDEX-A1",
    }
    first_balances = client.get(
        "/api/scm/v1/inventario/explorador", headers=headers,
        query_string={**common, "limite": 1},
    )
    assert first_balances.status_code == 200
    balance_payload = first_balances.get_json()
    assert balance_payload["page"]["total"] == 2
    assert balance_payload["totales"] == {
        "fisico_kg": "7.000", "reservado_kg": "1.500",
        "no_disponible_kg": "0.750", "libre_kg": "4.750",
    }
    second_balances = client.get(
        "/api/scm/v1/inventario/explorador", headers=headers,
        query_string={**common, "limite": 1, "cursor": balance_payload["page"]["next_cursor"]},
    )
    assert second_balances.status_code == 200
    assert second_balances.get_json()["totales"] == balance_payload["totales"]

    movement_common = {
        **common, "fecha_desde": "2026-11-30", "fecha_hasta": "2026-11-30",
        "limite": 1,
    }
    first_movements = client.get(
        "/api/scm/v1/inventario/movimientos", headers=headers,
        query_string=movement_common,
    )
    assert first_movements.status_code == 200
    movement_payload = first_movements.get_json()
    assert movement_payload["page"]["total"] == 4
    assert movement_payload["totales"] == {
        "entradas_kg": "9.000", "salidas_kg": "1.000", "saldo_neto_kg": "8.000",
    }
    second_movements = client.get(
        "/api/scm/v1/inventario/movimientos", headers=headers,
        query_string={**movement_common, "cursor": movement_payload["page"]["next_cursor"]},
    )
    assert second_movements.status_code == 200
    assert second_movements.get_json()["totales"] == movement_payload["totales"]

    filtered = client.get(
        "/api/scm/v1/inventario/movimientos", headers=headers,
        query_string={**movement_common, "q": "WIP"},
    )
    assert filtered.status_code == 200
    assert filtered.get_json()["totales"] == {
        "entradas_kg": "4.000", "salidas_kg": "0.000", "saldo_neto_kg": "4.000",
    }

    empty = client.get(
        "/api/scm/v1/inventario/explorador", headers=headers,
        query_string={**common, "pieza_id": "ARTICULO:999999"},
    )
    assert empty.status_code == 200
    assert empty.get_json()["totales"] == {
        "fisico_kg": "0.000", "reservado_kg": "0.000",
        "no_disponible_kg": "0.000", "libre_kg": "0.000",
    }
    empty_movements = client.get(
        "/api/scm/v1/inventario/movimientos", headers=headers,
        query_string={**movement_common, "pieza_id": "ARTICULO:999999"},
    )
    assert empty_movements.status_code == 200
    assert empty_movements.get_json()["totales"] == {
        "entradas_kg": "0.000", "salidas_kg": "0.000", "saldo_neto_kg": "0.000",
    }


def test_kardex_export_sin_filas_conserva_dos_hojas_sin_filtros(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/exportar",
        headers=_headers(actor_id),
        query_string={"pieza_id": "PIEZA:999999"},
    )

    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.data), read_only=False)
    assert workbook.sheetnames == ["Saldos", "Movimientos"]
    for sheet in workbook.worksheets:
        assert sheet.max_row == 1
        assert sheet.auto_filter.ref is None
        assert not list(sheet.tables)
    assert not _worksheet_has_filter(response.data, 1)
    assert not _worksheet_has_filter(response.data, 2)
    assert _workbook_defined_names(response.data) == []


def test_descargas_por_tabla_respetan_busqueda_ubicacion_y_disponibilidad(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    headers = _headers(actor_id)
    url = "/api/scm/v1/inventario/kardex-piezas/exportar"
    for table, sheet in (("saldos", "Saldos"), ("movimientos", "Movimientos")):
        response = client.get(url, headers=headers, query_string={
            "tabla": table, "q": "WIP-KARDEX-001", "ubicacion": "PZ-KARDEX-A1",
        })
        assert response.status_code == 200
        workbook = load_workbook(BytesIO(response.data))
        assert workbook.sheetnames == [sheet]
        rows = list(workbook.active.values)
        assert len(rows) == 2
        assert rows[1][rows[0].index("Código artículo")] == "WIP-KARDEX-001"
        assert "Color" in rows[0]
        assert table in response.headers["Content-Disposition"]
    empty = client.get(url, headers=headers, query_string={"tabla": "saldos", "disponibilidad": "RESERVADO"})
    assert empty.status_code == 200
    assert load_workbook(BytesIO(empty.data)).active.max_row == 1
    assert client.get(url, headers=headers, query_string={"tabla": "cualquiera"}).status_code == 400


def test_export_inventario_da_solo_mangas_con_filtros_de_habitacion(app, client, scm_config, monkeypatch):
    actor_id, _, _, _ = _catalog_fixture(app)
    from app.services import scm_inventario_inicial_service as physical
    monkeypatch.setattr(physical, "list_physical_inventory", lambda session, actor_id: {
        "items": [
            {"manga": "A-1", "zona_codigo": "P2", "pieza": "Tapa", "origen": "Conteo C66",
             "neto_kg": "4.1", "neto_observado_kg": "4.1", "neto_kardex_kg": "5.8", "estado_repesaje": "PENDIENTE"},
            {"manga": "A-2", "zona_codigo": "P3", "pieza": "Tapa"},
            {"manga": "A-3", "zona_codigo": None, "pieza": "Punta"},
        ], "pendientes": [{"pieza": "Punta"}], "zonas": [],
    }, raising=False)
    for zone, query, expected in (("P2", "tapa", "A-1"), ("SIN_ZONA", "punta", "A-3")):
        reply = client.get("/api/scm/v1/inventario/kardex-piezas/exportar", headers=_headers(actor_id),
                           query_string={"tabla": "inventario", "zona": zone, "q": query})
        assert reply.status_code == 200
        book = load_workbook(BytesIO(reply.data))
        assert book.sheetnames == ["Inventario por habitación"]
        rows = list(book.active.values)
        assert len(rows) == 2
        assert rows[1][rows[0].index("Manga")] == expected
        if expected == "A-1":
            assert rows[1][rows[0].index("Neto registrado (kg)")] == 5.8
            assert rows[1][rows[0].index("Neto observado en repesaje (kg)")] == 4.1


def _set_kardex_movement_dates(app, dates):
    from app.models.scm_inventory_kg import ScmMovimientoInventarioKg

    with app.app_context():
        movements = ScmMovimientoInventarioKg.query.order_by(ScmMovimientoInventarioKg.id).all()
        for movement, value in zip(movements, dates):
            movement.created_at = value
        db.session.commit()


def test_kardex_movements_filter_by_lima_civil_date_before_count_and_paging(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    _set_kardex_movement_dates(app, [
        datetime(2026, 11, 30, 4, 59, tzinfo=timezone.utc),
        datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc),
    ])

    response = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=_headers(actor_id),
        query_string={
            "unidad": "KG", "kardex": "PIEZAS_WIP", "fecha_desde": "2026-11-30",
            "fecha_hasta": "2026-11-30", "limite": 1,
        },
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["page"]["total"] == 1
    assert len(payload["items"]) == 1
    assert payload["items"][0]["created_at"].startswith("2026-11-30T05:00:00")


def test_kardex_movements_date_bounds_are_independent_and_exported(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    _set_kardex_movement_dates(app, [
        datetime(2026, 11, 30, 4, 59, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc),
    ])
    headers = _headers(actor_id)

    response = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={"unidad": "KG", "kardex": "PIEZAS_WIP", "fecha_desde": "2026-11-30"},
    )
    assert response.status_code == 200
    assert response.get_json()["page"]["total"] == 1

    exported = client.get(
        "/api/scm/v1/inventario/kardex-piezas/exportar",
        headers=headers,
        query_string={"tabla": "movimientos", "fecha_hasta": "2026-11-30"},
    )
    assert exported.status_code == 200
    workbook = load_workbook(BytesIO(exported.data), read_only=False)
    rows = list(workbook["Movimientos"].values)
    assert len(rows) == 2
    created_column = rows[0].index("Creado")
    assert rows[1][created_column] == "2026-11-29T23:59:00-05:00"


def test_kardex_movements_reject_invalid_or_inverted_date_filters(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    headers = _headers(actor_id)
    for params in (
        {"fecha_desde": "2026-02-30"},
        {"fecha_hasta": "2026-1-1"},
        {"fecha_desde": "2026-12-02", "fecha_hasta": "2026-12-01"},
    ):
        response = client.get(
            "/api/scm/v1/inventario/movimientos",
            headers=headers,
            query_string={"unidad": "KG", "kardex": "PIEZAS_WIP", **params},
        )
        assert response.status_code == 422

        exported = client.get(
            "/api/scm/v1/inventario/kardex-piezas/exportar",
            headers=headers,
            query_string={"tabla": "movimientos", **params},
        )
        assert exported.status_code == 422

    upper_bound = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={"unidad": "KG", "kardex": "PIEZAS_WIP", "fecha_hasta": "9999-12-31"},
    )
    assert upper_bound.status_code == 200
    assert upper_bound.get_json()["page"]["total"] == 2


def test_kardex_movements_cursor_is_bound_to_date_range_and_legacy_unfiltered_survives(app, client, scm_config):
    actor_id, _, _, _ = _catalog_fixture(app)
    _set_kardex_movement_dates(app, [
        datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc),
    ])
    headers = _headers(actor_id)
    first = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "unidad": "KG", "kardex": "PIEZAS_WIP", "limite": 1,
            "fecha_desde": "2026-11-30", "fecha_hasta": "2026-11-30",
        },
    )
    assert first.status_code == 200
    cursor = first.get_json()["page"]["next_cursor"]
    assert cursor

    second = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={
            "unidad": "KG", "kardex": "PIEZAS_WIP", "limite": 1,
            "fecha_desde": "2026-11-30", "fecha_hasta": "2026-11-30", "cursor": cursor,
        },
    )
    assert second.status_code == 200
    assert len(second.get_json()["items"]) == 1

    for changed_range in (
        {"fecha_desde": "2026-11-29", "fecha_hasta": "2026-11-30"},
        {},
    ):
        response = client.get(
            "/api/scm/v1/inventario/movimientos",
            headers=headers,
            query_string={"unidad": "KG", "kardex": "PIEZAS_WIP", "limite": 1, "cursor": cursor, **changed_range},
        )
        assert response.status_code == 400
        assert response.get_json()["error"]["code"] == "INVALID_INVENTORY_CURSOR"

    legacy = client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={"unidad": "KG", "kardex": "PIEZAS_WIP", "limite": 1},
    )
    assert legacy.status_code == 200
    legacy_next = legacy.get_json()["page"]["next_cursor"]
    assert legacy_next
    assert client.get(
        "/api/scm/v1/inventario/movimientos",
        headers=headers,
        query_string={"unidad": "KG", "kardex": "PIEZAS_WIP", "limite": 1, "cursor": legacy_next},
    ).status_code == 200
