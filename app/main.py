import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import settings
from app.routes.orders import router as orders_router
from app.workers import ConsumerWorker

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_worker: ConsumerWorker | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    global _worker
    _worker = ConsumerWorker(settings.rabbitmq_url)
    await _worker.start()

    yield

    if _worker:
        await _worker.stop()


app = FastAPI(title="x-trade-executor", lifespan=lifespan)
app.include_router(orders_router)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
