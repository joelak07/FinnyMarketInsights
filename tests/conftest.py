import pytest

from finny import contracts
from finny.market import Market


@pytest.fixture(scope="session")
def market() -> Market:
    return Market()


@pytest.fixture(scope="session")
def loaded() -> dict[str, contracts.Contract]:
    return contracts.load_all()
