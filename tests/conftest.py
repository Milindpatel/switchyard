import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import fakeredis
import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from switchyard.app import create_app
from switchyard.config import Settings
from switchyard.db import make_engine, reset
from switchyard.keys import KeyStore
from switchyard.limits import make_redis


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(Settings(require_keys=False)))


def ask(text: str = "What is a canary deploy?", **extra: object) -> dict[str, object]:
    return {"model": "fake-small", "messages": [{"role": "user", "content": text}], **extra}


# ---- databases -----------------------------------------------------------------------------


DATABASES = ["sqlite"] + (["postgres"] if os.environ.get("SWITCHYARD_TEST_DATABASE_URL") else [])


@pytest.fixture(params=DATABASES)
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[KeyStore]:
    """A fresh key store on SQLite, and on PostgreSQL too when SWITCHYARD_TEST_DATABASE_URL is
    set (CI sets it). SQLite is a file, as in a real deployment, so the burst tests exercise
    real connections from several threads."""
    if request.param == "sqlite":
        keys = KeyStore(f"sqlite:///{tmp_path / 'keys.db'}")
    else:
        url = os.environ["SWITCHYARD_TEST_DATABASE_URL"]
        engine = make_engine(url)
        reset(engine)
        engine.dispose()
        keys = KeyStore(url)
    yield keys
    keys.engine.dispose()


# ---- Redis ---------------------------------------------------------------------------------

REDISES = ["fake"] + (["real"] if os.environ.get("SWITCHYARD_TEST_REDIS_URL") else [])


@pytest.fixture(params=REDISES)
async def redis(request: pytest.FixtureRequest) -> AsyncIterator[Redis]:
    """fakeredis (with Lua) everywhere, plus a real Redis when SWITCHYARD_TEST_REDIS_URL is set
    (CI sets it). The real one is what proves the Lua scripts are atomic under concurrency."""
    if request.param == "fake":
        client: Redis = fakeredis.FakeAsyncRedis()
    else:
        client = make_redis(os.environ["SWITCHYARD_TEST_REDIS_URL"], max_connections=20)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
