import asyncio

from httpx import ASGITransport, AsyncClient

from app.main import app, lifespan


async def test_health() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_lifespan_starts_reconciler_without_rabbitmq() -> None:
    """RABBITMQ_URL points at an unreachable port (conftest): startup must not block on it."""
    async with asyncio.timeout(5):
        async with lifespan(app):
            assert app.state.reconciler_worker.running
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                assert (await ac.get("/health")).status_code == 200
    assert not app.state.reconciler_worker.running
