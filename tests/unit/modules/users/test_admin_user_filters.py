"""`admin_user_filter_errors`: the filter combinations the admin list refuses.

A half-open range `[from, to)` is empty unless `from` is before `to`, and
`never_logged_in=true` cannot meet a bound on the last login. The route's
422 locations are tested in `tests/integration/modules/users/test_admin_users.py`.
"""

from datetime import UTC, datetime, timedelta, timezone

from hypothesis import given
from hypothesis import strategies as st

from app.modules.users.schemas import AdminUserFilters, admin_user_filter_errors

_OFFSETS = st.sampled_from(
    [UTC, timezone(timedelta(hours=2)), timezone(-timedelta(hours=5))]
)
_TIMES = st.none() | st.datetimes(
    min_value=datetime(2000, 1, 1),  # noqa: DTZ001 - bounds of the naive part, zone from timezones
    max_value=datetime(2100, 1, 1),  # noqa: DTZ001 - bounds of the naive part, zone from timezones
    timezones=_OFFSETS,
)


def _empty(start: datetime | None, end: datetime | None) -> bool:
    return start is not None and end is not None and not start < end


@given(
    created_from=_TIMES,
    created_to=_TIMES,
    last_login_from=_TIMES,
    last_login_to=_TIMES,
    never_logged_in=st.none() | st.booleans(),
)
def test_errors_name_exactly_the_contradictions(
    *,
    created_from: datetime | None,
    created_to: datetime | None,
    last_login_from: datetime | None,
    last_login_to: datetime | None,
    never_logged_in: bool | None,
) -> None:
    filters = AdminUserFilters(
        created_from=created_from,
        created_to=created_to,
        last_login_from=last_login_from,
        last_login_to=last_login_to,
        never_logged_in=never_logged_in,
    )

    fields = [field for field, _ in admin_user_filter_errors(filters)]

    expected = []
    if _empty(created_from, created_to):
        expected.append("created_to")
    if _empty(last_login_from, last_login_to):
        expected.append("last_login_to")
    if never_logged_in and (last_login_from, last_login_to) != (None, None):
        expected.append("never_logged_in")
    assert fields == expected


def test_equal_instants_in_other_offsets_are_an_empty_range() -> None:
    start = datetime(2026, 2, 1, tzinfo=UTC)
    same = start.astimezone(timezone(timedelta(hours=1)))

    errors = admin_user_filter_errors(
        AdminUserFilters(created_from=start, created_to=same)
    )

    assert [field for field, _ in errors] == ["created_to"]


def test_no_filters_and_open_ranges_are_fine() -> None:
    a_day = datetime(2026, 2, 1, tzinfo=UTC)

    assert admin_user_filter_errors(AdminUserFilters()) == []
    assert (
        admin_user_filter_errors(
            AdminUserFilters(
                created_from=a_day,
                last_login_to=a_day,
                never_logged_in=False,
            )
        )
        == []
    )
