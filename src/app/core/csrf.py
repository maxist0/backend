"""Login CSRF guard for the routes that set or clear the refresh cookie.

The rules, and why non-browser clients pass:
documentation/authentication.md#cross-site-requests.
"""

from fastapi import Depends, Request

from app.core.config import SettingsDep
from app.core.errors import Forbidden
from app.core.logging import get_logger

logger = get_logger(__name__)

# `Sec-Fetch-Site` values of a request from the API's own origin or started by
# the user. Not `same-site`: a sibling subdomain (a status page, a tool host)
# is not trusted, and a frontend on another origin is in CORS_ORIGINS anyway.
_SAME_ORIGIN = frozenset({"same-origin", "none"})


class CrossSiteRequestError(Forbidden):
    """403: a browser sent the request from another site."""

    code = "cross_site_request"
    detail = "Cross-site requests are not allowed on this route."


def is_same_site_request(
    fetch_site: str | None, origin: str | None, allowed_origins: list[str]
) -> bool:
    """Decide whether a request may set or clear the session cookie.

    Args:
        fetch_site: The `Sec-Fetch-Site` header, if sent.
        origin: The `Origin` header, if sent.
        allowed_origins: `CORS_ORIGINS`: the browser origins the API trusts.

    Returns:
        True for a trusted origin, a same-origin browser request, or a client
        that sends neither header (not a browser, so no ambient cookie).
    """
    if origin is not None and origin in allowed_origins:
        return True
    if fetch_site is None:
        return origin is None
    return fetch_site in _SAME_ORIGIN


async def require_same_site(request: Request, settings: SettingsDep) -> None:
    """Refuse a cross-site browser request with 403 `cross_site_request`."""
    fetch_site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    if not is_same_site_request(fetch_site, origin, settings.CORS_ORIGINS):
        logger.warning(
            "http.cross_site_request_rejected",
            fetch_site=(fetch_site or "absent")[:32],
            has_origin=origin is not None,
        )
        raise CrossSiteRequestError


# The route marker: `dependencies=[SameSiteOnly, rate_limit(...)]`.
SameSiteOnly = Depends(require_same_site)
