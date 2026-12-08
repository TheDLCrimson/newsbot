"""A fake Discord bot API on top of httpx.MockTransport."""

import itertools
import json
from typing import Any
from urllib.parse import unquote

import httpx

from newsbot.discord_api import Bot

GUILD_ID = "900"
BRIEFING_CHANNEL = "500"
BREAKING_CHANNEL = "501"
BOT_TOKEN = "bot-token"
READER_ID = "777"
SOMEONE_ELSE = "888"


class FakeDiscord:
    def __init__(self) -> None:
        self._ids = itertools.count(1000)
        self.messages: dict[str, dict[str, Any]] = {}  # id -> stored message
        self.threads: dict[str, str] = {}  # thread id -> name
        # message id -> emoji -> {"count": int, "me": bool}
        self.reactions: dict[str, dict[str, dict[str, Any]]] = {}
        # message id -> emoji -> user ids, for the who-reacted endpoint
        self.reactors: dict[str, dict[str, list[str]]] = {}
        self.requests: list[httpx.Request] = []
        self.fail_after: int | None = None  # simulate a crash after N sent messages
        self.rate_limit_next = 0
        self.retry_after = 0.0
        self.refuse_renames = False  # simulate a missing Manage Threads permission

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.rate_limit_next:
            self.rate_limit_next -= 1
            return httpx.Response(429, json={"retry_after": self.retry_after, "global": False})

        path = request.url.path
        parts = path.strip("/").split("/")  # api, v10, channels, <id>, ...
        method = request.method
        if method == "GET" and "/reactions/" in path:
            users = self.reactors.get(parts[5], {}).get(unquote(parts[7]), [])
            return httpx.Response(200, json=[{"id": u} for u in users])
        if method == "GET" and path.endswith("/messages"):
            return self._thread_messages(parts[3])
        if method == "GET":
            return httpx.Response(200, json={"id": parts[3], "guild_id": GUILD_ID})
        if method == "PUT" and "/reactions/" in path:
            return self._add_reaction(parts[5], unquote(parts[7]))

        body = json.loads(request.content)
        if method == "PATCH" and path.endswith(f"/channels/{parts[3]}"):
            if self.refuse_renames:
                return httpx.Response(403, json={"message": "Missing Permissions"})
            self.threads[parts[3]] = body["name"]
            return httpx.Response(200, json={"id": parts[3], "name": body["name"]})
        if method == "PATCH":
            message_id = parts[5]
            if message_id not in self.messages:
                return httpx.Response(404, json={"message": "Unknown Message"})
            self.messages[message_id].update(body)
            return httpx.Response(200, json={"id": message_id, **self.messages[message_id]})

        if self.fail_after is not None and len(self.messages) >= self.fail_after:
            return httpx.Response(400, json={"message": "simulated failure"})
        if path.endswith("/threads"):
            return self._start_post(body)
        return self._send(parts[3], body)

    def _send(self, channel_id: str, body: dict[str, Any]) -> httpx.Response:
        message_id = str(next(self._ids))
        self.messages[message_id] = {**body, "channel_id": channel_id}
        return httpx.Response(200, json={"id": message_id, "channel_id": channel_id})

    def _start_post(self, body: dict[str, Any]) -> httpx.Response:
        # A forum post's starter message shares the thread's id.
        thread_id = str(next(self._ids))
        self.threads[thread_id] = body["name"]
        self.messages[thread_id] = {**body["message"], "channel_id": thread_id}
        return httpx.Response(
            200,
            json={
                "id": thread_id,
                "name": body["name"],
                "message": {"id": thread_id, "channel_id": thread_id},
            },
        )

    def _thread_messages(self, channel_id: str) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "id": message_id,
                    "channel_id": channel_id,
                    "reactions": [
                        {"emoji": {"name": emoji, "id": None}, **state}
                        for emoji, state in self.reactions.get(message_id, {}).items()
                    ],
                }
                for message_id, message in self.messages.items()
                if message["channel_id"] == channel_id
            ],
        )

    def _add_reaction(self, message_id: str, emoji: str) -> httpx.Response:
        state = self.reactions.setdefault(message_id, {}).setdefault(
            emoji, {"count": 0, "me": False}
        )
        if not state["me"]:
            state["count"] += 1
            state["me"] = True
        return httpx.Response(204)

    def react(self, message_id: str, emoji: str, count: int = 1, by: str = READER_ID) -> None:
        """Someone other than the bot reacts, on top of any seeded reaction."""
        state = self.reactions.setdefault(message_id, {}).setdefault(
            emoji, {"count": 0, "me": False}
        )
        state["count"] += count
        self.reactors.setdefault(message_id, {}).setdefault(emoji, []).append(by)

    def bot(self) -> tuple[httpx.AsyncClient, Bot]:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return http, Bot(http, BOT_TOKEN)

    def in_thread(self, thread_id: str) -> list[dict[str, Any]]:
        return [m for m in self.messages.values() if m["channel_id"] == thread_id]
