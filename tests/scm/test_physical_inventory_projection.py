from app.services.scm_inventario_inicial_service import _merge_inventory_items
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from app import db
from app.models.scm_articulos import ScmArticulo
from app.models.scm_mesa_inventory import (
    ScmMesaInventarioCampana,
    ScmMesaInventarioLectura,
    ScmMesaInventarioManga,
    ScmMesaInventarioNoHabida,
    ScmMesaInventarioRepesaje,
    ScmMesaInventarioSesion,
)
from app.models.scm_inventario_inicial import ScmInventarioInicialManga
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_kg import (
    ScmExistenciaMangaKg,
    ScmMovimientoInventarioKg,
    ScmSaldoInventarioKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_auditoria import ScmOperacion
from app.models.scm_inventory_operations import ScmAlmacen, ScmAlmacenTrabajador
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_ot import ScmManga
from app.models.trabajador import Trabajador, RolOperativo
from app.services.scm_inventario_inicial_service import list_physical_inventory


@pytest.fixture
def physical_actor(app, scm_config):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = actor.roles[0]
        for code, name in (("INVENTARIO_VER", "Ver inventario"), ("INVENTARIO_CONTROL_TRANSVERSAL", "Control transversal")):
            capability = ScmCapacidad.query.filter_by(codigo=code).first()
            if capability is None:
                capability = ScmCapacidad(codigo=code, nombre=name)
                db.session.add(capability)
            if capability not in role.capacidades:
                role.capacidades.append(capability)
        db.session.commit()
        return actor.id


def _physical_manga(actor_id, code, *, state="DISPONIBLE", zone="Z-ALMACEN-PIEZAS", kg="10.000"):
    article = ScmArticulo(
        codigo=f"PC-{code}", nombre=f"Pieza {code}", clase="PIEZA_COLOR",
        unidad_base="UN", unidad_inventario="KG",
    )
    db.session.add(article)
    db.session.flush()
    location = ScmUbicacionInventario.query.filter_by(codigo="PRODUCCION_KG").first()
    if location is None:
        warehouse = ScmAlmacen(codigo="WH-PHYSICAL-TEST", nombre="Physical test", tipo="PIEZAS_WIP")
        db.session.add(warehouse)
        db.session.flush()
        location = ScmUbicacionInventario(
            codigo="PRODUCCION_KG", nombre="Saldo KG", tipo="PUNTO_PRODUCCION",
            permite_saldo_libre=True, clases_articulo_json=["PIEZA_COLOR"], almacen_id=warehouse.id,
        )
        db.session.add(location)
        db.session.flush()
    saldo = ScmSaldoInventarioKg(
        articulo_scm_id=article.id, ubicacion_id=location.id,
        cantidad_fisica_kg=kg,
    )
    db.session.add(saldo)
    db.session.flush()
    operation = ScmOperacion(
        operation_id=uuid4(), endpoint="test-physical-inventory", actor_id=actor_id,
        request_sha256=(code + "-request").ljust(64, "0")[:64], estado_http=201, response_json={},
    )
    db.session.add(operation)
    db.session.flush()
    movement = ScmMovimientoInventarioKg(
        id=uuid4(), saldo_id=saldo.id, tipo="INGRESO_PRODUCCION",
        cantidad_delta_kg=kg, saldo_fisico_resultante_kg=kg, motivo="fixture",
        referencia_id=code, actor_id=actor_id, operation_id=operation.operation_id,
        projection_sha256=(code + "-projection").ljust(64, "0")[:64],
        peso_neto_snapshot_kg=kg, pesada_at_snapshot=operation.created_at,
    )
    db.session.add(movement)
    db.session.flush()
    intake_operation = ScmOperacion(
        operation_id=uuid4(), endpoint="test-physical-intake", actor_id=actor_id,
        request_sha256=(code + "-intake").ljust(64, "0")[:64], estado_http=201, response_json={},
    )
    db.session.add(intake_operation)
    db.session.flush()
    unit = ScmUnidadFisicaKg(
        public_id=uuid4(), codigo=code, articulo_scm_id=article.id,
        estado="ACTIVA", estado_logistico="RECIBIDA_ALMACEN",
        estado_calidad="SIN_CONTROL", kg_verificados=kg,
        saldo_id=saldo.id, ubicacion_id=location.id,
    )
    db.session.add(unit)
    db.session.flush()
    existence = ScmExistenciaMangaKg(
        id=uuid4(), unidad_fisica_kg_id=unit.id, articulo_scm_id=article.id,
        saldo_id=saldo.id, ubicacion_id=location.id, movimiento_ingreso_id=movement.id,
        operation_id=intake_operation.operation_id, resuelta_por="FIXTURE",
        estado_logistico="RECIBIDA_ALMACEN", estado_calidad="SIN_CONTROL",
        cantidad_fisica_kg=kg, peso_neto_snapshot_kg=kg,
        pesada_at_snapshot=operation.created_at, recibida_por_id=actor_id,
    )
    db.session.add(existence)
    db.session.flush()
    unit.recepcion_vigente_id = existence.id
    row = ScmMesaInventarioManga(
        codigo=code, unidad_fisica_id=unit.id, articulo_id=article.id,
        zona_hallazgo=zone, estado=state, neto_kg=kg,
    )
    db.session.add(row)
    db.session.flush()
    return row, unit


def _session(actor_id, suffix):
    campaign = ScmMesaInventarioCampana(codigo=f"C-{suffix}", creado_por_id=actor_id)
    db.session.add(campaign)
    db.session.flush()
    session = ScmMesaInventarioSesion(
        campana_id=campaign.id, zona_id="Z-ALMACEN-PIEZAS",
        estado="CERRADA", clave=f"S-{suffix}", creado_por_id=actor_id,
    )
    db.session.add(session)
    db.session.flush()
    return session


def _attach_real_preload(row, unit, actor_id, *, zone, observed_day="2026-12-01"):
    """Attach a minimal real production manga and initial-inventory row.

    The projection must exercise the same FK graph as production preload data;
    a plain dictionary would only test the merge helper and could miss the
    canonical existence join used by ``list_physical_inventory``.
    """
    index = ScmManga.query.count() + 1
    article = db.session.get(ScmArticulo, unit.articulo_scm_id)
    manga = ScmManga(
        public_id=uuid4(), codigo=row.codigo, ot_id=9000 + index,
        plan_linea_id=9000 + index, lote_articulo_id=9000 + index,
        secuencia_ot=index, estado="RECIBIDA", cantidad_planificada_un=10,
        cantidad_asignada_un=10, cantidad_confirmada_un=10,
        cantidad_contenida_un=10, maquinista_previsto_id=actor_id,
        articulo_codigo_snapshot=article.codigo,
        articulo_nombre_snapshot=article.nombre,
        regla_revision_id_snapshot=9000 + index,
        regla_hash_snapshot="a" * 64,
        tipo_contenedor_codigo_snapshot="MANGA",
        tipo_contenedor_nombre_snapshot="Manga", peso_unitario_snapshot_g=10,
        tara_nominal_g_snapshot=100, tolerancia_tara_g_snapshot=5,
        peso_bruto_max_kg_snapshot=20, created_by_id=actor_id,
    )
    db.session.add(manga)
    db.session.flush()
    existence = ScmExistenciaMangaKg.query.filter_by(unidad_fisica_kg_id=unit.id).one()
    existence.manga_id = manga.id
    db.session.add(ScmInventarioInicialManga(
        manga_id=manga.id,
        zona_codigo=zone,
        fuente_tipo="PRECARGA_HISTORICA",
        fuente_referencia="REC-2026-12-01",
        evidencia_json={
            "zona_informada_el": observed_day,
            "neto_kg": str(row.neto_kg),
            "pieza": article.nombre,
            "color": "PRUEBA",
        },
    ))
    db.session.flush()
    return manga


def test_physical_projection_unifies_historical_and_regular_manga_once():
    historical = [{
        "manga": "OF-1-M001",
        "pieza": "Tapa",
        "color": "Azul",
        "neto_kg": "10.000",
        "disponible_kg": "10.000",
        "zona_codigo": "Z-ALMACEN-PIEZAS",
    }]
    regular = [{
        "manga": "OF-1-M001",
        "pieza": "Tapa",
        "color": "Azul",
        "neto_kg": "8.500",
        "disponible_kg": "8.500",
        "zona_codigo": "Z-ALMACEN-ARMADO-3P",
        "estado": "DISPONIBLE",
        "origen": "INVENTARIO_C66",
    }, {
        "manga": "OF-2-M001",
        "pieza": "Cuerpo",
        "color": "Rojo",
        "neto_kg": "4.000",
        "disponible_kg": "0.000",
        "estado": "NO_HABIDA",
        "origen": "INVENTARIO_C66",
    }]

    result = _merge_inventory_items(historical, regular)

    assert [row["manga"] for row in result] == ["OF-1-M001", "OF-2-M001"]
    assert result[0]["neto_kg"] == "8.500"
    assert result[0]["zona_codigo"] == "Z-ALMACEN-ARMADO-3P"
    assert result[0]["origen"] == "PRECARGA_HISTORICA+INVENTARIO_C66"
    assert result[1]["disponible_kg"] == "0.000"


def test_physical_projection_keeps_historical_only_manga_with_provenance():
    result = _merge_inventory_items([{
        "manga": "LEGACY-1",
        "neto_kg": "6.100",
        "disponible_kg": "6.100",
    }], [])

    assert result == [{
        "manga": "LEGACY-1",
        "neto_kg": "6.100",
        "disponible_kg": "6.100",
        "origen": "PRECARGA_HISTORICA",
        "estado": "DISPONIBLE",
    }]


def test_physical_projection_preserves_station_origin_and_pending_reweigh():
    result = _merge_inventory_items([], [{
        "manga": "INV-MESA-001",
        "neto_kg": "7.250",
        "neto_kardex_kg": "7.000",
        "neto_observado_kg": "7.250",
        "estado": "PESADA_PENDIENTE_CONFIRMACION",
        "estado_repesaje": "PENDIENTE",
        "disponible_kg": "7.000",
        "origen": "ESTACION_PESAJE",
        "zona_codigo": "Z-ALMACEN-PIEZAS",
    }])

    assert result[0]["origen"] == "ESTACION_PESAJE"
    assert result[0]["estado_repesaje"] == "PENDIENTE"
    assert result[0]["neto_observado_kg"] == "7.250"
    assert result[0]["disponible_kg"] == "7.000"


def test_physical_inventory_requires_observation_and_zeroes_withdrawn_unit(app, physical_actor):
    with app.app_context():
        found, _ = _physical_manga(physical_actor, "C66-FOUND")
        withdrawn, withdrawn_unit = _physical_manga(physical_actor, "C66-RETIRED")
        withdrawn_unit.estado_logistico = "RETIRADA_ARMADO"
        session = _session(physical_actor, "OBS")
        db.session.add(ScmMesaInventarioLectura(
            sesion_id=session.id, manga_id=found.id, zona_lectura="Z-ALMACEN-PIEZAS",
            actor_id=physical_actor,
        ))
        db.session.add(ScmMesaInventarioLectura(
            sesion_id=session.id, manga_id=withdrawn.id, zona_lectura="Z-ALMACEN-PIEZAS",
            actor_id=physical_actor,
        ))
        _physical_manga(physical_actor, "MATERIALIZED-WITHOUT-EVIDENCE", zone=None)
        db.session.commit()

        payload = list_physical_inventory(db.session, actor_id=physical_actor)
        by_code = {item["manga"]: item for item in payload["items"]}

        assert "C66-FOUND" in by_code
        assert by_code["C66-FOUND"]["disponible_kg"] == "10.000"
        assert by_code["C66-RETIRED"]["disponible_kg"] == "0.000"
        assert "MATERIALIZED-WITHOUT-EVIDENCE" not in by_code


def test_physical_inventory_pending_no_habida_keeps_canonical_stock_until_approval(app, physical_actor):
    with app.app_context():
        row, _ = _physical_manga(physical_actor, "C66-MISSING")
        session = _session(physical_actor, "MISSING")
        db.session.add(ScmMesaInventarioNoHabida(
            sesion_id=session.id, manga_id=row.id, actor_id=physical_actor,
        ))
        db.session.commit()

        payload = list_physical_inventory(db.session, actor_id=physical_actor)
        item = next(value for value in payload["items"] if value["manga"] == "C66-MISSING")
        assert item["estado"] == "NO_HABIDA_PENDIENTE"
        assert item["disponible_kg"] == "10.000"


def test_physical_inventory_repesaje_after_c66_changes_observation_room_only(app, physical_actor):
    with app.app_context():
        row, _ = _physical_manga(physical_actor, "C66-REWEIGH")
        session = _session(physical_actor, "REWEIGH")
        first_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.session.add(ScmMesaInventarioLectura(
            sesion_id=session.id, manga_id=row.id, zona_lectura="Z-ALMACEN-PIEZAS",
            actor_id=physical_actor, created_at=first_at,
        ))
        db.session.add(ScmMesaInventarioRepesaje(
            sesion_id=session.id, manga_id=row.id, zona_hallazgo="Z-ALMACEN-ARMADO-3P",
            bruto_kg=Decimal("8.000"), tara_kg=Decimal("0.100"), neto_kg=Decimal("7.900"),
            neto_anterior_kg=Decimal("10.000"), lectura_id="R-1", station_id="MESA-2",
            clave="REP-1", actor_id=physical_actor, created_at=first_at + timedelta(minutes=5),
            estado="PENDIENTE",
        ))
        db.session.commit()

        payload = list_physical_inventory(db.session, actor_id=physical_actor)
        item = next(value for value in payload["items"] if value["manga"] == "C66-REWEIGH")
        assert item["zona_codigo"] == "Z-ALMACEN-ARMADO-3P"
        assert item["estado_repesaje"] == "PENDIENTE"
        assert item["neto_observado_kg"] == "7.900"
        assert item["disponible_kg"] == "10.000"


def test_physical_inventory_scope_rejects_unit_without_location_or_foreign_location(app, physical_actor):
    from app.models.scm_inventory_operations import ScmAlmacenTrabajador

    with app.app_context():
        actor = db.session.get(Trabajador, physical_actor)
        viewer = RolOperativo(codigo="FISICO_SOLO_PIEZAS", nombre="Piezas de mi almacén")
        viewer.capacidades.append(ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").one())
        actor.roles = [viewer]
        _, own = _physical_manga(actor.id, "EN-ALCANCE")
        _, foreign = _physical_manga(actor.id, "OTRO-ALMACEN")
        _, unknown = _physical_manga(actor.id, "SIN-UBICACION")
        own_warehouse = db.session.get(ScmUbicacionInventario, own.ubicacion_id).almacen_id
        other = ScmAlmacen(codigo="WH-FUERA", nombre="Otro almacén", tipo="PIEZAS_WIP")
        db.session.add(other)
        db.session.flush()
        other_location = ScmUbicacionInventario(codigo="U-FUERA", nombre="Ubicación ajena", almacen_id=other.id)
        db.session.add(other_location)
        db.session.flush()
        foreign.ubicacion_id = other_location.id
        foreign.almacen_responsable_id = own_warehouse
        unknown.ubicacion_id = None
        unknown.almacen_responsable_id = None
        db.session.add(ScmAlmacenTrabajador(almacen_id=own_warehouse, trabajador_id=actor.id,
                                           clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor.id))
        db.session.commit()
        rows = list_physical_inventory(db.session, actor_id=actor.id)["items"]
        assert [item["manga"] for item in rows] == ["EN-ALCANCE"]


def test_physical_inventory_later_finding_supersedes_no_habida(app, physical_actor):
    with app.app_context():
        row, _ = _physical_manga(physical_actor, "C66-FOUND-LATER")
        session = _session(physical_actor, "LATER")
        missing_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.session.add(ScmMesaInventarioNoHabida(
            sesion_id=session.id, manga_id=row.id, actor_id=physical_actor,
            created_at=missing_at,
        ))
        db.session.add(ScmMesaInventarioLectura(
            sesion_id=session.id, manga_id=row.id, zona_lectura="Z-ALMACEN-ARMADO-3P",
            actor_id=physical_actor, created_at=missing_at + timedelta(minutes=5),
        ))
        db.session.commit()

        item = next(value for value in list_physical_inventory(db.session, actor_id=physical_actor)["items"] if value["manga"] == "C66-FOUND-LATER")
        assert item["estado"] == "DISPONIBLE"
        assert item["zona_codigo"] == "Z-ALMACEN-ARMADO-3P"


def test_merge_keeps_precarga_zone_when_regular_scan_is_older():
    result = _merge_inventory_items([{
        "manga": "M-CRONO",
        "zona_codigo": "Z-ALMACEN-PIEZAS",
        "zona": "Almacén general",
        "fecha_observacion": "2026-12-01T15:00:00+00:00",
        "disponible_kg": "5.000",
    }], [{
        "manga": "M-CRONO",
        "zona_codigo": "Z-ALMACEN-ARMADO-3P",
        "zona": "Armado",
        "fecha_observacion": "2026-11-30T15:00:00+00:00",
        "disponible_kg": "5.000",
        "origen": "INVENTARIO_C66",
    }])
    assert result[0]["zona_codigo"] == "Z-ALMACEN-PIEZAS"


def test_physical_inventory_approved_no_habida_zeroes_available_stock(app, physical_actor):
    with app.app_context():
        row, _ = _physical_manga(physical_actor, "C66-MISSING-APPROVED", state="BAJA_COMPROBADA")
        session = _session(physical_actor, "MISSING-APPROVED")
        db.session.add(ScmMesaInventarioNoHabida(
            sesion_id=session.id, manga_id=row.id, actor_id=physical_actor,
        ))
        db.session.commit()

        item = next(value for value in list_physical_inventory(db.session, actor_id=physical_actor)["items"]
                    if value["manga"] == "C66-MISSING-APPROVED")

        assert item["estado"] == "BAJA_COMPROBADA"
        assert item["disponible_kg"] == "0.000"


def test_physical_inventory_annulled_reweigh_does_not_replace_valid_previous(app, physical_actor):
    with app.app_context():
        row, _ = _physical_manga(physical_actor, "C66-REWEIGH-ANNULLED")
        session = _session(physical_actor, "REWEIGH-ANNULLED")
        first_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.session.add(ScmMesaInventarioRepesaje(
            sesion_id=session.id, manga_id=row.id, zona_hallazgo="Z-ALMACEN-PIEZAS",
            bruto_kg=Decimal("8.000"), tara_kg=Decimal("0.100"), neto_kg=Decimal("7.900"),
            neto_anterior_kg=Decimal("10.000"), lectura_id="R-VALID", station_id="MESA-2",
            clave="REP-VALID", actor_id=physical_actor, created_at=first_at,
            estado="APROBADO",
        ))
        db.session.add(ScmMesaInventarioRepesaje(
            sesion_id=session.id, manga_id=row.id, zona_hallazgo="Z-ALMACEN-ARMADO-3P",
            bruto_kg=Decimal("6.000"), tara_kg=Decimal("0.100"), neto_kg=Decimal("5.900"),
            neto_anterior_kg=Decimal("7.900"), lectura_id="R-ANULADO", station_id="MESA-2",
            clave="REP-ANULADO", actor_id=physical_actor, created_at=first_at + timedelta(minutes=5),
            estado="ANULADO",
        ))
        db.session.commit()

        item = next(value for value in list_physical_inventory(db.session, actor_id=physical_actor)["items"]
                    if value["manga"] == "C66-REWEIGH-ANNULLED")

        assert item["zona_codigo"] == "Z-ALMACEN-PIEZAS"
        assert item["neto_observado_kg"] == "7.900"
        assert item["estado_repesaje"] == "APROBADO"


def test_physical_inventory_real_preload_and_older_scan_are_one_row(app, physical_actor):
    with app.app_context():
        row, unit = _physical_manga(physical_actor, "C66-PRELOAD-OVERLAP")
        _attach_real_preload(
            row, unit, physical_actor, zone="Z-ALMACEN-PIEZAS", observed_day="2026-12-01"
        )
        session = _session(physical_actor, "PRELOAD-OVERLAP")
        db.session.add(ScmMesaInventarioLectura(
            sesion_id=session.id, manga_id=row.id,
            zona_lectura="Z-ALMACEN-ARMADO-3P", actor_id=physical_actor,
            created_at=datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc),
        ))
        db.session.commit()

        items = [value for value in list_physical_inventory(db.session, actor_id=physical_actor)["items"]
                 if value["manga"] == "C66-PRELOAD-OVERLAP"]

        assert len(items) == 1
        assert items[0]["zona_codigo"] == "Z-ALMACEN-PIEZAS"
        assert items[0]["origen"] == "PRECARGA_HISTORICA+INVENTARIO_C66"
