import pytest
import os

# The CLI checks wombat for newer Claude skills (lb/skills.py): never from tests.
os.environ.setdefault("LB_NO_SKILL_CHECK", "1")


@pytest.fixture(autouse=True)
def no_background_looks(monkeypatch):
    """lb/returns.py checks released laptops in a thread; tests call look() themselves."""
    from lb import returns
    monkeypatch.setattr(returns, "look", lambda hub, lease_id: None)
