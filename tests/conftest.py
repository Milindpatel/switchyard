import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings
from switchyard.db import Base
from switchyard.keys import KeyStore


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(Settings(require_keys=False)))


def ask(text: str = "What is a canary deploy?", **extra: object) -> dict[str, object]:
    return {"model": "fake-small", "messages": [{"role": "user", "content": text}], **extra}


# ---- databases -----------------------------------------------------------------------------


DATABASES = ["sqlite"] + (["postgres"] if os.environ.get("SWITCHYARD_TEST_DATABASE_URL") else [])


@pytest.fixture(params=DATABASES)
def store(request: pytest.FixtureRequest) -> Iterator[KeyStore]:
    """A fresh key store on SQLite, and on PostgreSQL too when SWITCHYARD_TEST_DATABASE_URL is
    set (CI sets it)."""
    if request.param == "sqlite":
        keys = KeyStore("sqlite://")
    else:
        keys = KeyStore(os.environ["SWITCHYARD_TEST_DATABASE_URL"])
        Base.metadata.drop_all(keys.engine)
        Base.metadata.create_all(keys.engine)
    yield keys
    keys.engine.dispose()
