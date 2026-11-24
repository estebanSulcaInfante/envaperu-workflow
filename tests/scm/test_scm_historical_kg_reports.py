from uuid import uuid4

from app import db
from app.services.scm_historical_weighing_service import register_historical_documentary_weighing
from app.services.scm_historical_kg_promotion_service import (
    CAPABILITY, validate_historical_documentary_weighing,
)
from app.services.scm_production_reports_service import (
    list_production_history, list_production_progress, list_production_progress_tv,
)
from test_scm_historical_weighing import _grant, _make_output_kg, _payload
from test_scm_historical_kg_promotion_service import _grant as _grant_validation
from test_scm_ot_service import _seed_aggregate_color_work


def test_documentary_final_counts_on_production_date_without_physical_stock_or_manga(app):
    with app.app_context():
        actor, _, _, _, _, line, _, created = _seed_aggregate_color_work(
            operational_date="2026-08-11"
        )
        _make_output_kg(line)
        _grant(actor)
        doc = register_historical_documentary_weighing(
            db.session, actor_id=actor.id, operation_id=uuid4(),
            data=_payload(created["trabajo_color"], line, fecha_local_pesaje="2026-08-14"),
        )["pesaje_historico"]
        filters = {
            "fecha_desde": "2026-08-11", "fecha_hasta": "2026-08-11",
            "agrupar": "DIA,OT,ARTICULO", "incluir_jerarquia": "true",
        }
        assert list_production_history(db.session, actor_id=actor.id, filters=filters)["subtotal_documental_kg"] == 0

        _grant_validation(actor, CAPABILITY, "Validar evidencia documental")
        validate_historical_documentary_weighing(
            db.session, actor_id=actor.id, operation_id=uuid4(),
            data={
                "pesaje_historico_id": doc["id"], "disposicion": "SOLO_DOCUMENTAL",
                "version_esperada": doc["version"], "motivo_validacion": "Fixture documental",
            },
        )

        report = list_production_history(db.session, actor_id=actor.id, filters=filters)
        assert report["subtotal_conocido_kg"] == report["subtotal_documental_kg"] == 23.4
        assert report["registros_documentales"] == 1
        assert report["items"][0]["DIA"] == "2026-08-11"
        assert report["items"][0]["PESO_KG"] == 23.4
        assert report["items"][0]["MANGAS"] == report["resumen"]["MANGAS"] == 0
        other = {**filters, "fecha_desde": "2026-08-14", "fecha_hasta": "2026-08-14"}
        assert list_production_history(db.session, actor_id=actor.id, filters=other)["subtotal_documental_kg"] == 0
        item = list_production_progress(db.session, actor_id=actor.id)["items"][0]
        assert item["kg_finalizados_documentales"] == item["kg_finalizados_efectivos"] == 23.4
        assert item["peso_fisico_kg"] is None
        tv = list_production_progress_tv(db.session, actor_id=actor.id)
        output = next(v for card in tv["items"] for v in card["salidas"])
        assert output["kg_finalizados_documentales"] == output["finalizados_kg"] == 23.4
        assert output["peso_fisico_kg"] is None
