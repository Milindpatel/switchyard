import pytest

from switchyard.providers import FakeProvider
from switchyard.registry import Registry


def test_a_model_has_one_provider() -> None:
    a = FakeProvider(["m1"])
    b = FakeProvider(["m1"])
    with pytest.raises(ValueError, match="m1"):
        Registry([a, b])


def test_lookup() -> None:
    registry = Registry([FakeProvider(["m2", "m1"])])
    assert registry.get("m1") is not None
    assert registry.get("missing") is None
    assert registry.models() == [("m1", "fake"), ("m2", "fake")]
