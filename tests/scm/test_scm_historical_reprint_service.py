from uuid import UUID, uuid4

import pytest

from app import db
from app.models.estacion_pesaje import EstacionPesaje
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_inventory_kg import ScmMovimientoInventarioKg, ScmUnidadFisicaKg
from app.models.scm_ot import ScmEtiquetaManga, ScmPesajeManga
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_historical_manga_service import register_historical_mangas
from app.services.scm_historical_kg_promotion_service import (
    validate_historical_documentary_weighing,
)
from app.services.scm_postpesaje_reprint_service import (
    HISTORICAL_RENDERER_VERSION,
    claim_reprint_job,
    confirm_reprint,
    list_station_reprint_jobs,
    preview_reprint,
)
from app.services.scm_service_support import ScmServiceError
from app.services.station_auth import hash_station_token
from test_scm_historical_kg_promotion_service import _command, _prepare
from test_scm_historical_manga_service import _authorize

FIXTURE_STATION_TOKEN = "historical-print-station-test-token"


def _historical(app):
    actor, row = _prepare(app)
    _authorize(actor)
    validate_historical_documentary_weighing(
        db.session,
        actor_id=actor.id,
        operation_id=uuid4(),
        data=_command(row),
    )
    result = register_historical_mangas(
        db.session,
        actor_id=actor.id,
        operation_id=uuid4(),
        data={
            "pesajes": [{
                "pesaje_historico_id": str(row.public_id),
                "version": row.version,
            }],
            "motivo": "Reimpresion historica autorizada.",
        },
    )
    capability = ScmCapacidad(
        codigo="MANGA_ETIQUETA_POST_REIMPRIMIR",
        nombre="Reimpresion postpesaje",
        activo=True,
    )
    actor.roles[0].capacidades.append(capability)
    station = EstacionPesaje(
        station_id=str(uuid4()),
        codigo="HIST-PRINT-01",
        nombre="Historico",
        ubicacion="Administracion",
        token_hash=hash_station_token(FIXTURE_STATION_TOKEN),
    )
    db.session.add_all([capability, station])
    db.session.commit()
    app.config["POSTPESAJE_HISTORICAL_STATION_IDS"] = (station.station_id,)
    return actor, result["mangas"][0], station


def test_historical_preview_confirm_claim_requires_opt_in_and_has_documentary_payload(app, client):
    app.config["POSTPESAJE_REPRINT_ENABLED"] = True
    with app.app_context():
        actor, historical, station = _historical(app)
        web_headers = {"X-Actor-Id": str(actor.id)}
        station_headers = {
            "Authorization": f"Bearer {FIXTURE_STATION_TOKEN}",
            "X-Station-Version": "1.1.0",
            "X-Correlation-Id": str(uuid4()),
        }
        web = "/api/scm/v1/reimpresiones-postpesaje"
        queue = f"/api/integration/v1/stations/{station.station_id}/post-reprint-jobs"
        assert client.get(f"{web}/estaciones-historicas", headers=web_headers).get_json() == {
            "items": [{"station_id": station.station_id, "codigo": station.codigo, "nombre": station.nombre}]
        }
        native_models = (ScmPesajeManga, ScmEtiquetaManga, ScmUnidadFisicaKg, ScmMovimientoInventarioKg)
        before = [model.query.count() for model in native_models]
        item = {
            "manga_historica_id": historical["id"],
            "copias": 1,
        }
        preview = preview_reprint(
            db.session,
            actor_id=actor.id,
            data={"station_id": station.station_id, "items": [item]},
        )
        assert preview["renderer_version"] == HISTORICAL_RENDERER_VERSION
        assert preview["items"][0]["source_label_id"] is None
        payload = preview["items"][0]["source_payload"]
        assert payload["document_type"] == "POSTPESAJE"
        assert payload["template"]["version"] == "POSTPESAJE_TSPL_5"
        assert payload["origen"] == "PESAJE_HISTORICO_DOCUMENTAL"
        assert payload["fecha_ot"] == historical["fecha_operativa"]
        assert payload["ot_cierre"] == historical["ot_codigo"]
        assert payload["maquinista"] is None
        assert payload["cantidad_confirmada_un"] is None
        assert "aporte_desde_control_anterior_kg" not in payload
        assert "fuente_cantidad" not in payload
        assert payload["peso_neto_real_kg"] == historical["peso_neto_kg"]
        assert payload["fecha_local_pesaje"] == historical["fecha_local_pesaje"]
        assert payload["fecha_operativa"] == historical["fecha_operativa"]
        assert payload["hora_pesaje"] is None
        assert payload["station_id"] is None
        confirmed = confirm_reprint(
            db.session,
            actor_id=actor.id,
            data={
                "operation_id": str(uuid4()),
                "station_id": station.station_id,
                "motivo": "Reimpresion historica autorizada.",
                "preview_digest": preview["preview_digest"],
                "items": [item],
            },
        )
        job = confirmed["jobs"][0]
        assert job["job_kind"] == "PESAJE_HISTORICO_COPY"
        assert job["renderer_version"] == HISTORICAL_RENDERER_VERSION
        assert job["source_historical_manga_id"] == historical["id"]
        with pytest.raises(ScmServiceError) as error:
            claim_reprint_job(
                db.session,
                station_id=station.station_id,
                job_id=UUID(job["copy_job_id"]),
                attempt_id=uuid4(),
            )
        assert error.value.code == "HISTORICAL_RENDERER_OPT_IN_REQUIRED"
        assert client.get(queue, headers=station_headers).get_json()["jobs"] == []
        assert len(client.get(
            f"{queue}?supported_renderer={HISTORICAL_RENDERER_VERSION}",
            headers=station_headers,
        ).get_json()["jobs"]) == 1
        attempt = str(uuid4())
        job_url = f"{queue}/{job['copy_job_id']}"
        response = client.post(
            f"{job_url}/claim?supported_renderer={HISTORICAL_RENDERER_VERSION}",
            json={"attempt_id": attempt},
            headers=station_headers,
        )
        assert response.status_code == 200, response.get_json()
        claimed = response.get_json()
        assert claimed["job_kind"] == "PESAJE_HISTORICO_COPY"
        assert claimed["payload"]["source_historical_manga_id"] == historical["id"]
        evidence = {
            "attempt_id": attempt, "result": "NOT_EMITTED", "renderer_version": "POSTPESAJE_COPY_TSPL_1"
        }
        assert client.post(f"{job_url}/ack", json=evidence, headers=station_headers).status_code == 409
        evidence["renderer_version"] = HISTORICAL_RENDERER_VERSION
        ack = client.post(f"{job_url}/ack", json=evidence, headers=station_headers)
        assert ack.status_code == 200, ack.get_json()
        assert ack.get_json()["estado"] == "ACK_NOT_EMITTED"
        assert client.post(f"{job_url}/ack", json=evidence, headers=station_headers).get_json() == ack.get_json()
        assert [model.query.count() for model in native_models] == before


def test_legacy_station_list_excludes_historical_without_renderer_opt_in(app):
    app.config["POSTPESAJE_REPRINT_ENABLED"] = True
    with app.app_context():
        actor, historical, station = _historical(app)
        item = {"manga_historica_id": historical["id"], "copias": 1}
        app.config["POSTPESAJE_HISTORICAL_STATION_IDS"] = ()
        with pytest.raises(ScmServiceError) as error:
            preview_reprint(db.session, actor_id=actor.id, data={"station_id": station.station_id, "items": [item]})
        assert error.value.code == "HISTORICAL_STATION_NOT_ENABLED"
        app.config["POSTPESAJE_HISTORICAL_STATION_IDS"] = (station.station_id,)
        preview = preview_reprint(
            db.session,
            actor_id=actor.id,
            data={"station_id": station.station_id, "items": [item]},
        )
        confirmed = confirm_reprint(
            db.session,
            actor_id=actor.id,
            data={
                "operation_id": str(uuid4()),
                "station_id": station.station_id,
                "motivo": "Lista historica.",
                "preview_digest": preview["preview_digest"],
                "items": [item],
            },
        )
        assert list_station_reprint_jobs(
            db.session, station_id=station.station_id
        )["jobs"] == []
        assert len(list_station_reprint_jobs(
            db.session,
            station_id=station.station_id,
            supported_renderer=HISTORICAL_RENDERER_VERSION,
        )["jobs"]) == 1
        app.config["POSTPESAJE_HISTORICAL_STATION_IDS"] = ()
        assert list_station_reprint_jobs(
            db.session, station_id=station.station_id, supported_renderer=HISTORICAL_RENDERER_VERSION
        )["jobs"] == []
        app.config["POSTPESAJE_HISTORICAL_STATION_IDS"] = (station.station_id,)
        document = db.session.get(ScmPesajeHistoricoDocumental, historical["pesaje_historico_id"])
        document.version += 1
        db.session.commit()
        with pytest.raises(ScmServiceError) as stale:
            claim_reprint_job(
                db.session,
                station_id=station.station_id,
                job_id=UUID(confirmed["jobs"][0]["copy_job_id"]),
                attempt_id=uuid4(),
                supported_renderer=HISTORICAL_RENDERER_VERSION,
            )
        assert stale.value.code == "SOURCE_SNAPSHOT_STALE"
