from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

import httpx
from fastapi import FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool

from .access import Access, ApiError, Role
from .tokens import Tokens

API_PREFIX = "/api/v1"


@dataclass(frozen=True)
class Upstream:
    url: str
    token: str


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    owner: str
    role: Role = Role.CLIENT


ROUTES = (
    Route("GET", "/cars/nearby", "fleet"),
    Route("GET", "/zones", "fleet"),
    Route("GET", "/rentals/active", "rental"),
    Route("POST", "/bookings", "rental"),
    Route("GET", "/bookings/{booking_id}", "rental"),
    Route("POST", "/bookings/{booking_id}/cancel", "rental"),
    Route("POST", "/bookings/{booking_id}/start", "rental"),
    Route("GET", "/trips/{trip_id}", "rental"),
    Route("POST", "/trips/{trip_id}/wait", "rental"),
    Route("POST", "/trips/{trip_id}/resume", "rental"),
    Route("POST", "/trips/{trip_id}/finish", "rental"),
    Route("GET", "/trips", "rental"),
    Route("GET", "/operator/cars", "fleet", Role.OPERATOR),
    Route("PUT", "/operator/cars/{car_id}", "fleet", Role.OPERATOR),
    Route("GET", "/operator/cars/{car_id}/telemetry", "iot", Role.OPERATOR),
    Route("GET", "/operator/tariffs", "fleet", Role.OPERATOR),
    Route("PUT", "/operator/tariffs/{tariff_id}", "fleet", Role.OPERATOR),
    Route("GET", "/operator/zones", "fleet", Role.OPERATOR),
    Route("PUT", "/operator/zones/{zone_id}", "fleet", Role.OPERATOR),
    Route("POST", "/payments/webhook", "rental", Role.OPERATOR),
)


class Gateway:
    def __init__(
        self,
        http: httpx.AsyncClient,
        access: Access,
        tokens: Tokens,
        upstreams: dict[str, Upstream],
    ) -> None:
        self.http = http
        self.access = access
        self.tokens = tokens
        self.upstreams = upstreams

    def add_routes(self, app: FastAPI) -> None:
        for route in ROUTES:
            app.add_api_route(
                API_PREFIX + route.path,
                self.handler(route),
                methods=[route.method],
                include_in_schema=False,
            )

    def handler(self, route: Route) -> Callable[[Request], Awaitable[Response]]:
        async def proxy(request: Request) -> Response:
            return await self.forward(route, request)

        return proxy

    async def forward(self, route: Route, request: Request) -> Response:
        user_id, role = self.tokens.identify(
            request.headers.get("Authorization"),
            route.role,
        )
        try:
            path = route.path.format(
                **{name: UUID(value) for name, value in request.path_params.items()},
            )
        except ValueError as error:
            raise ApiError("validation_error") from error

        upstream = self.upstreams[route.owner]
        headers = {
            "Authorization": f"Bearer {upstream.token}",
            "X-Request-ID": request.state.request_id,
            "X-User-ID": str(user_id),
            "X-User-Role": role,
        }
        if route.method == "POST" and route.path == "/bookings":
            account = await run_in_threadpool(self.access.require_account, user_id)
            headers["X-Driver-License-Status"] = account.license_status
        for name in ("Content-Type", "Idempotency-Key"):
            if name in request.headers:
                headers[name] = request.headers[name]
        url = httpx.URL(
            upstream.url + path,
            query=request.scope["query_string"] or None,
        )
        outbound = httpx.Request(
            route.method,
            url,
            headers=headers,
            content=await request.body(),
        )
        try:
            received = await self.http.send(outbound)
        except httpx.RequestError as error:
            raise ApiError("dependency_unavailable") from error
        if received.status_code == httpx.codes.UNAUTHORIZED:
            raise ApiError("dependency_unavailable")
        response_headers = {}
        if "Content-Type" in received.headers:
            response_headers["Content-Type"] = received.headers["Content-Type"]
        return Response(received.content, received.status_code, response_headers)
