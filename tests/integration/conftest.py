import os
from collections.abc import Iterator
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import Connection

from tests.integration.test_auth_gateway import (
    operator_headers,
    pace_edge_requests,
    register_driver,
)


@pytest.fixture
def edge() -> Iterator[httpx.Client]:
    with httpx.Client(
        base_url="http://nginx/api/v1/",
        timeout=10,
        event_hooks={"request": [pace_edge_requests]},
    ) as client:
        yield client


@pytest.fixture
def driver(edge: httpx.Client) -> tuple[dict[str, Any], dict[str, str]]:
    return register_driver(edge)


@pytest.fixture
def operator(edge: httpx.Client) -> dict[str, str]:
    return operator_headers(edge)


@pytest.fixture
def fleet_db() -> Iterator[Connection[tuple[Any, ...]]]:
    with psycopg.connect(
        host="postgres",
        dbname="fleet",
        user="fleet",
        password=os.environ["POSTGRES_FLEET_PASSWORD"],
        autocommit=True,
    ) as connection:
        yield connection


@pytest.fixture
def rental_db() -> Iterator[Connection[tuple[Any, ...]]]:
    with psycopg.connect(
        host="postgres",
        dbname="rental",
        user="rental",
        password=os.environ["POSTGRES_RENTAL_PASSWORD"],
        autocommit=True,
    ) as connection:
        yield connection
