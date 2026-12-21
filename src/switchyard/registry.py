"""Which provider serves which model name. Aliases over several of them live in routing.py."""

from switchyard.providers.base import Provider


class Registry:
    def __init__(self, providers: list[Provider]) -> None:
        self.providers = list(providers)
        self._by_model: dict[str, Provider] = {}
        for provider in self.providers:
            for model in provider.models():
                if model in self._by_model:
                    other = self._by_model[model].name
                    raise ValueError(
                        f"model {model!r} is offered by both {other} and {provider.name}"
                    )
                self._by_model[model] = provider

    def get(self, model: str) -> Provider | None:
        return self._by_model.get(model)

    def models(self) -> list[tuple[str, str]]:
        """(model, provider name) pairs, in a stable order."""
        return [(model, p.name) for model, p in sorted(self._by_model.items())]
