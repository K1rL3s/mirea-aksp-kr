import json
import os
import re
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import date
from http import HTTPStatus
from time import monotonic
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

import httpx
from alembic import command
from alembic.config import Config
from email_validator import validate_email
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import URL, create_engine
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse

from services.api_docs import build_error_response, error_responses

from .access import Access, Account, ApiError, License, Role
from .gateway import API_PREFIX, Gateway, Upstream
from .store import PostgresAccounts
from .tokens import TOKEN_LIFETIME, Tokens

ERRORS = {
    "unauthorized": (401, "Недействительные учётные данные или токен"),
    "forbidden": (403, "Недопустимая роль"),
    "not_found": (404, "Ресурс не найден"),
    "method_not_allowed": (405, "Метод не поддерживается"),
    "email_exists": (409, "Адрес электронной почты уже используется"),
    "license_in_use": (409, "Удостоверение уже используется"),
    "license_unavailable": (
        409,
        "Сведения об удостоверении отсутствуют или срок истёк",
    ),
    "license_changed": (409, "Сведения об удостоверении изменились"),
    "validation_error": (422, "Проверьте данные запроса"),
    "dependency_unavailable": (503, "Необходимая зависимость недоступна"),
}


class Credentials(BaseModel):
    email: Annotated[
        str,
        Field(description="Адрес электронной почты", examples=["driver@example.com"]),
    ]
    password: Annotated[
        str,
        Field(min_length=8, max_length=128, examples=["Demo-pass-123"]),
    ]

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return validate_email(
            value.strip().lower(),
            check_deliverability=False,
        ).normalized.lower()


class LicenseInput(BaseModel):
    number: Annotated[
        str,
        Field(
            pattern=r"^[0-9]{10}$",
            description="Десять цифр",
            examples=["0000000001"],
        ),
    ]
    expires_on: Annotated[
        date,
        Field(
            description="Последний день действия, ГГГГ-ММ-ДД",
            examples=["2028-11-18"],
        ),
    ]

    @field_validator("expires_on", mode="before")
    @classmethod
    def require_iso_date(cls, value: object) -> object:
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
            value,
        ):
            raise ValueError("Введите дату в формате ГГГГ-ММ-ДД")
        return value


class VerificationInput(LicenseInput):
    status: Literal["verified"]


class UserResponse(BaseModel):
    user_id: UUID
    email: str
    role: Role
    license_status: Literal["missing", "pending", "verified", "expired"]

    @classmethod
    def from_account(cls, account: Account) -> Self:
        return cls(
            user_id=account.user_id,
            email=account.email,
            role=account.role,
            license_status=account.license_status,
        )


class LoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: Annotated[int, Field(description="Срок действия токена в секундах")] = (
        TOKEN_LIFETIME
    )
    user: UserResponse


class LicenseResponse(BaseModel):
    status: Literal["pending", "verified", "expired"]
    expires_on: date

    @classmethod
    def from_license(cls, license: License) -> Self:
        return cls(status=license.current_status, expires_on=license.expires_on)


def create_app() -> FastAPI:  # noqa: C901, PLR0915
    database = URL.create(
        "postgresql+psycopg",
        username="auth",
        password=os.environ["POSTGRES_AUTH_PASSWORD"],
        host="postgres",
        database="auth",
    )
    engine = create_engine(
        database,
        pool_pre_ping=True,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
    )
    accounts = PostgresAccounts(engine)
    access = Access(accounts)
    tokens = Tokens(os.environ["AUTH_JWT_SECRET"])
    upstreams = {
        service: Upstream(
            os.environ.get(f"{service.upper()}_URL", f"http://{service}:8000"),
            os.environ[f"AUTH_GW_{service.upper()}_TOKEN"],
        )
        for service in ("fleet", "rental", "iot")
    }
    if len({upstream.token for upstream in upstreams.values()}) != len(upstreams):
        raise ValueError("Each auth-gw recipient must have its own service token")
    http = httpx.AsyncClient(timeout=httpx.Timeout(10, connect=2), trust_env=False)
    gateway = Gateway(http, access, tokens, upstreams)
    registry = CollectorRegistry()
    requests = Counter(
        "auth_gw_http_requests_total",
        "HTTP requests resolved by auth-gw",
        ("method", "route", "status"),
        registry=registry,
    )
    duration = Histogram(
        "auth_gw_http_request_duration_seconds",
        "Time to return the HTTP response",
        ("method", "route"),
        registry=registry,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            migrations = Config("alembic.ini", ini_section="auth")
            migrations.attributes["database_url"] = database
            command.upgrade(migrations, "head")
            operator = Credentials(
                email=os.environ["AUTH_OPERATOR_EMAIL"],
                password=os.environ["AUTH_OPERATOR_PASSWORD"],
            )
            access.seed_operator(operator.email, operator.password)
            yield
        finally:
            await http.aclose()
            engine.dispose()

    app = FastAPI(
        title="Доступ и шлюз каршеринга",
        description=(
            "Учётные записи и удостоверения. Маршруты остальных сервисов описаны в "
            "публичном Swagger UI шлюза."
        ),
        responses=error_responses(ERRORS, "dependency_unavailable"),
        redirect_slashes=False,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def observe(request: Request, call_next: RequestResponseEndpoint) -> Response:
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
                            "service": "auth-gw",
                            "request_id": request_id,
                            "method": request.method,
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
    @app.exception_handler(PoolTimeoutError)
    async def handle_database_error(
        request: Request, _error: Exception
    ) -> JSONResponse:
        return error_response(request, "dependency_unavailable")

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, error: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code)
        if code:
            return error_response(request, code, error.headers)
        return JSONResponse(
            {"detail": error.detail},
            status_code=error.status_code,
            headers=error.headers,
        )

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        await accounts.check()
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.post(
        f"{API_PREFIX}/auth/register",
        status_code=201,
        tags=["Учётная запись"],
        summary="Зарегистрировать клиента",
        responses=error_responses(ERRORS, "validation_error", "email_exists"),
    )
    def register(body: Credentials) -> UserResponse:
        return UserResponse.from_account(access.register(body.email, body.password))

    @app.post(
        f"{API_PREFIX}/auth/login",
        tags=["Учётная запись"],
        summary="Получить JWT",
        responses=error_responses(ERRORS, "validation_error", "unauthorized"),
    )
    def login(body: Credentials) -> LoginResponse:
        account = access.login(body.email, body.password)
        return LoginResponse(
            access_token=tokens.issue(account),
            user=UserResponse.from_account(account),
        )

    @app.get(
        f"{API_PREFIX}/auth/me",
        tags=["Учётная запись"],
        summary="Получить свой профиль",
        responses=error_responses(ERRORS, "unauthorized"),
    )
    def me(authorization: Authorization = None) -> UserResponse:
        user_id, _ = tokens.identify(authorization, Role.CLIENT, Role.OPERATOR)
        return UserResponse.from_account(access.require_account(user_id))

    @app.put(
        f"{API_PREFIX}/auth/me/license",
        tags=["Удостоверения"],
        summary="Указать сведения об удостоверении",
        description="Изменение номера или срока переводит удостоверение в pending.",
        responses=error_responses(
            ERRORS,
            "unauthorized",
            "forbidden",
            "validation_error",
            "license_in_use",
        ),
    )
    def submit_license(
        body: LicenseInput,
        authorization: Authorization = None,
    ) -> LicenseResponse:
        user_id, _ = tokens.identify(authorization, Role.CLIENT)
        return LicenseResponse.from_license(
            access.submit_license(user_id, body.number, body.expires_on),
        )

    @app.put(
        f"{API_PREFIX}/operator/users/{{user_id}}/license/verification",
        tags=["Удостоверения"],
        summary="Подтвердить удостоверение клиента",
        description=(
            "Укажите номер и срок из заявления клиента. Новые удостоверения стенда "
            "содержат вымышленные сведения."
        ),
        responses=error_responses(
            ERRORS,
            "unauthorized",
            "forbidden",
            "validation_error",
            "license_unavailable",
            "license_changed",
        ),
    )
    def verify_license(
        user_id: UUID,
        body: VerificationInput,
        authorization: Authorization = None,
    ) -> LicenseResponse:
        tokens.identify(authorization, Role.OPERATOR)
        return LicenseResponse.from_license(
            access.verify_license(user_id, body.number, body.expires_on),
        )

    gateway.add_routes(app)
    return app


def error_response(
    request: Request,
    code: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    if ERRORS[code][0] == HTTPStatus.UNAUTHORIZED:
        headers = {**(headers or {}), "WWW-Authenticate": "Bearer"}
    return build_error_response(request, ERRORS, code, headers)


def user_authorization(
    request: Request,
    _credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(
            HTTPBearer(scheme_name="UserJWT", bearerFormat="JWT", auto_error=False)
        ),
    ],
) -> str | None:
    return request.headers.get("Authorization")


Authorization = Annotated[str | None, Depends(user_authorization)]
