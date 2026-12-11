"""Central contract tests for the named, multi-room piece count."""

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app.extensions import db
from app.models.scm_articulos import ScmArticulo
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_operations import ScmAlmacen, ScmAlmacenTrabajador
from app.models.scm_inventory_kg import ScmExistenciaMangaKg, ScmMedicionUnidadKg, ScmMovimientoInventarioKg, ScmSaldoInventarioKg, ScmUnidadFisicaKg
from app.models.scm_auditoria import ScmOperacion
from app.models.scm_mesa_inventory import ScmMesaInventarioManga, ScmMesaInventarioMovimiento, ScmMesaInventarioRevisionSolicitud, ScmMesaInventarioRepesaje
from app.models.scm_mesa_returns import ScmMesaRetornoUnion
from app.models.scm_ot import ScmEtiquetaManga, ScmManga, ScmTrabajoImpresionManga
from app.models.trabajador import RolOperativo, ScmCapacidad, Trabajador
from app.services.scm_mesa_inventory import _manga_by_code, _pending_manga_details, _require_review_scope, _revision_measurement_values, _select_revision_control, candidato_repesaje, dispatch, repesaje_etiqueta, vista_state, vista_state_conteo, vista_revision_sesion, vista_state_identidad
from app.services.scm_service_support import ScmServiceError


ZONE = "Z-ALMACEN-PIEZAS"
OTHER_ZONE = "Z-ALMACEN-ARMADO-3P"


@pytest.fixture
def count_actor(app, scm_config):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="MESA_COUNT_TEST").first()
        if role is None:
            role = RolOperativo(codigo="MESA_COUNT_TEST", nombre="Mesa count test")
            db.session.add(role)
        capability = next((item for item in role.capacidades if item.codigo == "INVENTARIO_CONTEO_C66"), None)
        if capability is None:
            from app.models.trabajador import ScmCapacidad
            capability = ScmCapacidad(codigo="INVENTARIO_CONTEO_C66", nombre="Conteo C66")
            role.capacidades.append(capability)
        actor.roles.append(role) if role not in actor.roles else None
        # The two color variants share the canonical base name.  The third
        # name is deliberately a prefix and must not be selected by "Tapa".
        article_green = ScmArticulo(codigo="PC-TAPA-VERDE", nombre="Tapa", clase="PIEZA_COLOR", unidad_base="UN", unidad_inventario="KG")
        article_blue = ScmArticulo(codigo="PC-TAPA-AZUL", nombre="Tapa", clase="PIEZA_COLOR", unidad_base="UN", unidad_inventario="KG")
        article_asa = ScmArticulo(codigo="PC-ASA-BLANCA", nombre="Tapa Grande", clase="PIEZA_COLOR", unidad_base="UN", unidad_inventario="KG")
        db.session.add_all([article_green, article_blue, article_asa])
        db.session.flush()
        warehouse = ScmAlmacen(codigo="WH-MESA-COUNT", nombre="Mesa count", tipo="PIEZAS_WIP")
        db.session.add(warehouse)
        db.session.flush()
        location = ScmUbicacionInventario(codigo="PRODUCCION_KG", nombre="Saldo KG", tipo="PUNTO_PRODUCCION", permite_saldo_libre=True, clases_articulo_json=["PIEZA_COLOR"], almacen_id=warehouse.id)
        db.session.add(location)
        db.session.flush()
        for article, code, kg in ((article_green, "CENTRAL-TAPA-VERDE", "2.000"), (article_blue, "CENTRAL-TAPA-AZUL", "3.000"), (article_asa, "CENTRAL-ASA-BLANCA", "1.000")):
            saldo = ScmSaldoInventarioKg(articulo_scm_id=article.id, ubicacion_id=location.id, cantidad_fisica_kg=kg)
            db.session.add(saldo)
            db.session.flush()
            operation = ScmOperacion(operation_id=uuid.uuid4(), endpoint="fixture", actor_id=actor.id, request_sha256="0" * 64, estado_http=201, response_json={})
            db.session.add(operation)
            db.session.flush()
            movement = ScmMovimientoInventarioKg(id=uuid.uuid4(), saldo_id=saldo.id, tipo="INGRESO_PRODUCCION", cantidad_delta_kg=kg, saldo_fisico_resultante_kg=kg, motivo="fixture", referencia_id=code, actor_id=actor.id, operation_id=operation.operation_id, projection_sha256="1" * 64, peso_neto_snapshot_kg=kg, pesada_at_snapshot=operation.created_at)
            db.session.add(movement)
            db.session.flush()
            intake_operation = ScmOperacion(operation_id=uuid.uuid4(), endpoint="fixture-intake", actor_id=actor.id, request_sha256="2" * 64, estado_http=201, response_json={})
            db.session.add(intake_operation)
            db.session.flush()
            unit = ScmUnidadFisicaKg(public_id=uuid.uuid4(), codigo=code, articulo_scm_id=article.id, estado="ACTIVA", estado_logistico="RECIBIDA_ALMACEN", estado_calidad="SIN_CONTROL", saldo_id=saldo.id, ubicacion_id=location.id, kg_verificados=kg)
            db.session.add(unit)
            db.session.flush()
            existence = ScmExistenciaMangaKg(id=uuid.uuid4(), unidad_fisica_kg_id=unit.id, articulo_scm_id=article.id, saldo_id=saldo.id, ubicacion_id=location.id, movimiento_ingreso_id=movement.id, operation_id=intake_operation.operation_id, resuelta_por="FIXTURE", estado_logistico="RECIBIDA_ALMACEN", estado_calidad="SIN_CONTROL", cantidad_fisica_kg=kg, peso_neto_snapshot_kg=kg, pesada_at_snapshot=intake_operation.created_at, recibida_por_id=actor.id)
            db.session.add(existence)
            unit.recepcion_vigente_id = existence.id
        db.session.commit()
        return actor.id


@pytest.fixture
def review_actors(app, count_actor):
    with app.app_context():
        role = RolOperativo.query.filter_by(codigo="MESA_REVIEW_APPROVER_TEST").first()
        if role is None:
            role = RolOperativo(codigo="MESA_REVIEW_APPROVER_TEST", nombre="Mesa review approver test")
            db.session.add(role)
            db.session.flush()
        for code, name in (("INVENTARIO_VER", "Inventario ver"), ("INVENTARIO_AJUSTAR", "Inventario ajustar")):
            capability = ScmCapacidad.query.filter_by(codigo=code).first()
            if not any(item.codigo == code for item in role.capacidades):
                role.capacidades.append(capability or ScmCapacidad(codigo=code, nombre=name))
        requester = db.session.get(Trabajador, count_actor)
        if role not in requester.roles:
            requester.roles.append(role)
        approver = Trabajador(codigo="TRB-REVIEW-01", nombres="Revisor", apellidos="Prueba", nombre_corto="Revisor", activo=True)
        approver.roles.append(role)
        db.session.add(approver)
        db.session.commit()
        return requester.id, approver.id


@pytest.fixture
def capturista_actor(app, review_actors):
    """A count-only worker must not be promoted to an inventory approver."""
    with app.app_context():
        count_role = RolOperativo.query.filter_by(codigo="MESA_CAPTURISTA_ONLY_TEST").first()
        if count_role is None:
            count_role = RolOperativo(codigo="MESA_CAPTURISTA_ONLY_TEST", nombre="Mesa capturista only test")
            db.session.add(count_role)
            db.session.flush()
            for code, name in (("INVENTARIO_CONTEO_C66", "Conteo C66"), ("INVENTARIO_VER", "Inventario ver")):
                capability = ScmCapacidad.query.filter_by(codigo=code).one()
                count_role.capacidades.append(capability)
        actor = Trabajador(
            codigo="TRB-CAPTURISTA-01", nombres="Capturista", apellidos="Prueba",
            nombre_corto="Capturista", activo=True,
        )
        actor.roles.append(count_role)
        db.session.add(actor)
        db.session.commit()
        return actor.id


def call(actor_id, method, path, data=None, operation=None):
    return dispatch(db.session, actor_id, method, path, data or {}, operation or uuid.uuid4())


def _attach_prepesaje_label(unit, existence, actor_id, index, *, label_state="IMPRESA"):
    """Attach the minimum central label graph used by the C66 parity test."""
    article = db.session.get(ScmArticulo, unit.articulo_scm_id)
    manga = ScmManga(
        public_id=uuid.uuid4(), codigo=unit.codigo, ot_id=9000 + index,
        plan_linea_id=9000 + index, lote_articulo_id=9000 + index,
        secuencia_ot=index, estado="RECIBIDA", cantidad_planificada_un=10,
        cantidad_asignada_un=10, cantidad_confirmada_un=10,
        cantidad_contenida_un=10, maquinista_previsto_id=actor_id,
        articulo_codigo_snapshot=article.codigo,
        articulo_nombre_snapshot=article.nombre,
        regla_revision_id_snapshot=9000 + index, regla_hash_snapshot="a" * 64,
        tipo_contenedor_codigo_snapshot="MANGA",
        tipo_contenedor_nombre_snapshot="Manga", peso_unitario_snapshot_g=10,
        tara_nominal_g_snapshot=100, tolerancia_tara_g_snapshot=5,
        peso_bruto_max_kg_snapshot=20, created_by_id=actor_id,
    )
    job = ScmTrabajoImpresionManga(
        public_id=uuid.uuid4(), estado="PROCESADO", payload_hash="b" * 64,
        solicitado_por_id=actor_id,
    )
    label_id = uuid.uuid4()
    label = ScmEtiquetaManga(
        public_id=label_id, manga=manga, trabajo_impresion=job,
        tipo="PREPESAJE", version=1, estado=label_state,
        payload_json={"v": 1, "label_id": str(label_id)}, payload_hash="c" * 64,
    )
    existence.manga = manga
    existence.etiqueta = label
    db.session.add_all([manga, job, label])
    return label_id


def test_label_exposes_compact_qr_for_current_original_prepesaje(app, count_actor):
    from app.services.scm_mesa_inventory import label
    from app.services.scm_mesa_label_service import unit_qr_value
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_inventory_kg import ScmEtiquetaUnidadKg

    with app.app_context():
        unit = ScmUnidadFisicaKg.query.filter_by(codigo="CENTRAL-TAPA-VERDE").one()
        actor = db.session.get(Trabajador, count_actor)
        capability = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").first()
        if capability is None:
            capability = ScmCapacidad(codigo="INVENTARIO_VER", nombre="Consultar inventario")
            db.session.add(capability)
        actor.roles[0].capacidades.append(capability) if capability not in actor.roles[0].capacidades else None
        existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=unit.id).one()
        label_id = _attach_prepesaje_label(unit, existence, count_actor, 901)
        kg_label_id = uuid.uuid4()
        db.session.add(ScmEtiquetaUnidadKg(
            public_id=kg_label_id, unidad_id=unit.id, version=1,
            payload_json={"v": 1, "label_id": str(kg_label_id)},
            payload_hash="e" * 64, estado="GENERADA",
        ))
        db.session.add(ScmMesaInventarioManga(
            codigo=unit.codigo, unidad_fisica_id=unit.id, articulo_id=unit.articulo_scm_id,
            estado="PENDIENTE_PESAJE",
        ))
        db.session.commit()

        payload = label(db.session, count_actor, "CENTRAL-TAPA-VERDE")

        assert payload["qr_value"] == f'{{"label_id":"{label_id}","v":1}}'
        json_payload = label(db.session, count_actor, payload["qr_value"])
        assert json_payload["qr_value"] == payload["qr_value"]
        state = vista_state(db.session, count_actor)
        current = next(item for item in state["mangas"] if item["codigo"] == unit.codigo)
        assert current["qr_value"] == payload["qr_value"]
        assert current["label_id"] == str(label_id)
        assert payload["qr_value"] in current["aliases"]
        pending = next(item for item in state["pendientes"] if item["codigo"] == unit.codigo)
        assert pending["qr_value"] == payload["qr_value"]

        prelabel = ScmEtiquetaManga.query.filter_by(public_id=label_id).one()
        prelabel.estado = "GENERADA"
        db.session.commit()
        assert unit_qr_value(db.session, unit) is None
        prelabel.estado = "INVALIDADA"
        db.session.commit()
        assert unit_qr_value(db.session, unit) is None


def test_identity_lookup_does_not_materialize_stock_shadow_and_reuses_candidate(app, review_actors):
    requester, _approver = review_actors
    with app.app_context():
        _enable_piece_scope(requester)
        code = "CENTRAL-TAPA-VERDE"
        assert db.session.query(ScmMesaInventarioManga).filter_by(codigo=code).count() == 0
        opened, _ = call(requester, "POST", "/sesiones", {
            "nombre": "Consulta acotada", "piezas": ["Tapa"],
            "zona": ZONE, "clave": "bounded-stock-lookup",
        })
        query = {"codigo": code, "sesion_id": opened["id"], "zona": ZONE}
        candidate = candidato_repesaje(db.session, requester, query, station_id="ESTACION-2")
        result = vista_state_identidad(
            db.session, requester, code,
            sesion_id=opened["id"], zona=ZONE, station_id="ESTACION-2",
        )
        assert result["codigo_resuelto"] == code
        assert result["mangas"] == []
        expected_candidate = {key: value for key, value in candidate.items() if key != "variantes"}
        assert result["candidato"] == expected_candidate
        assert result["zonas"] == [{"id": ZONE, "nombre": "Almacén general de piezas – 1.er piso"}]
        assert db.session.query(ScmMesaInventarioManga).filter_by(codigo=code).count() == 0


def test_named_count_freezes_all_color_variants_and_supports_rooms(app, count_actor):
    with app.app_context():
        opened, status = call(count_actor, "POST", "/sesiones", {
            "nombre": "Tapas del jueves", "piezas": ["Tapa"],
            "zona": [ZONE, OTHER_ZONE], "clave": "named-1",
        })
        assert status == 201
        assert set(opened["esperadas"]) == {"CENTRAL-TAPA-VERDE", "CENTRAL-TAPA-AZUL"}
        session_id = opened["id"]
        first, status = call(count_actor, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": "CENTRAL-TAPA-VERDE", "zona": ZONE})
        assert status == 201 and first["estado"] == "PRESENTE"
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": "CENTRAL-TAPA-VERDE", "zona": OTHER_ZONE})
        assert error.value.code == "ZONE_CONFLICT"
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": "CENTRAL-ASA-BLANCA", "zona": ZONE})
        assert error.value.code == "PIECE_OUT_OF_SCOPE"
        state = vista_state(db.session, count_actor)
        current = next(item for item in state["sesiones"] if item["id"] == session_id)
        assert current["nombre"] == "Tapas del jueves"
        assert current["piezas"] == ["Tapa"]
        assert current["pendientes_conteo"] == ["CENTRAL-TAPA-AZUL"]


def test_named_count_projects_pending_manga_detail_with_piece_color_and_weight(app, count_actor):
    """Pending rows need actionable identity data without relying on the code alone."""
    with app.app_context():
        opened, status = call(count_actor, "POST", "/sesiones", {
            "nombre": "Detalle pendiente", "piezas": ["Tapa"],
            "zona": ZONE, "clave": "named-pending-detail",
        })
        assert status == 201
        state = vista_state_conteo(db.session, count_actor, opened["id"])
        current = state["sesiones"][0]

        details = current["pendientes_detalle"]
        assert {item["codigo"] for item in details} == {
            "CENTRAL-TAPA-VERDE", "CENTRAL-TAPA-AZUL",
        }
        blue = next(item for item in details if item["codigo"] == "CENTRAL-TAPA-AZUL")
        assert blue["pieza"] == "Tapa"
        assert blue["color"] is None  # fixture has no linked production colour
        assert blue["color_hex"] is None
        assert blue["neto_kg"] == "3.000"


def test_named_count_explicit_article_scope_does_not_widen_to_same_piece(app, count_actor):
    with app.app_context():
        blue_id = ScmArticulo.query.filter_by(codigo="PC-TAPA-AZUL").one().id
        opened, status = call(count_actor, "POST", "/sesiones", {
            "nombre": "Solo tapa azul", "articulo_ids": [str(blue_id)],
            "zona": ZONE, "clave": "named-article-scope",
        })
        assert status == 201
        assert opened["esperadas"] == ["CENTRAL-TAPA-AZUL"]
        assert opened["variantes"][0]["articulo_id"] == str(blue_id)
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{opened['id']}/lecturas", {
                "codigo": "CENTRAL-TAPA-VERDE", "zona": ZONE,
            })
        assert error.value.code == "PIECE_OUT_OF_SCOPE"
        assert str(error.value) == "Esta combinación de pieza y color no está incluida en el conteo."
        found, status = call(count_actor, "POST", f"/sesiones/{opened['id']}/lecturas", {
            "codigo": "CENTRAL-TAPA-AZUL", "zona": ZONE,
        })
        assert status == 201 and found["codigo"] == "CENTRAL-TAPA-AZUL"


def test_explicit_variant_reweigh_rejects_same_piece_other_color(app, count_actor):
    with app.app_context():
        _enable_piece_scope(count_actor)
        blue_id = ScmArticulo.query.filter_by(codigo="PC-TAPA-AZUL").one().id
        opened, status = call(count_actor, "POST", "/sesiones", {
            "nombre": "Repesaje solo azul", "articulo_ids": [str(blue_id)],
            "zona": ZONE, "clave": "reweigh-blue-only",
        })
        assert status == 201
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", "/repesaje-candidato", {
                "codigo": "CENTRAL-TAPA-VERDE", "sesion_id": opened["id"], "zona": ZONE,
            })
        assert error.value.code == "PIECE_OUT_OF_SCOPE"
        assert str(error.value) == "Esta combinación de pieza y color no está incluida en el conteo."
        candidate = call(count_actor, "POST", "/repesaje-candidato", {
            "codigo": "CENTRAL-TAPA-AZUL", "sesion_id": opened["id"], "zona": ZONE,
        })
        assert candidate["codigo"] == "CENTRAL-TAPA-AZUL"


def test_named_count_rejects_mixed_or_invalid_explicit_scope(app, count_actor):
    with app.app_context():
        blue_id = ScmArticulo.query.filter_by(codigo="PC-TAPA-AZUL").one().id
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", "/sesiones", {
                "nombre": "Mezcla inválida", "piezas": ["Tapa"],
                "articulo_ids": [blue_id], "zona": ZONE, "clave": "named-mixed-scope",
            })
        assert error.value.code == "MIXED_SCOPE"
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", "/sesiones", {
                "nombre": "ID inválido", "articulo_ids": ["999999"],
                "zona": ZONE, "clave": "named-invalid-scope",
            })
        assert error.value.code == "ARTICLE_NOT_FOUND"


def test_named_count_delete_is_retriable_and_allows_reading_again(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Tapas", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-delete"})
        path = f"/sesiones/{opened['id']}/lecturas"
        call(count_actor, "POST", path, {"codigo": "CENTRAL-TAPA-VERDE"})
        operation = uuid.uuid4()
        deleted, status = dispatch(db.session, count_actor, "DELETE", f"{path}/CENTRAL-TAPA-VERDE", {}, operation)
        replay, replay_status = dispatch(db.session, count_actor, "DELETE", f"{path}/CENTRAL-TAPA-VERDE", {}, operation)
        assert status == 200 and replay_status == 200 and replay == deleted
        read, status = call(count_actor, "POST", path, {"codigo": "CENTRAL-TAPA-VERDE"})
        assert status == 201 and read["estado"] == "PRESENTE"


def test_named_count_delete_keeps_later_session_room(app, count_actor):
    with app.app_context():
        first, _ = call(count_actor, "POST", "/sesiones", {"nombre": "A", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-room-a"})
        first_path = f"/sesiones/{first['id']}/lecturas"
        call(count_actor, "POST", first_path, {"codigo": "CENTRAL-TAPA-VERDE", "zona": ZONE})
        second, _ = call(count_actor, "POST", "/sesiones", {"nombre": "B", "piezas": ["Tapa"], "zona": OTHER_ZONE, "clave": "named-room-b"})
        second_path = f"/sesiones/{second['id']}/lecturas"
        call(count_actor, "POST", second_path, {
            "codigo": "CENTRAL-TAPA-VERDE", "zona": OTHER_ZONE,
            "confirmar_zona": True, "zona_anterior": ZONE,
        })
        dispatch(db.session, count_actor, "DELETE", f"{first_path}/CENTRAL-TAPA-VERDE", {}, uuid.uuid4())
        manga = ScmMesaInventarioManga.query.filter_by(codigo="CENTRAL-TAPA-VERDE").one()
        assert manga.zona_hallazgo == OTHER_ZONE
        assert len(next(item for item in vista_state(db.session, count_actor)["sesiones"] if item["id"] == second["id"])["lecturas"]) == 1


def test_web_state_uses_reads_from_later_session_for_older_pending(app, count_actor):
    with app.app_context():
        first, _ = call(count_actor, "POST", "/sesiones", {"nombre": "A", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-cross-a"})
        second, _ = call(count_actor, "POST", "/sesiones", {"nombre": "B", "piezas": ["Tapa"], "zona": OTHER_ZONE, "clave": "named-cross-b"})
        call(count_actor, "POST", f"/sesiones/{second['id']}/lecturas", {"codigo": "CENTRAL-TAPA-VERDE", "zona": OTHER_ZONE, "confirmar_zona": True, "zona_anterior": ZONE})
        state = vista_state_conteo(db.session, count_actor, first["id"])
        older = next(item for item in state["sesiones"] if item["id"] == first["id"])
        assert "CENTRAL-TAPA-VERDE" not in older["pendientes_conteo"]
        closed, status = call(count_actor, "POST", f"/sesiones/{first['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": older["pendientes_conteo"]})
        assert status == 200 and closed["no_habidas"] == older["pendientes_conteo"]


def test_web_count_state_has_bounded_query_shape(app, count_actor):
    with app.app_context():
        call(count_actor, "POST", "/sesiones", {"nombre": "Budget", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-budget"})
        statements = []

        def observe(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", observe)
        try:
            payload = vista_state_conteo(db.session, count_actor)
        finally:
            event.remove(db.engine, "before_cursor_execute", observe)
        assert payload["conteo_por_pieza"] is True
        # The web projection must not call the global movement/pending
        # projection or issue one query per manga/session.
        assert len(statements) <= 20
        assert not any("scm_mesa_inventario_movimiento" in statement for statement in statements)


def test_named_count_close_records_missing_without_kardex_mutation_and_replays(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Tapas", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-2"})
        session_id = opened["id"]
        call(count_actor, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": "CENTRAL-TAPA-VERDE"})
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{session_id}/cerrar", {"marcar_no_habidas": True, "no_habidas": []})
        assert error.value.code == "MISSING_MISMATCH"
        before = len(vista_state(db.session, count_actor)["movimientos"])
        closed, status = call(count_actor, "POST", f"/sesiones/{session_id}/cerrar", {"marcar_no_habidas": True, "no_habidas": ["CENTRAL-TAPA-AZUL"]})
        assert status == 200
        replay, status = call(count_actor, "POST", f"/sesiones/{session_id}/cerrar", {"marcar_no_habidas": True, "no_habidas": ["CENTRAL-TAPA-AZUL"]})
        assert status == 200 and replay == closed
        after = vista_state(db.session, count_actor)
        assert len(after["movimientos"]) == before
        current = next(item for item in after["sesiones"] if item["id"] == session_id)
        assert current["no_habidas"] == ["CENTRAL-TAPA-AZUL"]


def test_web_state_preserves_pending_from_partial_close(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Tapas", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-partial-get"})
        closed, status = call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": False, "no_habidas": []})
        assert status == 200 and closed["pendientes_conteo"]
        state = vista_state_conteo(db.session, count_actor, opened["id"])
        current = next(item for item in state["sesiones"] if item["id"] == opened["id"])
        assert current["pendientes_conteo"] == closed["pendientes_conteo"]


def test_close_requests_review_with_zero_missing_and_zero_movements(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Cero diferencias", "piezas": ["Tapa"], "zona": ZONE, "clave": "review-zero"})
        for code in opened["esperadas"]:
            call(count_actor, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": code, "zona": ZONE})
        closed, status = call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": False, "no_habidas": [], "solicitar_revision": True})
        assert status == 200 and closed["solicitud_revision"]["id"]
        detail = vista_state_conteo(db.session, count_actor)
        assert ScmMesaInventarioRevisionSolicitud.query.count() == 1
        assert ScmMesaInventarioMovimiento.query.count() == 0


def test_review_request_rejects_unmarked_pending_scope(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Pendiente sin marcar", "piezas": ["Tapa"], "zona": ZONE, "clave": "review-pending"})
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": False, "no_habidas": [], "solicitar_revision": True})
        assert error.value.code == "REVIEW_PENDING_UNMARKED"


def test_marked_close_creates_request_and_legacy_review_is_blocked(app, count_actor):
    with app.app_context():
        role = RolOperativo.query.filter_by(codigo="MESA_COUNT_TEST").one()
        if not any(item.codigo == "INVENTARIO_VER" for item in role.capacidades):
            capability = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").first() or ScmCapacidad(codigo="INVENTARIO_VER", nombre="Inventario ver")
            role.capacidades.append(capability)
            db.session.commit()
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Faltantes solicitados", "piezas": ["Tapa"], "zona": ZONE, "clave": "review-missing"})
        closed, status = call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": opened["esperadas"]})
        assert status == 200 and closed["solicitud_revision"]["id"]
        assert ScmMesaInventarioRevisionSolicitud.query.count() == 1
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", "/revision", {"codigo": opened["esperadas"][0], "cobertura": True, "movimientos_revisados": True, "busqueda": True})
        assert error.value.code == "REVISION_REQUESTED_USE_APPROVAL"


def _coverage_closes(actor_id, pieces, zones, *, prefix):
    for index, zone in enumerate(zones):
        opened, _ = call(actor_id, "POST", "/sesiones", {"nombre": f"Cobertura {index}", "piezas": pieces, "zona": zone, "clave": f"{prefix}-{index}"})
        call(actor_id, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": opened["esperadas"], "cobertura": True})


def test_explicit_variant_coverage_does_not_certify_same_piece_other_color(app, count_actor):
    with app.app_context():
        blue_id = ScmArticulo.query.filter_by(codigo="PC-TAPA-AZUL").one().id
        for index, zone in enumerate([ZONE, OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P"]):
            opened, _ = call(count_actor, "POST", "/sesiones", {
                "nombre": f"Azul {index}", "articulo_ids": [str(blue_id)],
                "zona": zone, "clave": f"explicit-blue-cover-{index}",
            })
            call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {
                "marcar_no_habidas": True, "no_habidas": opened["esperadas"], "cobertura": True,
            })
        green = _manga_by_code(db.session, "CENTRAL-TAPA-VERDE")
        with pytest.raises(ScmServiceError) as error:
            _require_review_scope(db.session, green)
        assert error.value.code == "WALK_INCOMPLETE"


def test_pending_detail_prefers_current_canonical_weight_over_old_shadow(app, count_actor):
    with app.app_context():
        shadow = _manga_by_code(db.session, "CENTRAL-TAPA-AZUL")
        shadow.neto_kg = Decimal("9.000")
        db.session.flush()
        details = _pending_manga_details(db.session, ["CENTRAL-TAPA-AZUL"])
        assert details == [{
            "codigo": "CENTRAL-TAPA-AZUL", "pieza": "Tapa",
            "color": None, "color_hex": None, "neto_kg": "3.000",
        }]


def test_pending_detail_loads_piece_and_colour_relations_in_batch(app, count_actor):
    with app.app_context():
        statements = []

        def observe(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", observe)
        try:
            details = _pending_manga_details(db.session, [
                "CENTRAL-TAPA-VERDE", "CENTRAL-TAPA-AZUL", "CENTRAL-ASA-BLANCA",
            ])
        finally:
            event.remove(db.engine, "before_cursor_execute", observe)
        assert len(details) == 3
        # Units, current receipts, Mesa fallback and the two catalog relation
        # loads stay bounded as the number of pending identities grows.
        assert len(statements) <= 10


def test_revision_approval_post_mixed_scope_denial_and_idempotent_replay(app, review_actors):
    requester, approver = review_actors
    with app.app_context():
        opened, _ = call(requester, "POST", "/sesiones", {"nombre": "Mixta", "piezas": ["Tapa"], "zona": ZONE, "clave": "approve-mixed"})
        found = opened["esperadas"][0]
        missing = opened["esperadas"][1]
        call(requester, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": found, "zona": ZONE})
        call(requester, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": [missing], "cobertura": True})
        _coverage_closes(requester, ["Tapa"], [OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P"], prefix="approve-cover")
        detail = vista_revision_sesion(db.session, approver, opened["id"])
        body = {"version_revision": detail["version_revision"], "codigos": [missing], "motivo": "Faltante validado", "cobertura": True, "movimientos_revisados": True, "busqueda": True}
        same_account_detail = vista_revision_sesion(db.session, requester, opened["id"])
        assert same_account_detail["puede_aprobar"] is True
        assert same_account_detail["motivo_bloqueo"] is None
        with pytest.raises(ScmServiceError) as error:
            call(approver, "POST", f"/revision/sesiones/{opened['id']}/aprobar", {**body, "codigos": []})
        assert error.value.code in {"REVISION_SCOPE_CHANGED", "REVIEW_BLOCKED"}
        import os
        os.environ["SCM_MESA_INVENTARIO_HABILITADO"] = "1"
        try:
            operation = uuid.uuid4()
            receipt, status = call(approver, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body, operation)
            assert status == 201 and len(receipt["movimientos"]) == 1
            replay, replay_status = call(approver, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body, operation)
            assert replay_status == 201 and replay == receipt
            with pytest.raises(ScmServiceError) as error:
                call(approver, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body, uuid.uuid4())
            assert error.value.code == "REVISION_NOT_REQUESTED"
        finally:
            os.environ.pop("SCM_MESA_INVENTARIO_HABILITADO", None)


def test_revision_same_authorized_account_can_approve_own_count_and_keeps_audit_actor(app, review_actors, monkeypatch):
    requester, _approver = review_actors
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    with app.app_context():
        opened, _ = call(requester, "POST", "/sesiones", {
            "nombre": "Autoaprobación autorizada", "piezas": ["Tapa"], "zona": ZONE,
            "clave": "approve-same-account",
        })
        found, missing = opened["esperadas"]
        call(requester, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": found, "zona": ZONE})
        closed, status = call(requester, "POST", f"/sesiones/{opened['id']}/cerrar", {
            "marcar_no_habidas": True, "no_habidas": [missing], "cobertura": True,
        })
        assert status == 200 and closed["solicitud_revision"]
        _coverage_closes(
            requester, ["Tapa"],
            [OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P"],
            prefix="approve-same-account-cover",
        )
        detail = vista_revision_sesion(db.session, requester, opened["id"])
        assert detail["puede_aprobar"] is True and detail["motivo_bloqueo"] is None
        operation = uuid.uuid4()
        body = {
            "version_revision": detail["version_revision"], "codigos": [missing],
            "motivo": "Faltante validado", "cobertura": True,
            "movimientos_revisados": True, "busqueda": True,
        }
        receipt, status = call(requester, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body, operation)
        assert status == 201 and len(receipt["movimientos"]) == 1
        request = ScmMesaInventarioRevisionSolicitud.query.filter_by(sesion_id=uuid.UUID(opened["id"])).one()
        assert request.solicitada_por_id == requester
        assert request.aprobada_por_id == requester
        movement = ScmMesaInventarioMovimiento.query.one()
        assert movement.actor_id == requester and movement.revision_solicitud_id == request.id
        replay, replay_status = call(requester, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body, operation)
        assert replay_status == 201 and replay == receipt


def test_revision_approval_rejects_count_only_capturista(app, review_actors, capturista_actor):
    with app.app_context():
        before = {
            str(saldo.id): str(saldo.cantidad_fisica_kg)
            for saldo in ScmSaldoInventarioKg.query.all()
        }
        opened, _ = call(capturista_actor, "POST", "/sesiones", {
            "nombre": "Capturista sin ajuste", "piezas": ["Tapa"], "zona": ZONE,
            "clave": "approve-capturista-only",
        })
        found, missing = opened["esperadas"]
        call(capturista_actor, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": found, "zona": ZONE})
        call(capturista_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {
            "marcar_no_habidas": True, "no_habidas": [missing], "cobertura": True,
        })
        _coverage_closes(
            capturista_actor, ["Tapa"],
            [OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P"],
            prefix="approve-capturista-cover",
        )
        detail = vista_revision_sesion(db.session, capturista_actor, opened["id"])
        with pytest.raises(ScmServiceError) as error:
            call(capturista_actor, "POST", f"/revision/sesiones/{opened['id']}/aprobar", {
                "version_revision": detail["version_revision"], "codigos": [missing],
            })
        assert error.value.code == "CAPABILITY_REQUIRED"
        request = ScmMesaInventarioRevisionSolicitud.query.filter_by(sesion_id=uuid.UUID(opened["id"])).one()
        assert request.estado == "SOLICITADA" and request.solicitada_por_id == capturista_actor
        assert {
            str(saldo.id): str(saldo.cantidad_fisica_kg)
            for saldo in ScmSaldoInventarioKg.query.all()
        } == before
        assert ScmMesaInventarioMovimiento.query.count() == 0


@pytest.mark.parametrize("note", [None, ""], ids=["omitted", "empty"])
def test_revision_approval_accepts_optional_note_without_manual_attestations(app, review_actors, note):
    requester, approver = review_actors
    with app.app_context():
        measured_unit = ScmUnidadFisicaKg.query.filter_by(codigo="CENTRAL-TAPA-AZUL").one()
        measurement_operation = ScmOperacion(operation_id=uuid.uuid4(), endpoint="fixture-measurement", actor_id=requester, request_sha256="4" * 64, estado_http=201, response_json={})
        db.session.add(measurement_operation)
        db.session.flush()
        measurement = ScmMedicionUnidadKg(
            unidad_id=measured_unit.id, intencion="RETORNO", station_id="MESA-TEST",
            reading_id="CENTRAL-TAPA-AZUL", captured_at_utc=measurement_operation.created_at,
            modo_lectura="BRUTO_MENOS_TARA_CONFIGURADA", bruto_kg="3.200", tara_kg="0.200", neto_kg="3.000",
            payload_hash="4" * 64, actor_id=requester, operation_id=measurement_operation.operation_id,
        )
        db.session.add(measurement)
        db.session.flush()
        measured_unit.medicion_vigente_id = measurement.id
        returned_unit = ScmUnidadFisicaKg.query.filter_by(codigo="CENTRAL-TAPA-VERDE").one()
        returned_existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=returned_unit.id).one()
        return_operation = ScmOperacion(operation_id=uuid.uuid4(), endpoint="fixture-mesa-return", actor_id=requester, request_sha256="5" * 64, estado_http=201, response_json={})
        db.session.add(return_operation)
        db.session.flush()
        return_movement = ScmMovimientoInventarioKg.query.filter_by(referencia_id="CENTRAL-TAPA-VERDE").order_by(ScmMovimientoInventarioKg.created_at.desc()).first()
        db.session.add(ScmMesaRetornoUnion(
            codigo="CENTRAL-TAPA-VERDE", ciclo=1, articulo_scm_id=returned_unit.articulo_scm_id,
            zona_hallazgo=ZONE, estado="RECIBIDA", unidad_fisica_id=returned_unit.id,
            bruto_kg="2.100", tara_kg="0.100", neto_kg="2.000", station_id="MESA-RETORNO",
            actor_id=requester, operation_id=return_operation.operation_id,
            existencia_id=returned_existence.id,
            movimiento_id=return_movement.id if return_movement else None,
        ))
        db.session.commit()
        opened, _ = call(requester, "POST", "/sesiones", {"nombre": "Nota opcional", "piezas": ["Tapa"], "zona": ZONE, "clave": "approve-optional-note"})
        found, missing = "CENTRAL-TAPA-VERDE", "CENTRAL-TAPA-AZUL"
        call(requester, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": found, "zona": ZONE})
        call(requester, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": [missing], "cobertura": True})
        _coverage_closes(requester, ["Tapa"], [OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P"], prefix="approve-optional-cover")
        detail = vista_revision_sesion(db.session, approver, opened["id"])
        missing_row = next(row for row in detail["mangas"] if row["codigo"] == missing)
        assert {"bruto_kg", "neto_kg", "fuente_medicion"} <= missing_row.keys()
        assert missing_row["bruto_kg"] == "3.200" and missing_row["neto_kg"] == "3.000"
        assert missing_row["fuente_medicion"] == "MESA"
        returned_row = next(row for row in detail["mangas"] if row["codigo"] == found)
        assert returned_row["bruto_kg"] == "2.100" and returned_row["fuente_medicion"] == "MESA_RETORNO"
        body = {"version_revision": detail["version_revision"], "codigos": [missing]}
        if note is not None:
            body["motivo"] = note
        import os
        os.environ["SCM_MESA_INVENTARIO_HABILITADO"] = "1"
        try:
            receipt, status = call(approver, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body)
        finally:
            os.environ.pop("SCM_MESA_INVENTARIO_HABILITADO", None)
        assert status == 201 and len(receipt["movimientos"]) == 1
        movement = ScmMesaInventarioMovimiento.query.one()
        assert movement.motivo == "Ajuste de inventario por revisión aprobada de sesión"
        request = ScmMesaInventarioRevisionSolicitud.query.filter_by(sesion_id=uuid.UUID(opened["id"])).one()
        assert request.motivo is None
        assert request.cobertura is False and request.movimientos_revisados is False and request.busqueda is False


def test_revision_measurement_uses_applied_production_correction():
    original = SimpleNamespace(
        id=101, public_id=uuid.uuid4(), peso_bruto_kg="4.100",
        peso_fisico_neto_kg="4.000",
    )
    gross, source, _measurement_id = _revision_measurement_values(
        net="4.000", production_measurement=original,
        production_correction={"peso_bruto_kg": "5.200", "peso_fisico_neto_kg": "4.000"},
    )
    assert gross == "5.200" and source == "PRODUCCION"


def test_revision_measurement_prefers_current_mesa_return_over_old_equal_net():
    previous = SimpleNamespace(id=201, station_id="MESA-OLD", bruto_kg="3.100", neto_kg="3.000")
    current_return = SimpleNamespace(id=202, bruto_kg="4.200", neto_kg="3.000")
    gross, source, measurement_id = _revision_measurement_values(
        net="3.000", current_measurement=previous, mesa_return=current_return,
        return_matches_existence=True,
    )
    assert gross == "4.200" and source == "MESA_RETORNO" and measurement_id == "202"


def test_estacion_2_reweighs_a_confirmed_return_without_changing_the_cut(app, review_actors, monkeypatch):
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_inventory_kg import ScmReservaUnidadKg, ScmRetiroArmadoKg, ScmRetiroArmadoKgItem
    from app.models.scm_mesa_inventory import ScmMesaInventarioSesion
    from app.services.scm_mesa_returns import dispatch as returns_dispatch

    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    counter_id, approver_id = review_actors
    with app.app_context():
        actor = db.session.get(Trabajador, counter_id)
        actor.codigo = "ESTACION-2"
        capability = ScmCapacidad.query.filter_by(codigo="RETORNO_RECIBIR").one()
        if not actor.tiene_capacidad(capability.codigo):
            actor.roles[0].capacidades.append(capability)
        station = EstacionPesaje(station_id="MESA-ESTACION-2", codigo="MESA-ESTACION-2", nombre="Mesa",
                                 ubicacion="Mesa", token_hash="b" * 64)
        unit = ScmUnidadFisicaKg.query.filter_by(codigo="CENTRAL-TAPA-AZUL").one()
        balance = db.session.get(ScmSaldoInventarioKg, unit.saldo_id)
        location = db.session.get(ScmUbicacionInventario, unit.ubicacion_id)
        warehouse_id = location.almacen_id
        db.session.add(ScmAlmacenTrabajador(almacen_id=warehouse_id, trabajador_id=counter_id,
                                            clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=counter_id))
        balance.cantidad_fisica_kg = Decimal("0.000")
        unit.estado_logistico = "RETIRADA_ARMADO"
        unit.kg_entregado, unit.kg_verificados = Decimal("3.000"), None
        unit.almacen_responsable_id = warehouse_id
        unit.recepcion_vigente_id = unit.saldo_id = unit.ubicacion_id = None
        withdrawal_id = uuid.uuid4()
        db.session.add_all([station, ScmOperacion(operation_id=withdrawal_id, endpoint="withdrawal",
                                                   actor_id=counter_id, request_sha256="c" * 64)])
        db.session.flush()
        withdrawal = ScmRetiroArmadoKg(codigo="RET-LATE-MESA", actor_id=counter_id,
                                      almacen_responsable_id=warehouse_id, operation_id=withdrawal_id)
        reservation = ScmReservaUnidadKg(unidad_id=unit.id, cantidad_snapshot_kg=Decimal("3.000"),
                                        estado="RETIRADA", actor_id=counter_id, operation_id=withdrawal_id)
        db.session.add_all([withdrawal, reservation])
        db.session.flush()
        db.session.add(ScmRetiroArmadoKgItem(retiro_id=withdrawal.id, unidad_id=unit.id,
                                            reserva_id=reservation.id, neto_entregado_kg=Decimal("3.000")))
        db.session.commit()

        opened = call(counter_id, "POST", "/sesiones", {
            "nombre": "Tapa", "piezas": ["Tapa"], "zona": ZONE, "clave": str(uuid.uuid4()),
        })[0]
        count_id = opened["id"]
        count = db.session.get(ScmMesaInventarioSesion, uuid.UUID(count_id))
        assert count.esperadas_json == ["CENTRAL-TAPA-VERDE"]

        received, status = returns_dispatch(db.session, counter_id, station.station_id, "/receive", {
            "code": unit.codigo, "net_kg": "2.900",
            "captura": {"token": "late-return", "codigo": unit.codigo, "kg": "2.900", "base": "NT",
                        "captured_at": datetime.now(timezone.utc).isoformat()},
        }, uuid.uuid4())
        assert status == 201 and received["neto"] == "2.900"
        current = db.session.get(ScmExistenciaMangaKg, unit.recepcion_vigente_id)
        candidate_body = {"codigo": unit.codigo, "sesion_id": count_id, "zona": ZONE}
        with pytest.raises(ScmServiceError, match="corte"):
            dispatch(db.session, counter_id, "POST", "/repesaje-candidato", candidate_body, station_id="ESTACION-1")
        candidate = call(counter_id, "POST", "/repesaje-candidato", candidate_body)
        assert candidate["fuera_de_corte"] and candidate["neto"] == "2.900"

        weight_key = uuid.uuid4()
        repesaje_body = {**candidate_body, "bruto": "2.800", "tara": "0.000", "clave": str(weight_key),
                         "captura": {"codigo": unit.codigo, "base": "NT", "kg": "2.800", "token": str(weight_key)}}
        registered = call(counter_id, "POST", "/repesajes", repesaje_body, weight_key)
        assert registered[0]["diferencia"] == "-0.100" and registered[1] == 201
        assert call(counter_id, "POST", "/repesajes", repesaje_body, weight_key) == registered
        assert current.cantidad_fisica_kg == Decimal("2.900")

        call(counter_id, "POST", f"/sesiones/{count_id}/lecturas", {"codigo": "CENTRAL-TAPA-VERDE", "zona": ZONE})
        closed = call(counter_id, "POST", f"/sesiones/{count_id}/cerrar", {
            "solicitar_revision": True, "cobertura": True, "marcar_no_habidas": False,
        })[0]
        assert closed["solicitud_revision"]["encontradas_corte"] == 1 and closed["no_habidas"] == []
        detail = vista_revision_sesion(db.session, approver_id, count_id)
        row = next(item for item in detail["mangas"] if item["codigo"] == unit.codigo)
        assert row["fuera_de_corte"] and row["aprobable"] and row["estado"] == "REPESADA"
        assert row["neto_anterior_kg"] == "2.900" and row["diferencia_repesaje_kg"] == "-0.100"

        approval = {"version_revision": detail["version_revision"], "codigos": [unit.codigo]}
        approval_id = uuid.uuid4()
        result = call(approver_id, "POST", f"/revision/sesiones/{count_id}/aprobar", approval, approval_id)
        assert call(approver_id, "POST", f"/revision/sesiones/{count_id}/aprobar", approval, approval_id) == result
        assert current.cantidad_fisica_kg == Decimal("2.800")
        final = vista_revision_sesion(db.session, approver_id, count_id)
        assert final["sesion"]["encontradas"] == 1 and len(final["movimientos"]) == 1
        assert final["movimientos"][0]["delta_kg"] == "-0.100"
        assert count.esperadas_json == ["CENTRAL-TAPA-VERDE"]


def test_revision_measurement_uses_matching_production_control_when_no_final_pesaje():
    control = SimpleNamespace(public_id=uuid.uuid4(), peso_bruto_kg="4.600", peso_neto_kg="4.000")
    gross, source, _measurement_id = _revision_measurement_values(
        net="4.000", control_measurement=control,
    )
    assert gross == "4.600" and source == "PRODUCCION_CONTROL"


def test_revision_control_selection_falls_back_from_old_link_and_rejects_ambiguous_matches():
    closure_at = datetime(2026, 11, 23, 10, 0, tzinfo=timezone.utc)
    existence = SimpleNamespace(manga_id=77, peso_neto_snapshot_kg="4.000", pesada_at_snapshot=closure_at)
    old = SimpleNamespace(manga_id=77, peso_neto_kg="3.500", pesado_at=datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc), public_id=uuid.uuid4())
    current = SimpleNamespace(manga_id=77, peso_neto_kg="4.000", pesado_at=closure_at, public_id=uuid.uuid4())
    assert _select_revision_control(existence=existence, linked_control=old, candidates=[old, current]) is current
    duplicate = SimpleNamespace(manga_id=77, peso_neto_kg="4.000", pesado_at=closure_at, public_id=uuid.uuid4())
    assert _select_revision_control(existence=existence, linked_control=old, candidates=[old, current, duplicate]) is None


def test_revision_approval_post_zero_kg_works_with_gate_off(app, review_actors):
    requester, approver = review_actors
    with app.app_context():
        opened, _ = call(requester, "POST", "/sesiones", {"nombre": "Sin diferencias", "piezas": ["Tapa"], "zona": ZONE, "clave": "approve-zero"})
        for code in opened["esperadas"]:
            call(requester, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": code, "zona": ZONE})
        call(requester, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": False, "no_habidas": [], "solicitar_revision": True})
        detail = vista_revision_sesion(db.session, approver, opened["id"])
        body = {"version_revision": detail["version_revision"], "codigos": [], "motivo": "Sin diferencias", "cobertura": False, "movimientos_revisados": False, "busqueda": False}
        receipt, status = call(approver, "POST", f"/revision/sesiones/{opened['id']}/aprobar", body)
        assert status == 201 and receipt["movimientos"] == []


def test_review_requires_coverage_and_checks_movements_by_sleeve(app, review_actors):
    requester, approver = review_actors
    with app.app_context():
        opened, _ = call(requester, "POST", "/sesiones", {"nombre": "Tapas por localizar",
            "piezas": ["Tapa"], "zona": ZONE, "clave": "same-sku-movement"})
        found, missing = opened["esperadas"]
        call(requester, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": found, "zona": ZONE})
        call(requester, "POST", f"/sesiones/{opened['id']}/cerrar",
             {"marcar_no_habidas": True, "no_habidas": [missing], "cobertura": True})
        def inspected():
            review = vista_revision_sesion(db.session, approver, opened["id"])
            return next(row for row in review["mangas"] if row["codigo"] == missing)
        blocked = inspected()
        assert blocked["bloquea_sesion"] and "Falta completar el recorrido" in blocked["motivo_bloqueo"]
        _coverage_closes(requester, ["Tapa"], [OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P"], prefix="complete-piece")
        assert inspected()["aprobable"]
        unit = ScmUnidadFisicaKg.query.filter_by(codigo=missing).one()
        saldo = db.session.get(ScmSaldoInventarioKg, unit.saldo_id)
        operation = ScmOperacion(operation_id=uuid.uuid4(), endpoint="test-intake", actor_id=requester,
                                 request_sha256="a" * 64, estado_http=201, response_json={})
        db.session.add(operation)
        db.session.flush()
        saldo.cantidad_fisica_kg += 1
        movement = ScmMovimientoInventarioKg(id=uuid.uuid4(), saldo_id=saldo.id, tipo="INGRESO_PRODUCCION",
            cantidad_delta_kg=1, saldo_fisico_resultante_kg=saldo.cantidad_fisica_kg, motivo="Ingreso de otra manga",
            referencia_id="OTRA-MANGA-MISMO-COLOR", actor_id=requester, operation_id=operation.operation_id,
            projection_sha256="a"*64, peso_neto_snapshot_kg=1, pesada_at_snapshot=operation.created_at)
        db.session.add(movement)
        db.session.commit()
        assert inspected()["aprobable"]
        # A reservation leaves the sleeve in stock and obstructs the entire decision.
        unit.estado_logistico = "RESERVADA"
        db.session.commit()
        reserved = inspected()
        assert reserved["estado"] == "NO_HABIDA" and reserved["bloquea_sesion"]


def test_named_count_close_blocks_post_cut_identity_change(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Tapas", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-3"})
        call(count_actor, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": "CENTRAL-TAPA-VERDE"})
        manga = ScmMesaInventarioManga.query.filter_by(codigo="CENTRAL-TAPA-VERDE").one()
        manga.version += 1
        db.session.commit()
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": opened["esperadas"]})
        # Shadow updates are part of the snapshot guard even when no Kardex
        # movement was generated.
        assert error.value.code in {"COUNT_SNAPSHOT_STALE", "MISSING_MISMATCH"}


def test_named_count_recomputes_pending_after_identity_changes_at_cut(app, count_actor):
    with app.app_context():
        opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": "Tapas", "piezas": ["Tapa"], "zona": ZONE, "clave": "named-current-eligible"})
        unit = ScmUnidadFisicaKg.query.filter_by(codigo="CENTRAL-TAPA-AZUL").one()
        unit.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        with pytest.raises(ScmServiceError) as error:
            call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": opened["esperadas"]})
        assert error.value.code == "MISSING_MISMATCH"
        current_pending = error.value.details["pendientes_conteo"]
        closed, status = call(count_actor, "POST", f"/sesiones/{opened['id']}/cerrar", {"marcar_no_habidas": True, "no_habidas": current_pending})
        assert status == 200 and closed["no_habidas"] == current_pending


def test_typed_of_codes_have_json_prepesaje_parity_including_materialized_shadow(app, count_actor):
    """Typed OF input must not bypass current PREPESAJE or shadow checks."""
    with app.app_context():
        units = ScmUnidadFisicaKg.query.order_by(ScmUnidadFisicaKg.codigo).all()
        # The fixture has three active identities; use them for the active,
        # in-production and dispatched cases and add two more for the remaining
        # arm/reversed samples so all six staging decisions are represented.
        states = [
            ("KG-OF000102-OT106-M001", "DISPONIBLE_PRODUCCION", "ACTIVA", "IMPRESA", True),
            ("KG-OF000102-OT108-M006", "EN_PRODUCCION", "ACTIVA", "IMPRESA", True),
            ("KG-OF000129-OT524-M032", "RETIRADA_ARMADO", "ACTIVA", "IMPRESA", True),
            ("KG-OF000129-OT524-M033", "RETIRADA_ARMADO", "ACTIVA", "IMPRESA", True),
            ("KG-OF000138-OT419-M009", "RETIRADA_CLIENTE_MN31", "HISTORICA", "IMPRESA", False),
            ("KG-OF000030-OT009-M001", "REVERSADA", "HISTORICA", "INVALIDADA", False),
        ]
        samples = []
        for index, (code, logistics, identity_state, label_state, expected) in enumerate(states, 1):
            if index <= len(units):
                unit = units[index - 1]
                unit.codigo = code
                existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=unit.id).one()
            else:
                article = ScmArticulo.query.filter_by(codigo="PC-TAPA-VERDE").one()
                saldo = ScmSaldoInventarioKg.query.filter_by(articulo_scm_id=article.id).first()
                existence_logistics = logistics if logistics in {
                    "EN_PRODUCCION", "DISPONIBLE_PRODUCCION", "RECIBIDA_ALMACEN",
                    "REVERSADA", "DESPACHADA_CLIENTE_MN31",
                } else "RECIBIDA_ALMACEN"
                unit = ScmUnidadFisicaKg(
                    public_id=uuid.uuid4(), codigo=code, articulo_scm_id=article.id,
                    estado=identity_state, estado_logistico=logistics,
                    estado_calidad="SIN_CONTROL", saldo_id=saldo.id,
                    ubicacion_id=saldo.ubicacion_id, kg_verificados="1.000",
                )
                db.session.add(unit)
                db.session.flush()
                operation = ScmOperacion(
                    operation_id=uuid.uuid4(), endpoint=f"fixture-{index}",
                    actor_id=count_actor, request_sha256=str(index) * 64,
                    estado_http=201, response_json={},
                )
                db.session.add(operation)
                db.session.flush()
                movement = ScmMovimientoInventarioKg(
                    id=uuid.uuid4(), saldo_id=saldo.id, tipo="INGRESO_PRODUCCION",
                    cantidad_delta_kg="1.000", saldo_fisico_resultante_kg="1.000",
                    motivo="fixture", referencia_id=code, actor_id=count_actor,
                    operation_id=operation.operation_id, projection_sha256="d" * 64,
                    peso_neto_snapshot_kg="1.000", pesada_at_snapshot=operation.created_at,
                )
                db.session.add(movement)
                db.session.flush()
                existence = ScmExistenciaMangaKg(
                    id=uuid.uuid4(), articulo_scm_id=article.id,
                    saldo_id=saldo.id, ubicacion_id=saldo.ubicacion_id,
                    movimiento_ingreso_id=movement.id, operation_id=operation.operation_id,
                    unidad_fisica_kg_id=unit.id, resuelta_por="FIXTURE",
                    estado_logistico=existence_logistics, estado_calidad="SIN_CONTROL",
                    cantidad_fisica_kg="1.000", peso_neto_snapshot_kg="1.000",
                    pesada_at_snapshot=operation.created_at, recibida_por_id=count_actor,
                )
                db.session.add(existence)
                db.session.flush()
            unit.estado, unit.estado_logistico = identity_state, logistics
            existence.estado_logistico = logistics if logistics in {
                "EN_PRODUCCION", "DISPONIBLE_PRODUCCION", "RECIBIDA_ALMACEN",
                "REVERSADA", "DESPACHADA_CLIENTE_MN31",
            } else "RECIBIDA_ALMACEN"
            label_id = _attach_prepesaje_label(unit, existence, count_actor, index, label_state=label_state)
            samples.append((code, label_id, expected))
        db.session.commit()

        def read(session_id, value):
            return call(count_actor, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": value, "zona": ZONE})

        # JSON establishes the reference outcome in one session.
        for index, (code, label_id, expected) in enumerate(samples, 1):
            opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": f"json-{index}", "piezas": ["Tapa", "Tapa Grande"], "zona": ZONE, "clave": f"json-{index}"})
            qr = json.dumps({"v": 1, "label_id": str(label_id)}, separators=(",", ":"))
            if expected:
                payload, status = read(opened["id"], qr)
                assert status == 201 and payload["codigo"] == code
            else:
                with pytest.raises(ScmServiceError) as error:
                    read(opened["id"], qr)
                assert error.value.code in {"KG_UNIT_HISTORICAL", "ETIQUETA_INVALIDADA"}

        # The rejected samples must also remain rejected when an older C66
        # shadow already exists (the path that previously returned too early).
        for code, _label_id, expected in samples:
            if expected:
                continue
            unit = ScmUnidadFisicaKg.query.filter_by(codigo=code).one()
            db.session.add(ScmMesaInventarioManga(
                codigo=code, unidad_fisica_id=unit.id,
                articulo_id=unit.articulo_scm_id, estado="HALLAZGO",
            ))
        db.session.commit()

        # Typed code must make the same decision even when the accepted JSON
        # already materialized the shadow. Test both accepted input spellings.
        for index, (code, _label_id, expected) in enumerate(samples, 1):
            opened, _ = call(count_actor, "POST", "/sesiones", {"nombre": f"typed-{index}", "piezas": ["Tapa", "Tapa Grande"], "zona": ZONE, "clave": f"typed-{index}"})
            typed = code.removeprefix("KG-") if index % 2 else code
            if expected:
                payload, status = read(opened["id"], typed)
                assert status == 201 and payload["codigo"] == code
            else:
                with pytest.raises(ScmServiceError) as error:
                    read(opened["id"], typed)
                assert error.value.code in {"KG_UNIT_HISTORICAL", "ETIQUETA_INVALIDADA"}

        # A BAJA-shaped shadow without the persisted negative FALTANTE
        # movement is not enough to reopen a historical identity.
        recovery_code, recovery_label, _ = samples[4]
        recovery_shadow = ScmMesaInventarioManga.query.filter_by(codigo=recovery_code).one()
        recovery_shadow.estado, recovery_shadow.baja_motivo = "BAJA_COMPROBADA", "FALTANTE"
        recovery_shadow.baja_movimiento_id = None
        db.session.commit()
        qr = json.dumps({"v": 1, "label_id": str(recovery_label)}, separators=(",", ":"))
        blocked_session, _ = call(count_actor, "POST", "/sesiones", {"nombre": "reappear-blocked", "piezas": ["Tapa", "Tapa Grande"], "zona": ZONE, "clave": "reappear-blocked"})
        with pytest.raises(ScmServiceError) as error:
            read(blocked_session["id"], qr)
        assert error.value.code == "KG_UNIT_HISTORICAL"
        blocked_manual, _ = call(count_actor, "POST", "/sesiones", {"nombre": "reappear-blocked-manual", "piezas": ["Tapa", "Tapa Grande"], "zona": ZONE, "clave": "reappear-blocked-manual"})
        with pytest.raises(ScmServiceError) as error:
            read(blocked_manual["id"], recovery_code.removeprefix("KG-"))
        assert error.value.code == "KG_UNIT_HISTORICAL"

        # A documented missing-item reappearance is the only historical
        # exception: JSON and visible code both reopen the same shadow for
        # repesaje, while the dispatched sample above remains blocked.
        baja_movement = ScmMesaInventarioMovimiento(
            id=uuid.uuid4(), manga_id=recovery_shadow.id, tipo="AJUSTE_FALTANTE",
            delta_kg="-1.000", motivo="Faltante documentado", clave="baja-real-1",
            actor_id=count_actor,
        )
        db.session.add(baja_movement)
        recovery_shadow.estado = "BAJA_COMPROBADA"
        recovery_shadow.baja_motivo = "FALTANTE"
        recovery_shadow.baja_movimiento_id = baja_movement.id
        recovery_shadow.neto_kg = None
        recovery_unit = ScmUnidadFisicaKg.query.filter_by(codigo=recovery_code).one()
        recovery_unit.estado, recovery_unit.estado_logistico = "HISTORICA", "REVERSADA"
        recovery_existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=recovery_unit.id).one()
        recovery_existence.estado_logistico = "REVERSADA"
        db.session.commit()
        qr = json.dumps({"v": 1, "label_id": str(recovery_label)}, separators=(",", ":"))
        json_session, _ = call(count_actor, "POST", "/sesiones", {"nombre": "reappear-json", "piezas": ["Tapa", "Tapa Grande"], "zona": ZONE, "clave": "reappear-json"})
        payload, status = read(json_session["id"], qr)
        assert status == 201 and payload["codigo"] == recovery_code
        manual_session, _ = call(count_actor, "POST", "/sesiones", {"nombre": "reappear-manual", "piezas": ["Tapa", "Tapa Grande"], "zona": ZONE, "clave": "reappear-manual"})
        payload, status = read(manual_session["id"], recovery_code.removeprefix("KG-"))
        assert status == 201 and payload["codigo"] == recovery_code

        # The recovered visible OF continues through pesaje and confirmation;
        # QR/visible parity above is the C66 lookup contract, while the
        # existing visible-code path retains its confirmation idempotency.
        actor = db.session.get(Trabajador, count_actor)
        actor.roles.append(RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one())
        db.session.commit()
        visible_code = recovery_code.removeprefix("KG-")
        capture = {
            "token": "reappearance-scale", "codigo": visible_code, "kg": "1.500",
            "base": "NT", "captured_at": "2026-11-20T10:00:00+00:00",
            "reading_id": "reappearance-reading",
        }
        weighed, status = call(count_actor, "POST", "/pesajes", {
            "codigo": visible_code, "bruto": "1.500", "tara": "0.500",
            "captura": capture, "clave": "reappearance-weight",
        })
        assert status == 201 and weighed["estado"] == "PESADA_PENDIENTE_CONFIRMACION"
        confirm_operation = uuid.uuid4()
        confirm_body = {
            "codigo": visible_code, "motivo": "Reaparición verificada",
            "clave": "reappearance-confirm",
        }
        confirmed, status = dispatch(db.session, count_actor, "POST", "/confirmaciones", confirm_body, confirm_operation)
        replay, replay_status = dispatch(db.session, count_actor, "POST", "/confirmaciones", confirm_body, confirm_operation)
        assert status == 201 and replay_status == 201 and replay == confirmed


def _enable_piece_scope(actor_id):
    warehouse = ScmAlmacen.query.filter_by(codigo="WH-MESA-COUNT").one()
    if not ScmAlmacenTrabajador.query.filter_by(almacen_id=warehouse.id, trabajador_id=actor_id).first():
        db.session.add(ScmAlmacenTrabajador(
            almacen_id=warehouse.id, trabajador_id=actor_id,
            clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor_id,
        ))
        db.session.commit()


def _prepare_reweigh_session(actor_id, *, old_net="10.000"):
    unit = ScmUnidadFisicaKg.query.filter_by(codigo="CENTRAL-TAPA-VERDE").one()
    existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=unit.id).one()
    balance = db.session.get(ScmSaldoInventarioKg, existence.saldo_id)
    unit.kg_verificados = existence.cantidad_fisica_kg = existence.peso_neto_snapshot_kg = balance.cantidad_fisica_kg = old_net
    db.session.commit()
    opened, status = call(actor_id, "POST", "/sesiones", {
        "nombre": "Repesaje Tapa", "piezas": ["Tapa"], "zona": ZONE,
        "clave": f"repesaje-session-{uuid.uuid4()}",
    })
    assert status == 201
    return opened["id"], unit


def _record_reweigh(actor_id, session_id, *, net, key=None):
    key = key or str(uuid.uuid4())
    candidate = call(actor_id, "POST", "/repesaje-candidato", {
        "codigo": "CENTRAL-TAPA-VERDE", "sesion_id": session_id, "zona": ZONE,
    })
    assert candidate["codigo"] == "CENTRAL-TAPA-VERDE"
    bruto = (Decimal(net) + Decimal("1.000")).quantize(Decimal("0.001"))
    return call(actor_id, "POST", "/repesajes", {
        "sesion_id": session_id, "codigo": "CENTRAL-TAPA-VERDE", "zona": ZONE,
        "bruto": str(bruto), "tara": "1.000", "clave": key,
        "captura": {"token": f"capture-{key}", "codigo": "CENTRAL-TAPA-VERDE", "kg": str(bruto), "base": "NT"},
    }, uuid.UUID(key))


@pytest.mark.parametrize(("old_net", "new_net", "delta"), [
    ("10.000", "8.000", "-2.000"),
    ("8.000", "10.000", "2.000"),
    ("8.000", "8.000", "0.000"),
])
def test_reweigh_delta_is_approved_once_without_overwriting_production(app, review_actors, monkeypatch, old_net, new_net, delta):
    requester, approver = review_actors
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    with app.app_context():
        _enable_piece_scope(requester)
        session_id, unit = _prepare_reweigh_session(requester, old_net=old_net)
        response, status = _record_reweigh(requester, session_id, net=new_net)
        assert status == 201
        assert response["diferencia"] == delta
        assert ScmMesaInventarioRepesaje.query.count() == 1
        # The observation is not stock yet.
        assert str(unit.kg_verificados) == old_net
        call(requester, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": "CENTRAL-TAPA-AZUL", "zona": ZONE})
        closed, status = call(requester, "POST", f"/sesiones/{session_id}/cerrar", {
            "cobertura": True, "marcar_no_habidas": False, "no_habidas": [], "solicitar_revision": True,
        })
        assert status == 200 and closed["solicitud_revision"]
        detail = vista_revision_sesion(db.session, requester, session_id)
        row = next(item for item in detail["mangas"] if item["codigo"] == "CENTRAL-TAPA-VERDE")
        assert row["neto_anterior_kg"] == old_net
        assert row["neto_repesado_kg"] == new_net
        assert row["diferencia_repesaje_kg"] == delta
        approve, status = call(approver, "POST", f"/revision/sesiones/{session_id}/aprobar", {
            "version_revision": detail["version_revision"],
            "codigos": [] if delta == "0.000" else ["CENTRAL-TAPA-VERDE"],
            "cobertura": True, "movimientos_revisados": True, "busqueda": True,
        })
        assert status == 201
        existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=unit.id).one()
        assert str(existence.cantidad_fisica_kg) == new_net if delta != "0.000" else str(existence.cantidad_fisica_kg) == old_net
        rep = ScmMesaInventarioRepesaje.query.one()
        assert rep.estado == "APROBADO" and rep.aprobada_por_id == approver and rep.aprobada_at is not None
        if delta == "0.000":
            assert approve["movimientos"] == []
        next_session, status = call(requester, "POST", "/sesiones", {
            "nombre": "Repesaje posterior", "piezas": ["Tapa"], "zona": ZONE,
            "clave": f"repesaje-next-{uuid.uuid4()}",
        })
        assert status == 201
        next_candidate = call(requester, "POST", "/repesaje-candidato", {
            "codigo": "CENTRAL-TAPA-VERDE", "sesion_id": next_session["id"], "zona": ZONE,
        })
        assert next_candidate["neto"] == new_net


def test_review_preserves_found_and_missing_when_approving_a_reweigh_and_a_loss(app, review_actors, monkeypatch):
    requester, approver = review_actors
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    with app.app_context():
        _enable_piece_scope(requester)
        session_id, reweighed = _prepare_reweigh_session(requester)
        _record_reweigh(requester, session_id, net="11.000")
        missing = "CENTRAL-TAPA-AZUL"
        call(requester, "POST", f"/sesiones/{session_id}/cerrar", {
            "marcar_no_habidas": True, "no_habidas": [missing], "cobertura": True,
        })
        _coverage_closes(requester, ["Tapa"], [OTHER_ZONE, "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P"], prefix="mixed-weigh")
        detail = vista_revision_sesion(db.session, approver, session_id)
        call(approver, "POST", f"/revision/sesiones/{session_id}/aprobar", {
            "version_revision": detail["version_revision"], "codigos": [missing, reweighed.codigo],
        })
        receipt = vista_revision_sesion(db.session, approver, session_id)
        assert receipt["sesion"]["encontradas"] == 1
        assert receipt["sesion"]["no_habidas"] == 1
        explanations = {row["codigo"]: row["motivo_bloqueo"] for row in receipt["mangas"]}
        assert "repesaje" in explanations[reweighed.codigo]
        assert "faltante" in explanations[missing]


def test_reweigh_duplicate_and_stale_are_blocked(app, review_actors, monkeypatch):
    requester, approver = review_actors
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    with app.app_context():
        _enable_piece_scope(requester)
        session_id, unit = _prepare_reweigh_session(requester, old_net="10.000")
        key = str(uuid.uuid4())
        first, status = _record_reweigh(requester, session_id, net="8.000", key=key)
        assert status == 201
        with pytest.raises(ScmServiceError) as duplicate:
            _record_reweigh(requester, session_id, net="8.500", key=str(uuid.uuid4()))
        assert duplicate.value.code == "REPESAJE_DUPLICATE"
        existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=unit.id).one()
        existence.cantidad_fisica_kg = "9.000"
        db.session.commit()
        call(requester, "POST", f"/sesiones/{session_id}/lecturas", {"codigo": "CENTRAL-TAPA-AZUL", "zona": ZONE})
        call(requester, "POST", f"/sesiones/{session_id}/cerrar", {
            "cobertura": True, "marcar_no_habidas": False, "no_habidas": [], "solicitar_revision": True,
        })
        detail = vista_revision_sesion(db.session, requester, session_id)
        row = next(item for item in detail["mangas"] if item["codigo"] == "CENTRAL-TAPA-VERDE")
        assert row["bloquea_sesion"] is True and row["aprobable"] is False
        with pytest.raises(ScmServiceError) as stale:
            call(approver, "POST", f"/revision/sesiones/{session_id}/aprobar", {
                "version_revision": detail["version_revision"], "codigos": ["CENTRAL-TAPA-VERDE"],
            })
        assert stale.value.code in {"REVIEW_BLOCKED", "REVISION_STALE"}


def test_reweigh_label_date_uses_capture_in_lima_and_keeps_turno_absent(app, review_actors):
    requester, _approver = review_actors
    with app.app_context():
        _enable_piece_scope(requester)
        session_id, _unit = _prepare_reweigh_session(requester, old_net="10.000")
        response, status = _record_reweigh(requester, session_id, net="8.000")
        assert status == 201
        rep = ScmMesaInventarioRepesaje.query.one()
        rep.captura_at = datetime(2026, 11, 27, 4, 30, tzinfo=timezone.utc)  # 23:30 in Lima on Nov 26
        db.session.commit()
        label = repesaje_etiqueta(db.session, requester, response["repesaje_id"])
        assert label["fecha"] == "2026-11-26"
        assert label["turno"] is None
