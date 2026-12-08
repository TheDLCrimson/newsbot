from typing import Any

import httpx
import pytest
from fakes import CHEAP_ENDPOINT, FakeOpenRouter, chat_response

from newsbot import openrouter
from newsbot.openrouter import MAX_PRICE_PER_M, ModelNotAllowedError, OpenRouterError

SCHEMA = {"type": "object"}


def never_called(path: str, body: dict[str, Any]) -> httpx.Response:
    raise AssertionError("no generation request expected")


@pytest.mark.parametrize(
    "model",
    [
        "google/gemini-3.1-flash-lite",
        "anthropic/claude-haiku-4.5",
        "openai/gpt-5-nano",
        "~typesafe/jev-latest",
        "~deepseek/deepseek-flash-latest",
    ],
)
async def test_blocked_vendors_and_aliases_are_refused_offline(model: str) -> None:
    fake = FakeOpenRouter(never_called)
    http, client = fake.client()
    async with http:
        with pytest.raises(ModelNotAllowedError):
            await client.check_allowed(model)
    assert fake.endpoint_lookups == []


def endpoint(
    prompt_per_m: float,
    completion_per_m: float,
    request: str = "0",
    quantization: str | None = None,
) -> dict[str, Any]:
    return {
        "pricing": {
            "prompt": str(prompt_per_m / 1e6),
            "completion": str(completion_per_m / 1e6),
            "request": request,
        },
        "quantization": quantization,
    }


@pytest.mark.parametrize(
    ("listing", "allowed"),
    [
        ([endpoint(0.049, 0.098)], True),
        # One expensive provider does not disqualify a model with a cheap one.
        ([endpoint(0.21, 0.56), endpoint(0.04, 0.08)], True),
        ([endpoint(0.21, 0.56)], False),
        ([endpoint(0.1, MAX_PRICE_PER_M + 0.01)], False),
        ([endpoint(0.0, 0.0, request="0.001")], False),
        ([endpoint(0.042, 0.0)], True),  # Jev: output tokens are free
        # DeepSeek on 2026-10-20: the cheap hosts were FP4, the usable ones FP8.
        ([endpoint(0.04, 0.136, quantization="fp4")], False),
        ([endpoint(0.04, 0.136, quantization="fp4"), endpoint(0.09, 0.18, "0", "fp8")], True),
        ([endpoint(0.0, 0.0, quantization="unknown")], True),
    ],
)
async def test_price_cap_and_quantization(listing: list[dict[str, Any]], allowed: bool) -> None:
    fake = FakeOpenRouter(never_called, endpoints={"acme/model": listing})
    http, client = fake.client()
    async with http:
        if allowed:
            await client.check_allowed("acme/model")
        else:
            with pytest.raises(ModelNotAllowedError):
                await client.check_allowed("acme/model")


async def test_unknown_model_is_refused() -> None:
    fake = FakeOpenRouter(never_called, endpoints={"acme/other": [CHEAP_ENDPOINT]})
    http, client = fake.client()
    async with http:
        with pytest.raises(ModelNotAllowedError, match="not found"):
            await client.check_allowed("acme/missing")


async def test_chat_json_request_shape_and_parsing() -> None:
    fake = FakeOpenRouter(lambda path, body: chat_response({"ok": True}, model="acme/m"))
    http, client = fake.client()
    async with http:
        data, usage = await client.chat_json("acme/m", "sys", "user", "name", SCHEMA)
        await client.chat_json("acme/m", "sys", "user", "name", SCHEMA)

    assert data == {"ok": True}
    assert (usage.model, usage.input_tokens, usage.output_tokens) == ("acme/m", 100, 50)
    path, body = fake.posts[0]
    assert path == "/api/v1/chat/completions"
    assert body["model"] == "acme/m"
    assert body["reasoning"] == {"effort": "none"}
    assert body["provider"]["max_price"] == {
        "prompt": MAX_PRICE_PER_M,
        "completion": MAX_PRICE_PER_M,
    }
    assert "fp4" not in body["provider"]["quantizations"]
    assert "fp8" in body["provider"]["quantizations"]
    assert body["response_format"]["json_schema"]["strict"] is True
    # The allow check is cached per model.
    assert fake.endpoint_lookups == ["acme/m"]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (chat_response("not json"), "not JSON"),
        (chat_response('{"a": 1', finish_reason="length"), "max_tokens"),
        (httpx.Response(200, json={"error": {"message": "Upstream overloaded"}}), "overloaded"),
        (httpx.Response(400, json={"error": {"message": "bad request"}}), "bad request"),
    ],
)
async def test_chat_json_errors(response: httpx.Response, message: str) -> None:
    fake = FakeOpenRouter(lambda path, body: response)
    http, client = fake.client()
    async with http:
        with pytest.raises(OpenRouterError, match=message):
            await client.chat_json("acme/m", "sys", "user", "name", SCHEMA)


async def test_retries_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(openrouter.asyncio, "sleep", fake_sleep)
    responses = iter(
        [
            httpx.Response(429, headers={"retry-after": "3"}),
            httpx.Response(503),
            chat_response({"ok": True}),
        ]
    )
    fake = FakeOpenRouter(lambda path, body: next(responses))
    http, client = fake.client()
    async with http:
        data, _ = await client.chat_json("acme/m", "sys", "user", "name", SCHEMA)

    assert data == {"ok": True}
    assert sleeps == [3.0, 8.0]


async def test_decide_uses_decisions_endpoint() -> None:
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "typesafe/jev-1.13-20260917",
                "answers": {"is_finance": {"type": "noul", "noul": 0.98}},
                "usage": {"input_tokens": 346, "output_tokens": 36, "cost": 1.4532e-05},
            },
        )

    fake = FakeOpenRouter(on_post)
    http, client = fake.client()
    async with http:
        answers, usage = await client.decide("typesafe/jev-1.13", "state", {"q": {}})

    assert fake.posts[0][0] == "/api/alpha/decisions"
    assert answers["is_finance"]["noul"] == 0.98
    assert usage.cost == pytest.approx(1.4532e-05)
