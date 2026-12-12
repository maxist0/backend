"""Generated requests against every operation of the API contract (Schemathesis).

Schemathesis builds valid and invalid requests from the committed contract
(`tests/unit/core/openapi_snapshot.json`; the unit suite keeps it equal to the
app's document) and checks every answer: no 5xx, only documented status codes,
content types and headers, bodies that match their schema, and invalid input
rejected with a 4xx. The requests go through the suite's own `TestClient`, so
the app runs on the test event loop with in-process tasks, like every other
integration test; Schemathesis only generates and judges.

The client is signed in as one user per operation. Rate limits are off, so
the examples reach the code behind them. The number of examples follows the
Hypothesis profile (`HYPOTHESIS_PROFILE`; see `tests/conftest.py`).
"""

from typing import Any

import pytest
import requests
import schemathesis
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, settings
from schemathesis.checks import CheckFunction, not_a_server_error
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    negative_data_rejection,
    response_headers_conformance,
    response_schema_conformance,
    status_code_conformance,
)

from tests.helpers import BACKEND_DIR, bearer, register_and_login

schema = schemathesis.openapi.from_path(
    BACKEND_DIR / "tests" / "unit" / "core" / "openapi_snapshot.json"
)

# Checks that judge one answer. Checks that send requests of their own
# (`ignored_auth`, `unsupported_method`) would bypass this client.
CHECKS: list[CheckFunction] = [
    not_a_server_error,
    status_code_conformance,
    content_type_conformance,
    response_headers_conformance,
    response_schema_conformance,
    negative_data_rejection,
]


def _text(value: str | bytes) -> str:
    # Header values travel as latin-1 (RFC 9110 section 5.5).
    return value if isinstance(value, str) else value.decode("latin-1")


@schema.parametrize()
@settings(
    deadline=None,
    # One client and one signed-in user serve all examples of an operation.
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@pytest.mark.usefixtures("without_rate_limits")
def test_every_answer_matches_the_contract(
    # Any: the OpenAPI operation type takes four schema type parameters.
    case: schemathesis.Case[Any],
    client: TestClient,
) -> None:
    if "Authorization" not in client.headers:
        client.headers.update(bearer(register_and_login(client, username="fuzzer")))
    sent = requests.Request(
        **case.as_transport_kwargs(base_url=str(client.base_url))
    ).prepare()
    # Serialised bodies are bytes or text; a stream would not be replayable.
    assert sent.body is None or isinstance(sent.body, bytes | str)

    response = client.request(
        sent.method or "GET",
        sent.url or "",
        headers={name: _text(value) for name, value in sent.headers.items()},
        content=sent.body,
    )

    case.validate_response(response, checks=CHECKS)
