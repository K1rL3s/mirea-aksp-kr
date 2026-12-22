import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hmac import compare_digest
from http import HTTPStatus
from time import monotonic
from typing import Annotated, Any
from uuid import UUID, uuid4

import httpx
import psycopg
from alembic import command
from alembic.config import Config
from fastapi import APIRouter, Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from nats.errors import Error as NatsError
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import URL, create_engine
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeoutError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse

from services.api_docs import build_error_response, error_responses

from .adapters import (
    BOOKING_KEY,
    STREAM,
    RedisBookingExpiry,
    RentalBroker,
    RentalUpstreams,
)
from .domain import ApiError, Operation, Reply
from .schemas import (
    ActiveRental,
    Booking,
    BookingInput,
    Empty,
    History,
    PaymentInput,
    PaymentResult,
    Trip,
)
from .store import RentalStore
from .workflow import RentalWorkflow

LOGGER = logging.getLogger("uvicorn.error")
DATABASE_ERRORS = (OperationalError, PoolTimeoutError, psycopg.OperationalError)
ERRORS = {
    "unauthorized": (401, "Недействительные учётные данные или токен"),
    "forbidden": (403, "Недопустимая роль"),
    "license_unverified": (403, "Требуется подтверждённое удостоверение"),
    "not_found": (404, "Ресурс не найден"),
    "method_not_allowed": (405, "Метод не поддерживается"),
    "idempotency_conflict": (409, "Ключ уже связан с другим телом запроса"),
    "operation_in_progress": (409, "Команда для этого заказа ещё выполняется"),
    "booking_inactive": (409, "Бронь больше не действует"),
    "car_unavailable": (409, "Автомобиль недоступен"),
    "client_busy": (409, "У клиента уже есть действующая аренда"),
    "invalid_trip_state": (409, "Переход недоступен в текущем состоянии поездки"),
    "outside_finish_zone": (409, "Точка вне зоны завершения"),
    "telemetry_unavailable": (409, "Положение автомобиля недоступно"),
    "vehicle_rejected": (409, "Автомобиль отклонил команду"),
    "payment_event_conflict": (409, "Это событие оплаты уже принято с другими данными"),
    "payment_not_pending": (409, "Поездка не ожидает оплаты"),
    "fare_overflow": (409, "Сумма поездки превышает допустимую"),
    "payment_amount_mismatch": (409, "Сумма не соответствует стоимости поездки"),
    "validation_error": (422, "Проверьте данные запроса"),
    "dependency_unavailable": (503, "Необходимая зависимость недоступна"),
    "vehicle_timeout": (504, "Автомобиль не подтвердил команду в срок"),
}

Bearer = Annotated[
    HTTPAuthorizationCredentials | None,
    Depends(HTTPBearer(auto_error=False)),
]
IdempotencyKey = Annotated[
    UUID,
    Header(
        alias="Idempotency-Key",
        description="UUID команды. При повторе того же запроса передайте прежний ключ",
    ),
]
RETRY_ERRORS = ("validation_error", "not_found", "idempotency_conflict")
COMMAND_ERRORS = ("operation_in_progress", "vehicle_rejected", "vehicle_timeout")


class Permissions:
    def __init__(self, gateway_token: str) -> None:
        if not gateway_token:
            raise ValueError("Gateway token must be set")
        self.gateway_token = gateway_token.encode()

    def for_role(self, role: str) -> Callable[[Request, Bearer], UUID]:
        def authorize(request: Request, bearer: Bearer) -> UUID:
            if bearer is None or not compare_digest(
                bearer.credentials.encode(),
                self.gateway_token,
            ):
                raise ApiError("unauthorized")
            if request.headers.get("X-User-Role") != role:
                raise ApiError("forbidden")
            try:
                return UUID(request.headers.get("X-User-ID", ""))
            except ValueError as error:
                raise ApiError("unauthorized") from error

        return authorize


def create_app() -> FastAPI:  # noqa: C901, PLR0915
    postgres_password = os.environ["POSTGRES_RENTAL_PASSWORD"]
    database = URL.create(
        "postgresql+psycopg",
        username="rental",
        password=postgres_password,
        host="postgres",
        database="rental",
    )
    engine = create_engine(
        database,
        pool_pre_ping=True,
        pool_timeout=2,
        connect_args={"connect_timeout": 2},
    )
    http = httpx.AsyncClient(timeout=httpx.Timeout(2, connect=1), trust_env=False)
    redis = Redis(
        host="redis",
        username="rental",
        password=os.environ["REDIS_RENTAL_PASSWORD"],
        socket_connect_timeout=0.5,
        socket_timeout=1,
    )
    broker = RentalBroker(os.environ.get("NATS_URL", "nats://nats:4222"))
    store = RentalStore(engine)
    upstreams = RentalUpstreams(
        http,
        os.environ.get("FLEET_URL", "http://fleet:8000"),
        os.environ["RENTAL_FLEET_TOKEN"],
        os.environ.get("IOT_URL", "http://iot:8000"),
        os.environ["RENTAL_IOT_TOKEN"],
    )
    workflow = RentalWorkflow(
        store,
        upstreams,
        broker,
        RedisBookingExpiry(redis),
        run_in_threadpool,
    )
    permissions = Permissions(os.environ["AUTH_GW_RENTAL_TOKEN"])
    registry = CollectorRegistry()
    registry.register(ActiveRentalMetrics(store))
    requests = Counter(
        "rental_http_requests_total",
        "HTTP requests resolved by rental",
        ("method", "route", "status"),
        registry=registry,
    )
    duration = Histogram(
        "rental_http_request_duration_seconds",
        "Time to return the HTTP response",
        ("method", "route"),
        registry=registry,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        tasks = []
        try:
            migrations = Config("alembic.ini", ini_section="rental")
            migrations.attributes["database_url"] = database
            command.upgrade(migrations, "head")
            await run_in_threadpool(store.expire_due)
            tasks = [
                asyncio.create_task(expire_periodically(store)),
                asyncio.create_task(listen_for_expiry(store, redis)),
                asyncio.create_task(publish_outbox(store, broker)),
            ]
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await broker.close()
            await redis.aclose()
            await http.aclose()
            engine.dispose()

    app = FastAPI(
        title="Аренда автомобилей",
        description=(
            "Вызовы от шлюза требуют его сервисный токен, X-User-ID и X-User-Role. "
            "При бронировании шлюз передаёт X-Driver-License-Status."
        ),
        responses=error_responses(
            ERRORS,
            "unauthorized",
            "forbidden",
            "dependency_unavailable",
        ),
        redirect_slashes=False,
        lifespan=lifespan,
    )
    client = APIRouter()
    driver = Depends(permissions.for_role("client"))
    operator = Depends(permissions.for_role("operator"))

    @app.middleware("http")
    async def observe(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.received_at = datetime.now(UTC)
        try:
            request_id = UUID(request.headers.get("X-Request-ID", ""))
        except ValueError:
            request_id = uuid4()
        request.state.request_id = request_id
        started = monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = str(request_id)
            return response
        finally:
            matched = request.scope.get("route")
            route = matched.path if matched else "-"
            if route not in ("/health", "/metrics"):
                method = (
                    request.method if request.method in {"GET", "POST"} else "other"
                )
                elapsed = monotonic() - started
                requests.labels(method, route, status).inc()
                duration.labels(method, route).observe(elapsed)
                sys.stdout.write(
                    json.dumps(
                        {
                            "service": "rental",
                            "event": "rental_request",
                            "request_id": str(request_id),
                            "method": method,
                            "route": route,
                            "status": status,
                            "duration_ms": round(elapsed * 1000, 2),
                        },
                    )
                    + "\n"
                )
                sys.stdout.flush()

    @app.exception_handler(ApiError)
    async def api_error(request: Request, error: ApiError) -> JSONResponse:
        return error_response(request, error.code)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, _error: RequestValidationError) -> JSONResponse:
        return error_response(request, "validation_error")

    @app.exception_handler(HTTPException)
    async def invalid_path(request: Request, error: HTTPException) -> JSONResponse:
        if error.status_code in (404, 405):
            return error_response(
                request,
                {404: "not_found", 405: "method_not_allowed"}[error.status_code],
            )
        return JSONResponse({"detail": error.detail}, status_code=error.status_code)

    async def unavailable(request: Request, _error: Exception) -> JSONResponse:
        LOGGER.warning(
            "rental database unavailable; request_id=%s",
            request.state.request_id,
        )
        return error_response(request, "dependency_unavailable")

    for exc in DATABASE_ERRORS:
        app.add_exception_handler(exc, unavailable)

    @app.get("/health", include_in_schema=False, response_model=None)
    async def health(request: Request) -> Response | dict[str, str]:
        try:
            async with (
                asyncio.timeout(1.5),
                await psycopg.AsyncConnection.connect(
                    host="postgres",
                    dbname="rental",
                    user="rental",
                    password=postgres_password,
                ),
            ):
                await redis.ping()
                client = await broker.get_client()
                await client.jetstream(timeout=1).stream_info(STREAM)
        except (psycopg.OperationalError, RedisError, NatsError, TimeoutError, OSError):
            return error_response(request, "dependency_unavailable")
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @client.get(
        "/rentals/active",
        response_model=ActiveRental,
        tags=["Аренда"],
        summary="Получить активную аренду",
    )
    def active(request: Request, user: Annotated[UUID, driver]) -> dict[str, Any]:
        return store.active(user, request.state.request_id)

    @client.post(
        "/bookings",
        response_model=Booking,
        status_code=201,
        tags=["Бронирование"],
        summary="Забронировать автомобиль",
        description=(
            "Подтверждённое удостоверение обязательно. Бронь действует 10 минут."
        ),
        responses=error_responses(
            ERRORS,
            "validation_error",
            "forbidden",
            "license_unverified",
            "idempotency_conflict",
            "car_unavailable",
            "client_busy",
        ),
    )
    async def book(
        request: Request,
        user: Annotated[UUID, driver],
        key: IdempotencyKey,
        body: BookingInput,
    ) -> JSONResponse:
        operation = operation_for(request, user, key, body.model_dump(mode="json"))
        reply = await workflow.book(
            operation,
            body.car_id,
            request.headers.get("X-Driver-License-Status", ""),
        )
        return mutation_response(request, reply)

    @client.get(
        "/bookings/{booking_id}",
        response_model=Booking,
        tags=["Бронирование"],
        summary="Получить свою бронь",
        responses=error_responses(ERRORS, "validation_error", "not_found"),
    )
    def get_booking(
        request: Request, user: Annotated[UUID, driver], booking_id: UUID
    ) -> dict[str, Any]:
        return store.booking(user, booking_id, request.state.request_id)

    @client.post(
        "/bookings/{booking_id}/cancel",
        response_model=Booking,
        tags=["Бронирование"],
        summary="Отменить бронь",
        responses=error_responses(ERRORS, *RETRY_ERRORS, "booking_inactive"),
    )
    def cancel(
        request: Request,
        user: Annotated[UUID, driver],
        key: IdempotencyKey,
        booking_id: UUID,
        body: Empty,
    ) -> JSONResponse:
        return mutation_response(
            request,
            store.cancel(
                operation_for(request, user, key, body.model_dump(mode="json")),
                booking_id,
            ),
        )

    @client.post(
        "/bookings/{booking_id}/start",
        response_model=Trip,
        status_code=201,
        tags=["Поездки"],
        summary="Открыть автомобиль и начать поездку",
        description=(
            "Поездка начинается после подтверждения открытия автомобилем. "
            "При тайм-ауте повторите запрос с прежним ключом."
        ),
        responses=error_responses(
            ERRORS,
            *RETRY_ERRORS,
            *COMMAND_ERRORS,
            "booking_inactive",
        ),
    )
    async def start(
        request: Request,
        user: Annotated[UUID, driver],
        key: IdempotencyKey,
        booking_id: UUID,
        body: Empty,
    ) -> JSONResponse:
        reply = await workflow.start(
            operation_for(request, user, key, body.model_dump(mode="json")),
            booking_id,
            request.state.received_at,
        )
        return mutation_response(request, reply)

    @client.get(
        "/trips",
        response_model=History,
        tags=["Поездки"],
        summary="Получить историю поездок",
        description="Завершённые поездки отсортированы от новых к старым.",
    )
    def history(user: Annotated[UUID, driver]) -> dict[str, Any]:
        return store.history(user)

    @client.get(
        "/trips/{trip_id}",
        response_model=Trip,
        tags=["Поездки"],
        summary="Получить свою поездку",
        responses=error_responses(ERRORS, "validation_error", "not_found"),
    )
    def get_trip(user: Annotated[UUID, driver], trip_id: UUID) -> dict[str, Any]:
        return store.trip(user, trip_id)

    @client.post(
        "/trips/{trip_id}/wait",
        response_model=Trip,
        tags=["Поездки"],
        summary="Перейти в режим ожидания",
        responses=error_responses(
            ERRORS,
            *RETRY_ERRORS,
            "operation_in_progress",
            "invalid_trip_state",
        ),
    )
    def wait(
        request: Request,
        user: Annotated[UUID, driver],
        key: IdempotencyKey,
        trip_id: UUID,
        body: Empty,
    ) -> JSONResponse:
        return mutation_response(
            request,
            store.change_mode(
                operation_for(request, user, key, body.model_dump(mode="json")),
                trip_id,
                "waiting",
            ),
        )

    @client.post(
        "/trips/{trip_id}/resume",
        response_model=Trip,
        tags=["Поездки"],
        summary="Продолжить движение",
        responses=error_responses(
            ERRORS,
            *RETRY_ERRORS,
            "operation_in_progress",
            "invalid_trip_state",
        ),
    )
    def resume(
        request: Request,
        user: Annotated[UUID, driver],
        key: IdempotencyKey,
        trip_id: UUID,
        body: Empty,
    ) -> JSONResponse:
        return mutation_response(
            request,
            store.change_mode(
                operation_for(request, user, key, body.model_dump(mode="json")),
                trip_id,
                "driving",
            ),
        )

    @client.post(
        "/trips/{trip_id}/finish",
        response_model=Trip,
        tags=["Поездки"],
        summary="Завершить поездку",
        description=(
            "Последний замер должен быть в действующей зоне завершения. "
            "После подтверждения закрытия возвращаются итоговая стоимость и статус "
            "pending."
        ),
        responses=error_responses(
            ERRORS,
            *RETRY_ERRORS,
            *COMMAND_ERRORS,
            "invalid_trip_state",
            "outside_finish_zone",
            "fare_overflow",
            "telemetry_unavailable",
        ),
    )
    async def finish(
        request: Request,
        user: Annotated[UUID, driver],
        key: IdempotencyKey,
        trip_id: UUID,
        body: Empty,
    ) -> JSONResponse:
        reply = await workflow.finish(
            operation_for(request, user, key, body.model_dump(mode="json")), trip_id
        )
        return mutation_response(request, reply)

    @app.post(
        "/payments/webhook",
        response_model=PaymentResult,
        tags=["Оплата"],
        summary="Подтвердить тестовую оплату",
        description=(
            "Передайте итоговую стоимость поездки. Точный повтор с тем же event_id "
            "возвращает прежний результат."
        ),
        responses=error_responses(
            ERRORS,
            "validation_error",
            "payment_event_conflict",
            "payment_not_pending",
            "payment_amount_mismatch",
        ),
    )
    def pay(
        request: Request, _user: Annotated[UUID, operator], body: PaymentInput
    ) -> dict[str, Any]:
        return store.pay(
            request.state.request_id,
            body.event_id,
            body.trip_id,
            body.amount_kopecks,
        )

    app.include_router(client)
    return app


def operation_for(
    request: Request,
    user: UUID,
    key: UUID,
    body: dict[str, Any],
) -> Operation:
    path = request.scope["route"].path.format(
        **{name: UUID(value) for name, value in request.path_params.items()},
    )
    return Operation(user, path, key, request.state.request_id, body)


def error_response(request: Request, code: str) -> JSONResponse:
    return build_error_response(request, ERRORS, code)


def mutation_response(request: Request, reply: Reply) -> JSONResponse:
    if reply.status >= HTTPStatus.BAD_REQUEST:
        return error_response(request, reply.body["code"])
    return JSONResponse(reply.body, status_code=reply.status)


async def expire_periodically(store: RentalStore) -> None:
    while True:
        await asyncio.sleep(2)
        try:
            await run_in_threadpool(store.expire_due)
        except DATABASE_ERRORS as error:
            LOGGER.warning("rental expiry sweep: %s", error)


async def listen_for_expiry(store: RentalStore, redis: Redis) -> None:
    channel = "__keyspace@0__:" + BOOKING_KEY
    while True:
        try:
            async with redis.pubsub(ignore_subscribe_messages=True) as subscription:
                await subscription.psubscribe("__keyspace@0__:rental:*")
                async for item in subscription.listen():
                    key = item["channel"].decode()
                    if item["data"] == b"expired" and key.startswith(channel):
                        try:
                            booking_id = UUID(key.removeprefix(channel))
                        except ValueError:
                            continue
                        await run_in_threadpool(store.expire_due, booking_id)
        except (RedisError, *DATABASE_ERRORS) as error:
            LOGGER.warning("rental expiry subscription: %s", error)
            await asyncio.sleep(1)


async def publish_outbox(store: RentalStore, broker: RentalBroker) -> None:
    while True:
        try:
            if not broker.stream_ready:
                await broker.jetstream()
            rows = await run_in_threadpool(store.unpublished)
            for event_id, subject, body in rows:
                await broker.publish(event_id, subject, body)
                await run_in_threadpool(store.published, event_id)
            await asyncio.sleep(0.25)
        except (NatsError, OSError, *DATABASE_ERRORS) as error:
            LOGGER.warning("rental outbox: %s", error)
            await asyncio.sleep(1)


class ActiveRentalMetrics:
    def __init__(self, store: RentalStore) -> None:
        self.store = store

    def collect(self) -> Iterator[GaugeMetricFamily]:
        try:
            bookings, trips = self.store.active_counts()
        except DATABASE_ERRORS:
            LOGGER.warning("rental active booking and trip metrics unavailable")
            return
        metric = GaugeMetricFamily(
            "rental_active_rentals",
            "Active bookings and trips",
            labels=["stage"],
        )
        metric.add_metric(["booking"], bookings)
        metric.add_metric(["trip"], trips)
        yield metric
