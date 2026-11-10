import pytest
from sqlalchemy.orm import sessionmaker

from garmin_mcp.shared.db import User, init_db, make_engine
from garmin_mcp.shared.scoped import UserScopedDB


@pytest.fixture
def factory() -> sessionmaker:
    return init_db(make_engine("sqlite://"))


@pytest.fixture
def two_users(factory):
    orm = factory()
    a, b = User(name="alice"), User(name="bob")
    orm.add_all([a, b])
    orm.commit()
    return UserScopedDB(factory(), a.id), UserScopedDB(factory(), b.id)


def lap(i, step, kind, dist, dur, hr):
    """Synthetic Garmin lapDTO."""
    return {
        "lapIndex": i, "wktStepIndex": step, "intensityType": kind,
        "distance": dist, "duration": dur, "averageHR": hr, "maxHR": hr + 5,
        "averageRunCadence": 165.0, "lengthDTOs": [],
    }
