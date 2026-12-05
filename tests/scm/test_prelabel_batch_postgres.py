from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from app.extensions import db
from app.models.producto import Familia, Linea, LineaFamilia
from app.models.scm_ot import ScmEtiquetaManga, ScmTrabajoImpresionManga
from app.services.scm_ot_service import generate_prelabels
from tests.scm.test_scm_ot_service import _seed_aggregate_color_work
from tests.scm.test_scm_inline_assembly_postgres import postgres_inline_app

pytestmark = pytest.mark.postgres


def test_prelabel_overlapping_batches_postgres_lock_one_wins(postgres_inline_app):
    app = postgres_inline_app
    with app.app_context():
        linea = Linea(codigo=1, nombre="PG-TEST-LINEA")
        familia = Familia(codigo=1, nombre="PG-TEST-FAMILIA")
        db.session.add_all([linea, familia])
        db.session.flush()
        db.session.add(LineaFamilia(linea_id=linea.id, familia_id=familia.id))
        db.session.commit()
        creator, _approver, _order, _run, _output, _line, _header, created = (
            _seed_aggregate_color_work(quantity=700)
        )
        selected = [item["public_id"] for item in created["mangas"][:7]]
        actor_id = creator.id

    barrier = Barrier(2)

    def request():
        with app.app_context():
            barrier.wait(timeout=20)
            try:
                result = generate_prelabels(
                    db.session,
                    actor_id=actor_id,
                    manga_id=UUID(selected[0]),
                    operation_id=uuid4(),
                    data={"manga_ids": selected},
                )
                return ("ok", result["print_job_id"])
            except Exception as exc:
                db.session.rollback()
                return (type(exc).__name__, getattr(exc, "code", str(exc)))
            finally:
                db.session.remove()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _item: request(), (1, 2)))

    assert sum(outcome[0] == "ok" for outcome in outcomes) == 1
    rejected = [outcome[1] for outcome in outcomes if outcome[0] != "ok"]
    assert rejected and rejected[0] in {
        "LABEL_ALREADY_EMITTED", "INVALID_MANGA_STATE"
    }
    with app.app_context():
        assert ScmTrabajoImpresionManga.query.count() == 1
        assert ScmEtiquetaManga.query.count() == 7
