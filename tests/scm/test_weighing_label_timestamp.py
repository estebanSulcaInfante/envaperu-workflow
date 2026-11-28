from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from app.services import scm_weighing_service


def _work():
    order = SimpleNamespace(
        tipo_ot="FABRICACION",
        ot_fabricacion_contexto=None,
        fecha=date(2026, 11, 27),
        codigo_ot="OT-01",
        public_id=uuid4(),
        timezone_snapshot="America/Lima",
    )
    return SimpleNamespace(
        id=uuid4(),
        codigo="COLOR-01",
        orden_trabajo=order,
        orden_operacion=SimpleNamespace(codigo="OF-01"),
        trabajo_color=SimpleNamespace(corrida_fabricacion_id=uuid4()),
    )


def test_local_label_timestamp_recovers_utc_naive_sqlite_and_crosses_day():
    # SQLite returns DateTime(timezone=True) as a naive UTC wall clock.  The
    # station sends UTC, so recovering the offset must happen before converting
    # the instant to the plant timezone.
    stored_utc = datetime(2026, 11, 28, 3, 30)

    assert scm_weighing_service._local_label_timestamp(
        stored_utc, "America/Lima"
    ) == "2026-11-27T22:30:00-05:00"
    assert scm_weighing_service._local_label_timestamp(
        datetime(2026, 11, 28, 3, 30, tzinfo=timezone.utc), "America/Lima"
    ) == "2026-11-27T22:30:00-05:00"


def test_replacement_without_new_date_reuses_latest_label_snapshot():
    manga = SimpleNamespace(
        etiquetas=[SimpleNamespace(
            tipo="POSTPESAJE",
            estado="IMPRESA",
            payload_json={"pesada_at": "2026-11-27T21:15:00-05:00"},
        )]
    )

    assert scm_weighing_service._correction_label_timestamp(
        manga,
        {"pesada_at": "2026-11-28T03:30:00-05:00"},
        {"peso_bruto_kg": "9.100"},
    ) == "2026-11-27T21:15:00-05:00"


def test_control_and_post_payloads_expose_local_pesaje_timestamp(monkeypatch):
    work = _work()
    assignment = SimpleNamespace(trabajador=SimpleNamespace(nombre_completo="Operario"))
    segment = SimpleNamespace(
        id=uuid4(), secuencia=1, trabajo=work,
        asignacion_personal_trabajo=assignment,
    )
    manga = SimpleNamespace(
        trabajo=work,
        ot=work.orden_trabajo,
        tramos_trabajo=[segment],
        controles_peso=[],
        reaperturas=[],
        reaperturas_control_kg=[],
        correccion_asignacion=None,
        public_id=uuid4(),
        codigo="M-01",
        pieza_color_sku_snapshot="P-01",
        articulo_nombre_snapshot="Pieza",
        color_snapshot="Azul",
        tipo="NORMAL",
        peso_unitario_snapshot_g=Decimal("10"),
        lote_articulo=None,
        cantidad_planificada_un=Decimal("1"),
        cantidad_confirmada_un=Decimal("1"),
        cantidad_asignada_un=Decimal("1"),
    )
    control = SimpleNamespace(
        tramo=segment,
        tipo="AVANCE_KG",
        conteo_acumulado_un=None,
        peso_neto_kg=Decimal("8"),
        aporte_desde_control_anterior_kg=Decimal("3"),
        pesado_at=datetime(2026, 11, 28, 3, 30),
        timezone_snapshot="America/Lima",
    )
    weighing = SimpleNamespace(
        public_id=uuid4(),
        peso_fisico_neto_kg=Decimal("8"),
        kg_produccion_ot=Decimal("0.010"),
        cantidad_confirmada=Decimal("1"),
        fuente_cantidad="PLAN_CONFIRMADO_POR_PESAJE",
        pesada_at=datetime(2026, 11, 28, 3, 30),
        timezone_snapshot="America/Lima",
    )

    monkeypatch.setattr(scm_weighing_service, "_label_resources", lambda _ot: {})
    monkeypatch.setattr(scm_weighing_service, "_piece_color_label", lambda _manga: "Pieza")
    monkeypatch.setattr(scm_weighing_service, "_fabricated_theoretical_kg", lambda *_args: None)
    monkeypatch.setattr(scm_weighing_service, "build_postpesaje_identity", lambda *_args, **_kwargs: {})

    control_payload = scm_weighing_service._control_label_payload(
        manga, control, uuid4(), 1,
    )
    post_payload = scm_weighing_service._post_label_payload(
        manga, weighing, uuid4(), 1,
    )

    assert control_payload["pesada_at"] == "2026-11-27T22:30:00-05:00"
    assert post_payload["pesada_at"] == "2026-11-27T22:30:00-05:00"
