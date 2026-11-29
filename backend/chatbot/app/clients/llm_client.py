from functools import lru_cache
from time import perf_counter

import httpx

from app.core.config import get_settings
from app.core.errors import UpstreamError
from app.core.observability import observe_chat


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

    async def complete(self, messages: list[dict[str, str]]) -> str:
        payload = {"model": self._model, "messages": messages}
        if self._model != "gpt-6-luna":
            payload["temperature"] = 0.3
        headers = {"Authorization": f"Bearer {self._api_key}"}
        with observe_chat("llm.complete", kind="generation", model=self._model) as observation:
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    res = await client.post(self._url, json=payload, headers=headers)
                res.raise_for_status()
                result = res.json()
                answer = result["choices"][0]["message"]["content"].strip()
                if observation is not None:
                    observation.set_usage(result.get("usage"))
                return answer
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                raise UpstreamError("LLM request failed") from exc

    async def complete_with_tools(
        self, messages, tools, *, required_tool=None
    ) -> tuple[dict, float]:
        payload = {
            "model": self._model,
            "messages": messages,
            "store": False,
        }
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
