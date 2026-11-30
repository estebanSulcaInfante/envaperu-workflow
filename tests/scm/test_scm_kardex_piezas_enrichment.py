from datetime import datetime, timezone
from io import BytesIO
from uuid import uuid4

from openpyxl import load_workbook

from app import db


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
        assert sheet.auto_filter.ref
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
