from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO

from openpyxl import load_workbook


def test_pesajes_kardex_requires_inventory_view_capability(app, client):
    """The history is an inventory read, not a public production report."""
    from app.models.trabajador import Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        actor_id = actor.id

    response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
    )

    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "CAPABILITY_REQUIRED"
    exported = client.get("/api/scm/v1/inventario/kardex-piezas/exportar",
                          headers={"X-Actor-Id": str(actor_id)}, query_string={"tabla": "pesajes"})
    assert exported.status_code == 403


def test_pesajes_kardex_accepts_page_and_limit_without_public_side_channel(app, client, scm_config):
    from app import db
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        capability = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").one()
        if role not in actor.roles:
            actor.roles.append(role)
        if capability not in role.capacidades:
            role.capacidades.append(capability)
        db.session.commit()
        actor_id = actor.id

    response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"pagina": "1", "limite": "25", "manga": "NO-EXISTE"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"items": [], "total": 0}


def test_pesajes_kardex_returns_real_mesa_measurements_and_delta(app, client, scm_config):
    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_mesa_inventory import ScmMesaInventarioManga, ScmMesaInventarioPesaje
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        capability = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").one()
        if role not in actor.roles:
            actor.roles.append(role)
        if capability not in role.capacidades:
            role.capacidades.append(capability)
        article = ScmArticulo(
            codigo="PC-WEIGH-TEST", nombre="Pieza para historial", clase="PIEZA_COLOR",
            unidad_base="UN", unidad_inventario="KG",
        )
        db.session.add(article)
        db.session.flush()
        manga = ScmMesaInventarioManga(
            codigo="INV-MESA-TEST", articulo_id=article.id, estado="DISPONIBLE",
            zona_hallazgo="Z-ALMACEN-LLANTAS-3P",
        )
        db.session.add(manga)
        db.session.flush()
        for index, net in enumerate((Decimal("6.200"), Decimal("6.800")), start=1):
            captured = datetime(2026, 11, 30, 4 if index == 1 else 10, tzinfo=timezone.utc)
            db.session.add(ScmMesaInventarioPesaje(
                manga_id=manga.id, bruto_kg=net, tara_kg=Decimal("0"), neto_kg=net,
                lectura_id=f"reading-{index}", station_id="MESA-TEST", captura_base="NT",
                captura_kg=net, captura_at=captured, clave=f"capture-{index}", actor_id=actor.id,
                created_at=captured,
            ))
        db.session.commit()
        actor_id = actor.id

    response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"manga": "INV-MESA-TEST", "pagina": "1", "limite": "1"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["total"] == 2
    assert len(payload["items"]) == 1
    assert payload["items"][0]["manga"] == "INV-MESA-TEST"
    assert payload["items"][0]["neto_kg"] == "6.800"
    assert payload["items"][0]["variacion_kg"] == "0.600"
    assert payload["items"][0]["zona"] == "Cuarto de llantas – 2.º piso"

    civil_day = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={
            "manga": "INV-MESA-TEST", "fecha_desde": "2026-11-30",
            "fecha_hasta": "2026-11-30", "limite": "1",
        },
    )
    assert civil_day.status_code == 200
    assert civil_day.get_json()["total"] == 1
    assert civil_day.get_json()["items"][0]["variacion_kg"] == "0.600"

    exported = client.get(
        "/api/scm/v1/inventario/kardex-piezas/exportar",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"tabla": "pesajes", "manga": "INV-MESA-TEST"},
    )
    assert exported.status_code == 200
    workbook = load_workbook(BytesIO(exported.data), read_only=True, data_only=True)
    assert workbook.sheetnames == ["Pesajes"]
    rows = list(workbook["Pesajes"].values)
    assert len(rows) == 3
    assert rows[0][0:2] == ("Manga", "Fecha (America/Lima)")
    assert isinstance(rows[1][1], datetime)
    assert rows[1][7] == 6.8


def test_pesajes_kardex_does_not_execute_production_source_without_manga_permission(
    app, client, scm_config,
):
    from app import db
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        inventory = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").one()
        production = ScmCapacidad.query.filter_by(codigo="MANGA_PESAJE_VER").one()
        if role not in actor.roles:
            actor.roles.append(role)
        if inventory not in role.capacidades:
            role.capacidades.append(inventory)
        if production in role.capacidades:
            role.capacidades.remove(production)
        db.session.commit()
        actor_id = actor.id

    response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"manga": "NO-PRODUCTION-LEAK"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"items": [], "total": 0}


def test_pesajes_kardex_production_source_is_queryable_when_granted(app, client, scm_config):
    from app import db
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        for code in ("INVENTARIO_VER", "MANGA_PESAJE_VER"):
            capability = ScmCapacidad.query.filter_by(codigo=code).one()
            if capability not in role.capacidades:
                role.capacidades.append(capability)
        if role not in actor.roles:
            actor.roles.append(role)
        db.session.commit()
        actor_id = actor.id

    response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"manga": "NO-PRODUCTION-ROW"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"items": [], "total": 0}


def test_pesajes_kardex_rejects_invalid_or_inverted_civil_date_range(app, client, scm_config):
    from app import db
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        capability = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").one()
        if role not in actor.roles:
            actor.roles.append(role)
        if capability not in role.capacidades:
            role.capacidades.append(capability)
        db.session.commit()
        actor_id = actor.id

    for params in (
        {"fecha_desde": "2026-02-30"},
        {"fecha_hasta": "2026-1-1"},
        {"fecha_desde": "2026-12-02", "fecha_hasta": "2026-12-01"},
    ):
        response = client.get(
            "/api/scm/v1/inventario/kardex-piezas/pesajes",
            headers={"X-Actor-Id": str(actor_id)}, query_string=params,
        )
        assert response.status_code == 422
        assert response.get_json()["error"]["code"] in {"INVALID_DATE", "INVALID_DATE_RANGE"}


def test_pesajes_kardex_reads_simple_return_and_new_union_without_origin_projection(
    app, client, scm_config,
):
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import (
        ScmExistenciaMangaKg, ScmMedicionUnidadKg, ScmMovimientoInventarioKg,
        ScmSaldoInventarioKg, ScmUnidadFisicaKg,
    )
    from app.models.scm_mesa_returns import ScmMesaRetornoOrigen, ScmMesaRetornoUnion
    from app.models.scm_ot import ScmLoteArticulo, ScmManga, ScmPesajeManga
    from app.models.trabajador import RolOperativo, Trabajador

    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        if role not in actor.roles:
            actor.roles.append(role)
        for code in ("INVENTARIO_VER", "MANGA_PESAJE_VER"):
            capability = ScmCapacidad.query.filter_by(codigo=code).one()
            if capability not in role.capacidades:
                role.capacidades.append(capability)
        article = ScmArticulo(
            codigo=f"PC-RET-{uuid4().hex[:8]}".upper(), nombre="Pieza retorno",
            clase="PIEZA_COLOR", unidad_base="UN", unidad_inventario="KG",
        )
        lot = ScmLoteArticulo(
            codigo=f"LOT-RET-{uuid4().hex[:8]}".upper(), articulo=article,
            clase="SALIDA_ORDEN_OPERACION", orden_operacion_salida_id=uuid4(),
            cantidad_acreditada=1,
        )
        db.session.add(lot)
        db.session.flush()
        manga = ScmManga(
            public_id=uuid4(), codigo="OF-RETURN-M001", ot_id=1,
            plan_linea_id=1, lote_articulo_id=lot.id, secuencia_ot=1,
            cantidad_planificada_un=10, cantidad_asignada_un=10,
            cantidad_confirmada_un=10, maquinista_previsto_id=actor.id,
            articulo_codigo_snapshot=article.codigo, articulo_nombre_snapshot=article.nombre,
            regla_revision_id_snapshot=1, regla_hash_snapshot="m" * 64,
            tipo_contenedor_codigo_snapshot="MANGA", tipo_contenedor_nombre_snapshot="Manga",
            peso_unitario_snapshot_g=10, tara_nominal_g_snapshot=1,
            tolerancia_tara_g_snapshot=1, peso_bruto_max_kg_snapshot=20,
            created_by_id=actor.id,
        )
        db.session.add(manga)
        db.session.flush()
        production_at = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        production_operation = ScmOperacion(
            operation_id=uuid4(), endpoint="test-return-production", actor_id=actor.id,
            request_sha256="p" * 64, response_json={}, estado_http=201,
        )
        db.session.add(production_operation)
        db.session.flush()
        db.session.add(ScmPesajeManga(
            manga_id=manga.id, operation_id=production_operation.operation_id,
            source_system="TEST", station_id="RETURN-PRODUCTION", capture_id=uuid4(),
            peso_bruto_kg=Decimal("4.500"), tara_kg=Decimal("0"),
            peso_fisico_neto_kg=Decimal("4.500"), tara_fuente="TIPO_MANGA",
            cantidad_confirmada=Decimal("10"), kg_produccion_ot=Decimal("4.500"),
            pesada_at=production_at, timezone_snapshot="UTC", fecha_local_pesaje=production_at.date(),
            dias_desfase_operativo=0, pesado_por_id=actor.id, snapshots_json={},
        ))
        location = ScmUbicacionInventario(
            codigo=f"RET-LOC-{uuid4().hex[:8]}".upper(), nombre="Retorno físico",
            tipo="PUNTO_PRODUCCION", permite_saldo_libre=True,
            clases_articulo_json=["PIEZA_COLOR"], activo=True,
        )
        db.session.add(location)
        db.session.flush()
        saldo = ScmSaldoInventarioKg(
            articulo_scm_id=article.id, ubicacion_id=location.id,
            cantidad_fisica_kg=Decimal("5.000"),
        )
        db.session.add(saldo)
        db.session.flush()
        intake_operation = ScmOperacion(
            operation_id=uuid4(), endpoint="test-return-intake", actor_id=actor.id,
            request_sha256="i" * 64, response_json={}, estado_http=201,
        )
        db.session.add(intake_operation)
        db.session.flush()
        movement = ScmMovimientoInventarioKg(
            saldo_id=saldo.id, tipo="INGRESO_PRODUCCION", cantidad_delta_kg=Decimal("5.000"),
            saldo_fisico_resultante_kg=Decimal("5.000"), motivo="fixture", actor_id=actor.id,
            operation_id=intake_operation.operation_id, projection_sha256="x" * 64,
            peso_neto_snapshot_kg=Decimal("5.000"), pesada_at_snapshot=production_at,
        )
        db.session.add(movement)
        db.session.flush()
        simple = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="KG-OF-RETURN", articulo=article,
            estado="ACTIVA", estado_logistico="RECIBIDA_ALMACEN",
            estado_calidad="SIN_CONTROL", saldo_id=saldo.id, ubicacion_id=location.id,
        )
        union_unit = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="UNION-NEW-RETURN", articulo=article,
            estado="ACTIVA", estado_logistico="RECIBIDA_ALMACEN",
            estado_calidad="SIN_CONTROL",
        )
        db.session.add_all([article, simple, union_unit])
        db.session.flush()
        simple.unidad_raiz_id = simple.id
        union_unit.unidad_raiz_id = union_unit.id
        existence = ScmExistenciaMangaKg(
            id=uuid4(), manga_id=manga.id, unidad_fisica_kg_id=simple.id,
            articulo_scm_id=article.id, saldo_id=saldo.id, ubicacion_id=location.id,
            movimiento_ingreso_id=movement.id, operation_id=intake_operation.operation_id,
            resuelta_por="FIXTURE", estado_logistico="RECIBIDA_ALMACEN",
            estado_calidad="SIN_CONTROL", cantidad_fisica_kg=Decimal("5.000"),
            peso_neto_snapshot_kg=Decimal("5.000"), pesada_at_snapshot=production_at,
            recibida_por_id=actor.id,
        )
        db.session.add(existence)
        db.session.flush()
        simple.recepcion_vigente_id = existence.id
        first_at = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
        second_at = datetime(2026, 12, 1, 11, tzinfo=timezone.utc)
        for index, (captured, net) in enumerate(((first_at, Decimal("4.000")), (second_at, Decimal("5.000"))), 1):
            operation = ScmOperacion(
                operation_id=uuid4(), endpoint=f"test-return-measurement-{index}",
                actor_id=actor.id, request_sha256=str(index) * 64,
                response_json={}, estado_http=201,
            )
            db.session.add(operation)
            db.session.flush()
            db.session.add(ScmMedicionUnidadKg(
                unidad_id=simple.id, intencion="RETORNO", station_id="RETURN-TEST",
                reading_id=f"return-reading-{index}", captured_at_utc=captured,
                reading_stable=True, modo_lectura="NET_DIRECTO", bruto_kg=None,
                tara_kg=Decimal("0"), neto_kg=net, payload_hash=str(index) * 64,
                actor_id=actor.id, operation_id=operation.operation_id,
            ))
        union_operation = ScmOperacion(
            operation_id=uuid4(), endpoint="test-new-union", actor_id=actor.id,
            request_sha256="u" * 64, response_json={}, estado_http=201,
        )
        db.session.add(union_operation)
        db.session.flush()
        db.session.add(ScmMesaRetornoUnion(
            codigo="UNION-NEW-RETURN", ciclo=1, articulo_scm_id=article.id,
            pieza_color_sku=None, color=None, zona_hallazgo=None,
            estado="RECIBIDA", unidad_fisica_id=union_unit.id,
            bruto_kg=Decimal("3.000"), tara_kg=Decimal("0"), neto_kg=Decimal("3.000"),
            captura_token="union-return-capture", captura_base="NT",
            captura_at=datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
            station_id="RETURN-TEST", actor_id=actor.id,
            operation_id=union_operation.operation_id,
        ))
        simple_return_operation = ScmOperacion(
            operation_id=uuid4(), endpoint="test-simple-return-capture", actor_id=actor.id,
            request_sha256="s" * 64, response_json={}, estado_http=201,
        )
        db.session.add(simple_return_operation)
        db.session.flush()
        simple_return = ScmMesaRetornoUnion(
            codigo="KG-OF-RETURN", ciclo=3, articulo_scm_id=article.id,
            pieza_color_sku=None, color=None, zona_hallazgo=None,
            estado="RECIBIDA", unidad_fisica_id=simple.id,
            bruto_kg=Decimal("5.500"), tara_kg=Decimal("0"), neto_kg=Decimal("5.500"),
            captura_token="simple-return-capture", captura_base="NT",
            captura_at=datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
            station_id="RETURN-TEST", actor_id=actor.id,
            operation_id=simple_return_operation.operation_id,
        )
        db.session.add(simple_return)
        db.session.flush()
        db.session.add(ScmMesaRetornoOrigen(
            union_id=simple_return.id, unidad_fisica_id=simple.id, ciclo=3,
            neto_retirado_kg=Decimal("5.000"), actor_id=actor.id,
        ))
        db.session.commit()
        actor_id = actor.id
        denied_actor = Trabajador(
            codigo=f"TRB-DENIED-{uuid4().hex[:8]}", nombres="Sin", apellidos="Permiso", activo=True,
        )
        db.session.add(denied_actor)
        db.session.commit()
        denied_actor_id = denied_actor.id

    simple_response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"manga": "KG-OF-RETURN"},
    )
    union_response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"manga": "UNION-NEW-RETURN"},
    )
    denied_response = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(denied_actor_id)},
        query_string={"manga": "KG-OF-RETURN"},
    )
    assert denied_response.status_code == 403

    assert simple_response.status_code == 200
    simple_payload = simple_response.get_json()
    assert simple_payload["total"] == 4
    assert simple_payload["items"][0]["neto_kg"] == "5.500"
    assert simple_payload["items"][0]["variacion_kg"] == "0.500"
    assert simple_payload["items"][1]["neto_kg"] == "5.000"
    assert simple_payload["items"][1]["variacion_kg"] == "1.000"
    assert simple_payload["items"][2]["neto_kg"] == "4.000"
    assert simple_payload["items"][2]["variacion_kg"] == "-0.500"
    assert simple_payload["items"][3]["manga"] == "OF-RETURN-M001"
    assert simple_payload["items"][3]["variacion_kg"] is None
    assert simple_payload["items"][0]["zona"] is None
    assert union_response.status_code == 200
    union_payload = union_response.get_json()
    assert union_payload["total"] == 1
    assert union_payload["items"][0]["manga"] == "UNION-NEW-RETURN"
    assert union_payload["items"][0]["neto_kg"] == "3.000"

    with app.app_context():
        actor = db.session.get(Trabajador, actor_id)
        production = ScmCapacidad.query.filter_by(codigo="MANGA_PESAJE_VER").one()
        for actor_role in actor.roles:
            if production in actor_role.capacidades:
                actor_role.capacidades.remove(production)
        db.session.commit()
    no_production = client.get(
        "/api/scm/v1/inventario/kardex-piezas/pesajes",
        headers={"X-Actor-Id": str(actor_id)},
        query_string={"manga": "KG-OF-RETURN"},
    )
    assert no_production.status_code == 200
    assert no_production.get_json()["total"] == 3
    assert all("producción" not in (item["operacion"] or "").lower() for item in no_production.get_json()["items"])
    exported = client.get("/api/scm/v1/inventario/kardex-piezas/exportar",
                          headers={"X-Actor-Id": str(actor_id)},
                          query_string={"tabla": "pesajes", "manga": "KG-OF-RETURN"})
    assert exported.status_code == 200
    workbook = load_workbook(BytesIO(exported.data), read_only=True)
    rows = workbook["Pesajes"].values
    headers = next(rows)
    assert [row[headers.index("ID")] for row in rows] == [i["id"] for i in no_production.get_json()["items"]]
