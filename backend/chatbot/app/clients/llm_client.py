from functools import lru_cache
from time import perf_counter

import httpx

from app.core.config import get_settings
from app.core.errors import UpstreamError
from app.core.model_instruction_context import model_chat_messages
from app.core.observability import ChatObservation, observe_chat


class LlmClient:
    """OpenAI-compatible Chat Completions. The only place the LLM API key is used."""

    def __init__(self, base_url: str, api_key: str | None, model: str | None, timeout: float):
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._model = model
        self._timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self._api_key and self._model)

    @property
    def model(self) -> str | None:
        return self._model or None

    async def choose_ar_control(self, messages: list[dict[str, str]], tool: dict) -> dict:
        options = {"reasoning_effort": "none"} if self._model == "gpt-6-luna" else {}
        response = await self._request(
            messages, tools=[{"type": "function", "function": tool}], tool_choice="auto", **options
        )
        calls = response.get("tool_calls", [])
        if not calls:
            return {"answer": response.get("content", "")}
        if len(calls) != 1 or calls[0]["function"]["name"] != tool["name"]:
            raise UpstreamError("Unexpected AR tool call")
        return {"arguments": calls[0]["function"]["arguments"]}

    async def complete(self, messages: list[dict[str, str]], *, ar_feedback: bool = False) -> str:
        options = (
            {"reasoning_effort": "none"} if ar_feedback and self._model == "gpt-6-luna" else {}
        )
        with observe_chat("llm.complete", kind="generation", model=self._model) as observation:
            response = await self._request(messages, observation=observation, **options)
            content = response.get("content")
            if not isinstance(content, str) or not content.strip():
                raise UpstreamError("Empty LLM response")
            return content.strip()

    async def _request(
        self,
        messages: list[dict[str, str]],
        *,
        observation: ChatObservation | None = None,
        return_usage: bool = False,
        **options,
    ) -> dict:
        payload = {"model": self._model, "messages": model_chat_messages(messages), **options}
        if self._model != "gpt-6-luna":
            payload["temperature"] = 0.3
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                res = await client.post(self._url, json=payload, headers=headers)
            res.raise_for_status()
            result = res.json()
            message = result["choices"][0]["message"]
            if observation is not None:
                observation.set_usage(result.get("usage"))
            return (message, result.get("usage")) if return_usage else message
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            raise UpstreamError("LLM request failed") from exc

    async def complete_with_usage(
        self,
        messages,
        *,
        max_output_tokens: int,
        json_mode: bool = False,
    ):
        """Bounded read generation; existing complete() callers keep their native contract."""
        if type(max_output_tokens) is not int or max_output_tokens < 1:
            raise ValueError("An explicit output token limit is required")
        if type(json_mode) is not bool:
            raise ValueError("JSON mode must be a boolean")
        with observe_chat("llm.read", kind="generation", model=self._model) as observation:
            message, usage = await self._request(
                messages,
                observation=observation,
                return_usage=True,
                max_completion_tokens=max_output_tokens,
                store=False,
                **({"response_format": {"type": "json_object"}} if json_mode else {}),
            )
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                raise UpstreamError("Empty LLM response")
            return content.strip(), usage

    async def complete_with_tools(
        self, messages, tools, *, required_tool=None, max_output_tokens=None
    ) -> tuple[dict, float]:
        payload = {
            "model": self._model,
            "messages": model_chat_messages(messages, consumer="chat_completions_tools"),
            "store": False,
        }
        if max_output_tokens is not None:
            if type(max_output_tokens) is not int or max_output_tokens < 1:
                raise ValueError("An explicit output token limit is required")
            payload["max_completion_tokens"] = max_output_tokens
        if tools:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = False
        if self._model == "gpt-6-luna":
            # This model accepts Chat Completions function tools with reasoning disabled.
            payload["reasoning_effort"] = "none"
        if required_tool:
            payload["tool_choice"] = {"type": "function", "function": {"name": required_tool}}
        started = perf_counter()
        with observe_chat("llm.tools", kind="generation", model=self._model) as observation:
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(
                        self._url,
                        json=payload,
                        headers={"Authorization": f"Bearer {self._api_key}"},
                    )
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict):
                    raise ValueError("Invalid completion response")
                if observation is not None:
                    observation.set_usage(result.get("usage"))
                return result, round((perf_counter() - started) * 1000, 1)
            except (httpx.HTTPError, ValueError) as exc:
                raise UpstreamError("G1 LLM request failed") from exc


@lru_cache
def get_llm_client() -> LlmClient:
    s = get_settings()
    return LlmClient(s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_timeout_seconds)


@lru_cache
def get_ar_llm_client() -> LlmClient:
    return get_llm_client()
