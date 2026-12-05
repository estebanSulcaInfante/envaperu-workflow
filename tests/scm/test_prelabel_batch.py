from uuid import UUID, uuid4

import pytest

from app.extensions import db
from app.models.scm_ot import ScmEtiquetaManga, ScmManga, ScmTrabajoImpresionManga
from app.models.estacion_pesaje import EstacionPesaje
from app.services.scm_ot_service import generate_prelabels
from app.services.scm_ot_service import (
    acknowledge_station_print_job,
    claim_station_print_job,
    get_station_print_job,
    list_station_print_jobs,
)
from app.services.scm_service_support import ScmServiceError
from tests.scm.test_scm_ot_service import _seed_aggregate_color_work


def test_prelabels_accepts_seven_mangas_in_stable_order_and_replays(app):
    with app.app_context():
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=700)
        )
        mangas = created["mangas"]
        assert len(mangas) >= 7
        selected = [item["public_id"] for item in mangas[:7]]
        operation_id = uuid4()
        generated = generate_prelabels(
            db.session,
            actor_id=creator.id,
            manga_id=UUID(selected[0]),
            operation_id=operation_id,
            data={"manga_ids": selected},
        )

        assert [item["manga_id"] for item in generated["labels"]] == selected
        assert generated["print_job_id"]
        assert len(ScmTrabajoImpresionManga.query.one().etiquetas) == 7

        replay = generate_prelabels(
            db.session,
            actor_id=creator.id,
            manga_id=UUID(selected[0]),
            operation_id=operation_id,
            data={"manga_ids": selected},
        )
        assert replay == generated


def test_prelabels_rejects_duplicate_id_and_rolls_back_all_labels(app):
    with app.app_context():
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=700)
        )
        selected = [item["public_id"] for item in created["mangas"][:6]]
        selected.append(selected[0])
        with pytest.raises(ScmServiceError) as duplicate:
            generate_prelabels(
                db.session,
                actor_id=creator.id,
                manga_id=UUID(selected[0]),
                operation_id=uuid4(),
                data={"manga_ids": selected},
            )
        assert duplicate.value.code == "INVALID_LABEL_BATCH"
        assert ScmTrabajoImpresionManga.query.count() == 0
        assert ScmEtiquetaManga.query.count() == 0


def test_prelabels_partial_ack_recovers_remaining_rows_without_reprint(app):
    with app.app_context():
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=700)
        )
        selected = [item["public_id"] for item in created["mangas"][:7]]
        generated = generate_prelabels(
            db.session,
            actor_id=creator.id,
            manga_id=UUID(selected[0]),
            operation_id=uuid4(),
            data={"manga_ids": selected},
        )
        station_id = str(uuid4())
        db.session.add(EstacionPesaje(
            station_id=station_id,
            codigo="PESAJE-BATCH-UAT",
            nombre="Balanza batch",
            ubicacion="Piloto",
            token_hash="batch-token-hash",
        ))
        db.session.commit()
        job_id = UUID(generated["print_job_id"])
        claimed = claim_station_print_job(db.session, station_id=station_id, print_job_id=job_id)
        assert [item["manga_id"] for item in claimed["prelabel_batch"]] == selected
        assert len(claimed["labels"]) == 7
        first_two = claimed["labels"][:2]
        partial = acknowledge_station_print_job(
            db.session,
            station_id=station_id,
            print_job_id=job_id,
            data={"results": [
                {"label_id": item["public_id"], "estado": "IMPRESA", "printer_name": "TSC"}
                for item in first_two
            ]},
        )
        assert partial["estado"] == "PARCIAL"
        pending = list_station_print_jobs(db.session, station_id=station_id, status="PENDING", limit=20)
        assert len(pending["print_jobs"]) == 1
        recovered = claim_station_print_job(db.session, station_id=station_id, print_job_id=job_id)
        assert [item["manga_id"] for item in recovered["labels"]] == selected[2:]
        completed = acknowledge_station_print_job(
            db.session,
            station_id=station_id,
            print_job_id=job_id,
            data={"results": [
                {"label_id": item["public_id"], "estado": "IMPRESA", "printer_name": "TSC"}
                for item in recovered["labels"]
            ]},
        )
        assert completed["estado"] == "PROCESADO"
        recovered_after_lost_response = get_station_print_job(
            db.session, station_id=station_id, print_job_id=job_id
        )
        assert [
            item["manga_id"] for item in recovered_after_lost_response["prelabel_batch"]
        ] == selected
        assert all(
            item["estado"] == "IMPRESA"
            for item in recovered_after_lost_response["prelabel_batch"]
        )
        with pytest.raises(ScmServiceError) as already_complete:
            claim_station_print_job(
                db.session, station_id=station_id, print_job_id=job_id
            )
        assert already_complete.value.code in {
            "PRINT_JOB_ALREADY_PROCESSED", "PRINT_JOB_NOT_ACTIONABLE"
        }


def test_prelabel_batch_completes_when_one_label_is_invalidated(app):
    with app.app_context():
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=700)
        )
        selected = [item["public_id"] for item in created["mangas"][:7]]
        generated = generate_prelabels(
            db.session,
            actor_id=creator.id,
            manga_id=UUID(selected[0]),
            operation_id=uuid4(),
            data={"manga_ids": selected},
        )
        station_id = str(uuid4())
        db.session.add(EstacionPesaje(
            station_id=station_id,
            codigo="PESAJE-BATCH-INVALID",
            nombre="Balanza batch invalidación",
            ubicacion="Piloto",
            token_hash="batch-invalid-hash",
        ))
        db.session.commit()
        job_id = UUID(generated["print_job_id"])
        invalidated = ScmEtiquetaManga.query.filter_by(
            public_id=UUID(generated["labels"][0]["public_id"])
        ).one()
        invalidated.estado = "INVALIDADA"
        db.session.commit()
        claimed = claim_station_print_job(db.session, station_id=station_id, print_job_id=job_id)
        assert claimed["prelabel_batch"][0]["estado"] == "INVALIDADA"
        remaining = claimed["labels"]
        result = acknowledge_station_print_job(
            db.session,
            station_id=station_id,
            print_job_id=job_id,
            data={"results": [
                {"label_id": item["public_id"], "estado": "IMPRESA", "printer_name": "TSC"}
                for item in remaining
            ]},
        )
        assert result["estado"] == "PROCESADO"


def test_failed_without_emission_keeps_label_reservable_for_retry(app):
    with app.app_context():
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=100)
        )
        manga_id = UUID(created["mangas"][0]["public_id"])
        generated = generate_prelabels(
            db.session,
            actor_id=creator.id,
            manga_id=manga_id,
            operation_id=uuid4(),
            data={},
        )
        station_id = str(uuid4())
        db.session.add(EstacionPesaje(
            station_id=station_id,
            codigo="PESAJE-RETRY-GUARD",
            nombre="Balanza retry",
            ubicacion="Piloto",
            token_hash="retry-guard-hash",
        ))
        db.session.commit()
        acknowledge_station_print_job(
            db.session,
            station_id=station_id,
            print_job_id=UUID(generated["print_job_id"]),
            data={"results": [{
                "label_id": generated["labels"][0]["public_id"],
                "estado": "FALLIDA_SIN_EMISION",
            }]},
        )
        with pytest.raises(ScmServiceError) as duplicate:
            generate_prelabels(
                db.session,
                actor_id=creator.id,
                manga_id=manga_id,
                operation_id=uuid4(),
                data={},
            )
        assert duplicate.value.code == "INVALID_MANGA_STATE"
        assert ScmEtiquetaManga.query.count() == 1


def test_prelabel_batch_rejects_ineligible_manga_and_rolls_back(app):
    with app.app_context():
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=700)
        )
        selected = [item["public_id"] for item in created["mangas"][:7]]
        ineligible = ScmManga.query.filter_by(
            public_id=UUID(selected[-1])
        ).one()
        ineligible.estado = "PESADA"
        db.session.commit()
        with pytest.raises(ScmServiceError) as state_error:
            generate_prelabels(
                db.session,
                actor_id=creator.id,
                manga_id=UUID(selected[0]),
                operation_id=uuid4(),
                data={"manga_ids": selected},
            )
        assert state_error.value.code == "INVALID_MANGA_STATE"
        assert ScmTrabajoImpresionManga.query.count() == 0
        assert ScmEtiquetaManga.query.count() == 0
        assert ineligible.estado == "PESADA"
        assert all(
            item.estado == "PLANIFICADA"
            for item in ScmManga.query.filter(
                ScmManga.public_id.in_([UUID(value) for value in selected[:-1]])
            ).all()
        )
