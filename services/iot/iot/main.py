import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from time import monotonic
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse

from services.api_docs import build_error_response, error_responses
from services.nats_connection import connect_broker
from services.telematics import COMMAND_TOPIC, RAW_TOPIC, Telemetry

from .messaging import IoTMessages
from .store import RedisTelematics

ERRORS = {
    "unauthorized": (401, "Недействительные учётные данные или токен"),
    "forbidden": (403, "Недопустимая роль или отправитель"),
    "not_found": (404, "Ресурс не найден"),
    "method_not_allowed": (405, "Метод не поддерживается"),
    "telemetry_unavailable": (404, "Положение автомобиля недоступно"),
    "validation_error": (422, "Проверьте данные запроса"),
    "dependency_unavailable": (503, "Необходимая зависимость недоступна"),
}
Bearer = Annotated[
    HTTPAuthorizationCredentials | None,
    Depends(HTTPBearer(auto_error=False)),
]


class ApiError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class Permissions:
    def __init__(self, gateway_token: str, rental_token: str) -> None:
        if not gateway_token or not rental_token or gateway_token == rental_token:
            raise ValueError("IoT senders must have distinct service tokens")
        self.gateway_token = gateway_token.encode()
        self.rental_token = rental_token.encode()

    def from_operator(self, request: Request, bearer: Bearer) -> None:
        self.require_sender(bearer, self.gateway_token, self.rental_token)
        if request.headers.get("X-User-Role") != "operator":
            raise ApiError("forbidden")
        try:
            UUID(request.headers.get("X-User-ID", ""))
        except ValueError as error:
            raise ApiError("unauthorized") from error

    def from_rental(self, bearer: Bearer) -> None:
        self.require_sender(bearer, self.rental_token, self.gateway_token)

    def require_sender(
        self,
        bearer: HTTPAuthorizationCredentials | None,
        expected: bytes,
        other: bytes,
    ) -> None:
        if bearer is None:
            raise ApiError("unauthorized")
        presented = bearer.credentials.encode()
        if compare_digest(presented, expected):
            return
        raise ApiError(
            "forbidden" if compare_digest(presented, other) else "unauthorized",
        )


def create_app() -> FastAPI:  # noqa: C901, PLR0915
    store = RedisTelematics()
    permissions = Permissions(
        os.environ["AUTH_GW_IOT_TOKEN"],
        os.environ["RENTAL_IOT_TOKEN"],
    )
    registry = CollectorRegistry()
    accepted = Counter(
        "iot_telemetry_accepted_total",
        "Telemetry samples accepted by IoT",
        registry=registry,
    )
    requests = Counter(
        "iot_http_requests_total",
        "HTTP requests resolved by IoT",
        ("method", "route", "status"),
        registry=registry,
    )
    duration = Histogram(
        "iot_http_request_duration_seconds",
        "Time to return the HTTP response",
        ("method", "route"),
        registry=registry,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            async with (
                await connect_broker("iot") as nats,
                asyncio.TaskGroup() as group,
            ):
                app.state.nats = nats
                messages = IoTMessages(nats, store, accepted)

                async def dispatch(message: Msg) -> None:
                    group.create_task(messages.command(message))

                await nats.subscribe(
                    RAW_TOPIC,
                    queue="iot-telemetry-v1",
                    cb=messages.sample,
                )
                commands = await nats.subscribe(
                    COMMAND_TOPIC,
                    queue="iot-commands-v1",
                    cb=dispatch,
                )
                await nats.flush()
                try:
                    yield
                finally:
                    await commands.unsubscribe()
        finally:
            await store.redis.aclose()

    app = FastAPI(
        title="Телематика каршеринга",
        description=(
            "HTTP отдаёт замеры. Телеметрия и команды устройства передаются через "
            "NATS. "
            "Шлюз передаёт свой сервисный токен, X-User-ID и роль operator."
        ),
        responses=error_responses(
            ERRORS,
            "unauthorized",
            "forbidden",
            "validation_error",
            "telemetry_unavailable",
            "dependency_unavailable",
        ),
        redirect_slashes=False,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def observe(request: Request, call_next: RequestResponseEndpoint) -> Response:
        try:
            request_id = str(UUID(request.headers.get("X-Request-ID", "")))
        except ValueError:
            request_id = str(uuid4())
        request.state.request_id = request_id
        started = monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            matched = request.scope.get("route")
            route = matched.path if matched else "-"
            if route not in ("/health", "/metrics"):
                elapsed = monotonic() - started
                method = "GET" if request.method == "GET" else "other"
                requests.labels(method, route, status).inc()
                duration.labels(method, route).observe(elapsed)
                sys.stdout.write(
                    json.dumps(
                        {
                            "service": "iot",
                            "request_id": request_id,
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
    async def handle_api_error(request: Request, error: ApiError) -> JSONResponse:
        return error_response(request, error.code)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        _error: RequestValidationError,
    ) -> JSONResponse:
        return error_response(request, "validation_error")

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, error: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code)
        if code is not None:
            return error_response(request, code, error.headers)
        return JSONResponse({"detail": error.detail}, error.status_code, error.headers)

    @app.exception_handler(RedisError)
    @app.exception_handler(NatsError)
    async def handle_dependency_error(
        request: Request,
        _error: Exception,
    ) -> JSONResponse:
        return error_response(request, "dependency_unavailable")

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        if not app.state.nats.is_connected or not await store.redis.ping():
            raise ApiError("dependency_unavailable")
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.get(
        "/operator/cars/{car_id}/telemetry",
        tags=["Телеметрия"],
        summary="Получить последний замер автомобиля",
        description="Время последнего принятого замера указано в observed_at.",
        dependencies=[Depends(permissions.from_operator)],
    )
    async def operator_telemetry(car_id: UUID) -> Telemetry:
        telemetry = await store.latest(car_id)
        if telemetry is None:
            raise ApiError("telemetry_unavailable")
        return telemetry

    @app.get(
        "/internal/v1/cars/{car_id}/telemetry",
        tags=["Для сервиса аренды"],
        summary="Получить актуальный замер автомобиля",
        description=(
            "Вызов от сервиса аренды требует его токен. Допустимый возраст замера "
            "составляет 15 секунд."
        ),
        dependencies=[Depends(permissions.from_rental)],
    )
    async def rental_telemetry(car_id: UUID) -> Telemetry:
        telemetry = await store.latest(car_id)
        if telemetry is None or datetime.now(UTC) - telemetry.observed_at > timedelta(
            seconds=15,
        ):
            raise ApiError("telemetry_unavailable")
        return telemetry

    return app


def error_response(
    request: Request,
    code: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return build_error_response(request, ERRORS, code, headers)
