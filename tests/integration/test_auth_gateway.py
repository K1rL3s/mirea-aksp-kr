import os
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import jwt
import psycopg
import pytest

PASSWORD = "local-driver-password"


def test_registration_login_and_account(edge):
    email = f"driver-{uuid4()}@example.com"
    registration = edge.post(
        "/auth/register", json={"email": f" {email.upper()} ", "password": PASSWORD}
    )
    assert registration.status_code == 201
    user = registration.json()
    assert user == {
        "user_id": str(UUID(user["user_id"])),
        "email": email,
        "role": "client",
        "license_status": "missing",
    }
    with psycopg.connect(
        host="postgres",
        dbname="auth",
        user="auth",
        password=os.environ["POSTGRES_AUTH_PASSWORD"],
    ) as connection:
        password_hash = connection.execute(
            "SELECT password_hash FROM users WHERE email = %s", (email,)
        ).fetchone()[0]
        assert password_hash.startswith("$argon2id$")

    error(
        edge.post("/auth/register", json={"email": email, "password": PASSWORD}),
        409,
        "email_exists",
    )
    error(
        edge.post("/auth/login", json={"email": email, "password": "wrong-pass"}),
        401,
        "unauthorized",
    )

    response = edge.post(
        "/auth/login", json={"email": email.upper(), "password": PASSWORD}
    )
    assert response.status_code == 200
    login = response.json()
    assert login["user"] == user
    assert login["token_type"] == "bearer"
    assert login["expires_in"] == 1800
    claims = jwt.decode(
        login["access_token"],
        os.environ["AUTH_JWT_SECRET"],
        algorithms=["HS256"],
        issuer="auth-gw",
        audience="carsharing-api",
    )
    assert claims["sub"] == user["user_id"]
    assert claims["role"] == "client"
    assert 1790 < claims["exp"] - datetime.now(UTC).timestamp() <= 1800
    account = edge.get("/auth/me", headers=bearer(login["access_token"]))
    assert account.status_code == 200
    assert account.json() == user


@pytest.mark.parametrize(
    "body",
    (
        {"email": "wrong", "password": PASSWORD},
        {"email": "driver@example.com", "password": "short"},
        {"email": "driver@example.com", "password": "x" * 129},
    ),
)
def test_registration_validates_credentials(edge, body):
    error(edge.post("/auth/register", json=body), 422, "validation_error")


def test_protected_route_requires_current_token(edge, driver):
    user, headers = driver
    error(edge.get("/auth/me"), 401, "unauthorized")
    expired_token = jwt.encode(
        {
            "sub": user["user_id"],
            "role": "client",
            "iss": "auth-gw",
            "aud": "carsharing-api",
            "exp": datetime.now(UTC) - timedelta(seconds=1),
        },
        os.environ["AUTH_JWT_SECRET"],
        algorithm="HS256",
    )
    error(edge.get("/auth/me", headers=bearer(expired_token)), 401, "unauthorized")
    assert edge.get("/auth/me", headers=headers).status_code == 200


def test_operator_verifies_current_license(edge, driver, operator):
    user, client = driver
    route = f"/operator/users/{user['user_id']}/license/verification"
    number = str(uuid4().int % 10**10).zfill(10)
    expires_on = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
    license_data = {"number": number, "expires_on": expires_on}
    verification = {"status": "verified", **license_data}
    error(
        edge.put(route, headers=operator, json=verification),
        409,
        "license_unavailable",
    )
    error(edge.put(route, headers=client, json=verification), 403, "forbidden")
    error(
        edge.put(
            "/auth/me/license", headers=client, json={**license_data, "number": 123}
        ),
        422,
        "validation_error",
    )
    pending = edge.put("/auth/me/license", headers=client, json=license_data)
    assert pending.status_code == 200
    assert pending.json() == {"status": "pending", "expires_on": expires_on}
    error(
        edge.put(
            route, headers=operator, json={**verification, "expires_on": "2099-12-31"}
        ),
        409,
        "license_changed",
    )
    verified = edge.put(route, headers=operator, json=verification)
    assert verified.status_code == 200
    assert verified.json() == {"status": "verified", "expires_on": expires_on}
    repeat = edge.put("/auth/me/license", headers=client, json=license_data)
    assert repeat.json() == verified.json()
    account = edge.get("/auth/me", headers=client)
    assert account.json()["license_status"] == "verified"

    expired = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    changed = edge.put(
        "/auth/me/license", headers=client, json={**license_data, "expires_on": expired}
    )
    assert changed.json() == {"status": "expired", "expires_on": expired}
    error(
        edge.put(route, headers=operator, json={**verification, "expires_on": expired}),
        409,
        "license_unavailable",
    )
    assert edge.get("/auth/me", headers=operator).json()["role"] == "operator"
    error(
        edge.put("/auth/me/license", headers=operator, json=license_data),
        403,
        "forbidden",
    )


def test_license_number_can_only_belong_to_one_client(edge, driver):
    _, client = driver
    number = str(uuid4().int % 10**10).zfill(10)
    license_data = {"number": number, "expires_on": "2099-12-31"}
    result = edge.put("/auth/me/license", headers=client, json=license_data)
    assert result.status_code == 200
    _, other = register_driver(edge)
    error(
        edge.put("/auth/me/license", headers=other, json=license_data),
        409,
        "license_in_use",
    )
    assert edge.get("/auth/me", headers=other).json()["license_status"] == "missing"


def test_unavailable_route_owner_returns_contract_error(edge, operator):
    error(edge.get("/openapi.json", headers=operator), 404, "not_found")
    error(
        edge.get(f"/operator/cars/{uuid4()}/telemetry", headers=operator),
        503,
        "dependency_unavailable",
    )


def test_gateway_reports_readiness_and_metrics_internally(edge):
    error(edge.get("/metrics"), 404, "not_found")
    with httpx.Client(base_url="http://auth-gw:8000", timeout=5) as gateway:
        assert gateway.get("/health").json() == {"status": "ok"}
        metrics = gateway.get("/metrics")
        assert metrics.status_code == 200
        assert "auth_gw_http_requests_total" in metrics.text


@pytest.fixture
def edge():
    with httpx.Client(
        base_url="http://nginx/api/v1/",
        timeout=10,
        event_hooks={"request": [pace_edge_requests]},
    ) as client:
        yield client


@pytest.fixture
def driver(edge):
    return register_driver(edge)


@pytest.fixture
def operator(edge):
    return operator_headers(edge)


def pace_edge_requests(request):
    time.sleep(0.11)


def register_driver(edge):
    credentials = {"email": f"driver-{uuid4()}@example.com", "password": PASSWORD}
    registration = edge.post("/auth/register", json=credentials)
    assert registration.status_code == 201
    login = edge.post("/auth/login", json=credentials)
    assert login.status_code == 200
    return registration.json(), bearer(login.json()["access_token"])


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def error(response, status, code):
    assert response.status_code == status
    error_data = response.json()["error"]
    assert error_data["code"] == code
    assert error_data["message"]
    assert error_data["request_id"] == str(UUID(response.headers["X-Request-ID"]))


def operator_headers(edge):
    login = edge.post(
        "/auth/login",
        json={
            "email": os.environ["AUTH_OPERATOR_EMAIL"],
            "password": os.environ["AUTH_OPERATOR_PASSWORD"],
        },
    )
    assert login.status_code == 200
    assert login.json()["user"]["role"] == "operator"
    return bearer(login.json()["access_token"])
