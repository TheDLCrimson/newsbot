"""A fake OpenRouter API on top of httpx.MockTransport."""

import json
from collections.abc import Callable
from typing import Any

import httpx

from newsbot.openrouter import OpenRouter

CHEAP_ENDPOINT = {"pricing": {"prompt": "0.000000049", "completion": "0.000000098", "request": "0"}}


def chat_response(content: Any, model: str = "m", finish_reason: str = "stop") -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content)
    return httpx.Response(
        200,
        json={
            "model": model,
            "choices": [{"message": {"content": text}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.00001},
        },
    )


class FakeOpenRouter:
    """Serves cheap endpoint listings and delegates generation calls to `on_post`."""

    def __init__(
        self,
        on_post: Callable[[str, dict[str, Any]], httpx.Response],
        endpoints: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.on_post = on_post
        self.endpoints = endpoints or {}
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.endpoint_lookups: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/endpoints"):
            model = path.removeprefix("/api/v1/models/").removesuffix("/endpoints")
            self.endpoint_lookups.append(model)
            if model not in self.endpoints and self.endpoints:
                return httpx.Response(404, json={"error": {"message": "Not Found"}})
            listing = self.endpoints.get(model, [CHEAP_ENDPOINT])
            return httpx.Response(200, json={"data": {"endpoints": listing}})
        body = json.loads(request.content)
        self.posts.append((path, body))
        return self.on_post(path, body)

    def client(self) -> tuple[httpx.AsyncClient, OpenRouter]:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return http, OpenRouter(http, "test-key")
