"""Contract tests for the station-2 Mesa inventory adapter."""

import uuid
from decimal import Decimal

import pytest

from app.extensions import db
from app.models.producto import ColorBase, ColorProduccion, FamiliaColor, PiezaColor
from app.models.scm_articulos import ScmArticulo, ScmArticuloPiezaColor
from app.models.scm_inventory_kg import (
    ScmEtiquetaUnidadKg,
    ScmExistenciaMangaKg,
    ScmMovimientoInventarioKg,
    ScmSaldoInventarioKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_mesa_inventory import (
    ScmMesaInventarioManga, ScmMesaInventarioMovimiento,
    ScmMesaInventarioNoHabida, ScmMesaInventarioPesaje,
    ScmMesaInventarioRevision, ScmMesaInventarioSesion,
)
from app.models.trabajador import RolOperativo, Trabajador
from app.services.scm_mesa_inventory import dispatch, label, vista_state, vista_state_conteo, vista_state_revision, vista_state_identidad, vista_state_resumen
from app.services.scm_kg_custody_service import resolve_kg_outgoing, validate_kg_outgoing_batch
from app.services.scm_service_support import ScmServiceError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError


@pytest.fixture
def mesa_actor(app, scm_config):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        actor.roles.append(RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one())
        article = ScmArticulo(
            codigo="PC-MESA-TEST", nombre="Pieza Mesa de prueba",
            clase="PIEZA_COLOR", unidad_base="UN", unidad_inventario="KG",
        )
        db.session.add(article)
        location = ScmUbicacionInventario(
            codigo="PRODUCCION_KG", nombre="Saldo KG de producción",
            tipo="PUNTO_PRODUCCION", permite_saldo_libre=True,
            clases_articulo_json=["PIEZA_COLOR"], activo=True,
        )
        db.session.add(location)
        db.session.flush()
        db.session.add(ScmSaldoInventarioKg(articulo_scm_id=article.id, ubicacion_id=location.id))
        db.session.commit()
        return actor.id, article.id


def _call(actor_id, method, path, data=None, operation_id=None):
    return dispatch(db.session, actor_id, method, path, data or {}, operation_id or uuid.uuid4())


def _capture(code, kg):
    return {
        "token": "opaque-scale-token", "codigo": code, "kg": f"{kg:.3f}",
        "base": "NT", "captured_at": "2026-11-19T10:00:00+00:00",
        "reading_id": "edge-reading-1",
    }


def _close_full_walk(actor_id, existing=()):
    zones = (
        "Z-ALMACEN-PIEZAS", "Z-ALMACEN-ARMADO-3P",
        "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P",
        "Z-CUARTO-BALDES-3P",
    )
    covered = set()
    for session_id, zone in existing:
        _call(actor_id, "POST", f"/sesiones/{session_id}/cerrar", {"cobertura": True})
        covered.add(zone)
    for index, zone in enumerate(zones):
        if zone in covered:
            continue
        opened, _ = _call(actor_id, "POST", "/sesiones", {"zona": zone, "clave": f"walk-{index}-{uuid.uuid4().hex[:8]}"})
        _call(actor_id, "POST", f"/sesiones/{opened['id']}/cerrar", {"cobertura": True})


def _legacy_no_habida(session_id, code, actor_id):
    """Seed the pre-session-review no-habida shape used by legacy tests.

    New named closes that carry ``marcar_no_habidas`` create a review request
    automatically.  These three tests exercise the historical single-manga
    review endpoint, so their fixture deliberately inserts only the old
    no-habida row after an observation-only close.  This keeps the runtime
    compatibility rule under test without manufacturing a request row.
    """
    session_obj = db.session.get(ScmMesaInventarioSesion, uuid.UUID(str(session_id)))
    manga = db.session.query(ScmMesaInventarioManga).filter_by(codigo=code).one()
    assert session_obj is not None
    db.session.add(ScmMesaInventarioNoHabida(
        sesion_id=session_obj.id, manga_id=manga.id, actor_id=actor_id,
    ))
    db.session.commit()


def test_rooms_keep_count_ids_and_print_the_correct_floor(app, mesa_actor):
    actor_id, article_id = mesa_actor
    rooms = {
        "Z-ALMACEN-PIEZAS": "Almacén general de piezas – 1.er piso",
        "Z-ALMACEN-ARMADO-3P": "Almacén de armado – 2.º piso",
        "Z-ALMACEN-LLANTAS-3P": "Cuarto de llantas – 2.º piso",
        "Z-ALMACEN-ARMADO-4P": "Almacén del 3.er piso",
        "Z-CUARTO-BALDES-3P": "Cuarto de baldes – 3.er piso",
    }
    with app.app_context():
        for read in (vista_state, vista_state_conteo):
            assert {row["id"]: row["nombre"] for row in read(db.session, actor_id)["zonas"]} == rooms
        zone = "Z-ALMACEN-ARMADO-4P"
        old, _ = _call(actor_id, "POST", "/antiguas", {
            "articulo": article_id, "zona": zone, "clave": "historico-zona",
        })
        sticker = label(db.session, actor_id, old["codigo"])
        assert sticker["zona"] == rooms[zone]
        assert sticker["zona_id"] == zone
        assert db.session.query(ScmMesaInventarioManga).filter_by(codigo=old["codigo"]).one().zona_hallazgo == zone


def test_state_requires_view_capability(app):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        with pytest.raises(ScmServiceError) as error:
            vista_state(db.session, actor.id)
        assert error.value.code == "CAPABILITY_REQUIRED"


def test_identity_state_rejects_unknown_code_without_global_projection(app, mesa_actor):
    actor_id, _article_id = mesa_actor
    with app.app_context():
        with pytest.raises(ScmServiceError) as error:
            vista_state_identidad(db.session, actor_id, "NO-EXISTE")
        assert error.value.status_code == 404


def test_identity_state_keeps_pending_qr_bounded_before_and_after_weight(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        created, status = _call(actor_id, "POST", "/antiguas", {
            "articulo": article_id, "zona": "Z-ALMACEN-PIEZAS", "clave": "bounded-pending",
        })
        assert status == 201
        code = created["codigo"]
        before = vista_state_identidad(db.session, actor_id, code)
        qr = before["mangas"][0]["qr_value"]
        assert before["codigo_resuelto"] == code
        assert before["preetiquetas"] == []
        assert len(before["pendientes"]) == 1
        assert vista_state_identidad(db.session, actor_id, qr) == before
        assert vista_state_identidad(db.session, actor_id, code.lower()) == before
        assert vista_state_resumen(db.session, actor_id) == {"por_pesar": 1}

        _call(actor_id, "POST", "/pesajes", {
            "codigo": code, "bruto": "2.000", "tara": "0.500",
            "captura": _capture(code, 2), "clave": "bounded-pending-weight",
        })
        weighted = vista_state_identidad(db.session, actor_id, qr)
        assert weighted["pendientes"][0]["estado"] == "PESADA_PENDIENTE_CONFIRMACION"
        assert vista_state_resumen(db.session, actor_id) == {"por_pesar": 0}

        _call(actor_id, "POST", "/confirmaciones", {
            "codigo": code, "motivo": "Confirmación bounded", "clave": "bounded-pending-confirm",
        })
        confirmed = vista_state_identidad(db.session, actor_id, qr)
        assert confirmed["pendientes"] == []
        assert [item["tipo"] for item in confirmed["movimientos"]] == ["ALTA_INVENTARIO"]
        assert confirmed["preetiquetas"] == []


def test_identity_state_does_not_treat_armado_output_label_as_orphan(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        code = "INV-SALIDA-ARMADO-001"
        unit = ScmUnidadFisicaKg(
            public_id=uuid.uuid4(), codigo=code, articulo_scm_id=article_id,
            estado="ACTIVA", estado_logistico="RETIRADA_ARMADO",
            estado_calidad="SIN_CONTROL",
        )
        db.session.add(unit)
        db.session.flush()
        label_id = uuid.uuid4()
        db.session.add(ScmEtiquetaUnidadKg(
            public_id=label_id, unidad_id=unit.id, version=1, estado="IMPRESA",
            payload_json={"v": 1, "label_id": str(label_id)}, payload_hash="a" * 64,
        ))
        db.session.commit()
        result = vista_state_identidad(db.session, actor_id, code)
        assert result["preetiquetas"] == []
        opened, _ = _call(actor_id, "POST", "/sesiones", {
            "nombre": "Salida en contexto", "piezas": ["Pieza Mesa de prueba"],
            "zona": "Z-ALMACEN-PIEZAS", "clave": "salida-contexto",
        })
        with pytest.raises(ScmServiceError) as error:
            vista_state_identidad(
                db.session, actor_id, code,
                sesion_id=opened["id"], zona="Z-ALMACEN-PIEZAS", station_id="ESTACION-2",
            )
        assert error.value.status_code == 409
        assert error.value.code in {"IDENTITY_NOT_ELIGIBLE", "PIECE_OUT_OF_SCOPE"}


def test_revision_index_keeps_history_but_allows_only_one_active_token(app, mesa_actor):
    actor_id, _article_id = mesa_actor
    with app.app_context():
        db.session.add_all([
            ScmMesaInventarioRevision(codigo="REV-CYCLE-001", estado="INVALIDADA", actor_id=actor_id),
            ScmMesaInventarioRevision(codigo="REV-CYCLE-001", estado="CONSUMIDA", actor_id=actor_id),
        ])
        db.session.commit()
        db.session.add(ScmMesaInventarioRevision(codigo="REV-CYCLE-001", estado="ACTIVA", actor_id=actor_id))
        db.session.commit()
        db.session.add(ScmMesaInventarioRevision(codigo="REV-CYCLE-001", estado="ACTIVA", actor_id=actor_id))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        assert db.session.query(ScmMesaInventarioRevision).filter_by(codigo="REV-CYCLE-001").count() == 3


def test_revision_read_uses_inventory_view_without_c66_count_capability(app, mesa_actor):
    actor_id, _article_id = mesa_actor
    with app.app_context():
        actor = db.session.get(Trabajador, actor_id)
        for role in actor.roles:
            role.capacidades = [item for item in role.capacidades if item.codigo != "INVENTARIO_CONTEO_C66"]
        db.session.commit()
        assert actor.tiene_capacidad("INVENTARIO_VER")
        assert not actor.tiene_capacidad("INVENTARIO_CONTEO_C66")
        state = vista_state_revision(db.session, actor_id)
        assert state["revision"]["candidatas"] == []


def test_faltante_is_blocked_until_all_zone_sessions_are_closed(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        old, _ = _call(actor_id, "POST", "/antiguas", {"articulo": article_id, "zona": "Z-ALMACEN-PIEZAS", "clave": "old-partial"})
        code = old["codigo"]
        _call(actor_id, "POST", "/pesajes", {"codigo": code, "bruto": "5.000", "tara": "1.000", "captura": _capture(code, 5), "clave": "weight-partial"})
        _call(actor_id, "POST", "/confirmaciones", {"codigo": code, "motivo": "Confirmación", "clave": "confirm-partial"})
        for index, zone in enumerate(("Z-ALMACEN-PIEZAS", "Z-ALMACEN-ARMADO-3P", "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P")):
            opened, _ = _call(actor_id, "POST", "/sesiones", {"zona": zone, "clave": f"partial-{index}"})
            _call(actor_id, "POST", f"/sesiones/{opened['id']}/cerrar", {})
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/revision", {"codigo": code, "cobertura": True, "movimientos_revisados": True, "busqueda": True})
        assert error.value.code == "WALK_INCOMPLETE"


def test_manual_weight_is_rejected_and_confirmation_projects_canonical_ledger(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        # First valid catalog article: the canonical location exists but its
        # zero balance row has not been materialized yet.
        db.session.query(ScmSaldoInventarioKg).delete()
        db.session.commit()
        old, status = _call(actor_id, "POST", "/antiguas", {"codigo": "", "articulo": article_id, "zona": "Z-ALMACEN-PIEZAS", "clave": "old-1"})
        assert status == 201
        code = old["codigo"]
        from app.services.scm_mesa_inventory import label as mesa_label
        qr_value = mesa_label(db.session, actor_id, code)["qr_value"]
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/pesajes", {"codigo": code, "bruto": "5.000", "tara": "1.000", "clave": "manual-1"})
        assert error.value.code == "CAPTURE_REQUIRED"
        weighed, status = _call(actor_id, "POST", "/pesajes", {
            "codigo": qr_value, "bruto": "5.000", "tara": "1.000",
            "captura": _capture(qr_value, 5), "clave": "weight-1",
        })
        assert status == 201 and weighed["neto"] == "4.000"
        confirmed, status = _call(actor_id, "POST", "/confirmaciones", {
            "codigo": code, "motivo": "Hallazgo confirmado", "clave": "confirm-1",
        })
        assert status == 201
        assert db.session.query(ScmMovimientoInventarioKg).count() == 1
        balance = db.session.query(ScmSaldoInventarioKg).one()
        assert Decimal(balance.cantidad_fisica_kg) == Decimal("4.000")
        existence = db.session.query(ScmExistenciaMangaKg).one()
        assert existence.estado_logistico == "RECIBIDA_ALMACEN"
        local_movement = db.session.query(ScmMesaInventarioMovimiento).one()
        assert str(local_movement.kardex_movimiento_id) == str(confirmed["kardex_movimiento_id"])
        outgoing = resolve_kg_outgoing(db.session, actor_id=actor_id, code=code)
        assert outgoing["unit"]["codigo"].startswith("INV-MESA-")
        assert outgoing["unit"]["estado_logistico"] == "RECIBIDA_ALMACEN"
        assert outgoing["unit"]["kg_verificados"] == "4.000"
        unit = db.session.query(ScmUnidadFisicaKg).one()
        label = db.session.query(ScmEtiquetaUnidadKg).filter_by(unidad_id=unit.id).one()
        assert label.payload_json["qr_value"] == f'{{"label_id":"{label.public_id}","v":1}}'
        assert qr_value == f'{{"label_id":"{label.public_id}","v":1}}'
        opened, _ = _call(actor_id, "POST", "/sesiones", {"zona": "Z-ALMACEN-PIEZAS", "clave": "qr-session"})
        _call(actor_id, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": qr_value})
        assert db.session.query(ScmMesaInventarioManga).count() == 1
        # The capture token is used for validation only and is not persisted.
        assert "token" not in db.session.query(ScmMesaInventarioPesaje).one().__dict__


def test_direct_outgoing_projects_mesa_catalog_color_in_batch_and_get(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        suffix = uuid.uuid4().hex[:8].upper()
        base = ColorBase(nombre=f"MESA BASE {suffix}")
        family = FamiliaColor(nombre=f"MESA FAMILY {suffix}")
        color = ColorProduccion(
            color_base_rel=base,
            familia_color_rel=family,
            hex_referencia="#12AB34",
        )
        variant = PiezaColor(
            sku=f"PC-MESA-COLOR-{suffix}",
            piezas="Pieza Mesa color",
            color_produccion_rel=color,
        )
        db.session.add_all([base, family, color, variant])
        db.session.flush()
        # PiezaColor's catalog hook creates its article/link automatically;
        # attach that durable link to the Mesa test article.
        article_link = db.session.query(ScmArticuloPiezaColor).filter_by(
            pieza_color_sku=variant.sku,
        ).one()
        article_link.articulo_id = article_id
        db.session.commit()

        old, status = _call(actor_id, "POST", "/antiguas", {
            "codigo": "", "articulo": article_id,
            "zona": "Z-ALMACEN-PIEZAS", "clave": f"outgoing-color-{suffix}",
        })
        assert status == 201
        code = old["codigo"]
        qr_value = label(db.session, actor_id, code)["qr_value"]
        weighed, status = _call(actor_id, "POST", "/pesajes", {
            "codigo": qr_value, "bruto": "5.000", "tara": "1.000",
            "captura": _capture(qr_value, 5), "clave": f"outgoing-weight-{suffix}",
        })
        assert status == 201 and weighed["neto"] == "4.000"
        confirmed, status = _call(actor_id, "POST", "/confirmaciones", {
            "codigo": code, "motivo": "Color de catálogo", "clave": f"outgoing-confirm-{suffix}",
        })
        assert status == 201

        existence = db.session.query(ScmExistenciaMangaKg).one()
        unit = db.session.query(ScmUnidadFisicaKg).one()
        assert existence.resuelta_por == "MESA_INVENTARIO"
        assert existence.manga_id is None
        assert unit.codigo.startswith("INV-MESA-")

        # Exercise the cold batch path first; the GET must use the same DTO.
        db.session.expire_all()
        batch = validate_kg_outgoing_batch(
            db.session, actor_id=actor_id, codes=[unit.codigo]
        )
        single = resolve_kg_outgoing(
            db.session, actor_id=actor_id, code=unit.codigo
        )
        expected_color = {
            "id": color.id,
            "nombre": color.nombre,
            "hex": color.hex_referencia,
            "base": None,
            "familia": None,
        }
        assert batch["items"][0]["ok"] is True
        assert batch["items"][0]["unit"]["identidad"]["color"] == expected_color
        assert single["unit"]["identidad"]["color"] == expected_color
        assert batch["items"][0]["unit"] == single["unit"]


def test_backfill_mesa_labels_is_idempotent_and_skips_invalidated(app, mesa_actor):
    from app.services.scm_mesa_label_service import backfill_missing_mesa_kg_labels

    actor_id, article_id = mesa_actor
    with app.app_context():
        old, _ = _call(actor_id, "POST", "/antiguas", {
            "articulo": article_id, "zona": "Z-ALMACEN-PIEZAS", "clave": "legacy-backfill",
        })
        code = old["codigo"]
        session, _ = _call(actor_id, "POST", "/sesiones", {
            "zona": "Z-ALMACEN-PIEZAS", "clave": "legacy-backfill-session",
        })
        _call(actor_id, "POST", f"/sesiones/{session['id']}/lecturas", {"codigo": code})
        _call(actor_id, "POST", "/pesajes", {
            "codigo": code, "bruto": "5.000", "tara": "1.000",
            "captura": _capture(code, 5), "clave": "legacy-backfill-weight",
        })
        _call(actor_id, "POST", "/confirmaciones", {
            "codigo": code, "motivo": "Confirmación legado", "clave": "legacy-backfill-confirm",
        })
        unit = db.session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.codigo == code))
        label = db.session.query(ScmEtiquetaUnidadKg).filter_by(unidad_id=unit.id).one()
        db.session.delete(label)
        db.session.commit()

        created = backfill_missing_mesa_kg_labels(db.session)
        db.session.commit()
        assert len(created) == 1
        label = db.session.query(ScmEtiquetaUnidadKg).filter_by(unidad_id=unit.id).one()
        label.estado = "INVALIDADA"
        db.session.commit()

        assert backfill_missing_mesa_kg_labels(db.session) == []
        assert db.session.query(ScmEtiquetaUnidadKg).filter_by(unidad_id=unit.id).count() == 1


def test_faltante_and_reappearance_project_one_negative_and_one_new_positive(app, mesa_actor, monkeypatch):
    actor_id, article_id = mesa_actor
    with app.app_context():
        old, _ = _call(actor_id, "POST", "/antiguas", {"articulo": article_id, "zona": "Z-ALMACEN-PIEZAS", "clave": "old-2"})
        code = old["codigo"]
        initial = next(item for item in vista_state(db.session, actor_id)["mangas"] if item["codigo"] == code)
        assert initial["reaparecida"] is False
        session, _ = _call(actor_id, "POST", "/sesiones", {"zona": "Z-ALMACEN-PIEZAS", "clave": "session-2"})
        _call(actor_id, "POST", f"/sesiones/{session['id']}/lecturas", {"codigo": code})
        _call(actor_id, "POST", "/pesajes", {"codigo": code, "bruto": "5.000", "tara": "1.000", "captura": _capture(code, 5), "clave": "weight-2"})
        _call(actor_id, "POST", "/confirmaciones", {"codigo": code, "motivo": "Confirmación", "clave": "confirm-2"})
        _close_full_walk(actor_id, ((session["id"], "Z-ALMACEN-PIEZAS"),))
        zones = ("Z-ALMACEN-PIEZAS", "Z-ALMACEN-ARMADO-3P", "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P")
        for index, zone in enumerate(zones):
            named, _ = _call(actor_id, "POST", "/sesiones", {
                "nombre": "Conteo pieza de prueba",
                "piezas": ["Pieza Mesa de prueba"],
                "zona": zone,
                "clave": f"named-missing-2-{index}",
            })
            _call(actor_id, "POST", f"/sesiones/{named['id']}/cerrar", {
                "cobertura": True,
            })
            if index == len(zones) - 1:
                _legacy_no_habida(named["id"], code, actor_id)
        review, _ = _call(actor_id, "POST", "/revision", {"codigo": code, "cobertura": True, "movimientos_revisados": True, "busqueda": True})
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/faltantes", {
                "codigo": code, "token": review["token"],
                "motivo": "No localizado", "clave": "missing-gate-2",
            })
        assert error.value.code == "MOVEMENTS_DISABLED"
        assert db.session.query(ScmMesaInventarioMovimiento).filter_by(tipo="AJUSTE_FALTANTE").count() == 0
        monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
        monkeypatch.setenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", "1")
        missing_operation = uuid.uuid4()
        missing_body = {"codigo": code, "token": review["token"], "motivo": "No localizado", "clave": "missing-2"}
        missing, _ = _call(actor_id, "POST", "/faltantes", missing_body, missing_operation)
        replay, replay_status = _call(actor_id, "POST", "/faltantes", missing_body, missing_operation)
        assert replay_status == 201 and replay == missing
        assert db.session.query(ScmMovimientoInventarioKg).count() == 2
        assert Decimal(db.session.query(ScmSaldoInventarioKg).one().cantidad_fisica_kg) == Decimal("0.000")
        assert db.session.query(ScmExistenciaMangaKg).one().estado_logistico == "REVERSADA"
        assert db.session.query(ScmUnidadFisicaKg).one().estado == "HISTORICA"

        # A later scan reopens only this identity; it does not create a second
        # canonical unit or duplicate the positive adjustment.
        session, _ = _call(actor_id, "POST", "/sesiones", {"zona": "Z-ALMACEN-PIEZAS", "clave": "session-3"})
        _call(actor_id, "POST", f"/sesiones/{session['id']}/lecturas", {"codigo": code})
        reappeared = next(item for item in vista_state(db.session, actor_id)["mangas"] if item["codigo"] == code)
        assert reappeared["estado"] == "PENDIENTE_PESAJE"
        assert reappeared["reaparecida"] is True
        individual = vista_state_identidad(db.session, actor_id, code)
        assert individual["pendientes"][0]["reaparecida"] is True
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/confirmaciones", {"codigo": code, "motivo": "Sin pesaje", "clave": "confirm-unweighed"})
        assert error.value.code == "WEIGHT_REQUIRED"
        _call(actor_id, "POST", "/pesajes", {"codigo": code, "bruto": "5.000", "tara": "1.000", "captura": _capture(code, 5), "clave": "weight-3"})
        _call(actor_id, "POST", "/confirmaciones", {"codigo": code, "motivo": "Reaparición", "clave": "confirm-3"})
        assert db.session.query(ScmMovimientoInventarioKg).count() == 3
        assert db.session.query(ScmUnidadFisicaKg).count() == 1
        assert Decimal(db.session.query(ScmSaldoInventarioKg).one().cantidad_fisica_kg) == Decimal("4.000")
        assert db.session.query(ScmExistenciaMangaKg).filter_by(estado_logistico="RECIBIDA_ALMACEN").count() == 1


def test_second_review_cycle_after_hallazgo_keeps_prior_invalidated_token(app, mesa_actor):
    actor_id, article_id = mesa_actor
    zones = (
        "Z-ALMACEN-PIEZAS", "Z-ALMACEN-ARMADO-3P",
        "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P",
        "Z-CUARTO-BALDES-3P",
    )
    with app.app_context():
        old, _ = _call(actor_id, "POST", "/antiguas", {
            "articulo": article_id, "zona": zones[0], "clave": "cycle-old",
        })
        code = old["codigo"]
        _call(actor_id, "POST", "/pesajes", {
            "codigo": code, "bruto": "5.000", "tara": "1.000",
            "captura": _capture(code, 5), "clave": "cycle-weight",
        })
        _call(actor_id, "POST", "/confirmaciones", {
            "codigo": code, "motivo": "Cycle", "clave": "cycle-confirm",
        })

        def mark_missing(prefix):
            for index, zone in enumerate(zones):
                opened, _ = _call(actor_id, "POST", "/sesiones", {
                    "nombre": "Conteo ciclo", "piezas": ["Pieza Mesa de prueba"],
                    "zona": zone, "clave": f"{prefix}-{index}",
                })
                _call(actor_id, "POST", f"/sesiones/{opened['id']}/cerrar", {
                    "cobertura": True,
                })
                if index == len(zones) - 1:
                    _legacy_no_habida(opened["id"], code, actor_id)

        mark_missing("cycle-one")
        first, _ = _call(actor_id, "POST", "/revision", {
            "codigo": code, "cobertura": True,
            "movimientos_revisados": True, "busqueda": True,
        })

        # A later physical observation invalidates the first token; this is
        # the historical row that previously collided on the old constraint.
        later, _ = _call(actor_id, "POST", "/sesiones", {
            "zona": zones[0], "clave": "cycle-hallazgo",
        })
        _call(actor_id, "POST", f"/sesiones/{later['id']}/lecturas", {"codigo": code})
        _call(actor_id, "POST", f"/sesiones/{later['id']}/cerrar", {"cobertura": True})

        mark_missing("cycle-two")
        operation_id = uuid.uuid4()
        second, status = _call(actor_id, "POST", "/revision", {
            "codigo": code, "cobertura": True,
            "movimientos_revisados": True, "busqueda": True,
        }, operation_id)
        replay, replay_status = _call(actor_id, "POST", "/revision", {
            "codigo": code, "cobertura": True,
            "movimientos_revisados": True, "busqueda": True,
        }, operation_id)
        assert status == 201 and replay_status == 201 and replay == second
        assert first["token"] != second["token"]
        assert db.session.query(ScmMesaInventarioRevision).filter_by(codigo=code).count() == 2
        assert db.session.query(ScmMesaInventarioRevision).filter_by(codigo=code, estado="INVALIDADA").count() == 1
        assert db.session.query(ScmMesaInventarioRevision).filter_by(codigo=code, estado="ACTIVA").count() == 1


def test_custody_scan_is_observation_only_and_cannot_be_weighed_or_confirmed(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        unit = ScmUnidadFisicaKg(
            public_id=uuid.uuid4(), codigo="INV-ARMADO-OBS-001",
            articulo_scm_id=article_id, estado="ACTIVA",
            estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL",
        )
        db.session.add(unit)
        db.session.commit()
        opened, _ = _call(actor_id, "POST", "/sesiones", {"zona": "Z-ALMACEN-PIEZAS", "clave": "custody-scan"})
        _call(actor_id, "POST", f"/sesiones/{opened['id']}/lecturas", {"codigo": unit.codigo})
        manga = db.session.query(ScmMesaInventarioManga).one()
        assert manga.estado == "HALLAZGO"
        assert db.session.query(ScmMovimientoInventarioKg).count() == 0
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/pesajes", {
                "codigo": unit.codigo, "bruto": "2.000", "tara": "0.500",
                "captura": _capture(unit.codigo, 2), "clave": "custody-weight",
            })
        assert error.value.code == "WEIGHING_NOT_PENDING"
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/confirmaciones", {
                "codigo": unit.codigo, "motivo": "No debe ingresar", "clave": "custody-confirm",
            })
        assert error.value.code == "WEIGHT_REQUIRED"
        assert db.session.query(ScmMovimientoInventarioKg).count() == 0


def test_revision_queue_only_contains_current_no_habidas_and_discards_later_hallazgo(app, mesa_actor):
    actor_id, article_id = mesa_actor
    with app.app_context():
        old, _ = _call(actor_id, "POST", "/antiguas", {
            "articulo": article_id, "zona": "Z-ALMACEN-PIEZAS", "clave": "old-stale-1",
        })
        code = old["codigo"]
        _call(actor_id, "POST", "/pesajes", {
            "codigo": code, "bruto": "5.000", "tara": "1.000",
            "captura": _capture(code, 5), "clave": "weight-stale-1",
        })
        _call(actor_id, "POST", "/confirmaciones", {
            "codigo": code, "motivo": "Confirmación", "clave": "confirm-stale-1",
        })
        _close_full_walk(actor_id)
        zones = ("Z-ALMACEN-PIEZAS", "Z-ALMACEN-ARMADO-3P", "Z-ALMACEN-LLANTAS-3P", "Z-ALMACEN-ARMADO-4P", "Z-CUARTO-BALDES-3P")
        for index, zone in enumerate(zones):
            named, _ = _call(actor_id, "POST", "/sesiones", {
                "nombre": "Conteo para revisión", "piezas": ["Pieza Mesa de prueba"],
                "zona": zone, "clave": f"named-stale-1-{index}",
            })
            _call(actor_id, "POST", f"/sesiones/{named['id']}/cerrar", {
                "cobertura": True,
            })
            if index == len(zones) - 1:
                _legacy_no_habida(named["id"], code, actor_id)

        # A later observation makes the historical missing mark stale; it
        # must remain in history but must not be actionable.
        later, _ = _call(actor_id, "POST", "/sesiones", {
            "zona": "Z-ALMACEN-PIEZAS", "clave": "later-hallazgo-1",
        })
        _call(actor_id, "POST", f"/sesiones/{later['id']}/lecturas", {"codigo": code})
        _call(actor_id, "POST", f"/sesiones/{later['id']}/cerrar", {"cobertura": True})
        state = vista_state_revision(db.session, actor_id)
        assert state["revision"]["candidatas"] == []
        assert state["revision"]["historial"][0]["codigo"] == code
        assert state["revision"]["historial"][0]["vigente"] is False
        assert "hallada" in state["revision"]["historial"][0]["motivo_bloqueo"]
        with pytest.raises(ScmServiceError) as error:
            _call(actor_id, "POST", "/revision", {
                "codigo": code, "cobertura": True,
                "movimientos_revisados": True, "busqueda": True,
            })
        assert error.value.code == "REVIEW_STALE"
