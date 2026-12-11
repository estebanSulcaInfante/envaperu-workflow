"""Aprovisiona la cuenta central de Inventario para Mesa Estación 1.

Lee la credencial una sola vez desde stdin y conserva exclusivamente su hash
SHA-256 en ``estacion_pesaje``. El perfil base cubre Inventario. La opción
``--habilitar-retornos`` añade la capacidad de Retornos al mismo puesto.
"""
import hashlib
import secrets
import sys
import uuid
import argparse
import re

from sqlalchemy import select

from app import create_app
from app.extensions import db
from app.models.estacion_pesaje import EstacionPesaje
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_operations import ScmAlmacenTrabajador
from app.models.trabajador import RolOperativo, Trabajador


STATION_CODE = "MESA-ESTACION-1"
ACTOR_CODE = "ESTACION-1-INV"
ROLE_CODE = "MESA_INVENTARIO_E1"
CAPABILITY_CODES = {"INVENTARIO_VER", "INVENTARIO_AJUSTAR"}
RETURN_CAPABILITY = "RETORNO_RECIBIR"


def _location(session):
    location = session.scalar(select(ScmUbicacionInventario).where(
        ScmUbicacionInventario.codigo == "PRODUCCION_KG",
        ScmUbicacionInventario.activo.is_(True),
    ))
    if not location or not location.almacen_id:
        raise RuntimeError("El saldo de piezas carece de almacén responsable.")
    return location


def _credential_digest(value, *, is_sha256):
    if is_sha256:
        digest = str(value or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Se requiere un digest SHA-256 hexadecimal de 64 caracteres.")
        return digest
    if len(value) < 40 or not value.isascii():
        raise ValueError("Credencial de dispositivo inválida.")
    return hashlib.sha256(value.encode()).hexdigest()


def provision(session, credential, *, is_sha256=False, habilitar_retornos=False):
    digest = _credential_digest(credential, is_sha256=is_sha256)
    actor = session.scalar(select(Trabajador).where(Trabajador.codigo == ACTOR_CODE))
    station = session.scalar(select(EstacionPesaje).where(EstacionPesaje.codigo == STATION_CODE))
    role = session.scalar(select(RolOperativo).where(RolOperativo.codigo == ROLE_CODE))
    location = _location(session)
    requested = CAPABILITY_CODES | ({RETURN_CAPABILITY} if habilitar_retornos else set())
    caps = session.scalars(select(ScmCapacidad).where(
        ScmCapacidad.activo.is_(True), ScmCapacidad.codigo.in_(requested),
    )).all()
    if {item.codigo for item in caps} != requested:
        raise RuntimeError("Faltan capacidades del perfil solicitado para Estación 1.")

    if any((actor, station, role)):
        if not (actor and station and role and actor.activo and role.activo
                and station.estado_admin == "ACTIVA"
                and secrets.compare_digest(station.token_hash, digest)
                and role in actor.roles):
            raise RuntimeError("Hay una asignación anterior. Revísela antes de cambiar la cuenta.")
        assigned = {item.codigo for item in role.capacidades}
        forbidden = assigned - (CAPABILITY_CODES | {RETURN_CAPABILITY})
        if forbidden:
            raise RuntimeError("El rol de Estación 1 tiene capacidades fuera de su perfil.")
        shared = session.scalar(select(Trabajador.id).where(
            Trabajador.id != actor.id, Trabajador.roles.any(RolOperativo.id == role.id),
        ).limit(1))
        if shared is not None:
            raise RuntimeError("El rol de la estación también está asignado a otro trabajador.")
        role.capacidades.extend(item for item in caps if item not in role.capacidades)
        membership = session.scalar(select(ScmAlmacenTrabajador).where(
            ScmAlmacenTrabajador.almacen_id == location.almacen_id,
            ScmAlmacenTrabajador.trabajador_id == actor.id,
        ))
        if membership is not None and not membership.activo:
            raise RuntimeError("La asignación de almacén de Estación 1 está inactiva.")
        if membership is None:
            session.add(ScmAlmacenTrabajador(
                almacen_id=location.almacen_id,
                trabajador_id=actor.id,
                clases_articulo_json=["PIEZA_COLOR"],
                asignado_por_id=actor.id,
            ))
        session.commit()
        return

    role = RolOperativo(codigo=ROLE_CODE, nombre="Inventario de Mesa Estación 1", capacidades=caps)
    actor = Trabajador(
        codigo=ACTOR_CODE,
        nombres="Estación",
        apellidos="1",
        nombre_corto="Estación 1 Inventario",
        roles=[role],
    )
    station = EstacionPesaje(
        station_id=str(uuid.uuid4()),
        codigo=STATION_CODE,
        nombre="Estación 1",
        ubicacion="Mesa de piezas",
        estado_admin="ACTIVA",
        token_hash=digest,
    )
    session.add_all([actor, station])
    session.flush()
    session.add(ScmAlmacenTrabajador(
        almacen_id=location.almacen_id,
        trabajador_id=actor.id,
        clases_articulo_json=["PIEZA_COLOR"],
        asignado_por_id=actor.id,
    ))
    session.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--habilitar-retornos", action="store_true",
                        help="Añadir RETORNO_RECIBIR al perfil de esta estación.")
    parser.add_argument(
        "--sha256", action="store_true",
        help="leer desde stdin únicamente el digest SHA-256; nunca recibe el secreto del equipo",
    )
    args = parser.parse_args()
    if not args.sha256:
        parser.error("use --sha256 para aprovisionar sin transportar el secreto de Estación 1")
    with create_app().app_context():
        provision(db.session, sys.stdin.readline().strip(), is_sha256=True,
                  habilitar_retornos=args.habilitar_retornos)
