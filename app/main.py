import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import settings
from app.routes.orders import router as orders_router
from app.workers import ConsumerWorker, build_executor, build_reconciler_worker

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    executor = build_executor(settings)
    # The reconciler starts first and independently of RabbitMQ (design D7).
    reconciler = build_reconciler_worker(settings, executor)
    await reconciler.start()
    consumer = ConsumerWorker(settings.rabbitmq_url, executor)
    await consumer.start()
    app.state.reconciler_worker = reconciler
    app.state.consumer_worker = consumer

    yield

    await consumer.stop()
    await reconciler.stop()


app = FastAPI(title="x-trade-executor", lifespan=lifespan)
app.include_router(orders_router)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
