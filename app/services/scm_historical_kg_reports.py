"""Read-side projection of reviewed documentary KG into production reports."""

from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models.scm_articulos import ScmArticuloPiezaColor, ScmArticulo
from app.models.producto import PiezaColor
from app.models.scm_manga_historica import ScmMangaHistorica
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental


def documentary_weights_by_work(session, work_ids):
    if not work_ids:
        return {}
    record = ScmPesajeHistoricoDocumental
    rows = session.scalars(
        select(record)
        .where(
            record.estado == "VALIDADA_DOCUMENTAL",
            record.trabajo_ot_id.in_(work_ids),
        )
        .options(
            selectinload(record.articulo)
            .selectinload(ScmArticulo.pieza_color)
            .selectinload(ScmArticuloPiezaColor.pieza_color)
            .selectinload(PiezaColor.pieza_rel)
        )
        .order_by(record.id)
    ).all()
    codes = dict(session.execute(select(
        ScmMangaHistorica.pesaje_historico_id, ScmMangaHistorica.codigo,
    ).where(ScmMangaHistorica.pesaje_historico_id.in_([row.id for row in rows]))).all()) if rows else {}
    result = defaultdict(list)
    for row in rows:
        row._report_historical_manga_code = codes.get(row.id)
        result[row.trabajo_ot_id].append(row)
    return dict(result)


def documentary_total(run, work_ids, *, article_id=None):
    rows = [
        row
        for work_id in work_ids
        for row in run.get("documentary_weights_by_work", {}).get(work_id, ())
        if article_id is None or row.articulo_scm_id == article_id
    ]
    return sum((Decimal(row.peso_neto_kg) for row in rows), Decimal(0)), len(rows)


def documentary_history_rows(runs, filters, *, matches, dimensions, mold, article_identity):
    """Build source-bearing fact rows, separate from physical manga detail."""
    for run in runs:
        documents = run.get("documentary_weights_by_work", {})
        for context in run.get("contexts", ()):
            for row in documents.get(context["work"].id, ()):
                article = row.articulo
                subject = SimpleNamespace(
                    articulo_codigo_snapshot=article.codigo,
                    articulo_nombre_snapshot=article.nombre,
                    _report_identity=article_identity(article),
                )
                if not matches(run, context, subject, filters):
                    continue
                values = dimensions(run, context, subject)
                mold_code, mold_name = mold(run, context)
                net = float(row.peso_neto_kg)
                yield {
                    **values,
                    "ARTICULO": article.codigo,
                    "ARTICULO_NOMBRE": article.nombre,
                    "PIEZA_CODIGO": subject._report_identity["pieza_codigo"],
                    "PIEZA_NOMBRE": subject._report_identity["pieza_nombre"],
                    "MOLDE_CODIGO": mold_code,
                    "MOLDE_NOMBRE": mold_name,
                    "_COLOR_ID": run.get("color_id"),
                    "COLOR_CODIGO": run.get("color_code"),
                    "COLOR_HEX": run.get("color_hex"),
                    "PESO_KG": net,
                    "SUBTOTAL_CONOCIDO_KG": net,
                    "SUBTOTAL_DOCUMENTAL_KG": net,
                    "MANGAS": 0,
                    "P_UNITARIO_G": None,
                    "P_TEORICO_KG": None,
                    "_known": True,
                    "_documentary_id": str(row.public_id),
                    "_historical_manga_code": getattr(row, "_report_historical_manga_code", None),
                }
