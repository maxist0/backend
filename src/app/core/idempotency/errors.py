"""The idempotency problem codes and the replay carrier."""

from fastapi import Response

from app.core.errors import AppError, BadRequest, Conflict


class IdempotencyKeyInvalidError(BadRequest):
    """400: the `Idempotency-Key` header is malformed or sent twice."""

    code = "idempotency_key_invalid"
    detail = (
        "The Idempotency-Key header must be one value of 16 to 255 characters "
        "(letters, digits and + / = _ . : ~ -), optionally in double quotes."
    )


class IdempotencyKeyInUseError(Conflict):
    """409: a request with this key is still being processed."""

    code = "idempotency_key_in_use"
    detail = "A request with this Idempotency-Key is still being processed."

    def __init__(self) -> None:
        super().__init__(headers={"Retry-After": "1"})


class IdempotencyOutcomeUnknownError(Conflict):
    """409: a request with this key ran, but its response is not available."""

    code = "idempotency_outcome_unknown"
    detail = (
        "A request with this Idempotency-Key was processed, but its result is "
        "not available. Do not retry with this key; read the current state."
    )


class IdempotencyKeyReusedError(AppError):
    """422: the key was used before for a different request."""

    status = 422
    code = "idempotency_key_reused"
    detail = "This Idempotency-Key was used for a different request."


class IdempotentReplayError(Exception):
    """Carries a stored response to the handler that sends it; not a request error.

    Args:
        response: The stored response, rebuilt for this request.
    """

    def __init__(self, response: Response) -> None:
        super().__init__("replay")
        self.response = response
