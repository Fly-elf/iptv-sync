"""Check both behaviour and the fields used by the sync on a real release."""

import pytest

from tests.scenarios import RunScenarios

pytestmark = pytest.mark.integration


class TestDispatcharr(RunScenarios):
    """Run the same channel lifecycle as the fast suite."""
