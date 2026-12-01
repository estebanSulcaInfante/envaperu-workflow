"""Read-only batch validation for direct KG output scans."""
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import event

from app import db
from app.models.scm_auditoria import ScmOperacion
from app.models.scm_inventory_kg import (
    ScmMovimientoInventarioKg,
    ScmReservaUnidadKg,
    ScmRetiroArmadoKg,
)
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_inventory_kg import ScmExistenciaMangaKg
from app.models.scm_ot import ScmEtiquetaManga
from app.services.scm_kg_custody_service import (
    list_kg_retiros,
    resolve_kg_outgoing,
    validate_kg_outgoing_batch,
    withdraw_kg_batch,
)
from app.services.scm_service_support import ScmServiceError
from test_scm_kg_batch import _batch_ready


def _codes(units, *, total=88):
    return [units[index % len(units)].codigo for index in range(total)]


def test_validation_batch_keeps_order_matches_get_and_does_not_mutate(app):
    with app.app_context():
        actor, units = _batch_ready(app)
        before = {
            "versions": [unit.version for unit in units],
            "states": [unit.estado_logistico for unit in units],
            "balances": [Decimal(unit.saldo.cantidad_fisica_kg) for unit in units],
            "operations": ScmOperacion.query.count(),
            "movements": ScmMovimientoInventarioKg.query.count(),
            "reservations": ScmReservaUnidadKg.query.count(),
            "withdrawals": ScmRetiroArmadoKg.query.count(),
        }
        codes = [units[1].codigo, "NO-EXISTE-KG", units[0].codigo, units[1].codigo]

        response = validate_kg_outgoing_batch(
            db.session, actor_id=actor.id, codes=codes
        )

        assert len(response["items"]) == len(codes)
        assert response["items"][0]["unit"] == resolve_kg_outgoing(
            db.session, actor_id=actor.id, code=codes[0]
        )["unit"]
        assert response["items"][2]["unit"] == resolve_kg_outgoing(
            db.session, actor_id=actor.id, code=codes[2]
        )["unit"]
        assert response["items"][3]["unit"] == response["items"][0]["unit"]
        assert response["items"][1] == {
            "ok": False,
            "error": {
                "code": "KG_UNIT_NOT_FOUND",
                "message": "La identidad KG no existe.",
            },
        }
        assert [item["ok"] for item in response["items"]] == [True, False, True, True]
        assert [unit.version for unit in units] == before["versions"]
        assert [unit.estado_logistico for unit in units] == before["states"]
        assert [Decimal(unit.saldo.cantidad_fisica_kg) for unit in units] == before["balances"]
        assert ScmOperacion.query.count() == before["operations"]
        assert ScmMovimientoInventarioKg.query.count() == before["movements"]
        assert ScmReservaUnidadKg.query.count() == before["reservations"]
        assert ScmRetiroArmadoKg.query.count() == before["withdrawals"]


def test_outgoing_identity_uses_article_variant_color_for_mesa_existence(app):
    """Mesa inventory has no manga, but its article variant still owns color."""
    with app.app_context():
        actor, units = _batch_ready(app)
        unit = units[0]
        existence = db.session.get(ScmExistenciaMangaKg, unit.recepcion_vigente_id)
        variant = unit.articulo.pieza_color.pieza_color
        catalog_color = variant.color_produccion_rel
        assert catalog_color is not None

        # INV-MESA receipts intentionally have no production manga association.
        existence.manga_id = None
        unit.codigo = f"INV-MESA-{unit.id}"
        db.session.commit()

        expected = {
            "id": catalog_color.id,
            "nombre": catalog_color.nombre,
            "hex": catalog_color.hex_referencia,
            "base": None,
            "familia": None,
        }
        single = resolve_kg_outgoing(
            db.session, actor_id=actor.id, code=unit.codigo
        )["unit"]
        batch = validate_kg_outgoing_batch(
            db.session, actor_id=actor.id, codes=[unit.codigo]
        )["items"][0]["unit"]

        assert single["identidad"]["color"] == expected
        assert batch["identidad"]["color"] == expected
        assert batch == single


def test_validation_batch_preserves_plain_qr_and_case_aliases(app):
    import json

    with app.app_context():
        actor, units = _batch_ready(app)
        existence = db.session.get(ScmExistenciaMangaKg, units[0].recepcion_vigente_id)
        label = db.session.query(ScmEtiquetaManga).filter_by(
            manga_id=existence.manga_id, tipo="PREPESAJE"
        ).order_by(ScmEtiquetaManga.version.desc()).first()
        codes = [
            existence.manga.codigo,
            existence.manga.codigo.lower(),
            f"KG-{existence.manga.codigo}",
            json.dumps({"v": 1, "label_id": str(label.public_id)}),
        ]

        batch = validate_kg_outgoing_batch(db.session, actor_id=actor.id, codes=codes)
        singles = [
            resolve_kg_outgoing(db.session, actor_id=actor.id, code=code)["unit"]
            for code in codes
        ]

        assert [item["ok"] for item in batch["items"]] == [True] * len(codes)
        assert [item["unit"] for item in batch["items"]] == singles


def test_validation_batch_preserves_replaced_qr_error(app):
    import json
    from uuid import uuid4

    with app.app_context():
        actor, units = _batch_ready(app)
        existence = db.session.get(ScmExistenciaMangaKg, units[0].recepcion_vigente_id)
        label = db.session.query(ScmEtiquetaManga).filter_by(
            manga_id=existence.manga_id, tipo="PREPESAJE"
        ).order_by(ScmEtiquetaManga.version.desc()).first()
        replacement = ScmEtiquetaManga(
            public_id=uuid4(), manga_id=label.manga_id,
            trabajo_impresion_id=label.trabajo_impresion_id,
            tipo="PREPESAJE", version=label.version + 1,
            estado="IMPRESA", plantilla_version=label.plantilla_version,
            payload_hash="c" * 64, payload_json=dict(label.payload_json or {}),
        )
        db.session.add(replacement)
        db.session.commit()

        code = json.dumps({"v": 1, "label_id": str(label.public_id)})
        batch = validate_kg_outgoing_batch(db.session, actor_id=actor.id, codes=[code])
        assert batch["items"] == [{
            "ok": False,
            "error": {
                "code": "ETIQUETA_VERSION_CONFLICT",
                "message": "La etiqueta PREPESAJE ya no es la versión vigente.",
            },
        }]


def test_validation_batch_checks_both_picking_capabilities_once_globally(app):
    with app.app_context():
        actor, units = _batch_ready(app)
        capability = ScmCapacidad.query.filter_by(codigo="PICKING_DESPACHAR").one()
        for role in actor.roles:
            if capability in role.capacidades:
                role.capacidades.remove(capability)
        db.session.commit()

        from app.services import scm_kg_custody_service as service

        with patch.object(service, "load_actor", wraps=service.load_actor) as load:
            with pytest.raises(ScmServiceError) as error:
                validate_kg_outgoing_batch(
                    db.session,
                    actor_id=actor.id,
                    codes=_codes(units),
                )

        assert error.value.status_code == 403
        assert error.value.code == "CAPABILITY_REQUIRED"
        assert error.value.details["capabilities_all"] == [
            "PICKING_PREPARAR",
            "PICKING_DESPACHAR",
        ]
        assert load.call_count == 1


def test_validation_batch_reuses_actor_and_code_cache_for_rows(app):
    with app.app_context():
        actor, units = _batch_ready(app)
        from app.services import scm_kg_custody_service as service

        with patch.object(service, "load_actor", wraps=service.load_actor) as load:
            with patch.object(
                service,
                "_resolve_kg_outgoing_for_actor",
                wraps=service._resolve_kg_outgoing_for_actor,
            ) as resolve:
                response = validate_kg_outgoing_batch(
                    db.session,
                    actor_id=actor.id,
                    codes=[units[0].codigo, units[1].codigo, units[0].codigo, units[1].codigo],
                )

        assert all(item["ok"] for item in response["items"])
        assert load.call_count == 1
        assert resolve.call_count == 2


def test_validation_batch_prefetches_88_unique_direct_codes(app):
    with app.app_context():
        actor, _units = _batch_ready(app)
        actor_id = actor.id
        codes = [f"KG-NO-EXISTE-{index:03d}" for index in range(88)]
        selects = []

        def count_selects(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        event.listen(db.engine, "before_cursor_execute", count_selects)
        try:
            response = validate_kg_outgoing_batch(
                db.session, actor_id=actor_id, codes=codes
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", count_selects)

        assert len(response["items"]) == 88
        assert all(not item["ok"] for item in response["items"])
        # The common direct-code path performs one bulk identity lookup, not
        # one identity SELECT per unknown scan.
        assert len(selects) < 20


def test_list_kg_retiros_reuses_scope_once_and_preserves_payload(app):
    from unittest.mock import patch
    from uuid import uuid4

    with app.app_context():
        actor, units = _batch_ready(app)
        body = {
            "items": [
                {"unit_id": str(unit.id), "version": unit.version}
                for unit in units
            ],
            "motivo_operativo": "Listado UAT",
            "tenedor_fisico_id": actor.id,
        }
        withdraw_kg_batch(
            db.session,
            actor_id=actor.id,
            operation_id=uuid4(),
            data=body,
        )
        from app.services import scm_warehouse_scope_service as scope_service

        with patch.object(scope_service, "warehouse_scope", wraps=scope_service.warehouse_scope) as scope:
            listed = list_kg_retiros(db.session, actor_id=actor.id)

        assert len(listed["items"]) == 2
        assert all(len(item["items"]) == 1 for item in listed["items"])
        assert scope.call_count == 1


def test_http_validation_batch_rejects_invalid_shape_and_returns_88_rows(app, client):
    with app.app_context():
        actor, units = _batch_ready(app)
        actor_id = actor.id
        unit_ids = [str(unit.id) for unit in units]
        unit_codes = [unit.codigo for unit in units]

    invalid = client.post(
        "/api/scm/v1/unidades-kg/validar-salida-lote",
        headers={"X-Actor-Id": str(actor_id)},
        json={"codigos": []},
    )
    assert invalid.status_code == 400
    assert invalid.get_json()["error"]["code"] == "CODIGOS_REQUIRED"

    response = client.post(
        "/api/scm/v1/unidades-kg/validar-salida-lote",
        headers={"X-Actor-Id": str(actor_id)},
        json={"codigos": [unit_codes[index % len(unit_codes)] for index in range(88)]},
    )
    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    assert len(payload["items"]) == 88
    assert payload["items"][0]["unit"]["id"] == unit_ids[0]
    assert payload["items"][1]["unit"]["id"] == unit_ids[1]
    assert all(item["ok"] for item in payload["items"])
