import json
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from starlette.routing import compile_path

from auth_gw.access import Role
from auth_gw.gateway import API_PREFIX, ROUTES
from auth_gw.main import create_app as auth_app
from fleet.main import create_app as fleet_app
from iot.main import create_app as iot_app
from rental.main import create_app as rental_app
from services.api_docs import error_responses

AUTH_OPERATIONS = (
    ("post", "/auth/register", "public"),
    ("post", "/auth/login", "public"),
    ("get", "/auth/me", "authenticated"),
    ("put", "/auth/me/license", Role.CLIENT),
    ("put", "/operator/users/{user_id}/license/verification", Role.OPERATOR),
)
ACCESS = {
    "public": "Без токена",
    "authenticated": "JWT клиента или оператора",
    Role.CLIENT: "JWT клиента",
    Role.OPERATOR: "JWT оператора",
}
TAGS = (
    ("Учётная запись", "Регистрация, вход и профиль"),
    ("Удостоверения", "Подача и проверка сведений"),
    ("Автопарк", "Поиск свободных машин и зон завершения"),
    ("Бронирование", "Создание, просмотр и отмена брони"),
    ("Аренда", "Восстановление активной брони или поездки"),
    ("Поездки", "Открытие автомобиля, режим ожидания, завершение и история"),
    ("Управление автопарком", "Автомобили, тарифы и зоны"),
    ("Телеметрия", "Последний замер автомобиля"),
    ("Оплата", "Уведомление платёжной заглушки"),
)
COMMON_ERRORS = {
    "401": ("Unauthorized", "unauthorized"),
    "403": ("Forbidden", "forbidden"),
    "404": ("NotFound", "not_found"),
    "422": ("ValidationError", "validation_error"),
    "429": ("RateLimited", "rate_limited"),
    "503": ("Unavailable", "dependency_unavailable"),
    "504": ("VehicleTimeout", "vehicle_timeout"),
}
EXAMPLES_PATH = Path("docs/contracts/rest-examples.json")


def public_schema() -> dict[str, Any]:
    native = {
        "auth-gw": auth_app().openapi(),
        "fleet": fleet_app().openapi(),
        "rental": rental_app().openapi(),
        "iot": iot_app().openapi(),
    }
    paths: dict[str, dict[str, Any]] = {}
    schemas: dict[str, Any] = {}
    shared_responses: dict[str, Any] = {}
    documents = json.loads(EXAMPLES_PATH.read_text(encoding="utf-8"))
    examples = [
        (request["method"].lower(), urlsplit(request["path"]), exchange)
        for exchange in documents.values()
        if (request := exchange.get("request"))
        and HTTPStatus.OK
        <= exchange["response"]["status"]
        < HTTPStatus.MULTIPLE_CHOICES
    ]

    operations = [
        ("auth-gw", method, path, access) for method, path, access in AUTH_OPERATIONS
    ] + [
        (route.owner, route.method.lower(), route.path, route.role) for route in ROUTES
    ]
    for owner, method, path, access in operations:
        public_path = API_PREFIX + path
        native_path = public_path if owner == "auth-gw" else path
        source = native[owner]
        operation = source["paths"][native_path][method]
        operation["x-access"] = access
        operation["security"] = [] if access == "public" else [{"UserJWT": []}]
        description = operation.get("description", "")
        operation["description"] = f"Доступ: {ACCESS[access]}." + (
            f"\n\n{description}" if description else ""
        )
        if "parameters" in operation:
            operation["parameters"] = [
                parameter
                for parameter in operation["parameters"]
                if parameter["in"] != "header"
                or parameter["name"].lower() == "idempotency-key"
            ]
        if not (operation.get("parameters") or "requestBody" in operation):
            operation["responses"].pop("422", None)
        pattern, _, _ = compile_path(public_path)
        for example_method, url, exchange in examples:
            if example_method == method and (match := pattern.fullmatch(url.path)):
                add_examples(
                    operation,
                    exchange,
                    dict(parse_qsl(url.query)),
                    match.groupdict(),
                )
                break
        operation = copy_refs(
            operation,
            owner,
            source["components"]["schemas"],
            schemas,
        )
        public_responses(operation["responses"], shared_responses)
        paths.setdefault(public_path, {})[method] = operation

    return {
        "openapi": native["auth-gw"]["openapi"],
        "info": {
            "title": "API каршеринга",
            "version": "1.0",
            "description": (
                "Войдите и вставьте `access_token` через **Authorize**. Выбор роли "
                "фильтрует операции.\n\n"
                "Координаты в градусах WGS 84, расстояния в метрах, суммы в копейках, "
                "время в UTC.\n\n"
                "Укажите UUID в `Idempotency-Key` для команды аренды и её повтора."
            ),
        },
        "tags": [
            {"name": name, "description": description} for name, description in TAGS
        ],
        "paths": paths,
        "components": {
            "schemas": schemas,
            "responses": shared_responses,
            "headers": {
                "RequestId": {
                    "description": "Идентификатор запроса для поиска в журналах",
                    "schema": {"type": "string", "format": "uuid"},
                },
            },
            "securitySchemes": {
                "UserJWT": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
            },
        },
    }


def copy_refs(
    value: Any,
    owner: str,
    source: dict[str, Any],
    components: dict[str, Any],
) -> Any:
    if isinstance(value, list):
        return [copy_refs(item, owner, source, components) for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" in value:
        name = value["$ref"].rsplit("/", 1)[-1]
        public_name = {"ApiErrorBody": "ApiError", "ErrorDetail": "ErrorDetail"}.get(
            name,
            f"{owner}.{name}",
        )
        if public_name not in components:
            components[public_name] = {}
            components[public_name] = copy_refs(source[name], owner, source, components)
        return {**value, "$ref": f"#/components/schemas/{public_name}"}
    return {
        name: copy_refs(item, owner, source, components) for name, item in value.items()
    }


def add_examples(
    operation: dict[str, Any],
    exchange: dict[str, Any],
    query: dict[str, str],
    path_values: dict[str, str],
) -> None:
    request, response = exchange["request"], exchange["response"]
    if "body" in request:
        operation["requestBody"]["content"]["application/json"]["example"] = request[
            "body"
        ]
    operation["responses"][str(response["status"])]["content"]["application/json"][
        "example"
    ] = response["body"]
    for parameter in operation.get("parameters", []):
        name = parameter["name"]
        if parameter["in"] == "query" and name in query:
            value: str | float = query[name]
            parameter_type = parameter["schema"]["type"]
            if parameter_type == "integer":
                value = int(value)
            elif parameter_type == "number":
                value = float(value)
            parameter["example"] = value
        elif parameter["in"] == "path":
            parameter["example"] = path_values[name]
        elif name in request.get("headers", {}):
            parameter["example"] = request["headers"][name]


def public_responses(responses: dict[str, Any], shared: dict[str, Any]) -> None:
    limited = error_responses(
        {"rate_limited": (429, "Превышен лимит запросов")},
        "rate_limited",
    )[429]
    del limited["model"]
    limited["content"]["application/json"]["schema"] = {
        "$ref": "#/components/schemas/ApiError",
    }
    responses["429"] = limited
    for response in responses.values():
        response.setdefault("headers", {})["X-Request-ID"] = {
            "$ref": "#/components/headers/RequestId",
        }
    for status, (name, code) in COMMON_ERRORS.items():
        if status not in responses:
            continue
        response = responses[status]
        examples = response["content"]["application/json"]["examples"]
        if list(examples) != [code]:
            continue
        if status == "403":
            response["description"] = "Недопустимая роль"
            examples[code]["summary"] = response["description"]
            examples[code]["value"]["error"]["message"] = response["description"]
        shared.setdefault(name, response)
        responses[status] = {"$ref": f"#/components/responses/{name}"}


if __name__ == "__main__":
    print(json.dumps(public_schema(), ensure_ascii=False, separators=(",", ":")))  # noqa: T201
