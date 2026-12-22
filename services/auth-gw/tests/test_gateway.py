import asyncio
from secrets import token_hex
from uuid import uuid4

import httpx
import pytest

from auth_gw import main
from auth_gw.access import Account, Role
from auth_gw.tokens import Tokens


def test_gateway_distinguishes_service_denial_from_session_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = token_hex(32)
    tokens = Tokens(secret)
    account = Account(uuid4(), "driver@example.com", "", Role.CLIENT)
    monkeypatch.setenv("AUTH_JWT_SECRET", secret)
    monkeypatch.setenv("POSTGRES_AUTH_PASSWORD", "unused")
    for service in ("FLEET", "RENTAL", "IOT"):
        monkeypatch.setenv(f"AUTH_GW_{service}_TOKEN", f"token-for-{service}")

    async def probe() -> None:
        transport = httpx.MockTransport(
            lambda _: httpx.Response(401, json={"error": {"code": "unauthorized"}}),
        )
        async with httpx.AsyncClient(transport=transport) as downstream:
            with monkeypatch.context() as temporary:
                temporary.setattr(httpx, "AsyncClient", lambda **_: downstream)
                app = main.create_app()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="http://gateway.test",
            ) as client:
                path = "/api/v1/zones"
                response = await client.get(
                    path,
                    headers={"Authorization": f"Bearer {tokens.issue(account)}"},
                )
                assert response.status_code == 503
                error = response.json()["error"]
                assert error["code"] == "dependency_unavailable"
                assert error["request_id"] == response.headers["X-Request-ID"]
                assert (await client.get(path)).status_code == 401

    asyncio.run(probe())
