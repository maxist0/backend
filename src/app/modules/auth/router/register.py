"""Route `POST /auth/register`: a new account."""

from fastapi import APIRouter, Request, status

from app.core import (
    DbSession,
    RateLimitedError,
    by_ip,
    get_logger,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.errors import (
    UserExistsError,
)
from app.modules.auth.schemas import (
    RegisterRequest,
)
from app.modules.users import (
    Idempotent,
)
from app.modules.users.schemas import UserResponse
from app.modules.users.service import user_to_response

logger = get_logger(__name__)
router = APIRouter()


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    summary="Register an account",
    dependencies=[rate_limit("auth.register.ip", "5/hour", key=by_ip), Idempotent],
    responses=problem_responses(UserExistsError, 422, RateLimitedError),
)
async def register(
    body: RegisterRequest, request: Request, db: DbSession
) -> UserResponse:
    """Create an account and send a verification email to its address.

    The account can sign in right away; the address stays unverified until
    the link in the email is used. At most 5 registrations per hour from one
    client address; more get 429 with `Retry-After`.
    """
    user = await service.register_user(
        db=db,
        username=body.username,
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        request=request,
    )
    return user_to_response(user)
