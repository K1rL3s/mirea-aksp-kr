import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    generate_latest,
)
from pydantic import ValidationError
from sqlalchemy import URL, create_engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from services.nats_connection import (
    LOGGER,
    RENTAL_EVENTS_STREAM,
    connect_broker,
    consume_rental_events,
)

from .store import PostgresAnalytics, RentalEvent

DURABLE = "analytics-v1"


def create_app() -> FastAPI:
    database = URL.create(
        "postgresql+psycopg",
        username="analytics",
        password=os.environ["POSTGRES_ANALYTICS_PASSWORD"],
        host="postgres",
        database="analytics",
    )
    engine = create_engine(
        database,
        pool_pre_ping=True,
        pool_timeout=2,
        connect_args={"connect_timeout": 2},
    )
    store = PostgresAnalytics(engine)
    registry = CollectorRegistry()
    recorded = Counter(
        "analytics_rental_events_total",
        "Rental events recorded by analytics",
        registry=registry,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            migrations = Config("alembic.ini", ini_section="analytics")
            migrations.attributes["database_url"] = database
            command.upgrade(migrations, "head")
            async with await connect_broker("analytics") as nats:
                projection = RentalProjection(store, recorded)
                task = asyncio.create_task(
                    consume_rental_events(nats, DURABLE, projection.receive),
                )
                app.state.nats = nats
                app.state.consumer = task
                try:
                    yield
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            engine.dispose()

    app = FastAPI(
        title="Аналитика каршеринга",
        description=(
            "Сервис получает события аренды из JetStream и обновляет витрины "
            "PostgreSQL для Grafana."
        ),
        lifespan=lifespan,
    )

    @app.get("/health", include_in_schema=False, response_model=None)
    async def health() -> Response | dict[str, str]:
        nats = app.state.nats
        if nats.is_connected and not app.state.consumer.done():
            try:
                await nats.jetstream(timeout=1).consumer_info(
                    RENTAL_EVENTS_STREAM,
                    DURABLE,
                )
                await run_in_threadpool(store.check)
                return {"status": "ok"}
            except (NatsError, SQLAlchemyError):
                pass
        return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app


class RentalProjection:
    def __init__(self, store: PostgresAnalytics, recorded: Counter) -> None:
        self.store = store
        self.recorded = recorded

    async def receive(self, message: Msg) -> None:
        try:
            event = RentalEvent.model_validate_json(message.data)
            recorded = await run_in_threadpool(
                self.store.project,
                message.subject,
                event,
            )
        except ValidationError:
            LOGGER.warning("analytics rejected invalid %s event", message.subject)
            await message.term()
            return
        except SQLAlchemyError as error:
            LOGGER.warning(
                "analytics could not record event %s: %s",
                message.subject,
                type(error).__name__,
            )
            await message.nak(delay=1)
            return
        if recorded:
            self.recorded.inc()
            sys.stdout.write(
                json.dumps(
                    {
                        "service": "analytics",
                        "event_id": str(event.event_id),
                        "request_id": str(event.request_id),
                        "subject": message.subject,
                    },
                )
                + "\n"
            )
            sys.stdout.flush()
        await message.ack()
