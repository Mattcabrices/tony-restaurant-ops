import copy
import pytest
from app.storage import DB


class MemoryVault:
    def __init__(self, data=None):
        self.data = data or {}

    def read(self):
        return copy.deepcopy(self.data)

    def update(self, **values):
        self.data.update(copy.deepcopy(values))


@pytest.fixture
def vault():
    return MemoryVault()


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path)


@pytest.fixture
def sample_restaurant(monkeypatch):
    """Owner settings the report tests rely on. Synthetic."""
    from app import restaurant_profile
    for key, value in {'toast_start_date': '2026-07-20', 'closed_holidays': ['Thanksgiving', 'Christmas Day', 'Easter'],
                       'share_guest_contacts_with_ai': True}.items():
        monkeypatch.setitem(restaurant_profile.DEFAULT, key, value)
