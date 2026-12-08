"""Talking to Discord as a bot, over the REST API only.

There is no gateway connection and nothing to host: every call below is one HTTPS request
made by whichever process is running the job, which then exits. The bot shows as offline
in the member list and posts and reads all the same.

The bot needs these permissions on the two channels it uses: View Channel, Send Messages,
Send Messages in Threads, Create Posts, Embed Links, Read Message History, Add Reactions.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
# Discord requires this shape on every API call and enforces it unevenly: posting from a
# laptop worked with httpx's default agent, while the identical request from a GitHub
# runner came back 403 "internal network error" (code 40333) until this was set.
# See https://discord.com/developers/docs/reference#user-agent
BOT_USER_AGENT = "DiscordBot (https://github.com/TheDLCrimson/newsbot, 0.1)"
MAX_ATTEMPTS = 5
# Longest we will sit out a rate limit. Message buckets clear in seconds, but renaming a
# channel is capped at 2 per 10 minutes, and waiting that out would burn the whole job.
# Anything slower than this is reported as an error for the caller to shrug off or retry
# on the next run.
MAX_RETRY_WAIT = 60.0
# Discord limits, see https://discord.com/developers/docs/resources/message#embed-object
EMBEDS_PER_MESSAGE = 10
EMBED_TOTAL_CHARS = 6000
EMBED_TITLE_CHARS = 256
EMBED_DESCRIPTION_CHARS = 4096
CONTENT_CHARS = 2000
THREAD_NAME_CHARS = 100
# Headlines are untrusted text: never let them ping anyone.
NO_MENTIONS: dict[str, Any] = {"parse": []}


class DiscordError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    channel_id: str  # the thread id for messages inside a forum post


class Bot:
    """Everything this project does to Discord.

    A thread is a channel, so posting inside a forum post is an ordinary send to the
    thread's id. That is the one simplification a bot buys over a webhook, which had to
    carry the thread along as a query parameter on every call.
    """

    def __init__(self, http: httpx.AsyncClient, token: str) -> None:
        self._http = http
        self._headers = {
            "Authorization": f"Bot {token.strip()}",
            "User-Agent": BOT_USER_AGENT,
        }

    async def guild_of(self, channel_id: str) -> str:
        """The server a channel belongs to, needed to build jump links."""
        data = await self._call("GET", f"/channels/{channel_id}")
        return str(data["guild_id"])

    async def send(
        self,
        channel_id: str,
        *,
        content: str | None = None,
        embeds: list[dict[str, Any]] | None = None,
    ) -> Message:
        """Post a message to a channel or thread."""
        data = await self._call(
            "POST", f"/channels/{channel_id}/messages", json=_body(content, embeds)
        )
        return Message(id=str(data["id"]), channel_id=str(data["channel_id"]))

    async def start_post(
        self,
        channel_id: str,
        *,
        name: str,
        content: str | None = None,
        embeds: list[dict[str, Any]] | None = None,
    ) -> Message:
        """Open a forum post. The reply is the thread, carrying its starter message."""
        body = {"name": name[:THREAD_NAME_CHARS], "message": _body(content, embeds)}
        data = await self._call("POST", f"/channels/{channel_id}/threads", json=body)
        thread_id = str(data["id"])
        starter = data.get("message") or {}
        # For a forum post the starter message shares the thread's id, but take what the
        # reply actually says rather than relying on that.
        return Message(id=str(starter.get("id") or thread_id), channel_id=thread_id)

    async def edit(
        self,
        channel_id: str,
        message_id: str,
        *,
        content: str | None = None,
        embeds: list[dict[str, Any]] | None = None,
    ) -> None:
        """Change one of the bot's own messages. Fields left out are not touched."""
        body = _body(content, embeds, keep_empty=True)
        await self._call("PATCH", f"/channels/{channel_id}/messages/{message_id}", json=body)

    async def rename_post(self, thread_id: str, name: str) -> None:
        """Retitle a forum post. A webhook could not do this; a bot can."""
        await self._call("PATCH", f"/channels/{thread_id}", json={"name": name[:THREAD_NAME_CHARS]})

    async def messages(self, channel_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """The most recent messages of a channel or thread, each with its reactions.

        One call covers a whole briefing post, which is far cheaper than asking for each
        message on its own.
        """
        data = await self._call(
            "GET", f"/channels/{channel_id}/messages", params={"limit": min(limit, 100)}
        )
        return data if isinstance(data, list) else []

    async def add_reaction(self, channel_id: str, message_id: str, emoji: str) -> None:
        """Put one reaction on a message, so reacting back is a single tap. Idempotent."""
        await self._call(
            "PUT",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{quote(emoji, safe='')}/@me",
        )

    async def reaction_users(self, channel_id: str, message_id: str, emoji: str) -> set[str]:
        """Who reacted with one emoji. The message object only carries a total count."""
        data = await self._call(
            "GET",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{quote(emoji, safe='')}",
            params={"limit": 100},
        )
        return {str(user["id"]) for user in data} if isinstance(data, list) else set()

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{API_BASE}{path}"
        return await request(self._http, method, url, headers=self._headers, **kwargs)


def _body(
    content: str | None, embeds: list[dict[str, Any]] | None, keep_empty: bool = False
) -> dict[str, Any]:
    body: dict[str, Any] = {"allowed_mentions": NO_MENTIONS}
    if content or (keep_empty and content is not None):
        body["content"] = (content or "")[:CONTENT_CHARS]
    if embeds or (keep_empty and embeds is not None):
        body["embeds"] = embeds
    return body


async def request(http: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> Any:
    """One Discord call, retrying rate limits and server errors."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = await http.request(method, url, timeout=30, **kwargs)
        except httpx.TransportError as exc:
            if attempt == MAX_ATTEMPTS:
                raise DiscordError(f"{type(exc).__name__}: {exc}") from exc
            await asyncio.sleep(2.0 * attempt)
            continue
        if response.status_code == 429 or response.status_code >= 500:
            if attempt == MAX_ATTEMPTS:
                break
            delay = _retry_after(response, attempt)
            if delay > MAX_RETRY_WAIT:
                raise DiscordError(f"rate limited for {delay:.0f}s, longer than we will wait")
            log.warning("Discord %s, retrying in %.1fs", response.status_code, delay)
            await asyncio.sleep(delay)
            continue
        if response.status_code >= 400:
            raise DiscordError(f"HTTP {response.status_code}: {response.text[:500]}")
        await _respect_bucket(response)
        return response.json() if response.content else {}
    raise DiscordError(f"HTTP {response.status_code} after {MAX_ATTEMPTS} attempts")


def _retry_after(response: httpx.Response, attempt: int) -> float:
    try:
        return float(response.json()["retry_after"]) + 0.25
    except (ValueError, KeyError, TypeError):
        pass
    try:
        return float(response.headers["retry-after"]) + 0.25
    except (KeyError, ValueError):
        return 2.0 * attempt


async def _respect_bucket(response: httpx.Response) -> None:
    """Wait out an exhausted rate-limit bucket instead of running into a 429."""
    if response.headers.get("x-ratelimit-remaining") != "0":
        return
    try:
        delay = float(response.headers["x-ratelimit-reset-after"])
    except (KeyError, ValueError):
        return
    await asyncio.sleep(delay)


def jump_url(guild_id: str, message: Message) -> str:
    return f"https://discord.com/channels/{guild_id}/{message.channel_id}/{message.id}"
