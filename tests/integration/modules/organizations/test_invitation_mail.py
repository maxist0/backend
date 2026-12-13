"""The invitation mail: queued with the invitation, keyed in the worker.

The request stores a hash nobody holds. The worker gives the invitation a fresh
token for each mail and puts it in the link, so the token never travels through
the outbox or Redis, and a second mail ends the first link.
"""

import html
import logging
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.core import hash_token
from app.core.config import get_settings
from app.core.mail import MailDeliveryError
from app.modules.organizations import service
from app.modules.organizations.tasks import send_invitation_task
from tests.helpers import (
    INVITATIONS,
    CapturedEmails,
    Db,
    app_of,
    assert_nothing_personal_in_redis,
    assert_problem,
    call_in_app,
    insert_invitation,
    log_events,
    log_text,
    relay_now,
    run_task,
    unpublished_topics,
)
from tests.integration.modules.organizations.conftest import Duo, InviteFunction

OTTO = "otto@example.com"


def _lookup(client: TestClient, token: str) -> int:
    return client.post(f"{INVITATIONS}/lookup", json={"token": token}).status_code


def _stored_hash(db: Db, invitation_id: str) -> str:
    return str(
        db.scalar(
            "SELECT token_hash FROM invitations WHERE id = CAST(:i AS uuid)",
            i=invitation_id,
        )
    )


class TestTheMail:
    def test_creating_an_invitation_mails_the_address_a_working_link(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        db: Db,
        duo: Duo,
    ) -> None:
        r = client.post(
            f"{duo.org.url}/invitations",
            json={"email": OTTO, "role_id": duo.org.roles["member"]},
            headers=duo.owner.headers,
        )

        assert r.status_code == 201, r.text
        [mail] = captured_emails.of_kind("invitation")
        assert mail.to == OTTO
        settings = get_settings()
        parts = urlsplit(mail.link)
        assert f"{parts.scheme}://{parts.netloc}" == settings.FRONTEND_URL.rstrip("/")
        assert parts.path == settings.FRONTEND_INVITATION_PATH
        assert parse_qs(parts.query) == {"token": [mail.token]}
        lookup = client.post(f"{INVITATIONS}/lookup", json={"token": mail.token})
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["id"] == r.json()["id"]
        assert unpublished_topics(db) == []

    def test_the_mail_names_the_organization_role_inviter_and_expiry(
        self,
        captured_emails: CapturedEmails,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        db.execute(
            "UPDATE users SET display_name = 'Olga <Owner>' WHERE username = 'olga'"
        )

        invited = invite(duo.org, duo.owner, OTTO, "guest")

        [mail] = captured_emails.of_kind("invitation")
        body = html.unescape(mail.html)
        assert "Olga <Owner>" in body
        assert "<Owner>" not in mail.html, "the name is escaped in the HTML"
        assert "Acme" in body
        assert "Guest" in body
        expires = db.scalar(
            "SELECT to_char(expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') "
            "FROM invitations WHERE id = CAST(:i AS uuid)",
            i=invited.id,
        )
        assert f"{expires} UTC" in body

    def test_the_inviter_is_named_by_username_without_a_display_name(
        self,
        captured_emails: CapturedEmails,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        invite(duo.org, duo.owner, OTTO)

        [mail] = captured_emails.of_kind("invitation")
        assert "olga" in mail.html

    def test_only_the_invited_address_gets_a_mail(
        self, captured_emails: CapturedEmails, duo: Duo, invite: InviteFunction
    ) -> None:
        invite(duo.org, duo.owner, "somebody@example.com")

        assert [m.to for m in captured_emails.of_kind("invitation")] == [
            "somebody@example.com"
        ]

    def test_the_stored_hash_is_the_one_of_the_mailed_token(
        self, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        assert _stored_hash(db, invited.id) == hash_token(invited.token)
        assert invited.token not in _stored_hash(db, invited.id)

    def test_no_token_or_address_reaches_the_outbox_or_redis(
        self, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        payloads = [
            str(row["payload"]) for row in db.rows("SELECT payload FROM outbox")
        ]
        assert all(invited.token not in p and OTTO not in p for p in payloads)
        assert_nothing_personal_in_redis(invited.token, hash_token(invited.token), OTTO)

    def test_a_mail_for_an_invitation_that_ended_is_not_sent(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        db: Db,
        duo: Duo,
    ) -> None:
        revoked = insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            ended="-1 hour",
            reason="revoked",
        )

        run_task(client, send_invitation_task, revoked)

        assert captured_emails.of_kind("invitation") == []

    def test_a_mail_for_an_invitation_that_ran_out_is_not_sent(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        db: Db,
        duo: Duo,
    ) -> None:
        late = insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            expires="-1 hour",
        )
        before = _stored_hash(db, late)

        run_task(client, send_invitation_task, late)

        assert captured_emails.of_kind("invitation") == []
        assert _stored_hash(db, late) == before

    def test_a_mail_for_an_unknown_invitation_is_skipped_quietly(
        self, client: TestClient, captured_emails: CapturedEmails
    ) -> None:
        run_task(client, send_invitation_task, "0197a5e0-0000-7000-8000-000000000000")

        assert captured_emails.of_kind("invitation") == []

    def test_a_superseded_invitation_is_not_mailed_when_its_message_comes_late(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        invite: InviteFunction,
        duo: Duo,
    ) -> None:
        old = invite(duo.org, duo.owner, OTTO)
        invite(duo.org, duo.owner, OTTO, "guest")
        captured_emails.clear()

        run_task(client, send_invitation_task, old.id)

        assert captured_emails.of_kind("invitation") == []


class TestResend:
    def test_running_the_task_again_mails_a_new_token_and_ends_the_first_link(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        run_task(client, send_invitation_task, invited.id)

        mails = captured_emails.of_kind("invitation")
        assert len(mails) == 2
        first, second = mails[0].token, mails[1].token
        assert first == invited.token
        assert second is not None
        assert first != second
        assert_problem(
            client.post(f"{INVITATIONS}/lookup", json={"token": first}),
            400,
            "invitation_invalid",
        )
        assert _lookup(client, second) == 200
        assert _stored_hash(db, invited.id) == hash_token(second)
        assert db.scalar("SELECT count(*) FROM invitations") == 1

    def test_a_resend_keeps_the_expiry_of_the_invitation(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        expires = db.scalar(
            "SELECT expires_at FROM invitations WHERE id = CAST(:i AS uuid)",
            i=invited.id,
        )

        run_task(client, send_invitation_task, invited.id)

        assert (
            db.scalar(
                "SELECT expires_at FROM invitations WHERE id = CAST(:i AS uuid)",
                i=invited.id,
            )
            == expires
        )

    def test_a_redelivered_message_does_not_send_a_second_mail_or_end_the_link(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        """At-least-once delivery: the same outbox message may arrive twice."""
        invited = invite(duo.org, duo.owner, OTTO)
        assert (
            db.scalar(
                "SELECT count(*) FROM inbox "
                "WHERE consumer = 'organizations.send_invitation'"
            )
            == 1
        )
        db.execute(
            "UPDATE outbox SET published_at = NULL "
            "WHERE topic = 'organizations.invitation_created'"
        )

        sent = call_in_app(client, lambda: relay_now(app_of(client)))

        assert sent == 1
        assert len(captured_emails.of_kind("invitation")) == 1
        assert _lookup(client, invited.token) == 200


class TestFailure:
    def test_a_failed_send_raises_a_delivery_error_without_the_address(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO)
        invitation_id = insert_invitation(
            db, duo.org.id, OTTO, duo.org.roles["member"], duo.owner.id
        )

        class FailingMailer:
            async def send_message(self, _message: object) -> None:
                raise ConnectionError(f"cannot reach the server for {OTTO}")

        failing = FailingMailer()
        monkeypatch.setattr("app.core.mail.get_mailer", lambda: failing)
        monkeypatch.setattr(
            "app.modules.organizations.service.invitation_mail.get_mailer",
            lambda: failing,
        )

        async def send() -> None:
            async with app_of(client).state.session_factory() as session:
                await service.send_invitation_mail(session, invitation_id)

        with pytest.raises(MailDeliveryError) as caught:
            call_in_app(client, send)

        assert OTTO not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ is True
        [event] = log_events(caplog, "email.send_failed")
        assert event["error_type"] == "ConnectionError"
        assert OTTO not in log_text(caplog)

    def test_nothing_is_sent_while_mail_is_not_configured(
        self, client: TestClient, db: Db, duo: Duo, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Without `captured_emails` the mailer is `None`: the token stays unkeyed."""
        caplog.set_level(logging.INFO)
        invitation_id = insert_invitation(
            db, duo.org.id, OTTO, duo.org.roles["member"], duo.owner.id
        )
        before = _stored_hash(db, invitation_id)

        run_task(client, send_invitation_task, invitation_id)

        assert _stored_hash(db, invitation_id) == before
        assert [e["reason"] for e in log_events(caplog, "email.not_sent")] == [
            "mail_not_configured"
        ]
