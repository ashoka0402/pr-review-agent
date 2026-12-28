"""Async provider clients, strict local validation and bounded inference."""

from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx

from app.config import Settings
from app.llm.schemas import ModelReview


class LLMError(Exception):
    pass


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reserved_input: int = 0
    reserved_output: int = 0


class LLMClient(ABC):
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client

    @abstractmethod
    async def generate_review(
        self, system_prompt: str, user_prompt: str, usage: Usage, *, routine: bool = False
    ) -> ModelReview: ...

    async def reserve(self, system: str, user: str, usage: Usage) -> None:
        # UTF-8 bytes are a conservative content-size budget, not a tokenizer measurement.
        estimated = len((system + user).encode("utf-8")) + 1024
        if (
            estimated > self.settings.LLM_MAX_INPUT_BYTES
            or usage.calls >= self.settings.LLM_MAX_CALLS
            or usage.reserved_input + estimated > self.settings.LLM_MAX_INPUT_TOKENS_PER_JOB
            or usage.reserved_output + self.settings.LLM_MAX_TOKENS
            > self.settings.LLM_MAX_OUTPUT_TOKENS_PER_JOB
        ):
            raise LLMError("Inference budget exhausted")
        callback = getattr(usage, "reserve_callback", None)
        if callback and not await callback(estimated, self.settings.LLM_MAX_TOKENS):
            raise LLMError("Persistent inference budget exhausted")
        usage.calls += 1
        usage.reserved_input += estimated
        usage.reserved_output += self.settings.LLM_MAX_TOKENS

    async def record_usage(self, usage, input_tokens, output_tokens):
        usage.input_tokens += input_tokens
        usage.output_tokens += output_tokens
        callback = getattr(usage, "usage_callback", None)
        if callback:
            await callback(input_tokens, output_tokens)

    def model(self, routine: bool) -> str:
        return (self.settings.LLM_ROUTINE_MODEL if routine else "") or self.settings.LLM_MODEL

    @staticmethod
    def parse(raw: str) -> ModelReview:
        try:
            return ModelReview.model_validate_json(raw)
        except (ValueError, TypeError):
            raise LLMError("Invalid model output") from None


class AnthropicClient(LLMClient):
    async def generate_review(self, system_prompt, user_prompt, usage, *, routine=False):
        await self.reserve(system_prompt, user_prompt, usage)
        try:
            response = await self.client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": self.settings.ANTHROPIC_API_KEY.get_secret_value(),
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": self.model(routine),
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_prompt}],
                    "max_tokens": self.settings.LLM_MAX_TOKENS,
                    "temperature": self.settings.LLM_TEMPERATURE,
                },
            )
            response.raise_for_status()
            data = response.json()
            await self.record_usage(
                usage,
                data.get("usage", {}).get("input_tokens", 0),
                data.get("usage", {}).get("output_tokens", 0),
            )
            if data.get("stop_reason") != "end_turn":
                raise LLMError("Incomplete model output")
            return self.parse("".join(x["text"] for x in data["content"] if x.get("type") == "text"))
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise LLMError("Anthropic request failed") from None


class OpenAIClient(LLMClient):
    async def generate_review(self, system_prompt, user_prompt, usage, *, routine=False):
        await self.reserve(system_prompt, user_prompt, usage)
        try:
            response = await self.client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.settings.OPENAI_API_KEY.get_secret_value()}"},
                json={
                    "model": self.model(routine),
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "response_format": {"type": "json_object"},
                    "max_completion_tokens": self.settings.LLM_MAX_TOKENS,
                    "temperature": self.settings.LLM_TEMPERATURE,
                },
            )
            response.raise_for_status()
            data = response.json()
            await self.record_usage(
                usage,
                data.get("usage", {}).get("prompt_tokens", 0),
                data.get("usage", {}).get("completion_tokens", 0),
            )
            choice = data["choices"][0]
            if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
                raise LLMError("Incomplete model output")
            return self.parse(choice["message"]["content"])
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
            raise LLMError("OpenAI request failed") from None


def get_llm_client(settings: Settings, client: httpx.AsyncClient) -> LLMClient:
    return (AnthropicClient if settings.LLM_PROVIDER == "anthropic" else OpenAIClient)(settings, client)
