import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from hmac import compare_digest
from time import monotonic
from typing import Annotated
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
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
from psycopg import DatabaseError, OperationalError as PostgresOperationalError
from sqlalchemy import URL, create_engine
from sqlalchemy.exc import (
    IntegrityError,
    OperationalError,
    TimeoutError as PoolTimeoutError,
)
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse

from services.api_docs import build_error_response, error_responses
from services.nats_connection import (
    RENTAL_EVENTS_STREAM,
    connect_broker,
    consume_rental_events,
)
from services.telematics import LATEST_TOPIC

from .projections import FleetProjections
from .schemas import (
    CarInput,
    FinishInput,
    FinishResult,
    Items,
    ManagedCar,
    NearbyCar,
    NearbyQuery,
    RentalTerms,
    Tariff,
    TariffInput,
    Zone,
    ZoneInput,
)
from .store import PostgresFleet

DURABLE = "fleet-v1"
ERRORS = {
    "unauthorized": (401, "Недействительные учётные данные или токен"),
    "forbidden": (403, "Недопустимая роль"),
    "not_found": (404, "Ресурс не найден"),
    "method_not_allowed": (405, "Метод не поддерживается"),
    "plate_exists": (409, "Государственный номер уже используется"),
    "validation_error": (422, "Проверьте данные запроса"),
    "dependency_unavailable": (503, "Необходимая зависимость недоступна"),
}
CONSTRAINT_ERRORS = {
    "uq_cars_plate": "plate_exists",
    "fk_cars_tariff": "not_found",
    "ck_zones_polygon": "validation_error",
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
            raise ValueError("Fleet senders must have distinct service tokens")
        self.gateway_token = gateway_token.encode()
        self.rental_token = rental_token.encode()

    def from_gateway(self, role: str) -> Callable[[Request, Bearer], None]:
        def authorize(request: Request, bearer: Bearer) -> None:
            self.require_sender(bearer, self.gateway_token)
            if request.headers.get("X-User-Role") != role:
                raise ApiError("forbidden")
            try:
                UUID(request.headers.get("X-User-ID", ""))
            except ValueError as error:
                raise ApiError("unauthorized") from error

        return authorize

    def from_rental(self, bearer: Bearer) -> None:
        self.require_sender(bearer, self.rental_token)

    def require_sender(
        self,
        bearer: HTTPAuthorizationCredentials | None,
        token: bytes,
    ) -> None:
        if bearer is None:
            raise ApiError("unauthorized")
        presented = bearer.credentials.encode()
        if compare_digest(presented, token):
            return
        other = self.rental_token if token == self.gateway_token else self.gateway_token
        if compare_digest(presented, other):
            raise ApiError("forbidden")
        raise ApiError("unauthorized")


def create_app() -> FastAPI:  # noqa: C901, PLR0915
    database = URL.create(
        "postgresql+psycopg",
        username="fleet",
        password=os.environ["POSTGRES_FLEET_PASSWORD"],
        host="postgres",
        database="fleet",
    )
    engine = create_engine(
        database,
        pool_pre_ping=True,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
    )
    store = PostgresFleet(engine)
    permissions = Permissions(
        os.environ["AUTH_GW_FLEET_TOKEN"],
        os.environ["RENTAL_FLEET_TOKEN"],
    )
    registry = CollectorRegistry()
    requests = Counter(
        "fleet_http_requests_total",
        "HTTP requests resolved by fleet",
        ("method", "route", "status"),
        registry=registry,
    )
    duration = Histogram(
        "fleet_http_request_duration_seconds",
        "Time to return the HTTP response",
        ("method", "route"),
        registry=registry,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            migrations = Config("alembic.ini", ini_section="fleet")
            migrations.attributes["database_url"] = database
            command.upgrade(migrations, "head")
            async with await connect_broker("fleet") as nats:
                app.state.nats = nats
                projections = FleetProjections(store)
                await nats.subscribe(
                    LATEST_TOPIC,
                    queue="fleet-telemetry-v1",
                    cb=projections.update_position,
                )
                await nats.flush()
                consume = asyncio.create_task(
                    consume_rental_events(nats, DURABLE, projections.update_occupancy),
                )
                app.state.consumer = consume
                try:
                    yield
                finally:
                    consume.cancel()
                    await asyncio.gather(consume, return_exceptions=True)
        finally:
            engine.dispose()

    app = FastAPI(
        title="Автопарк каршеринга",
        description=(
            "Запросы шлюза используют его сервисный токен, X-User-ID и X-User-Role. "
            "Сервис аренды обращается к своим маршрутам с отдельным токеном."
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
    client = APIRouter(
        tags=["Автопарк"],
        dependencies=[Depends(permissions.from_gateway("client"))],
    )
    operator = APIRouter(
        prefix="/operator",
        tags=["Управление автопарком"],
        dependencies=[Depends(permissions.from_gateway("operator"))],
    )
    rental = APIRouter(
        prefix="/internal/v1",
        tags=["Для сервиса аренды"],
        dependencies=[Depends(permissions.from_rental)],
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
                method = (
                    request.method
                    if request.method in {"GET", "POST", "PUT"}
                    else "other"
                )
                requests.labels(method, route, status).inc()
                duration.labels(method, route).observe(elapsed)
                sys.stdout.write(
                    json.dumps(
                        {
                            "service": "fleet",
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

    @app.exception_handler(OperationalError)
    @app.exception_handler(PostgresOperationalError)
    @app.exception_handler(PoolTimeoutError)
    @app.exception_handler(TimeoutError)
    @app.exception_handler(NatsError)
    async def handle_dependency_error(
        request: Request,
        _error: Exception,
    ) -> JSONResponse:
        return error_response(request, "dependency_unavailable")

    @app.exception_handler(IntegrityError)
    async def handle_integrity_error(
        request: Request,
        error: IntegrityError,
    ) -> JSONResponse:
        code = (
            CONSTRAINT_ERRORS.get(error.orig.diag.constraint_name or "")
            if isinstance(error.orig, DatabaseError)
            else None
        )
        if code is None:
            raise error
        return error_response(request, code)

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, error: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code)
        if code is not None:
            return error_response(request, code, error.headers)
        return JSONResponse({"detail": error.detail}, error.status_code, error.headers)

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        if not app.state.nats.is_connected or app.state.consumer.done():
            raise ApiError("dependency_unavailable")
        await app.state.nats.jetstream(timeout=1).consumer_info(
            RENTAL_EVENTS_STREAM,
            DURABLE,
        )
        await store.check()
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @client.get(
        "/cars/nearby",
        summary="Найти свободные автомобили",
        description="Машины отсортированы по расстоянию, при равенстве - по car_id.",
        responses=error_responses(ERRORS, "validation_error"),
    )
    def nearby(query: Annotated[NearbyQuery, Query()]) -> Items[NearbyCar]:
        return Items[NearbyCar](
            items=store.nearby(query.lat, query.lon, query.radius_m),
        )

    @client.get("/zones", summary="Получить действующие зоны завершения")
    def zones() -> Items[Zone]:
        return Items[Zone](items=store.zones(enabled_only=True))

    @operator.get("/cars", summary="Получить список автомобилей")
    def managed_cars() -> Items[ManagedCar]:
        return Items[ManagedCar](items=store.cars())

    @operator.put(
        "/cars/{car_id}",
        summary="Создать или обновить автомобиль",
        description=(
            "После первого замера телеметрии положение автомобиля обновляется по её "
            "данным."
        ),
        responses={
            201: {"model": ManagedCar},
            **error_responses(ERRORS, "validation_error", "not_found", "plate_exists"),
        },
    )
    def put_car(car_id: UUID, body: CarInput, response: Response) -> ManagedCar:
        fields = body.model_dump(exclude={"position"})
        row, created = store.put_car(
            {"car_id": car_id, **fields, **body.position.model_dump()},
        )
        response.status_code = 201 if created else 200
        return ManagedCar.model_validate(row)

    @operator.get("/tariffs", summary="Получить список тарифов")
    def tariffs() -> Items[Tariff]:
        return Items[Tariff](items=store.tariffs())

    @operator.put(
        "/tariffs/{tariff_id}",
        summary="Создать или обновить тариф",
        description="Новые ставки действуют для последующих бронирований.",
        responses={
            201: {"model": Tariff},
            **error_responses(ERRORS, "validation_error"),
        },
    )
    def put_tariff(tariff_id: UUID, body: TariffInput, response: Response) -> Tariff:
        row, created = store.put_tariff({"tariff_id": tariff_id, **body.model_dump()})
        response.status_code = 201 if created else 200
        return Tariff.model_validate(row)

    @operator.get("/zones", summary="Получить список зон")
    def managed_zones() -> Items[Zone]:
        return Items[Zone](items=store.zones(enabled_only=False))

    @operator.put(
        "/zones/{zone_id}",
        summary="Создать или обновить зону",
        responses={201: {"model": Zone}, **error_responses(ERRORS, "validation_error")},
    )
    def put_zone(zone_id: UUID, body: ZoneInput, response: Response) -> Zone:
        ring = ", ".join(f"{point.lon} {point.lat}" for point in body.polygon)
        fields = body.model_dump(exclude={"polygon"})
        row, created = store.put_zone(
            {"zone_id": zone_id, **fields, "polygon": f"POLYGON(({ring}))"},
        )
        response.status_code = 201 if created else 200
        return Zone.model_validate(row)

    @rental.get(
        "/cars/{car_id}/rental-terms",
        summary="Получить условия аренды автомобиля",
        responses=error_responses(ERRORS, "validation_error", "not_found"),
    )
    def rental_terms(car_id: UUID) -> RentalTerms:
        row = store.rental_terms(car_id)
        if row is None:
            raise ApiError("not_found")
        return RentalTerms.model_validate(row)

    @rental.post(
        "/zones/finish-check",
        summary="Проверить точку завершения поездки",
        description=(
            "Точка на границе полигона входит в зону. При перекрытии выбирается зона с "
            "наименьшим UUID."
        ),
        responses=error_responses(ERRORS, "validation_error"),
    )
    def finish_check(body: FinishInput) -> FinishResult:
        zone_id = store.finish_zone(body.position.lat, body.position.lon)
        return FinishResult(allowed=zone_id is not None, zone_id=zone_id)

    app.include_router(client)
    app.include_router(operator)
    app.include_router(rental)
    return app


def error_response(
    request: Request,
    code: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return build_error_response(request, ERRORS, code, headers)
