import pytest

from switchyard.app import default_providers
from switchyard.config import Settings


def test_only_the_offline_provider_by_default() -> None:
    assert [p.name for p in default_providers(Settings(require_keys=False))] == ["fake"]


def test_providers_turn_on_when_their_models_are_listed() -> None:
    settings = Settings(
        fake_models=[],
        openai_api_key="sk-1",
        openai_models=["gpt-a"],
        anthropic_api_key="sk-ant-1",
        anthropic_models=["claude-a"],
        ollama_models=["llama-a"],
    )
    providers = default_providers(settings)
    assert [p.name for p in providers] == ["openai", "anthropic", "ollama"]
    assert [p.models() for p in providers] == [["gpt-a"], ["claude-a"], ["llama-a"]]


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_models_without_a_key_stop_startup(provider: str) -> None:
    with pytest.raises(ValueError, match=f"SWITCHYARD_{provider.upper()}_API_KEY"):
        default_providers(Settings(**{f"{provider}_models": ["m"]}))


def test_settings_read_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWITCHYARD_OLLAMA_MODELS", '["llama-a","llama-b"]')
    monkeypatch.setenv("SWITCHYARD_FAKE_MODELS", "[]")
    providers = default_providers(Settings(require_keys=False))
    assert [(p.name, p.models()) for p in providers] == [("ollama", ["llama-a", "llama-b"])]
