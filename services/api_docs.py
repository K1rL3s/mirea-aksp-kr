from collections.abc import Mapping
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse

REQUEST_ID = "00000000-0000-4000-8000-000000000046"


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: UUID


class ApiErrorBody(BaseModel):
    error: ErrorDetail


def error_responses(
    errors: dict[str, tuple[int, str]], *codes: str
) -> dict[int | str, dict[str, Any]]:
    responses: dict[int | str, dict[str, Any]] = {}
    for code in codes:
        status, message = errors[code]
        response = responses.setdefault(
            status,
            {
                "model": ApiErrorBody,
                "description": message,
                "content": {"application/json": {"examples": {}}},
            },
        )
        examples = response["content"]["application/json"]["examples"]
        examples[code] = {
            "summary": message,
            "value": error_body(code, message, REQUEST_ID),
        }
        if len(examples) > 1:
            response["description"] = "Операция отклонена"
    return responses


def build_error_response(
    request: Request,
    errors: dict[str, tuple[int, str]],
    code: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    status, message = errors[code]
    return JSONResponse(
        error_body(code, message, str(request.state.request_id)),
        status,
        headers,
    )


def error_body(code: str, message: str, request_id: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "request_id": request_id}}
