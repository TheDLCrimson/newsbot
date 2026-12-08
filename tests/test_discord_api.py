import json

import pytest
from fake_discord import BRIEFING_CHANNEL, GUILD_ID, FakeDiscord

from newsbot import discord_api
from newsbot.discord_api import DiscordError, Message, jump_url


async def test_forum_post_then_reply_in_the_thread() -> None:
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        starter = await bot.start_post(BRIEFING_CHANNEL, name="📰 Briefing", content="intro")
        reply = await bot.send(starter.channel_id, content="story")
        guild = await bot.guild_of(BRIEFING_CHANNEL)

    # A thread is a channel, so the reply is an ordinary send to the thread's id.
    assert reply.channel_id == starter.channel_id
    assert fake.threads[starter.channel_id] == "📰 Briefing"
    assert guild == GUILD_ID
    post = fake.requests[0]
    assert post.url.path == f"/api/v10/channels/{BRIEFING_CHANNEL}/threads"
    assert post.headers["authorization"].startswith("Bot ")
    # Headlines are untrusted: never ping anyone.
    assert json.loads(post.content)["message"]["allowed_mentions"] == {"parse": []}


async def test_edit_targets_a_message_in_its_channel() -> None:
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        message = await bot.send(BRIEFING_CHANNEL, content="old")
        await bot.edit(message.channel_id, message.id, content="new")

    patch = fake.requests[-1]
    assert patch.method == "PATCH"
    assert patch.url.path.endswith(f"/channels/{BRIEFING_CHANNEL}/messages/{message.id}")
    assert fake.messages[message.id]["content"] == "new"


async def test_a_post_can_be_retitled() -> None:
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        starter = await bot.start_post(BRIEFING_CHANNEL, name="🎮 Games", content="x")
        await bot.rename_post(starter.channel_id, "🎮 Games · 5 stories")

    assert fake.threads[starter.channel_id] == "🎮 Games · 5 stories"


async def test_long_titles_are_cut_to_discords_limit() -> None:
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        starter = await bot.start_post(BRIEFING_CHANNEL, name="x" * 200, content="x")

    assert len(fake.threads[starter.channel_id]) == discord_api.THREAD_NAME_CHARS


async def test_waits_out_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(discord_api.asyncio, "sleep", fake_sleep)
    fake = FakeDiscord()
    fake.rate_limit_next = 2
    http, bot = fake.bot()
    async with http:
        await bot.send(BRIEFING_CHANNEL, content="hi")

    assert len(sleeps) == 2
    assert len(fake.messages) == 1


async def test_client_errors_raise() -> None:
    fake = FakeDiscord()
    fake.fail_after = 0
    http, bot = fake.bot()
    async with http:
        with pytest.raises(DiscordError, match="simulated failure"):
            await bot.send(BRIEFING_CHANNEL, content="hi")


def test_jump_url() -> None:
    assert jump_url("9", Message(id="3", channel_id="7")) == "https://discord.com/channels/9/7/3"


async def test_a_long_rate_limit_is_refused_rather_than_waited_out() -> None:
    # Renaming a channel is capped at 2 per 10 minutes. Sitting that out would cost the
    # job its whole budget, so it fails and the next run picks it up.
    fake = FakeDiscord()
    fake.rate_limit_next = 1
    fake.retry_after = 600.0
    http, bot = fake.bot()
    async with http:
        with pytest.raises(DiscordError, match="longer than we will wait"):
            await bot.rename_post("123", "new name")


async def test_every_request_identifies_the_bot() -> None:
    # Discord requires this header and enforces it unevenly: the same call that worked
    # from a laptop came back 403 "internal network error" from a GitHub runner.
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await bot.send(BRIEFING_CHANNEL, content="hi")
        await bot.guild_of(BRIEFING_CHANNEL)

    assert fake.requests
    for request in fake.requests:
        assert request.headers["user-agent"].startswith("DiscordBot (")
