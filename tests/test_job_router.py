from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.model.solicitud_job import SolicitudJob

HEADERS = {"x-usuario-sub": "user-1"}


@pytest.fixture
async def cliente():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_consultar_job_encontrado(cliente):
    job_mock = SolicitudJob(
        ticket_id="ticket-123",
        modulo="ESPACIOS",
        accion="CREAR_RESERVA",
        usuario_id="user-1",
        estado="COMPLETADO",
        resultado='{"id": 42, "estado": "confirmada"}',
        error=None,
    )
    with patch(
        "app.api.v1.job_router.job_repository.obtener_por_ticket_y_usuario",
        new=AsyncMock(return_value=job_mock),
    ):
        resp = await cliente.get("/api/v1/jobs/ticket-123", headers=HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        assert body["ticket_id"] == "ticket-123"
        assert body["estado"] == "COMPLETADO"
        assert body["resultado"] == {"id": 42, "estado": "confirmada"}
        assert body["error"] is None


@pytest.mark.asyncio
async def test_consultar_job_no_encontrado(cliente):
    with patch(
        "app.api.v1.job_router.job_repository.obtener_por_ticket_y_usuario",
        new=AsyncMock(return_value=None),
    ):
        resp = await cliente.get("/api/v1/jobs/ticket-inexistente", headers=HEADERS)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Job no encontrado"


@pytest.mark.asyncio
async def test_consultar_job_sin_header_401(cliente):
    resp = await cliente.get("/api/v1/jobs/ticket-123")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_consultar_job_pasa_usuario_a_la_consulta(cliente):
    mock = AsyncMock(return_value=None)
    with patch("app.api.v1.job_router.job_repository.obtener_por_ticket_y_usuario", new=mock):
        resp = await cliente.get(
            "/api/v1/jobs/ticket-123", headers={"x-usuario-sub": " otro "}
        )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Job no encontrado"
    assert mock.await_args.args[1:] == ("ticket-123", "otro")


@pytest.mark.asyncio
async def test_repositorio_filtra_por_dueno_y_excluye_null():
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.model.modelos import Base
    from app.repository import job_repository

    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as s:
        s.add(SolicitudJob(ticket_id="t1", modulo="ESPACIOS", accion="X", usuario_id="user-1"))
        await s.flush()
        obtener = job_repository.obtener_por_ticket_y_usuario
        assert (await obtener(s, "t1", "user-1")).ticket_id == "t1"
        assert await obtener(s, "t1", "user-2") is None
        assert await obtener(s, "t2", "user-1") is None
    await engine.dispose()
