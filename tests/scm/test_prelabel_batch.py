from uuid import UUID, uuid4

import pytest

from app.extensions import db
from app.models.scm_ot import ScmEtiquetaManga, ScmTrabajoImpresionManga
from app.models.estacion_pesaje import EstacionPesaje
from app.services.scm_ot_service import generate_prelabels
from app.services.scm_ot_service import (
    acknowledge_station_print_job,
    claim_station_print_job,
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
