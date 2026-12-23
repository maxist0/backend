"""Which built-in routes accept `Idempotency-Key` (owner decision, ADR 0014).

Every route that creates something or has a side effect is marked. Never
marked: routes whose response carries credentials (login, refresh: a token
or `Set-Cookie` must never be stored or replayed), the logouts (idempotent by
nature) and the MFA routes (a secret, recovery codes or a session in the
answer, or a code spent).
"""

from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts

from app.core.idempotency import marks_idempotent
from app.main import create_app
from tests.helpers import SettingsFactory

MARKED = {
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/password/forgot"),
    ("POST", "/api/v1/auth/password/reset"),
    ("POST", "/api/v1/auth/email/verify"),
    ("POST", "/api/v1/auth/email/verify/resend"),
    ("PUT", "/api/v1/users/me/email"),
    ("PUT", "/api/v1/users/me/password"),
    ("PATCH", "/api/v1/users/me"),
    ("POST", "/api/v1/admin/permissions/assignments"),
    ("POST", "/api/v1/admin/audit/verifications"),
    ("POST", "/api/v1/admin/permissions/assignments/{assignment_id}/revoke"),
    ("POST", "/api/v1/admin/users/{user_id}/lock"),
    ("POST", "/api/v1/admin/users/{user_id}/unlock"),
    ("POST", "/api/v1/admin/users/{user_id}/deactivate"),
    ("POST", "/api/v1/admin/users/{user_id}/reactivate"),
    ("POST", "/api/v1/admin/users/{user_id}/force-password-change"),
    ("POST", "/api/v1/admin/users/{user_id}/verify-email"),
    ("POST", "/api/v1/admin/users/{user_id}/password-reset"),
    ("DELETE", "/api/v1/admin/users/{user_id}/mfa"),
    ("DELETE", "/api/v1/admin/users/{user_id}/sessions"),
    ("DELETE", "/api/v1/admin/users/{user_id}/sessions/{session_id}"),
    ("PUT", "/api/v1/admin/config/log-levels/{target}"),
    ("POST", "/api/v1/admin/config/log-levels/{target}/reset"),
    ("PUT", "/api/v1/admin/config/kill-switches/{module}"),
    ("PUT", "/api/v1/admin/config/flags/{name}"),
    ("POST", "/api/v1/admin/config/flags/{name}/reset"),
    ("PUT", "/api/v1/admin/config/flags/{name}/overrides/{subject_type}/{subject_id}"),
    (
        "POST",
        "/api/v1/admin/config/flags/{name}/overrides/{subject_type}/{subject_id}/reset",
    ),
    ("PUT", "/api/v1/admin/config/settings/{name}"),
    ("POST", "/api/v1/admin/config/settings/{name}/reset"),
    ("POST", "/api/v1/admin/jobs/dead-letters/{dead_letter_id}/replay"),
    ("POST", "/api/v1/admin/jobs/dead-letters/{dead_letter_id}/discard"),
    ("POST", "/api/v1/admin/jobs/dead-letters/replay"),
    ("POST", "/api/v1/admin/jobs/schedules/{task_name}/pause"),
    ("POST", "/api/v1/admin/jobs/schedules/{task_name}/resume"),
    ("POST", "/api/v1/admin/jobs/schedules/{task_name}/run"),
    ("POST", "/api/v1/admin/jobs/admin-jobs/{name}/runs"),
    ("POST", "/api/v1/orgs"),
    ("PATCH", "/api/v1/orgs/{org_id}"),
    ("DELETE", "/api/v1/orgs/{org_id}/members/{user_id}"),
    ("POST", "/api/v1/orgs/{org_id}/members/me/leave"),
    ("POST", "/api/v1/orgs/{org_id}/role-assignments"),
    ("POST", "/api/v1/orgs/{org_id}/role-assignments/{assignment_id}/revoke"),
    ("POST", "/api/v1/orgs/{org_id}/invitations"),
    ("POST", "/api/v1/orgs/{org_id}/invitations/{invitation_id}/revoke"),
    ("POST", "/api/v1/orgs/{org_id}/roles"),
    ("PATCH", "/api/v1/orgs/{org_id}/roles/{role_id}"),
    ("DELETE", "/api/v1/orgs/{org_id}/roles/{role_id}"),
    ("POST", "/api/v1/orgs/{org_id}/roles/{role_id}/transfer"),
    ("POST", "/api/v1/orgs/{org_id}/groups"),
    ("PATCH", "/api/v1/orgs/{org_id}/groups/{group_id}"),
    ("DELETE", "/api/v1/orgs/{org_id}/groups/{group_id}"),
    ("POST", "/api/v1/orgs/{org_id}/groups/{group_id}/members"),
    ("DELETE", "/api/v1/orgs/{org_id}/groups/{group_id}/members/{user_id}"),
    ("POST", "/api/v1/invitations/accept"),
    ("POST", "/api/v1/invitations/{invitation_id}/accept"),
    ("POST", "/api/v1/invitations/{invitation_id}/decline"),
}
NEVER_MARKED = {
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/logout-all"),
    # The admin sign-in: a credential or a cookie in every answer.
    ("POST", "/api/v1/admin/auth/login"),
    ("POST", "/api/v1/admin/auth/login/mfa"),
    ("POST", "/api/v1/admin/auth/refresh"),
    ("POST", "/api/v1/admin/auth/logout"),
    ("POST", "/api/v1/admin/auth/step-up"),
    # Idempotent by nature, like the logouts: a repeat answers 404.
    ("DELETE", "/api/v1/users/me/sessions/{session_id}"),
    # Their answers carry a credential or a fresh cookie, or prove a factor.
    ("POST", "/api/v1/auth/login/mfa"),
    ("POST", "/api/v1/users/me/mfa/totp"),
    ("POST", "/api/v1/users/me/mfa/totp/confirm"),
    ("DELETE", "/api/v1/users/me/mfa/totp"),
    ("POST", "/api/v1/users/me/mfa/recovery-codes"),
    # No side effect: they only read, so there is nothing to replay.
    ("POST", "/api/v1/invitations/lookup"),
    ("POST", "/api/v1/orgs/{org_id}/roles/{role_id}/preview"),
}


def _routes(settings_factory: SettingsFactory) -> dict[tuple[str, str], bool]:
    app = create_app(settings_factory())
    routes: dict[tuple[str, str], bool] = {}
    for context in iter_route_contexts(app.routes):
        dependant: Dependant | None = getattr(context, "dependant", None)
        if dependant is None or context.path_format is None:
            continue
        for method in context.methods or ():
            routes[method, context.path_format] = marks_idempotent(dependant)
    return routes


def test_exactly_the_approved_routes_are_marked(
    settings_factory: SettingsFactory,
) -> None:
    routes = _routes(settings_factory)

    assert {route for route, marked in routes.items() if marked} == MARKED


def test_credential_logout_and_mfa_routes_are_never_marked(
    settings_factory: SettingsFactory,
) -> None:
    routes = _routes(settings_factory)

    assert set(routes) >= NEVER_MARKED
    assert not any(routes[route] for route in NEVER_MARKED)
