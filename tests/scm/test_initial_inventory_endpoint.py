from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from app import db


ENDPOINT = "/api/scm/v1/inventario/kardex-piezas/inventario-inicial"


def test_initial_inventory_requires_inventory_view_capability(app, client):
    with app.app_context():
        from app.models.trabajador import Trabajador

        actor_id = Trabajador.query.filter_by(codigo="TRB-01").one().id

    response = client.get(ENDPOINT, headers={"X-Actor-Id": str(actor_id)})

    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "CAPABILITY_REQUIRED"


def test_initial_inventory_endpoint_exposes_zones_for_authorized_empty_cut(
    app, client, scm_config,
):
    with app.app_context():
        from app.models.scm_catalogos import ScmCapacidad
        from app.models.trabajador import RolOperativo, Trabajador

        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one()
        capability = ScmCapacidad.query.filter_by(codigo="INVENTARIO_VER").one()
        if role not in actor.roles:
            actor.roles.append(role)
        if capability not in role.capacidades:
            role.capacidades.append(capability)
        db.session.commit()
        actor_id = actor.id

    response = client.get(ENDPOINT, headers={"X-Actor-Id": str(actor_id)})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["items"] == []
    assert payload["pendientes"] == []
    assert {zone["codigo"] for zone in payload["zonas"]} >= {
        "Z-ALMACEN-PIEZAS",
        "Z-ALMACEN-ARMADO-3P",
        "Z-ALMACEN-LLANTAS-3P",
        "Z-ALMACEN-ARMADO-4P",
        "Z-CUARTO-BALDES-3P",
    }
    assert next(
        zone["nombre"] for zone in payload["zonas"]
        if zone["codigo"] == "Z-CUARTO-BALDES-3P"
    ) == "Cuarto de baldes – 3.er piso"


def test_initial_inventory_projection_uses_snapshot_and_current_unit_once():
    from app.services import scm_inventario_inicial_service as service

    unit_id = uuid4()
    existence_id = uuid4()
    manga = SimpleNamespace(
        codigo="M-0001",
        ot=None,
        pieza_color_sku_snapshot="PC-01",
        articulo_codigo_snapshot="ART-01",
        color_snapshot="Rojo",
    )
    row = SimpleNamespace(
        manga_id=41,
        manga=manga,
        zona_codigo="Z-CUARTO-BALDES-3P",
        evidencia_json={
            "pesaje_public_id": "pesaje-41",
            "neto_kg": "6.100",
            "fecha_pesaje": "2026-11-30T10:00:00-05:00",
            "pieza": "Pieza histórica",
            "color": "Azul",
            "of": "OF-000159",
            "ot": "OT-000022",
        },
    )
    existence = SimpleNamespace(
        id=existence_id,
        manga_id=41,
        unidad_fisica_kg_id=unit_id,
        ubicacion_id=99,
    )
    unit = SimpleNamespace(
        id=unit_id,
        existencia_manga_kg_id=existence_id,
        ubicacion_id=99,
        almacen_responsable_id=None,
        kg_verificados=Decimal("5.250"),
        kg_entregado=Decimal("7.000"),
        estado="ACTIVA",
        estado_calidad="LIBERADA",
        estado_logistico="DISPONIBLE_PRODUCCION",
    )
    pending = SimpleNamespace(
        id=1,
        pieza=SimpleNamespace(nombre="Punta de jarra 1200 ML"),
        of_codigo="OF-000159",
        zona_codigo="Z-CUARTO-BALDES-3P",
    )

    class FakeResult:
        def __init__(self, values):
            self.values = values

        def all(self):
            return self.values

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def scalars(self, _statement):
            self.calls += 1
            values = {
                1: [row],
                2: [],
                3: [existence],
                4: [unit],
                5: [pending],
            }[self.calls]
            return FakeResult(values)

        def execute(self, _statement):
            return FakeResult([(unit_id, Decimal("0.750"))])

    fake_actor = SimpleNamespace(tiene_capacidad=lambda _code: True)
    fake_session = FakeSession()
    with patch.object(service, "load_actor", return_value=fake_actor), \
            patch.object(service, "warehouse_scope", return_value={
                "configured": False,
                "transversal": True,
                "classes": {},
            }):
        payload = service.list_initial_inventory(fake_session, actor_id=7)

    assert payload["items"] == [{
        "manga": "M-0001",
        "of": "OF-000159",
        "ot": "OT-000022",
        "pieza": "Pieza histórica",
        "color": "Azul",
        "fecha_pesaje": "2026-11-30T10:00:00-05:00",
        "neto_kg": "6.100",
        "disponible_kg": "4.500",
        "custodia": "DISPONIBLE_PRODUCCION",
        "zona_codigo": "Z-CUARTO-BALDES-3P",
        "zona": "Cuarto de baldes – 3.er piso",
    }]
    assert payload["pendientes"] == [{
        "pieza": "Punta de jarra 1200 ML",
        "of": "OF-000159",
        "zona_codigo": "Z-CUARTO-BALDES-3P",
        "zona": "Cuarto de baldes – 3.er piso",
    }]


def test_initial_inventory_pending_is_transversal_only():
    from app.services.scm_inventario_inicial_service import _pending_visible

    assert _pending_visible({"transversal": True}) is True
    assert _pending_visible({
        "transversal": False,
        "configured": True,
        "classes": {10: {"PIEZA_COLOR"}},
    }) is False


def test_partial_scope_uses_current_unit_location_before_responsible_warehouse():
    from app.services.scm_inventario_inicial_service import _unit_in_scope

    moved_unit = SimpleNamespace(ubicacion_id=20, almacen_responsable_id=10)
    returned_unit = SimpleNamespace(ubicacion_id=None, almacen_responsable_id=10)

    assert _unit_in_scope(moved_unit, {30}, {10}) is False
    assert _unit_in_scope(returned_unit, {30}, {10}) is True


def test_wip_only_scope_cannot_read_piece_initial_inventory_in_same_warehouse():
    from app.services.scm_inventario_inicial_service import (
        _allowed_initial_piece_warehouses,
    )

    assert _allowed_initial_piece_warehouses({
        "classes": {10: {"SUBENSAMBLE_WIP"}},
    }) == set()
