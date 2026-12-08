"""Fixtures of the auth module's integration tests."""

from collections.abc import Iterator

import pytest

from app.core import get_settings


@pytest.fixture
def reuse_interval_off() -> Iterator[None]:
    """`REFRESH_TOKEN_REUSE_INTERVAL_SECONDS=0`, as an operator would set it.

    For tests of strict reuse detection that present the previous refresh
    token right after its rotation, which the interval would tolerate once.
    The service reads the settings per request; the environment and the
    settings cache are restored together.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("REFRESH_TOKEN_REUSE_INTERVAL_SECONDS", "0")
        get_settings.cache_clear()
        try:
            yield
        finally:
            get_settings.cache_clear()
