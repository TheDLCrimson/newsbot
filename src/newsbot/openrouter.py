"""OpenRouter client with a hard cost guard.

Two layers keep spending near zero:
1. Before a model is used, its catalog entry is checked: no blocked vendors, no floating
   aliases, and at least one provider priced within MAX_PRICE_PER_M.
2. Every chat request carries `provider.max_price`, so OpenRouter itself refuses to route
   to a provider above the cap. The same model can cost 5x more on some providers.

Cheapest is not always usable: chat requests also exclude providers that serve a model
squeezed below 8 bits, which is often why they are the cheapest.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

BASE_URL = "https://openrouter.ai/api"
# Project rule: never these vendors, whatever the price.
BLOCKED_AUTHORS = frozenset({"google", "anthropic", "openai"})
# Highest accepted price, in USD per million tokens, for both input and output.
MAX_PRICE_PER_M = 0.20
# From 2026-10-17 `sort: price` sent every DeepSeek call to an FP4 host, and tagging broke
# without a single error: on the same real batch it tagged 1 of 25 articles, or invented 95
# with made-up ids until max_tokens, where an FP8 host tagged all 25 in 2,000 tokens.
# "unknown" stays allowed because first-party hosts (Nvidia's free tier, TypeSafe's Jev)
# report no quantization at all.
ALLOWED_QUANTIZATIONS = ("fp8", "fp16", "bf16", "fp32", "unknown")
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_ATTEMPTS = 3


class ModelNotAllowedError(Exception):
    pass


class OpenRouterError(Exception):
    pass


# Unlike a blocked vendor or a floating alias, this can change hour to hour, so callers
# treat it like any failed call instead of letting it end the run.
class ModelUnavailableError(ModelNotAllowedError, OpenRouterError):
    pass


@dataclass(frozen=True, slots=True)
class Usage:
    model: str
    input_tokens: int
    output_tokens: int
    cost: float


class OpenRouter:
    def __init__(self, http: httpx.AsyncClient, api_key: str) -> None:
        self._http = http
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._allowed: set[str] = set()

    async def check_allowed(self, model: str) -> None:
        if model in self._allowed:
            return
        if model.startswith("~"):
            raise ModelNotAllowedError(
                f"{model}: floating aliases can switch to a pricier model; pin a version"
            )
        if model.split("/", 1)[0] in BLOCKED_AUTHORS:
            raise ModelNotAllowedError(f"{model}: vendor is blocked for this project")

        response = await self._http.get(f"{BASE_URL}/v1/models/{model}/endpoints")
        if response.status_code == 404:
            raise ModelUnavailableError(f"{model}: not found on OpenRouter")
        response.raise_for_status()
        endpoints = response.json()["data"]["endpoints"]
        affordable = [e for e in endpoints if _within_cap(e["pricing"]) and _full_precision(e)]
        if not affordable:
            raise ModelUnavailableError(
                f"{model}: no provider at or below ${MAX_PRICE_PER_M}/M tokens "
                f"serving it at {', '.join(ALLOWED_QUANTIZATIONS)}"
            )
        self._allowed.add(model)

    async def chat_json(
        self,
        model: str,
        system: str,
        user: str,
        schema_name: str,
        schema: dict[str, Any],
        max_tokens: int = 8000,
    ) -> tuple[dict[str, Any], Usage]:
        """Ask one model for JSON matching `schema`. Callers own model fallback."""
        await self.check_allowed(model)
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            "reasoning": {"effort": "none"},
            "provider": {
                "require_parameters": True,
                "sort": "price",
                "max_price": {"prompt": MAX_PRICE_PER_M, "completion": MAX_PRICE_PER_M},
                "quantizations": list(ALLOWED_QUANTIZATIONS),
            },
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }
        data = await self._post("/v1/chat/completions", body)
        choice = data["choices"][0]
        content = choice["message"].get("content") or ""
        if choice.get("finish_reason") == "length":
            raise OpenRouterError(f"{data.get('model')}: output hit max_tokens={max_tokens}")
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise OpenRouterError(f"{data.get('model')}: response is not JSON: {exc}") from exc
        return parsed, _usage(data, "prompt_tokens", "completion_tokens")

    async def decide(
        self, model: str, state: Any, questions: dict[str, Any]
    ) -> tuple[dict[str, Any], Usage]:
        """Call a decision model such as Jev. Returns its typed answers by question id."""
        await self.check_allowed(model)
        data = await self._post(
            "/alpha/decisions", {"model": model, "state": state, "questions": questions}
        )
        return data["answers"], _usage(data, "input_tokens", "output_tokens")

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = await self._http.post(
                    f"{BASE_URL}{path}", json=body, headers=self._headers, timeout=120
                )
            except httpx.TransportError as exc:
                if attempt == MAX_ATTEMPTS:
                    raise OpenRouterError(f"{type(exc).__name__}: {exc}") from exc
                log.warning("OpenRouter %s, retrying", type(exc).__name__)
                await asyncio.sleep(2.0 * 2**attempt)
                continue
            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                delay = _retry_delay(response, attempt)
                log.warning("OpenRouter %s, retrying in %.0fs", response.status_code, delay)
                await asyncio.sleep(delay)
                continue
            try:
                data = response.json()
            except ValueError:
                data = {}
            # OpenRouter can report upstream failures inside a 200 response.
            error = data.get("error") if isinstance(data, dict) else None
            if response.status_code != 200 or error:
                message = error.get("message") if isinstance(error, dict) else response.text
                raise OpenRouterError(f"HTTP {response.status_code}: {message}")
            return data
        raise AssertionError("unreachable")


def _within_cap(pricing: dict[str, str]) -> bool:
    per_m = [float(pricing.get(key) or 0) * 1_000_000 for key in ("prompt", "completion")]
    per_request = float(pricing.get("request") or 0)
    return all(price <= MAX_PRICE_PER_M for price in per_m) and per_request == 0


def _full_precision(endpoint: dict[str, Any]) -> bool:
    return (endpoint.get("quantization") or "unknown") in ALLOWED_QUANTIZATIONS


def _usage(data: dict[str, Any], input_key: str, output_key: str) -> Usage:
    usage = data.get("usage") or {}
    return Usage(
        model=data.get("model", "?"),
        input_tokens=usage.get(input_key, 0),
        output_tokens=usage.get(output_key, 0),
        cost=float(usage.get("cost") or 0),
    )


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    try:
        return min(float(response.headers["retry-after"]), 30.0)
    except (KeyError, ValueError):
        return 2.0 * 2**attempt
