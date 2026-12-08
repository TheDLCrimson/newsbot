from datetime import timedelta

from conftest import NOW
from fake_discord import BRIEFING_CHANNEL, READER_ID, SOMEONE_ELSE, FakeDiscord
from test_briefing import seed
from test_hot import SOURCES

from newsbot.briefing import post_briefing
from newsbot.config import ReactionRules
from newsbot.feedback import collect, profile_text, taste
from newsbot.store import Store

RULES = ReactionRules()


def story_ids(fake: FakeDiscord) -> list[str]:
    """Message ids of the story embeds, in the order they were posted."""
    return [
        message_id
        for message_id, message in fake.messages.items()
        if message.get("embeds") and "url" in message["embeds"][0]
    ]


async def test_every_story_gets_the_answer_buttons(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)

    posted = story_ids(fake)
    assert len(posted) == 3
    assert all(list(fake.reactions[message_id]) == ["👍", "👎"] for message_id in posted)
    # The intro and the list are not stories, so they get no buttons.
    assert set(fake.reactions) == set(posted)


async def test_the_bots_own_seed_is_not_an_answer(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        assert await collect(store, bot, RULES, NOW) == 0

    assert store.reactions("2000-01-01") == []


async def test_reactions_become_a_profile(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        gold, fed, phone = story_ids(fake)
        fake.react(gold, "👍")
        fake.react(fed, "❤️")  # not a seeded button, but still a yes
        fake.react(phone, "👎")
        fake.react(phone, "🤡")  # meaningless to us, and ignored
        assert await collect(store, bot, RULES, NOW) == 3

    rows = {row.story_key: row for row in store.reactions("2000-01-01")}
    assert rows["gold-record"].positive == 1
    assert rows["fed-cut"].positive == 1
    phone_row = rows["new-phone"]
    assert (phone_row.day, phone_row.category, phone_row.country) == ("2026-09-22", "tech", "CN")
    assert (phone_row.positive, phone_row.negative, phone_row.signal) == (0, 1, -1)

    profile = taste(store, RULES, NOW)
    assert profile is not None
    assert profile.signals == 3
    assert profile.liked == [("finance", 2)]
    assert profile.skipped == [("tech", 1)]
    assert profile_text(profile).startswith("opens finance (2), skips tech (1), recently opened:")


async def test_collecting_twice_updates_rather_than_duplicates(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        gold = story_ids(fake)[0]
        fake.react(gold, "👍")
        await collect(store, bot, RULES, NOW)
        fake.react(gold, "🔥", count=2)  # someone else agrees, an hour later
        await collect(store, bot, RULES, NOW)

    [row] = store.reactions("2000-01-01")
    assert (row.story_key, row.positive, row.negative) == ("gold-record", 3, 0)


async def test_too_little_evidence_is_no_profile(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        fake.react(story_ids(fake)[0], "👍")
        await collect(store, bot, RULES, NOW)

    assert taste(store, RULES, NOW) is None  # one tap is not a habit
    assert profile_text(None) == ""


async def test_old_reactions_drop_out_of_the_profile(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        for message_id in story_ids(fake):
            fake.react(message_id, "👍")
        await collect(store, bot, RULES, NOW)

    assert taste(store, RULES, NOW) is not None
    later = NOW + timedelta(days=RULES.profile_days + 1)
    assert taste(store, RULES, later) is None


async def test_seeding_can_be_switched_off(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    quiet = ReactionRules(seed=[])
    async with http:
        result = await post_briefing(
            store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, quiet
        )

    assert result.startswith("posted briefing")
    assert fake.reactions == {}


async def test_only_the_readers_own_reactions_count(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        gold, fed, _phone = story_ids(fake)
        fake.react(gold, "👍", by=READER_ID)
        fake.react(fed, "👍", by=SOMEONE_ELSE)  # a friend in the server, not the reader
        recorded = await collect(store, bot, RULES, NOW, reader_id=READER_ID)

    assert recorded == 1
    [row] = store.reactions("2000-01-01")
    assert (row.story_key, row.positive) == ("gold-record", 1)


async def test_without_a_reader_id_everyone_counts(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW, RULES)
        gold = story_ids(fake)[0]
        fake.react(gold, "👍", by=SOMEONE_ELSE)
        recorded = await collect(store, bot, RULES, NOW)

    assert recorded == 1  # alone in a private server this is the right answer
