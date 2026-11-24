from uuid import uuid4

import pytest

from app import db
from app.models.scm_auditoria import ScmEvento
from app.models.scm_manga_historica import ScmMangaHistorica
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_historical_kg_promotion_service import (
    validate_historical_documentary_weighing,
)
from app.services.scm_historical_weighing_service import (
    register_historical_documentary_weighing,
)
from app.services.scm_historical_manga_service import (
    get_historical_manga_by_code,
    register_historical_mangas,
)
from app.services.scm_service_support import ScmServiceError
from test_scm_historical_kg_promotion_service import _command, _grant, _prepare


def _authorize(actor):
    for code in ("PESAJE_CORRECCION_APROBAR", "OPERACION_CORREGIR"):
        _grant(actor, code, code)


def _validated(app):
    actor, row = _prepare(app)
    _authorize(actor)
    validate_historical_documentary_weighing(
        db.session,
        actor_id=actor.id,
        operation_id=uuid4(),
        data=_command(row),
    )
    db.session.expire_all()
    return actor, db.session.get(ScmPesajeHistoricoDocumental, row.id)


def _payload(row, **overrides):
    payload = {
        "pesajes": [{
            "pesaje_historico_id": str(row.public_id),
            "version": row.version,
        }],
        "motivo": "Produccion confirma entrega historica a Armado.",
    }
    payload.update(overrides)
    return payload


def test_registers_identity_with_stable_lookup_payload_and_event(app):
    with app.app_context():
        actor, row = _validated(app)

        result = register_historical_mangas(
            db.session,
            actor_id=actor.id,
            operation_id=uuid4(),
            data=_payload(row),
        )

        historical = result["mangas"][0]
        assert historical["id"]
        assert historical["codigo"]
        assert historical["estado_logistico"] == "RETIRADA_ARMADO"
        assert historical["of_codigo"]
        assert historical["ot_codigo"]
        assert historical["peso_neto_kg"] == "23.400"
        assert historical["fecha_entrega_observada"] is None
        assert historical["pesaje"]["id"] == historical["pesaje_historico_id"]
        assert get_historical_manga_by_code(
            db.session, historical["codigo"]
        ) == historical
        assert get_historical_manga_by_code(db.session, "missing-code") is None
        event = ScmEvento.query.filter_by(
            aggregate_type="SCM_MANGA_HISTORICA",
            tipo="RETIRADA_ARMADO",
        ).one()
        assert event.aggregate_id == historical["id"]
        assert event.after_json["after"]["codigo"] == historical["codigo"]


def test_exact_retry_is_replayed_without_duplicate_identity_or_event(app):
    with app.app_context():
        actor, row = _validated(app)
        operation_id = uuid4()
        payload = _payload(row)
        first = register_historical_mangas(
            db.session,
            actor_id=actor.id,
            operation_id=operation_id,
            data=payload,
        )
        replay = register_historical_mangas(
            db.session,
            actor_id=actor.id,
            operation_id=operation_id,
            data=payload,
        )
        assert replay == first
        assert ScmMangaHistorica.query.count() == 1
        assert ScmEvento.query.filter_by(tipo="RETIRADA_ARMADO").count() == 1


def test_rejects_stale_version_without_creating_identity(app):
    with app.app_context():
        actor, row = _validated(app)
        with pytest.raises(ScmServiceError) as error:
            register_historical_mangas(
                db.session,
                actor_id=actor.id,
                operation_id=uuid4(),
                data=_payload(row, pesajes=[{
                    "pesaje_historico_id": str(row.public_id),
                    "version": 1,
                }]),
            )
        assert error.value.code == "HISTORICAL_VERSION_CONFLICT"
        db.session.rollback()
        assert ScmMangaHistorica.query.count() == 0


def test_rejects_mixed_batch_atomically_when_second_source_is_not_validated(app):
    with app.app_context():
        actor, validated = _validated(app)
        # Create a second real documentary source which remains pending.
        register_historical_documentary_weighing(
            db.session,
            actor_id=actor.id,
            operation_id=uuid4(),
            data={
                "trabajo_ot_id": str(validated.trabajo_ot_id),
                "salida_id": str(validated.salida_id),
                "fecha_local_pesaje": validated.fecha_local_pesaje.isoformat(),
                "turno": validated.turno,
                "peso_bruto_kg": "24.400",
                "tara_kg": "0.000",
                "fuente_documental_id": "INC-2026-11-16-MIXED",
                "linea_fuente": "LINEA-02",
                "motivo": "Segunda evidencia pendiente de revision.",
            },
        )
        pending = ScmPesajeHistoricoDocumental.query.filter(
            ScmPesajeHistoricoDocumental.id != validated.id
        ).one()
        with pytest.raises(ScmServiceError) as error:
            register_historical_mangas(
                db.session,
                actor_id=actor.id,
                operation_id=uuid4(),
                data={
                    "pesajes": [
                        {
                            "pesaje_historico_id": str(validated.public_id),
                            "version": validated.version,
                        },
                        {
                            "pesaje_historico_id": str(pending.public_id),
                            "version": pending.version,
                        },
                    ],
                    "motivo": "Entrega historica completa.",
                },
            )
        assert error.value.code == "HISTORICAL_WEIGHING_NOT_VALIDATED"
        db.session.rollback()
        assert ScmMangaHistorica.query.count() == 0
