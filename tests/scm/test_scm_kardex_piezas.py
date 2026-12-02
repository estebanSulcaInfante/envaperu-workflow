from uuid import uuid4
from datetime import datetime, timezone

from app import db
from app.models.scm_articulos import ScmArticulo
from app.models.scm_auditoria import ScmOperacion
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_kg import ScmMovimientoInventarioKg, ScmSaldoInventarioKg
from app.models.trabajador import RolOperativo, Trabajador


def test_kardex_piezas_solo_incluye_piezas_y_wip_en_kg(app, client, scm_config):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        actor.roles.append(RolOperativo.query.filter_by(codigo="GERENTE_GENERAL").one())
        lugar = ScmUbicacionInventario(codigo="PZ-KG", nombre="Piezas", tipo="POSICION")
        db.session.add(lugar)
        # El histórico puede contener registros que no corresponden a la familia consultada.
        for clase, peso in [("PIEZA_COLOR", 3), ("SUBENSAMBLE_WIP", 4), ("PRODUCTO_TERMINADO", 8)]:
            articulo = ScmArticulo(codigo=f"TEST-{clase}", nombre=clase, clase=clase)
            saldo = ScmSaldoInventarioKg(articulo=articulo, ubicacion=lugar, cantidad_fisica_kg=peso)
            db.session.add(saldo)
            db.session.flush()
            # Misma fecha para probar el desempate al atravesar el límite histórico de 100.
            for _ in range(101 if clase == "PIEZA_COLOR" else 1):
                operacion = ScmOperacion(operation_id=uuid4(), endpoint="fixture", actor_id=actor.id,
                                         request_sha256="0" * 64, estado_http=201, response_json={})
                db.session.add(operacion)
                db.session.add(ScmMovimientoInventarioKg(
                    saldo=saldo, tipo="INGRESO_PRODUCCION", cantidad_delta_kg=peso, saldo_fisico_resultante_kg=peso,
                    motivo="Muestra", actor_id=actor.id, operation_id=operacion.operation_id,
                    projection_sha256="0" * 64, peso_neto_snapshot_kg=peso,
                    pesada_at_snapshot=datetime(2026, 11, 29, tzinfo=timezone.utc),
                    created_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
                ))
        db.session.commit()
        headers = {"X-Actor-Id": str(actor.id)}

    query = {"kardex": "PIEZAS_WIP", "unidad": "KG"}
    def consultar(recurso, **params):
        response = client.get("/api/scm/v1/inventario/" + recurso, headers=headers, query_string={**query, **params})
        assert response.status_code == 200
        return response.get_json()

    resumen = consultar("resumen")
    assert set(resumen) == {"as_of", "piezas_kg", "ubicaciones", "piezas", "articulos"}
    assert resumen["ubicaciones"] == [{"codigo": "PZ-KG", "nombre": "Piezas"}]
    assert datetime.fromisoformat(resumen["as_of"]).tzinfo is not None
    assert [float(fila["fisico"]) for fila in resumen["piezas_kg"]] == [7.0]
    pagina = consultar("movimientos", limite=100)
    assert pagina["page"]["total"] == 102 and pagina["as_of"]
    assert len(pagina["items"]) == 100
    siguiente = consultar("movimientos", limite=100, cursor=pagina["page"]["next_cursor"])
    assert not siguiente["page"]["has_more"] and len(siguiente["items"]) == 2
    movimientos = pagina["items"] + siguiente["items"]
    assert len({m["id"] for m in movimientos}) == 102
    encontrados = consultar("movimientos", q="SUBENSAMBLE", ordenar="ANTIGUOS", ubicacion="PZ-KG")
    assert encontrados["page"]["total"] == 1
    assert consultar("movimientos", ubicacion="OTRA")["page"]["total"] == 0
    orden_incompatible = client.get(
        "/api/scm/v1/inventario/movimientos", headers=headers,
        query_string={**query, "ordenar": "ANTIGUOS", "cursor": pagina["page"]["next_cursor"]},
    )
    assert orden_incompatible.status_code == 400
    assert orden_incompatible.get_json()["error"]["code"] == "INVALID_INVENTORY_CURSOR"
    explorador = consultar("explorador")
    assert explorador["as_of"] and explorador["scope"] == pagina["scope"]
    saldos = explorador["items"]
    esperado = {"TEST-PIEZA_COLOR", "TEST-SUBENSAMBLE_WIP"}
    assert {m["articulo_codigo"] for m in movimientos} == esperado
    assert {s["articulo"]["codigo"] for s in saldos} == esperado
