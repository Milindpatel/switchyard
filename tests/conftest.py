import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(Settings()))


def ask(text: str = "What is a canary deploy?", **extra: object) -> dict[str, object]:
    return {"model": "fake-small", "messages": [{"role": "user", "content": text}], **extra}
