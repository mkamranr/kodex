"""Model gateway: routes agent roles to models, applies fallback, hides protocol details."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

import httpx

from kodex.config.models import KodexConfig, ModelConfig, ProviderConfig
from kodex.llm_gateway.anthropic_messages import AnthropicMessagesAdapter
from kodex.llm_gateway.openai_chat import OpenAIChatAdapter
from kodex.llm_gateway.openai_responses import OpenAIResponsesAdapter
from kodex.llm_gateway.types import ChatMessage, CompletionResult, StreamEvent, ToolSpec
from kodex.shared.errors import ConfigError, ModelError


class ChatAdapter(Protocol):
    provider: ProviderConfig
    model: ModelConfig

    def stream_chat(self, messages: list[ChatMessage], tools: list[ToolSpec], *,
                    max_tokens: int | None = None) -> AsyncIterator[StreamEvent]: ...

    async def complete(self, messages: list[ChatMessage], tools: list[ToolSpec], *,
                       max_tokens: int | None = None, json_mode: bool = False) -> CompletionResult: ...


ADAPTERS = {
    "openai-chat-completions": OpenAIChatAdapter,
    "openai-responses": OpenAIResponsesAdapter,
    "anthropic-messages": AnthropicMessagesAdapter,
}


def adapter_for(provider: ProviderConfig, model: ModelConfig, *,
                transport: httpx.AsyncBaseTransport | None = None) -> ChatAdapter:
    cls = ADAPTERS.get(provider.protocol)
    if cls is None:
        raise ConfigError(f"Provider {provider.id}: protocol '{provider.protocol}' is not supported "
                          f"(supported: {', '.join(ADAPTERS)})")
    return cls(provider, model, transport=transport)


class ModelGateway:
    def __init__(self, config: KodexConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self._transport = transport  # injectable for tests

    def adapter(self, model_ref: str) -> ChatAdapter:
        try:
            provider, model = self.config.find_model(model_ref)
        except KeyError as e:
            raise ConfigError(str(e.args[0])) from None
        return adapter_for(provider, model, transport=self._transport)

    def resolve(self, role: str | None = None, override: str | None = None) -> str:
        ref = override or (self.config.model_for_role(role) if role else self.config.default_model)
        if not ref:
            raise ConfigError("No model configured. Run `kodex models add` or edit ~/.kodex/config.yaml.")
        return ref

    def candidates(self, ref: str) -> list[str]:
        return [ref, *self.config.fallback_models.get(ref, [])]

    async def stream_with_fallback(self, ref: str, messages: list[ChatMessage], tools: list[ToolSpec],
                                   on_fallback=None, thinking: str | None = None
                                   ) -> AsyncIterator[tuple[ChatAdapter, StreamEvent]]:
        """Stream from ``ref``; if it fails before producing output, try configured fallbacks.

        ``thinking`` overrides the model's thinking level for this call, but only for models whose level is set
        explicitly: for ``default`` Kodex doesn't know which reasoning control the server understands."""
        last: ModelError | None = None
        for i, cand in enumerate(self.candidates(ref)):
            adapter = self.adapter(cand)
            if thinking and adapter.model.thinking != "default":
                adapter.model = adapter.model.model_copy(update={"thinking": thinking})
            produced = False
            try:
                async for ev in adapter.stream_chat(messages, tools):
                    produced = True
                    yield adapter, ev
                return
            except ModelError as e:
                if produced or not e.transient:
                    raise
                last = e
                nxt = self.candidates(ref)[i + 1] if i + 1 < len(self.candidates(ref)) else None
                if nxt and on_fallback:
                    on_fallback(cand, nxt, str(e))
        assert last is not None
        raise last
