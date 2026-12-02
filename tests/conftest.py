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
