"""Pure parts of the audit search: bucket counting, verification details, the body."""

from datetime import UTC, date, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core import ChainProblem
from app.core.audit import chain_verified_details
from app.modules.audit.schemas import Bucket, CreateVerificationRequest
from app.modules.audit.service import _problem_days, bucket_count

DAY = date(2026, 12, 1)
MIDNIGHT = datetime(2026, 12, 1, tzinfo=UTC)
NOON = MIDNIGHT + timedelta(hours=12)


class TestBucketCount:
    @pytest.mark.parametrize(
        ("start", "end", "bucket", "count"),
        [
            (NOON, NOON + timedelta(hours=1), Bucket.HOUR, 1),
            (NOON, NOON + timedelta(hours=1, microseconds=1), Bucket.HOUR, 2),
            (NOON + timedelta(minutes=30), NOON + timedelta(hours=1), Bucket.HOUR, 1),
            (NOON - timedelta(minutes=1), NOON + timedelta(minutes=1), Bucket.HOUR, 2),
            (MIDNIGHT, MIDNIGHT + timedelta(days=500), Bucket.DAY, 500),
            (MIDNIGHT, MIDNIGHT + timedelta(days=500, hours=1), Bucket.DAY, 501),
        ],
        ids=["one", "one-past", "inside", "across", "500-days", "501-days"],
    )
    def test_counts_the_aligned_buckets_the_range_touches(
        self, start: datetime, end: datetime, bucket: Bucket, count: int
    ) -> None:
        assert bucket_count(start, end, bucket.width) == count

    @given(
        start=st.datetimes(
            min_value=datetime(2001, 1, 1),  # noqa: DTZ001 - hypothesis adds the zone
            max_value=datetime(2090, 1, 1),  # noqa: DTZ001 - hypothesis adds the zone
            timezones=st.just(UTC),
        ),
        length=st.timedeltas(
            min_value=timedelta(microseconds=1), max_value=timedelta(days=30)
        ),
        bucket=st.sampled_from(list(Bucket)),
    )
    def test_never_fewer_than_the_length_needs(
        self, start: datetime, length: timedelta, bucket: Bucket
    ) -> None:
        count = bucket_count(start, start + length, bucket.width)

        assert count >= 1
        assert count * bucket.width >= length
        assert (count - 2) * bucket.width < length


class TestVerificationDetails:
    def test_an_ok_verification(self) -> None:
        assert chain_verified_details(DAY, DAY + timedelta(days=2), []) == {
            "first": "2026-12-01",
            "last": "2026-12-03",
            "problems": 0,
            "first_problem": None,
            "problem_days": "",
        }

    def test_problems_name_the_first_place_and_count_per_day(self) -> None:
        problems = [
            ChainProblem(DAY, 2, "hash_mismatch"),
            ChainProblem(DAY, 3, "prev_hash_mismatch"),
            ChainProblem(DAY + timedelta(days=1), None, "checkpoint_missing"),
        ]

        details = chain_verified_details(DAY, DAY + timedelta(days=1), problems)

        assert details["problems"] == 3
        assert details["first_problem"] == "2026-12-01#2 hash_mismatch"
        assert details["problem_days"] == "2026-12-01:2,2026-12-02:1"
        assert _problem_days(details["problem_days"]) == {
            DAY: 2,
            DAY + timedelta(days=1): 1,
        }

    @pytest.mark.parametrize("value", [None, 3, "2026-12-01", "x:1"])
    def test_unreadable_problem_days_are_none(self, value: object) -> None:
        assert _problem_days(value) is None


class TestCreateVerificationRequest:
    def test_takes_from_and_to(self) -> None:
        body = CreateVerificationRequest.model_validate(
            {"from": "2026-12-01", "to": "2026-12-01"}
        )

        assert (body.first, body.last) == (DAY, DAY)

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ({"from": "2026-12-02", "to": "2026-12-01"}, "before `from`"),
            ({"from": "2025-01-01", "to": "2026-01-02"}, "at most 366 days"),
            ({"from": "2026-12-01", "to": "2999-01-01"}, "in the future"),
            ({"from": "2026-12-01", "to": "2026-12-01", "x": 1}, "Extra inputs"),
            ({"first": "2026-12-01", "last": "2026-12-01"}, "Field required"),
        ],
        ids=["reversed", "too-long", "future", "extra", "field-names"],
    )
    def test_refuses(self, body: dict[str, object], message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            CreateVerificationRequest.model_validate(body)

    def test_366_days_are_allowed(self) -> None:
        body = CreateVerificationRequest.model_validate(
            {"from": "2024-01-01", "to": "2024-12-31"}
        )

        assert (body.last - body.first).days + 1 == 366
