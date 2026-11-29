"""Cancelar una reserva registra `reserva_cancelada` en el outbox de RabbitMQ.

Base real (SQLite en memoria): se verifica la fila escrita en la misma
transaccion que la cancelacion, no solo que se llamo a sesion.add.
"""

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.exception.reserva_exception import ReservaNoAutorizadaException
from app.model.modelos import Base, Espacio, EventoOutbox, Reserva
from app.service import reserva_service
from app.service.reserva_service import payload_reserva


@pytest_asyncio.fixture
async def fabrica():
    motor = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with motor.begin() as conexion:
        await conexion.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(motor, class_=AsyncSession, expire_on_commit=False)
    await motor.dispose()


async def _sembrar_reserva(fabrica, estado="pendiente_pago"):
    async with fabrica() as sesion:
        espacio = Espacio(condominio_id=1, nombre="Quincho", capacidad=10, tarifa_hora=1000)
        sesion.add(espacio)
        await sesion.flush()
        inicio = datetime.datetime(2030, 1, 1, 10, 0)
        reserva = Reserva(
            espacio_id=espacio.id,
            usuario_sub="u1",
            usuario_email="u1@x.cl",
            fecha_inicio=inicio,
            fecha_fin=inicio + datetime.timedelta(hours=2),
            estado=estado,
            monto_total=2000,
        )
        sesion.add(reserva)
        await sesion.commit()
        return reserva.id


async def _outbox(fabrica):
    async with fabrica() as sesion:
        return list((await sesion.execute(select(EventoOutbox))).scalars())


async def test_cancelar_con_dueno_registra_un_evento_reserva_cancelada(fabrica):
    reserva_id = await _sembrar_reserva(fabrica)
    async with fabrica() as sesion:
        await reserva_service.cancelar_con_dueno(sesion, reserva_id, "u1", privilegiado=False)
        await sesion.commit()

    filas = await _outbox(fabrica)
    assert [f.tipo_evento for f in filas] == ["reserva_cancelada"]
    payload = json.loads(filas[0].carga_util)
    assert payload["tipo"] == "reserva_cancelada"
    assert payload["event_id"] == payload["eventId"] == f"reserva-{reserva_id}-cancelada"
    assert payload["reserva_id"] == payload["reservaId"] == str(reserva_id)
    assert payload["usuario_sub"] == "u1"
    assert payload["timestamp"].endswith("Z")


async def test_payload_cancelada_tiene_los_mismos_campos_que_reserva_expirada(fabrica):
    reserva_id = await _sembrar_reserva(fabrica)
    async with fabrica() as sesion:
        await reserva_service.cancelar_por_id(sesion, reserva_id, actor_sub="u1")
        await sesion.commit()
        reserva = await sesion.get(Reserva, reserva_id)
        espacio = await sesion.get(Espacio, reserva.espacio_id)
        esperado = json.loads(payload_reserva(reserva, espacio, "reserva_expirada", "x"))

    cancelada = json.loads((await _outbox(fabrica))[0].carga_util)
    assert cancelada.keys() == esperado.keys()


async def test_admin_cancela_reserva_ajena_tambien_anula_cobro(fabrica):
    reserva_id = await _sembrar_reserva(fabrica, estado="activa")
    async with fabrica() as sesion:
        await reserva_service.cancelar_por_id(
            sesion, reserva_id, actor_sub="admin-1", privilegiado=True
        )
        await sesion.commit()

    assert [f.tipo_evento for f in await _outbox(fabrica)] == ["reserva_cancelada"]


async def test_cancelar_dos_veces_no_duplica_el_evento(fabrica):
    reserva_id = await _sembrar_reserva(fabrica)
    for _ in range(2):
        async with fabrica() as sesion:
            await reserva_service.cancelar_por_id(sesion, reserva_id, actor_sub="u1")
            await sesion.commit()

    assert len(await _outbox(fabrica)) == 1


async def test_reserva_ya_expirada_no_genera_evento(fabrica):
    reserva_id = await _sembrar_reserva(fabrica, estado="expirada")
    async with fabrica() as sesion:
        await reserva_service.cancelar_por_id(sesion, reserva_id, actor_sub="u1")
        await sesion.commit()

    assert await _outbox(fabrica) == []


async def test_compensacion_por_gasto_fallido_no_publica_reserva_cancelada(fabrica):
    reserva_id = await _sembrar_reserva(fabrica)
    async with fabrica() as sesion:
        await reserva_service.compensar_por_gasto_fallido(sesion, reserva_id=reserva_id)
        await sesion.commit()
        assert (await sesion.get(Reserva, reserva_id)).estado == "cancelada"

    assert await _outbox(fabrica) == []


async def test_cancelacion_rechazada_no_deja_fila_en_el_outbox(fabrica):
    reserva_id = await _sembrar_reserva(fabrica)
    async with fabrica() as sesion:
        with pytest.raises(ReservaNoAutorizadaException):
            await reserva_service.cancelar_con_dueno(
                sesion, reserva_id, "otro", privilegiado=False
            )
        await sesion.commit()

    assert await _outbox(fabrica) == []


async def test_cancelacion_que_falla_hace_rollback_del_outbox(fabrica):
    reserva_id = await _sembrar_reserva(fabrica)
    with patch(
        "app.service.reserva_service.kafka_outbox.registrar_alerta",
        MagicMock(side_effect=RuntimeError("boom")),
    ):
        with pytest.raises(RuntimeError):
            async with fabrica.begin() as sesion:
                await reserva_service.cancelar_por_id(
                    sesion, reserva_id, actor_sub="admin-1", privilegiado=True
                )

    assert await _outbox(fabrica) == []
    async with fabrica() as sesion:
        assert (await sesion.get(Reserva, reserva_id)).estado == "pendiente_pago"
