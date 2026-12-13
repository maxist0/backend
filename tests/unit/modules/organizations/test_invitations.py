"""Pure rules of invitations: the status, the mailed link, the cleanup bounds.

What the routes do with them is tested in
`tests/integration/modules/organizations/`.
"""

import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.modules.organizations.models import Invitation, InvitationEndReason
from app.modules.organizations.schemas import InvitationStatus
from app.modules.organizations.service import (
    INVITATION_RETENTION,
    invitation_link,
    invitation_status,
)
from tests.helpers import SettingsFactory, build_settings

NOW = datetime(2031, 5, 17, 12, 0, tzinfo=UTC)
EXPECTED_STATUS = {
    InvitationEndReason.ACCEPTED: InvitationStatus.ACCEPTED,
    InvitationEndReason.DECLINED: InvitationStatus.DECLINED,
    InvitationEndReason.REVOKED: InvitationStatus.REVOKED,
    InvitationEndReason.SUPERSEDED: InvitationStatus.SUPERSEDED,
}


def _invitation(
    *, expires_in: timedelta, reason: InvitationEndReason | None = None
) -> Invitation:
    return Invitation(expires_at=NOW + expires_in, end_reason=reason)


class TestInvitationStatus:
    def test_an_open_invitation_that_has_time_left_is_pending(self) -> None:
        invitation = _invitation(expires_in=timedelta(seconds=1))

        assert invitation_status(invitation, NOW) is InvitationStatus.PENDING

    def test_an_open_invitation_is_expired_at_its_expiry_instant(self) -> None:
        """The boundary belongs to `expired`, like `expires_at > now()` in SQL."""
        invitation = _invitation(expires_in=timedelta(0))

        assert invitation_status(invitation, NOW) is InvitationStatus.EXPIRED

    def test_an_open_invitation_past_its_expiry_is_expired(self) -> None:
        invitation = _invitation(expires_in=-timedelta(days=3))

        assert invitation_status(invitation, NOW) is InvitationStatus.EXPIRED

    @pytest.mark.parametrize("reason", list(InvitationEndReason))
    def test_an_ended_invitation_shows_why_it_ended(
        self, reason: InvitationEndReason
    ) -> None:
        invitation = _invitation(expires_in=timedelta(days=1), reason=reason)

        assert invitation_status(invitation, NOW) is EXPECTED_STATUS[reason]

    @pytest.mark.parametrize("reason", list(InvitationEndReason))
    def test_the_end_reason_wins_over_the_expiry(
        self, reason: InvitationEndReason
    ) -> None:
        invitation = _invitation(expires_in=-timedelta(days=1), reason=reason)

        assert invitation_status(invitation, NOW) is EXPECTED_STATUS[reason]

    def test_every_end_reason_has_a_status_of_the_same_name(self) -> None:
        assert {reason.value for reason in InvitationEndReason} <= {
            status.value for status in InvitationStatus
        }

    @given(
        offset=st.integers(min_value=-10_000_000, max_value=10_000_000),
        reason=st.none() | st.sampled_from(list(InvitationEndReason)),
    )
    def test_the_status_follows_the_end_reason_first_and_the_clock_second(
        self, offset: int, reason: InvitationEndReason | None
    ) -> None:
        invitation = _invitation(expires_in=timedelta(seconds=offset), reason=reason)

        status = invitation_status(invitation, NOW)

        if reason is not None:
            assert status is EXPECTED_STATUS[reason]
        elif offset <= 0:
            assert status is InvitationStatus.EXPIRED
        else:
            assert status is InvitationStatus.PENDING


class TestInvitationLink:
    def test_the_default_link_opens_the_frontend_page(
        self, settings_factory: SettingsFactory
    ) -> None:
        link = invitation_link(settings_factory(), "abc_-123")

        assert link == "http://localhost:5173/user/einladung?token=abc_-123"

    def test_base_url_and_path_come_from_the_settings(
        self, settings_factory: SettingsFactory
    ) -> None:
        settings = settings_factory(
            FRONTEND_URL="https://app.example.com/",
            FRONTEND_INVITATION_PATH="/en/user/invitation",
        )

        assert invitation_link(settings, "t") == (
            "https://app.example.com/en/user/invitation?token=t"
        )

    def test_the_token_is_url_encoded(self, settings_factory: SettingsFactory) -> None:
        link = invitation_link(settings_factory(), "a+b/c=d&e f#g")

        assert link.endswith("?token=a%2Bb%2Fc%3Dd%26e+f%23g")

    @given(token=st.text(min_size=1, max_size=200))
    def test_any_token_survives_the_round_trip_through_the_query(
        self, token: str
    ) -> None:
        """The frontend reads the token back from `?token=`; the path stays put."""
        link = invitation_link(build_settings(), token)

        parts = urlsplit(link)
        assert parts.path == "/user/einladung"
        assert parts.fragment == ""
        assert parse_qs(parts.query, keep_blank_values=True) == {"token": [token]}

    def test_a_real_token_needs_no_escaping(
        self, settings_factory: SettingsFactory
    ) -> None:
        token = secrets.token_urlsafe(32)

        assert invitation_link(settings_factory(), token).endswith(f"?token={token}")


class TestInvitationPathSetting:
    @pytest.mark.parametrize(
        "value",
        [
            "https://evil.example/x",
            "//evil.example/x",
            "user/x",
            "",
            "/",
            "/a//b",
            "/x?token=1",
            "/x#y",
            "/x y",
            "/x\\y",
        ],
    )
    def test_only_absolute_paths_are_accepted(
        self, settings_factory: SettingsFactory, value: str
    ) -> None:
        with pytest.raises(ValidationError):
            settings_factory(FRONTEND_INVITATION_PATH=value)


def test_old_invitations_are_kept_for_30_days_only() -> None:
    """The address may belong to someone who never signs up (GDPR)."""
    assert timedelta(days=30) == INVITATION_RETENTION
