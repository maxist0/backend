"""Wiring into the app: the replay handler and the OpenAPI text of marked routes.

Modules write only the marker; this step adds the header and the
idempotency errors to every marked operation.
"""

import re
from collections.abc import Sequence
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts
from starlette.routing import BaseRoute

from app.core.errors import problem_responses
from app.core.idempotency.errors import (
    IdempotencyKeyInUseError,
    IdempotencyKeyInvalidError,
    IdempotencyKeyReusedError,
    IdempotencyOutcomeUnknownError,
    IdempotentReplayError,
)
from app.core.idempotency.guard import GUARDS, IDEMPOTENCY_KEY_HEADER
from app.core.registry import CORE_RUNTIME_SETTINGS, IDEMPOTENCY_RETENTION_HOURS

_CODE = re.compile(r"`([a-z0-9_]+)`")


def marks_idempotent(dependant: Dependant) -> bool:
    """Whether a route's dependency tree contains an `idempotent` guard."""
    if dependant.call in GUARDS:
        return True
    return any(marks_idempotent(sub) for sub in dependant.dependencies)


def _retention_text() -> str:
    """The retention as the declaration states it; the value itself is runtime."""
    (setting,) = (
        s for s in CORE_RUNTIME_SETTINGS if s.name == IDEMPOTENCY_RETENTION_HOURS
    )
    return (
        f"Keys are kept for at least {setting.minimum} hour, {setting.default} hours "
        "by default"
    )


def _header_parameter() -> dict[str, Any]:
    # Any: an OpenAPI parameter object is arbitrary JSON.
    return {
        "name": IDEMPOTENCY_KEY_HEADER,
        "in": "header",
        "required": False,
        "schema": {"type": "string"},
        "description": (
            "Optional. A unique value per intended operation (a UUID), 16 to 255 "
            "characters of letters, digits and `+ / = _ . : ~ -`, bare or as a "
            "quoted string. A retry with the same key and the same request gets "
            "the stored response with `Idempotent-Replayed: true` instead of "
            f"running again. {_retention_text()}; use a new key whenever the "
            "request changes."
        ),
    }


def merge_error_responses(operation: dict[str, Any]) -> None:
    """Add the idempotency problem codes to an OpenAPI operation's responses.

    A status the route documents already gets the codes appended to its
    description; a new status gets a `problem_responses` entry.

    Args:
        operation: The operation object, changed in place. Any: OpenAPI
            JSON is arbitrary.
    """
    responses: dict[str, Any] = operation.setdefault("responses", {})
    for error in (
        IdempotencyKeyInvalidError,
        IdempotencyKeyInUseError,
        IdempotencyOutcomeUnknownError,
        IdempotencyKeyReusedError,
    ):
        entry = responses.setdefault(
            str(error.status), problem_responses(error)[error.status]
        )
        codes = _CODE.findall(entry.get("description", ""))
        if error.code not in codes:
            codes.append(error.code)
        entry["description"] = f"{HTTPStatus(error.status).phrase}: " + ", ".join(
            f"`{code}`" for code in codes
        )
    operation["responses"] = dict(sorted(responses.items()))


def document_idempotent_routes(
    schema: dict[str, Any], routes: Sequence[BaseRoute]
) -> None:
    """Add the header and the idempotency errors to every marked operation.

    Args:
        schema: The generated OpenAPI document, changed in place.
        routes: The app's routes.
    """
    paths: dict[str, Any] = schema.get("paths", {})
    for context in iter_route_contexts(routes):
        dependant: Dependant | None = getattr(context, "dependant", None)
        path = context.path_format
        if dependant is None or path is None or not marks_idempotent(dependant):
            continue
        for method in sorted(context.methods or ()):
            operation = paths.get(path, {}).get(method.lower())
            if operation is None:
                continue
            operation.setdefault("parameters", []).append(_header_parameter())
            merge_error_responses(operation)


async def _replay(_request: Request, exc: IdempotentReplayError) -> Response:
    return exc.response


def register_idempotency(app: FastAPI) -> None:
    """Install the replay handler and the OpenAPI step on `app`.

    Called by `create_app` after `register_error_handlers`.
    """
    app.exception_handler(IdempotentReplayError)(_replay)
    generate_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        first = app.openapi_schema is None
        schema = generate_openapi()
        if first:
            document_idempotent_routes(schema, app.routes)
        return schema

    # Assigning `app.openapi` is FastAPI's documented extension point.
    app.openapi = openapi
