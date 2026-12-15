import os
from collections.abc import Iterator

import pytest

import agentic_pm.adapters  # noqa: F401  (loads before audit, as the app does)
from agentic_pm.audit import configure_signing_key


@pytest.fixture(autouse=True)
def _fresh_signing_key() -> Iterator[None]:
    """The footer key is process-wide (set by the runtime or a Guard): reset it per test."""
    configure_signing_key(None)
    yield
    configure_signing_key(None)


@pytest.fixture(autouse=True, scope="session")
def _clock() -> Iterator[None]:
    """`AGENT_PM_TEST_TODAY=2027-12-15 pytest` runs every test on another day.

    CI runs the suite a year ahead too, so a test that only passes because of
    today's date (a hard date next to the real clock) fails now, not later."""
    when = os.environ.get("AGENT_PM_TEST_TODAY")
    if not when:
        yield
        return
    import time_machine

    with time_machine.travel(when, tick=True):
        yield
