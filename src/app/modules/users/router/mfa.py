"""Routes under `/users/me/mfa`: the signed-in user's MFA methods and recovery codes.

None is `Idempotent`: the answers carry a secret or recovery codes, or spend
a code; see `documentation/authentication.md#mfa`.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    TokenData,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.users import service
from app.modules.users.dependencies import (
    CurrentUser,
    by_user,
    get_current_token_data,
)
from app.modules.users.errors import (
    MfaMethodExistsError,
    MfaMethodNotFoundError,
    MfaNotEnabledError,
    NoPendingMfaMethodError,
    PasswordChangeRequiredError,
    PlatformRoleRequiresMfaError,
    WrongMfaCodeError,
    WrongPasswordError,
)
from app.modules.users.schemas import (
    ConfirmTotpRequest,
    MfaMethodResponse,
    MfaOverviewResponse,
    MfaProofRequest,
    RecoveryCodesResponse,
    StartTotpRequest,
    TotpEnrollmentResponse,
)

router = APIRouter()


@router.get(
    "/me/mfa",
    status_code=status.HTTP_200_OK,
    summary="Show the MFA setup",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError),
)
async def get_my_mfa(db: DbSession, current_user: CurrentUser) -> MfaOverviewResponse:
    """List the signed-in user's MFA methods.

    Also says how many recovery codes are unused and which methods can
    still be set up (`enrollable_methods`).
    """
    overview = await service.get_mfa_overview(db, current_user.id)
    return MfaOverviewResponse(
        methods=[
            MfaMethodResponse.model_validate(method, from_attributes=True)
            for method in overview.methods
        ],
        recovery_codes_remaining=overview.recovery_codes_remaining,
        enrollable_methods=list(overview.enrollable_methods),
    )


@router.post(
    "/me/mfa/totp",
    status_code=status.HTTP_201_CREATED,
    summary="Start setting up an authenticator app",
    dependencies=[rate_limit("users.mfa_setup.user", "5/15 minutes", key=by_user)],
    responses=problem_responses(
        WrongPasswordError,
        MfaMethodExistsError,
        Unauthorized,
        PasswordChangeRequiredError,
        422,
        RateLimitedError,
    ),
)
async def start_my_totp(
    body: StartTotpRequest,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> TotpEnrollmentResponse:
    """Create a TOTP secret for an authenticator app; requires the current password.

    Show `otpauth_uri` as a QR code (and `secret` for manual entry), then
    send one code of the app to `POST /users/me/mfa/totp/confirm`. Until
    then the account signs in without it; a new request replaces an
    unconfirmed secret, and one left unconfirmed is deleted after a day.
    409 `mfa_method_exists` if an authenticator app is set up already. At
    most 5 attempts per 15 minutes per user; more get 429 with `Retry-After`.
    """
    enrollment = await service.start_totp_enrollment(
        db, current_user, body.current_password, body.label, request
    )
    return TotpEnrollmentResponse(
        method_id=enrollment.method_id,
        secret=enrollment.secret,
        otpauth_uri=enrollment.otpauth_uri,
    )


@router.post(
    "/me/mfa/totp/confirm",
    status_code=status.HTTP_200_OK,
    summary="Finish setting up the authenticator app",
    dependencies=[rate_limit("users.mfa_confirm.user", "10/15 minutes", key=by_user)],
    responses=problem_responses(
        NoPendingMfaMethodError,
        WrongMfaCodeError,
        Unauthorized,
        PasswordChangeRequiredError,
        422,
        RateLimitedError,
    ),
)
async def confirm_my_totp(
    body: ConfirmTotpRequest,
    request: Request,
    db: DbSession,
    token_data: Annotated[TokenData, Depends(get_current_token_data)],
    current_user: CurrentUser,
) -> RecoveryCodesResponse:
    """Turn on the authenticator app with one of its current codes.

    From now on signing in needs a code. Every other session of the user is
    signed out; the calling session stays. The answer holds the recovery
    codes, shown only once (empty if the account kept unused codes). 400
    `wrong_mfa_code` for a wrong code, `no_pending_mfa_method` without a
    setup. At most 10 attempts per 15 minutes per user; more get 429 with
    `Retry-After`.
    """
    codes = await service.confirm_totp_enrollment(
        db,
        current_user.id,
        body.code,
        keep_session_family=uuid.UUID(token_data.session_id),
        request=request,
    )
    return RecoveryCodesResponse(recovery_codes=codes)


@router.delete(
    "/me/mfa/totp",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove the authenticator app",
    dependencies=[rate_limit("users.mfa_remove.user", "5/15 minutes", key=by_user)],
    responses=problem_responses(
        WrongPasswordError,
        WrongMfaCodeError,
        Unauthorized,
        PasswordChangeRequiredError,
        MfaMethodNotFoundError,
        PlatformRoleRequiresMfaError,
        422,
        RateLimitedError,
    ),
)
async def remove_my_totp(
    body: Annotated[MfaProofRequest, Body()],
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> None:
    """Remove the authenticator app; requires the current password and a code.

    The code is one of an MFA method or a recovery code. Removing the last
    MFA method deletes the recovery codes too. A wrong code gets 400
    `wrong_mfa_code` and counts like a wrong password towards the account
    lock; 404 `mfa_method_not_found` without an authenticator app; 409
    `platform_role_requires_mfa` while it is the last method of an account
    with a platform role, now or scheduled. At most 5 attempts per 15
    minutes per user; more get 429 with `Retry-After`.
    """
    await service.remove_totp(
        db,
        current_user.id,
        body.current_password,
        body.method,
        body.code,
        request,
    )


@router.post(
    "/me/mfa/recovery-codes",
    status_code=status.HTTP_200_OK,
    summary="Create new recovery codes",
    dependencies=[
        rate_limit("users.mfa_recovery_codes.user", "5/15 minutes", key=by_user)
    ],
    responses=problem_responses(
        WrongPasswordError,
        MfaNotEnabledError,
        WrongMfaCodeError,
        Unauthorized,
        PasswordChangeRequiredError,
        422,
        RateLimitedError,
    ),
)
async def regenerate_my_recovery_codes(
    body: MfaProofRequest,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> RecoveryCodesResponse:
    """Replace the recovery codes; requires the current password and a code.

    Every earlier recovery code stops working; the new ones are shown only
    in this answer. 400 `mfa_not_enabled` without an MFA method. A wrong
    code counts like a wrong password towards the account lock. At most 5
    attempts per 15 minutes per user; more get 429 with `Retry-After`.
    """
    codes = await service.regenerate_recovery_codes(
        db,
        current_user.id,
        body.current_password,
        body.method,
        body.code,
        request,
    )
    return RecoveryCodesResponse(recovery_codes=codes)
